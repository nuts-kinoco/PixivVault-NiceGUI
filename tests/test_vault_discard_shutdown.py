"""Exercise the real generation store and Shaft policy with synthetic replies."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from pixivvault_nicegui.external_vault import VaultError
from pixivvault_nicegui.external_vault_transport import ACCOUNT, OAUTH, VaultResponse
from test_oauth_send_boundary import make_vault, payout, reopened


FRESH_ACCESS = 'fixture-fresh'
ROTATED_ACCESS = 'fixture-rotated'
UNCONFIRMED_REFRESH = 'fixture-unused'
UNCONFIRMED_ACCESS = 'fixture-old'

FRESH = VaultResponse(200, {'account': {'access_token': FRESH_ACCESS}, 'expiresAt': 9000000})
ROTATED = VaultResponse(200, {'access_token': ROTATED_ACCESS, 'expires_in': 3600})


@pytest.mark.parametrize('status', (401, 403, 429))
def test_discard_all_pending_preserves_history_stop_and_payout_limits(tmp_path, status):
    vault, wire, scope = make_vault(tmp_path, [payout(), VaultError('transport-failed')])
    budget = []
    vault.transport.bind_request_budget(lambda *args: budget.append(args))
    try:
        with pytest.raises(VaultError, match='pixiv-outcome-uncertain'):
            vault.refresh(1)
        epoch, data = vault._snapshot()
        data['slots']['2'].update(oauth_send_pending=True, refresh_token=UNCONFIRMED_REFRESH,
                                  access_token=UNCONFIRMED_ACCESS, payout_not_before=1200)
        vault._publish(epoch, data)
        generation = vault.root / 'generations' / vault._revision / 'vault.enc'
        before = generation.read_bytes()
        scope.gate.trip(status)
        stopped = scope.gate.snapshot()
        vault._resolve_pending_borrow()
        resolved = vault._revision
        vault._resolve_pending_borrow()
        assert vault._revision == resolved
        assert generation.read_bytes() == before and scope.gate.snapshot() == stopped
        assert wire.calls == [ACCOUNT, OAUTH] and budget == [('payout', 1)]
        slots = vault._snapshot()[1]['slots']
        assert not vault.status()['oauth_review_required']
        assert all('refresh_token' not in s and 'access_token' not in s for s in slots.values())
        assert slots['2']['payout_not_before'] == 1200
        with pytest.raises(VaultError, match='pixiv-network-stopped'):
            vault.refresh(1)
        assert wire.calls == [ACCOUNT, OAUTH] and budget == [('payout', 1)]
    finally:
        vault.close()


def test_next_payout_cannot_replay_the_unknown_request(tmp_path):
    vault, wire, _ = make_vault(tmp_path, [payout(), VaultError('transport-failed')])
    try:
        with pytest.raises(VaultError, match='pixiv-outcome-uncertain'):
            vault.refresh(1)
        vault = reopened(vault)
        vault._resolve_pending_borrow()
        wire.responses.extend([payout(), FRESH])
        vault.refresh(1)
        assert wire.calls == [ACCOUNT, OAUTH, ACCOUNT, ACCOUNT]
        assert vault._snapshot()[1]['slots']['1']['access_token'] == FRESH.body['account']['access_token']
    finally:
        vault.close()


def test_legacy_pending_requires_a_fresh_payout_without_oauth(tmp_path):
    vault, wire, _ = make_vault(tmp_path, [payout(), FRESH])
    try:
        epoch, data = vault._snapshot()
        data['slots']['1']['oauth_send_pending'] = True
        vault._publish(epoch, data)
        vault._resolve_pending_borrow()
        vault = reopened(vault)
        vault.refresh(1)
        assert wire.calls == [ACCOUNT, ACCOUNT]
        assert not vault._snapshot()[1]['slots']['1'].get('require_fresh_payout')
    finally:
        vault.close()


@pytest.mark.usefixtures("synthetic_vault_device_settings")
def test_automatic_resolution_prefers_verified_result_and_keeps_records(tmp_path, monkeypatch):
    from test_vault_known_result_recovery import interrupted_result
    vault, wire, _ = interrupted_result(tmp_path, monkeypatch)
    before = (vault.root / 'CURRENT').read_bytes()
    records = {path: path.read_bytes() for path in (vault.root / 'known-results').glob('*/*.enc')}
    assert len(records) == 2
    try:
        vault._resolve_pending_borrow()
        assert (vault.root / 'CURRENT').read_bytes() != before
        assert all(path.read_bytes() == value for path, value in records.items())
        assert wire.calls == [ACCOUNT, OAUTH]
        assert not vault.status()['oauth_review_required']
        assert vault._snapshot()[1]['slots']['1'].get('access_token') == 'generated-recovered-access'
    finally:
        vault.close()


@pytest.mark.parametrize('after_pointer', (False, True))
def test_discard_can_retry_an_interrupted_generation_commit(tmp_path, monkeypatch, after_pointer):
    from pixivvault_nicegui import external_vault
    vault, wire, _ = make_vault(tmp_path, [payout(), VaultError('transport-failed')])
    replace = external_vault.os.replace
    def interrupt(source, target):
        if target.name != 'CURRENT':
            return replace(source, target)
        if after_pointer:
            replace(source, target)
        raise OSError('synthetic interrupted commit')
    try:
        with pytest.raises(VaultError, match='pixiv-outcome-uncertain'):
            vault.refresh(1)
        with monkeypatch.context() as fault:
            fault.setattr(external_vault.os, 'replace', interrupt)
            with pytest.raises(VaultError, match='premium-recovery-failed'):
                vault._resolve_pending_borrow()
        vault = reopened(vault)
        assert vault.status()['oauth_review_required'] is (not after_pointer)
        vault._resolve_pending_borrow()
        assert not vault.status()['oauth_review_required'] and wire.calls == [ACCOUNT, OAUTH]
    finally:
        vault.close()


@pytest.mark.parametrize('where', ('before-send', 'marking', 'response-wait', 'before-save'))
def test_shutdown_fences_new_emission_and_drains_sent_result(tmp_path, monkeypatch, where):
    vault, wire, _ = make_vault(tmp_path, [payout(), ROTATED])
    reached, release = Event(), Event()
    request = wire.fenced_request
    save = vault._save_known_result
    commit = vault._commit

    def pause():
        reached.set()
        assert release.wait(5)

    def request_at_boundary(method, url, **kwargs):
        if where == 'before-send' and url == OAUTH:
            pause()
        return request(method, url, **kwargs)

    def save_at_boundary(*args, **kwargs):
        if where == 'before-save':
            pause()
        return save(*args, **kwargs)

    def commit_at_boundary(data, *args):
        if where == 'marking' and data['slots']['1'].get('oauth_send_pending'):
            pause()
        return commit(data, *args)

    if where == 'response-wait':
        wire.before_send = lambda url: pause() if url == OAUTH else None
    monkeypatch.setattr(wire, 'fenced_request', request_at_boundary)
    monkeypatch.setattr(vault, '_save_known_result', save_at_boundary)
    monkeypatch.setattr(vault, '_commit', commit_at_boundary)
    with ThreadPoolExecutor(max_workers=2) as pool:
        update = pool.submit(vault.refresh, 1)
        assert reached.wait(5)
        try:
            vault.begin_shutdown()
            closing = pool.submit(vault.close)
            if where == 'before-send':
                closing.result(timeout=2)
            else:
                assert not closing.done()
        finally:
            release.set()
        if where in ('before-send', 'marking'):
            with pytest.raises(VaultError):
                update.result(timeout=5)
        else:
            update.result(timeout=5)
        closing.result(timeout=5)
    vault = reopened(vault)
    try:
        assert not vault.status()['oauth_review_required']
        unsent = where in ('before-send', 'marking')
        assert wire.calls == ([ACCOUNT] if unsent else [ACCOUNT, OAUTH])
        expected = None if unsent else ROTATED.body['access_token']
        assert vault._snapshot()[1]['slots']['1'].get('access_token') == expected
    finally:
        vault.close()


@pytest.mark.parametrize('status', (401, 403, 429))
def test_terminal_stop_still_latches_during_shutdown(tmp_path, status):
    vault, wire, scope = make_vault(tmp_path, [payout(), VaultResponse(status, {'error': 'challenge'})])
    wire.before_send = lambda url: vault.begin_shutdown() if url == OAUTH else None
    try:
        with pytest.raises(VaultError, match='pixiv-network-stopped'):
            vault.refresh(1)
        assert scope.gate.snapshot().status_code == status and vault.wait_for_shutdown()
        assert not vault.status()['oauth_review_required'] and wire.calls == [ACCOUNT, OAUTH]
    finally:
        vault.close()


@pytest.mark.parametrize('revoke', ('off', 'deadline'))
def test_off_and_expired_shutdown_wait_revoke_without_replay(tmp_path, monkeypatch, revoke):
    from pixivvault_nicegui import external_vault
    monkeypatch.setattr(external_vault, 'VAULT_SHUTDOWN_TIMEOUT', .05)
    vault, wire, _ = make_vault(tmp_path, [payout(), ROTATED])
    sent, release = Event(), Event()

    def await_reply(url):
        if url == OAUTH:
            sent.set()
            assert release.wait(5)

    wire.before_send = await_reply
    with ThreadPoolExecutor(max_workers=2) as pool:
        update = pool.submit(vault.refresh, 1)
        assert sent.wait(5)
        try:
            vault.begin_shutdown()
            if revoke == 'off':
                vault.lock()
                assert vault.wait_for_shutdown()
            else:
                assert not vault.wait_for_shutdown()
            closing = pool.submit(vault.close)
            closing.result(timeout=2)
        finally:
            release.set()
        with pytest.raises(VaultError):
            update.result(timeout=5)
    vault = reopened(vault)
    try:
        assert vault.status()['oauth_review_required'] and wire.calls == [ACCOUNT, OAUTH]
    finally:
        vault.close()
