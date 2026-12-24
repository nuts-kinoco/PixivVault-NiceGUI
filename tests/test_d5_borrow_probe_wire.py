from urllib.parse import parse_qs, urlsplit
from types import SimpleNamespace

import pytest

from pixivvault_nicegui import external_vault_autounlock
from pixivvault_nicegui.external_vault import VaultError
from pixivvault_nicegui.external_vault_transport import ACCOUNT, OAUTH, SEARCH, VaultResponse
from pixivvault_nicegui.premium_gate import PremiumAuthorization
from pixivvault_nicegui.request_policy import RequestRetryPolicy
from test_oauth_send_boundary import make_vault, payout
from test_premium_authorization import CHECK, Protection, TEST_PASSWORD


SEARCH_OK = VaultResponse(200, {'illusts': [{'id': 1, 'total_bookmarks': 1400}]})


def oauth_result(user):
    return VaultResponse(200, {
        'user': user, 'access_token': 'synthetic-rotated-access',
        'refresh_token': 'synthetic-rotated-refresh', 'expires_in': 3600,
    })


@pytest.fixture
def activation(tmp_path, monkeypatch):
    vaults = []

    def create(responses, *, cached=None, payout_limit=10, borrow_limit=200):
        vault, wire, scope = make_vault(tmp_path, responses)
        if cached is not None:
            epoch, data = vault._snapshot()
            data['slots']['1'].update({
                'access_token': 'synthetic-cached-access', 'account_uid': 42,
                'token_expires_at_ms': 5000000, **cached,
            })
            vault._publish(epoch, data)
        protection = Protection()
        monkeypatch.setattr(external_vault_autounlock, '_dpapi', protection)
        gate = PremiumAuthorization(vault, protect=protection, verifier=CHECK)
        vaults.append((vault, gate))
        vault.premium_authorization = gate
        vault.transport.bind_premium_authorization(gate.require_borrow_authorized)
        vault.enable_request_budget(payout_limit=payout_limit, borrow_limit=borrow_limit, min_interval=0)
        policy = RequestRetryPolicy(lambda: SimpleNamespace(retry_limit=1, rate_limit_wait_seconds=3))
        vault.transport.bind_process_send_admission(policy.require_new_send_open)
        vault.transport.bind_borrowed_app_rate_stop(policy.observe_borrowed_app_rate_stop)
        # The real local password prompt may unlock a vault with a different password.
        gate.disable()
        epoch = gate.begin_prompt()
        gate.authenticate(TEST_PASSWORD, expected_epoch=epoch)
        gate.unlock_legacy('generated-password', expected_epoch=epoch)
        return vault, gate, wire, scope, policy, epoch

    yield create
    for vault, gate in vaults:
        gate.end_prompt()
        gate.close()
        vault.close()


def routes(wire):
    return [url.split('?', 1)[0] for url in wire.calls]


def assert_off(gate):
    assert not gate.status()['enabled']
    assert not gate.vault.status()['open']
    assert gate._path('activation-state').read_bytes() == b'off\n'


def test_diagnostic_payout_429_persists_without_secrets(activation, tmp_path):
    import json
    from pixivvault_nicegui.ui.premium_gate_view import verification_error_message
    vault, gate, wire, scope, policy, epoch = activation([
        VaultResponse(429, {'secret': 'synthetic-secret-should-not-appear'})])
    gate.diagnostic_root = tmp_path
    with pytest.raises(VaultError) as failure:
        gate.verify_activation(epoch, True, '', 'synthetic-signing-key')
    assert failure.value.code == 'rate-limited'
    assert failure.value.premium_diagnostic == 'http-429'
    assert 'HTTP 429' in verification_error_message(failure.value.code, failure.value.premium_diagnostic)
    assert routes(wire) == [ACCOUNT]
    assert_off(gate)
    record = json.loads((tmp_path / 'premium-verification-diagnostic.json').read_text(encoding='utf-8'))
    assert record['category'] == 'http-429' and record['http_status'] == 'present'
    assert set(record) == {'time', 'stage', 'reason', 'category', 'http_status'}
    assert 'synthetic' not in str(record)
    assert (tmp_path / 'premium-verification-diagnostic.json').stat().st_size < 512
    assert not scope.gate.snapshot().blocked


def test_diagnostic_local_budget_refusal_is_not_sent(activation, tmp_path):
    from pixivvault_nicegui.ui.premium_gate_view import verification_error_message
    vault, gate, wire, scope, policy, epoch = activation([], payout_limit=0)
    gate.diagnostic_root = tmp_path
    with pytest.raises(VaultError) as failure:
        gate.verify_activation(epoch, True, '', '')
    assert failure.value.code == 'payout-limit'
    assert failure.value.premium_diagnostic == 'not-sent'
    assert '送信前' in verification_error_message(failure.value.code, failure.value.premium_diagnostic)
    assert not wire.calls and not scope.gate.snapshot().blocked
    assert_off(gate)


