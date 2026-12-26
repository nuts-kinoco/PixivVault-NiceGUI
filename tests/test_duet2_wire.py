"""Synthetic HTTPS only. Exercise the product parsers, shared STOP and retry clocks."""
from contextlib import closing
from email.utils import formatdate
import io
import subprocess
import sys
from threading import Event
import time
from urllib.error import HTTPError

import pytest

from pixivvault_nicegui import external_vault_transport as vault
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped, RetryAfterPending
from pixivvault_nicegui.pixiv_read_client import HomeVerificationPending, HTTPStatusRejected, PixivReadError
from pixivvault_nicegui.pixiv_write_client import PixivWriteClient
from pixivvault_nicegui.ui.request_status_view import retry_status_text
from stage5_generated_shared_owner import generated_shared_scope
from test_captcha_stop import HOME, IMAGE, retry_policy, wire
from test_external_vault import Request, profile
from test_h2_401_recovery import HOME as HOME_URL, recovery  # noqa: F401
from test_shared_get_faults import borrowed_request, owned_post
from test_uc050_single_work_403 import session


def test_media_gate_restart_and_readonly_history(tmp_path, monkeypatch):
    from pixivvault_nicegui import managed_network_stop_gate as gate
    from pixivvault_nicegui.managed_network_stop_history_readonly import read_existing_stop_history_readonly
    from pixivvault_nicegui.managed_network_stop_integration import ManagedNetworkStopIntegration
    from test_managed_network_stop_integration import _owned_root, _cookie

    now = [1000., 10000.]
    monkeypatch.setattr(gate, '_retry_clocks', lambda: tuple(now))
    root, cookie = _owned_root(tmp_path), _cookie(tmp_path)
    calls = []

    def limited(request, *_):
        calls.append(1)
        raise HTTPError(request.full_url, 429, '', {'Retry-After': '30'}, io.BytesIO())

    owner = ManagedNetworkStopIntegration(root)
    with owner.create_reader(cookie, transport=limited) as reader:
        reader.set_retry_policy(retry_policy(3))
        with pytest.raises(PixivReadError):
            reader._get(*READS['api'], deadline=time.monotonic() + 5)
    assert calls == [1]
    restarted = ManagedNetworkStopIntegration(root)
    assert read_existing_stop_history_readonly(root, owner_kind='images').state == 'history_unverified'
    # Even if the system uptime has reset, a forward wall jump alone is insufficient.
    now[:] = [1040, 29]
    with pytest.raises(RetryAfterPending):
        restarted.require_allowed()
    now[:] = [1041, 30]
    history = read_existing_stop_history_readonly(root, owner_kind='images')
    assert history.state == 'observed_unblocked' and not history.authorizes_get
    restarted.require_allowed()


@pytest.mark.parametrize('value', ['20', formatdate(1020, usegmt=True)])
def test_manual_confirmation_after_restart_and_clock_changes(recovery, monkeypatch, value):
    from pixivvault_nicegui import managed_network_stop_gate as gate
    binding, local, shared, _, chosen, sends, responses, _ = recovery
    now = [1000., 100.]
    monkeypatch.setattr(gate, '_retry_clocks', lambda: tuple(now))
    shared.gate.trip(403)
    responses[HOME_URL] = HTTPError(HOME_URL, 429, '', {'Retry-After': value}, io.BytesIO())

    def check():
        return binding._verify_auth_result(chosen, Event(), committing=Event())[0]

    assert not check().ok and sends == [HOME_URL]
    assert local.gate.snapshot().status_code == shared.gate.snapshot().status_code == 429
    responses.clear()
    binding.shared_network_stop_scope = type(shared)(shared.root)
    for clocks in [(1000, 100), (9000, 119), (990, 121), (1019, 121)]:
        now[:] = clocks
        result = check()
        assert not result.ok and sends == [HOME_URL]
        assert 'Retry-After' in result.message
    now[:] = [1020, 122]
    assert check().ok and len(sends) == 3