def test_diagnostic_unknown_and_failed_record_leave_exception_unchanged(activation, tmp_path, monkeypatch):
    from pixivvault_nicegui.ui.premium_gate_view import verification_error_message
    vault, gate, wire, scope, policy, epoch = activation([])
    gate.diagnostic_root = tmp_path / 'missing-directory'
    def fail():
        raise VaultError('borrowed-rate-limited')
    monkeypatch.setattr(vault, 'probe_premium_search', fail)
    with pytest.raises(VaultError) as failure:
        gate.verify_activation(epoch, True, '', '')
    assert failure.value.code == 'borrowed-rate-limited'
    assert failure.value.premium_diagnostic == 'unknown'
    assert '判別できません' in verification_error_message(failure.value.code, failure.value.premium_diagnostic)
    assert not wire.calls
    assert_off(gate)


def test_diagnostic_received_429_dominates_later_local_refusal():
    from pixivvault_nicegui.premium_diagnostic import observation, status_observed, local_refusal, classify
    with observation() as state:
        status_observed(429)
        local_refusal('rate-limited')
        assert classify(state, 'rate-limited') == 'http-429'


def test_diagnostic_never_writes_inside_vault(activation):
    vault, gate, wire, _, _, epoch = activation([], payout_limit=0)
    gate.diagnostic_root = vault.root
    with pytest.raises(VaultError, match='payout-limit'):
        gate.verify_activation(epoch, True, '', '')
    assert not (vault.root / 'premium-verification-diagnostic.json').exists()


def test_cold_oauth_probe_uses_exactly_one_search_and_defers_reports(activation, monkeypatch):
    vault, gate, wire, scope, _, epoch = activation([
        payout(), oauth_result({'id': 42, 'is_premium': True}), SEARCH_OK,
    ])
    monkeypatch.setattr(vault, '_cache_pages', lambda *args: pytest.fail('search results must stay out of the cache'))
    gate.verify_activation(epoch, True, '', '')
    assert routes(wire) == [ACCOUNT, OAUTH, SEARCH]
    query = parse_qs(urlsplit(wire.calls[-1]).query)
    assert query['sort'] == ['popular_desc'] and query['bookmark_num_min'] == ['1000']
    assert 'offset' not in query
    assert gate.status()['enabled'] and not scope.gate.snapshot().blocked
    assert vault._snapshot()[1]['slots']['1']['is_premium'] is True
    assert not vault._pages and len(vault.transport._online) == 1
    assert vault._request_budget.counts(1, {'account_uid': 42}) == (1, 1)


@pytest.mark.parametrize('flag,code', [
    ({}, 'premium-evidence-unavailable'),
    ({'is_premium': None}, 'premium-evidence-unavailable'),
    ({'is_premium': 1}, 'premium-evidence-unavailable'),
    ({'is_premium': False}, 'not-premium'),
])
def test_oauth_response_must_explicitly_prove_premium(activation, flag, code):
    _, gate, wire, _, _, epoch = activation([payout(), oauth_result({'id': 42, **flag}), SEARCH_OK], cached={})
    with pytest.raises(VaultError, match=code):
        gate.verify_activation(epoch, True, '', '')
    assert routes(wire) == [ACCOUNT, OAUTH]
    assert_off(gate)


@pytest.mark.parametrize('body', [
    {'illusts': []},
    {'illusts': [{'id': 1, 'total_bookmarks': 999}]},
    {'illusts': [{'id': True, 'total_bookmarks': 1400}]},
    {'illusts': {'id': 1, 'total_bookmarks': 1400}},
    {'error': {'message': 'synthetic search failure'}, 'illusts': [{'id': 1, 'total_bookmarks': 1400}]},
])
def test_cached_true_requires_a_valid_single_search(activation, body):
    _, gate, wire, _, _, epoch = activation([VaultResponse(200, body)], cached={'is_premium': True})
    with pytest.raises(VaultError, match='premium-probe-unverified'):
        gate.verify_activation(epoch, True, '', '')
    assert routes(wire) == [SEARCH]
    assert_off(gate)


def test_cached_explicit_false_is_not_nonempty_search_success(activation):
    _, gate, wire, _, _, epoch = activation([SEARCH_OK], cached={'is_premium': False})
    with pytest.raises(VaultError, match='not-premium'):
        gate.verify_activation(epoch, True, '', '')
    assert not wire.calls
    assert_off(gate)


def test_rejected_payout_does_not_relabel_the_previous_token_or_block_retry(activation):
    refused = VaultResponse(200, {'account': {'user': {'id': 52, 'is_premium': False}}})
    fresh = VaultResponse(200, {'account': {'access_token': 'synthetic-other-account',
                                             'user': {'id': 53, 'is_premium': True}},
                               'expiresAt': 5000000})
    vault, gate, wire, _, _, epoch = activation([refused, fresh, SEARCH_OK], cached={})
    with pytest.raises(VaultError, match='not-premium'):
        gate.verify_activation(epoch, True, '', '')
    assert_off(gate)
    gate.end_prompt()
    epoch = gate.begin_prompt()
    gate.authenticate(TEST_PASSWORD, expected_epoch=epoch)
    gate.unlock_legacy('generated-password', expected_epoch=epoch)
    cached = vault._snapshot()[1]['slots']['1']
    assert cached['access_token'] == 'synthetic-cached-access'
    assert 'is_premium' not in cached
    gate.verify_activation(epoch, True, '', '')
    assert routes(wire) == [ACCOUNT, ACCOUNT, SEARCH]
    assert gate.status()['enabled']


def test_expired_false_evidence_does_not_apply_to_a_new_token(activation):
    fresh = VaultResponse(200, {'account': {'access_token': 'synthetic-fresh',
                                            'user': {'id': 42, 'is_premium': True}},
                               'expiresAt': 5000000})
    _, gate, wire, _, _, epoch = activation(
        [fresh, SEARCH_OK], cached={'is_premium': False, 'token_expires_at_ms': 900000})
    gate.verify_activation(epoch, True, '', '')
    assert routes(wire) == [ACCOUNT, SEARCH]
    assert gate.status()['enabled']


@pytest.mark.parametrize('status', [401,403,429])
def test_pixiv_search_stop_is_latched_and_never_retried(activation, status):
    _, gate, wire, scope, policy, epoch = activation(
        [VaultResponse(status, {}), SEARCH_OK], cached={'is_premium': True})
    with pytest.raises(VaultError, match='pixiv-network-stopped'):
        gate.verify_activation(epoch, True, '', '')
    assert routes(wire) == [SEARCH]
    assert scope.gate.snapshot().status_code == status
    if status == 429:assert policy._rate_stopped
    assert_off(gate)


@pytest.mark.parametrize('case,code', [
    ('shared-stop', 'pixiv-network-stopped'),
    ('process-stop', 'pixiv-network-stopped'),
    ('socket', 'socket-shutdown-unverified'),
    ('unverified-stop', 'borrow-stop-unverified'),
    ('payout-cap', 'payout-limit'),
    ('cached-payout-cap', 'payout-limit'),
    ('borrow-cap', 'account-cooldown'),
])
def test_admission_is_checked_before_any_payout_or_search(activation, monkeypatch, case, code):
    payout_limit = 0 if case.endswith('payout-cap') else 10
    borrow_limit = 0 if case == 'borrow-cap' else 200
    cached = {'is_premium': True} if case == 'cached-payout-cap' else None
    vault, gate, wire, scope, policy, epoch = activation(
        [SEARCH_OK], cached=cached, payout_limit=payout_limit, borrow_limit=borrow_limit)
    if case == 'shared-stop':scope.gate.trip(429)
    if case == 'process-stop':policy.observe_borrowed_app_rate_stop()
    if case == 'unverified-stop':vault.transport.bind_shared_pixiv_stop(None)
    with monkeypatch.context() as patch:
        if case == 'socket':
            patch.setattr(type(vault.transport), 'revocation_unverified', True)
        with pytest.raises(VaultError, match=code):
            gate.verify_activation(epoch, True, '', '')
    assert not wire.calls
    assert_off(gate)


@pytest.mark.parametrize('reply,code', [
    (VaultResponse(400, {'error': 'synthetic response'}), 'payout-auth-rejected'),
    (VaultResponse(401, {}), 'payout-auth-rejected'),
    (VaultResponse(403, {}), 'payout-auth-rejected'),
    (VaultResponse(429, {}), 'rate-limited'),
    (VaultResponse(503, {}), 'payout-failed'),
])
def test_shaft_failure_is_single_attempt_and_does_not_latch_pixiv_stop(activation, reply, code):
    _, gate, wire, scope, _, epoch = activation([reply, payout()])
    with pytest.raises(VaultError, match=code):
        gate.verify_activation(epoch, True, '', '')
    assert routes(wire) == [ACCOUNT]
    assert not scope.gate.snapshot().blocked
    assert_off(gate)


@pytest.mark.parametrize('oauth_reply,code', [
    (VaultResponse(400, {'error': 'invalid_grant'}), 'invalid-grant'),
    (VaultResponse(403, {'code': 918}), 'oauth-failed'),
])
def test_oauth_failure_never_retries_profile_or_reports_during_probe(activation, oauth_reply, code):
    _, gate, wire, _, _, epoch = activation([payout(), oauth_reply, SEARCH_OK])
    with pytest.raises(VaultError, match=code):
        gate.verify_activation(epoch, True, '', '')
    assert routes(wire) == [ACCOUNT, OAUTH]
    assert_off(gate)