@pytest.mark.parametrize('route', ['api', 'display', 'write', 'app', 'oauth', 'shaft'])
def test_new_owner_cannot_send_early(tmp_path, monkeypatch, route):
    from pixivvault_nicegui import managed_network_stop_gate as gate
    from pixivvault_nicegui.managed_network_stop_auth_recovery import recover_draft_auth
    from test_stage5_r1_shared_stop_transport import generated_owners

    now = [1000., 100.]
    monkeypatch.setattr(gate, '_retry_clocks', lambda: tuple(now))
    local, _, _, cookie = generated_owners(tmp_path)
    scope = generated_shared_scope(tmp_path)
    state = wire(monkeypatch, 429, b'{}', 'Retry-After: 60\r\n')
    if route == 'api':
        with scope.create_reader(cookie) as reader:
            reader.set_retry_policy(retry_policy(3))
            with pytest.raises(PixivReadError):
                reader._get(*READS['api'], deadline=time.monotonic() + 10)
    elif route == 'display':
        with scope.create_reader(cookie) as reader, pytest.raises(ManagedNetworkStopped):
            reader.get_display_image_bytes(IMAGE)
    elif route == 'shaft':
        assert borrowed_request(scope, vault.ACCOUNT).status == 429
    elif route == 'write':
        with pytest.raises(HTTPStatusRejected):
            owned_post(scope)
    else:
        with pytest.raises(vault.VaultError):
            borrowed_request(scope, vault.OAUTH if route == 'oauth' else vault.RANKING)
    for _ in range(2):
        reopened = type(scope)(scope.root)
        if route == 'shaft':
            with pytest.raises(vault.VaultError, match='rate-limited'):
                borrowed_request(reopened, vault.ONLINE)
            reopened.require_allowed()
        elif route == 'api':
            with pytest.raises(RetryAfterPending):
                owned_post(reopened)
        else:
            with pytest.raises(RetryAfterPending):
                recover_draft_auth(local, reopened, cookie, None, lambda: None, Event())
    assert sum(p.startswith((b'POST ', b'GET ')) for p in state.sends) == 1


def test_bounded_429_survives_new_process_without_making_stop_permanent(tmp_path, monkeypatch):
    def reply(path):
        return 429, 'application/json', b'{}', {'headers': 'Retry-After: 600\r\n'}

    with session(tmp_path, monkeypatch, reply) as (reader, local, shared, paths, _):
        reader.set_retry_policy(retry_policy(3))
        with pytest.raises(RetryAfterPending) as refusal:
            reader._get(*READS['api'], deadline=time.monotonic() + 30)
        assert 0 < refusal.value.remaining <= 600
        assert len(paths) == 1 and not shared.snapshot().blocked
        root = shared.path.parent
    script = """
import sys
from pixivvault_nicegui.managed_network_stop_gate import RetryAfterPending
from pixivvault_nicegui.managed_network_stop_shared_scope import ManagedUserNetworkStopScope
gate = ManagedUserNetworkStopScope(sys.argv[1]).gate
try:
    with gate.request():
        sys.exit(1)
except RetryAfterPending as error:
    assert 0 < error.remaining <= 600
"""
    subprocess.run([sys.executable, '-B', '-c', script, str(root)], check=True, timeout=20,
                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


@pytest.mark.parametrize('status', [429, 503])
@pytest.mark.parametrize('widget', [
    b'<div class="cf-turnstile" data-sitekey="fixture"></div>',
    b'<div class="g-recaptcha" data-sitekey="fixture"></div>',
    b'<div class="h-captcha" data-sitekey="fixture"></div>',
    b'<input name="captcha">',
])
def test_ambiguous_home_errors_do_not_retry_or_persist_403(tmp_path, monkeypatch, status, widget):
    from pixivvault_nicegui import managed_network_stop_gate as gate

    def reply(path):
        return status, 'text/html', b'<html>' + widget + b'</html>', {}

    with session(tmp_path, monkeypatch, reply, verified=False) as (reader, local, shared, paths, _):
        policy = retry_policy(3)
        monkeypatch.setattr(gate, '_retry_clocks', lambda: (policy.clock(), policy.clock()))
        reader.set_retry_policy(policy)
        with pytest.raises(HTTPStatusRejected) as failed:
            reader.require_identity()
        assert failed.value.status_code == status and paths == ['/']
        assert not policy._rate_stopped
        with pytest.raises(HomeVerificationPending):
            policy.require_new_send_open()
        assert paths == ['/']
        local.require_allowed()
        if status == 429:
            # Only the temporary wait expires. The ambiguous home still needs verification.
            assert not shared.snapshot().blocked
            with pytest.raises(RetryAfterPending) as pending:
                shared.require_allowed()
            assert pending.value.remaining == pytest.approx(5)
            policy.sleep(5)
            with pytest.raises(HomeVerificationPending):
                policy.require_new_send_open()
            assert paths == ['/']
        shared.require_allowed()
        with pytest.raises(HomeVerificationPending):
            policy.require_new_send_open()
        assert paths == ['/']


@pytest.mark.parametrize('route', ['home', 'api', 'image'])
def test_maintenance_with_jsd_is_not_a_challenge(tmp_path, monkeypatch, route):
    def reply(path):
        return 503, 'text/html', (b'<html>Maintenance<script src="/cdn-cgi/challenge-platform/'
                                  b'h/g/scripts/jsd/main.js"></script></html>'), {}

    with session(tmp_path, monkeypatch, reply) as (reader, local, shared, paths, _):
        reader.set_retry_policy(retry_policy(3))
        with pytest.raises(HTTPStatusRejected) as failed:
            reader._get(*READS[route], deadline=time.monotonic() + 120)
        assert failed.value.status_code == 503 and len(paths) == 3
        local.require_allowed()
        shared.require_allowed()


def test_cf_header_overrides_single_work_json_exemption(tmp_path, monkeypatch):
    def reply(path):
        return 403, 'application/json', b'{"error":true}', {'headers': 'CF-Mitigated: challenge\r\n'}

    with session(tmp_path, monkeypatch, reply) as (reader, local, shared, paths, _):
        with pytest.raises(ManagedNetworkStopped):
            reader._get(*READS['api'], deadline=time.monotonic() + 120)
        assert local.snapshot().status_code == shared.snapshot().status_code == 403
        assert len(paths) == 1


@pytest.mark.parametrize('header,delay', [
    (None, 5), ('0', 5), ('-1', 5), ('000000000000000012', 12),
    ('1.5', 5), (formatdate(999, usegmt=True), 5),
])
def test_bounded_wait_fallback_and_boundary(tmp_path, monkeypatch, header, delay):
    from pixivvault_nicegui import managed_network_stop_gate as gate
    policy = retry_policy(3)
    started = policy.clock()
    monkeypatch.setattr(gate, '_retry_clocks',
                        lambda: (1000. + (policy.clock() - started), policy.clock()))

    def reply(path):
        if len(paths) == 1:
            fields = {'headers': f'Retry-After: {header}\r\n'} if header is not None else {}
            return 429, 'application/json', b'{}', fields
        return 200, 'application/json', b'{}', {}

    with session(tmp_path, monkeypatch, reply) as (reader, local, shared, paths, _):
        reader.set_retry_policy(policy)
        assert reader._get(*READS['api'], deadline=time.monotonic() + 60) == b'{}'
        assert policy.clock() - started == pytest.approx(delay)
        assert len(paths) == 2


def test_server_delay_on_failed_body_and_peer_admission(tmp_path, monkeypatch):
    from pixivvault_nicegui import managed_network_stop_gate as gate
    from pixivvault_nicegui.pixiv_read_client import _PeerRateStopped
    from pixivvault_nicegui.request_policy import RequestRetryPolicy
    policy = retry_policy(3)
    started = policy.clock()
    monkeypatch.setattr(gate, '_retry_clocks', lambda: (policy.clock(), policy.clock()))
    peer = RequestRetryPolicy(policy.settings, share_rate_stop_with=policy)
    sleep = policy.sleep
    checked = []

    def advance(seconds):
        if not checked:
            with pytest.raises(_PeerRateStopped):
                peer.require_new_send_open()
            with pytest.raises(gate.RetryAfterPending):
                type(shared)(shared.path).require_allowed()
            checked.append(True)
        sleep(seconds)

    policy.sleep = advance

    def reply(path):
        if len(paths) == 1:
            return 429, 'text/plain', b'', {'headers': 'Retry-After: 16\r\n', 'interrupt': True}
        return 200, 'application/json', b'{}', {}

    with session(tmp_path, monkeypatch, reply) as (reader, local, shared, paths, _):
        reader.set_retry_policy(policy)
        assert reader._get(*READS['api'], deadline=time.monotonic() + 60) == b'{}'
        assert checked and len(paths) == 2 and policy.clock() - started == pytest.approx(16)
        peer.require_new_send_open()


def test_shaft_wait_precedes_body_validation_and_stays_separate(tmp_path, monkeypatch):
    scope = generated_shared_scope(tmp_path)
    state = wire(monkeypatch, 429, b'not-json', 'Retry-After: 90\r\n')
    for route in (vault.ONLINE, vault.ACCOUNT, vault.INVALID):
        with pytest.raises(vault.VaultError):
            borrowed_request(scope, route)
    assert sum(p.startswith(b'POST ') for p in state.sends) == 1
    scope.require_allowed()


@pytest.mark.parametrize('injection', [
    b'<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script>',
    b"<script>(function(){var a=document.createElement('script');"
    b"a.src='/cdn-cgi/challenge-platform/h/b/scripts/jsd/main.js';})();</script>",
    b'<script src="/cdn-cgi/challenge-platform/h/g"></script>',
], ids=['jsd', 'inline-jsd', 'platform-only'])
def test_injected_home_identity_and_csrf(tmp_path, monkeypatch, injection):
    def reply(path):
        if path == '/':
            return 200, 'text/html', HOME + injection + b'</html>', {}
        return 200, 'application/json', b'{"error":false,"body":{"id":"55"}}', {}

    with session(tmp_path, monkeypatch, reply, verified=False) as (reader, local, shared, paths, _):
        assert reader.require_identity() == '55'
        with closing(PixivWriteClient(reader)) as writer:
            assert writer._csrf_token('55') == '0123456789abcdef0123456789abcdef'
        assert paths == ['/', '/ajax/user/extra', '/']
        local.require_allowed()
        shared.require_allowed()


PAGES = {
    'managed': (b'', 'CF-Mitigated: Challenge\r\n'),
    'js': (b"<script>window['_cf_chl_opt'] = {cType:'js'};</script>", ''),
    'interactive': (b'<form id="challenge-form" action="/?__cf_chl_f_tk=fixture"></form>', ''),
    'turnstile': (b'<form action="/captcha/verify"><div class="cf-turnstile"></div></form>', ''),
    'recaptcha': (b'<iframe src="https://www.google.com/recaptcha/api2/bframe"></iframe>', ''),
    'hcaptcha': (b'<iframe src="https://newassets.hcaptcha.com/captcha/v1/abc/static/'
                 b'hcaptcha.html#frame=challenge"></iframe>', ''),
}
READS = {
    'home': ('home', 'https://www.pixiv.net/'),
    'api': ('pages', 'https://www.pixiv.net/ajax/illust/124/pages'),
    'image': ('image', IMAGE),
}


@pytest.mark.parametrize('page', PAGES)
@pytest.mark.parametrize('status', [200, 403, 429, 503])
@pytest.mark.parametrize('route', [*READS, 'write', 'app', 'oauth', 'shaft'])
def test_challenge_matrix(tmp_path, monkeypatch, route, status, page):
    body, header = PAGES[page]
    if route in READS:
        def reply(path):
            return status, 'text/html', body, {'headers': header}

        with session(tmp_path, monkeypatch, reply) as (reader, local, shared, paths, _):
            reader.set_retry_policy(retry_policy(3))
            with pytest.raises(ManagedNetworkStopped):
                reader._get(*READS[route], deadline=time.monotonic() + 120)
            assert local.snapshot().status_code == shared.snapshot().status_code == 403
            assert len(paths) == 1
        return

    scope = generated_shared_scope(tmp_path)
    state = wire(monkeypatch, status, body, header)
    if route == 'shaft':
        with pytest.raises(vault.VaultError, match='shaft-verification'):
            borrowed_request(scope, vault.ACCOUNT)
        scope.require_allowed()
    else:
        if route == 'write':
            with pytest.raises(HTTPStatusRejected):
                owned_post(scope)
        else:
            with pytest.raises(vault.VaultError, match='pixiv-network-stopped'):
                borrowed_request(scope, vault.OAUTH if route == 'oauth' else vault.RANKING)
        # A terminal 429 already closed admission at the status line.
        assert generated_shared_scope(tmp_path).gate.snapshot().status_code == (429 if status == 429 else 403)
    assert sum(p.startswith((b'POST ', b'GET ')) for p in state.sends) == 1


@pytest.mark.parametrize('route', READS)
@pytest.mark.parametrize('header,minimum', [
    ('17', 17), ('1', 5), ('invalid', 5), (formatdate(1017, usegmt=True), 17),
    ('2\r\nRetry-After: 17', 17),
])
def test_get_next_send(tmp_path, monkeypatch, route, header, minimum):
    from pixivvault_nicegui import managed_network_stop_gate as gate
    policy = retry_policy(3)
    monkeypatch.setattr(gate, '_retry_clocks', lambda: (policy.clock(), policy.clock()))
    sends = []

    def reply(path):
        sends.append(policy.clock())
        if len(sends) == 1:
            headers = f'Date: {formatdate(1000, usegmt=True)}\r\nrEtRy-AfTeR: {header}\r\n'
            return 429, 'application/json', b'{}', {'headers': headers}
        if route == 'home':
            return 200, 'text/html', HOME, {}
        return 200, 'application/octet-stream', b'{}', {}

    with session(tmp_path, monkeypatch, reply) as (reader, local, shared, paths, _):
        reader.set_retry_policy(policy)
        expected = HOME if route == 'home' else b'{}'
        assert reader._get(*READS[route], deadline=time.monotonic() + 120) == expected
        assert len(sends) == 2 and sends[1] - sends[0] == pytest.approx(minimum)
        local.require_allowed()
        shared.require_allowed()


@pytest.mark.parametrize('header', ['3600', '9' * 5000], ids=['beyond-budget', 'huge'])
def test_server_wait_exceeds_operation(tmp_path, monkeypatch, header):
    def reply(path):
        return 429, 'text/plain', b'', {'headers': f'Retry-After: {header}\r\n'}

    with session(tmp_path, monkeypatch, reply) as (reader, local, shared, paths, _):
        # Start at a whole monotonic second so subtraction remains exact.
        policy = retry_policy(3, initial_clock=float(int(time.monotonic())))
        reader.set_retry_policy(policy)
        for _ in range(2):
            with pytest.raises(PixivReadError):
                reader._get(*READS['api'], deadline=time.monotonic() + 120)
        assert len(paths) == 1 and not policy._rate_stopped
        assert policy._rate_wait_remaining() == (3600 if header == '3600' else 86400)
        assert 'Retry-After' in retry_status_text(policy.progress_snapshot())


@pytest.mark.parametrize('value', ['30', formatdate(1030, usegmt=True)])
def test_online_and_payout_honor_server_wait(value):
    headers = {'rEtRy-AfTeR': value, 'Date': formatdate(1000, usegmt=True)}
    limited = vault.VaultResponse(429, {'quotas': [dict(remaining=0, resetsAt=1005000)]}, headers)
    request = Request([limited, vault.VaultResponse(200, {})])
    transport = vault.ShaftTransport(request, oauth_profiles=[profile()])
    transport.queue_online('fixture', 55, {'access_token': 'a', 'refresh_token': 'b'}, 1000)
    assert transport.online_tick(1000) == 30
    transport.online_tick(1029)
    assert len(request.calls) == 1
    transport.online_tick(1030)
    assert len(request.calls) == 2
    payout = vault.ShaftTransport(Request([limited]), oauth_profiles=[profile()])
    with pytest.raises(vault.RateLimited) as stopped:
        payout.fetch_account(55, 'fixture', {}, 1000)
    assert stopped.value.retry_at == 1030
