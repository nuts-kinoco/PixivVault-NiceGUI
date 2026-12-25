"""Duet 2e: one home classification table and one release route per stop state. Synthetic wire only."""

import asyncio
import gzip

import pytest

from pixivvault_nicegui import home_verification
from pixivvault_nicegui.managed_network_stop_gate import RetryAfterPending
from pixivvault_nicegui.pixiv_read_client import HOME_BODY_KINDS, PixivReadError, classify_home
from pixivvault_nicegui.ui.request_status_view import retry_status_text
from test_accept_duet2_r2_20261225 import (
    TURNSTILE, Clock, Profile, blocked_403, get_json, patch_clocks, reader_for, restart_sends,
)
from test_accept_duet2_20261225 import JSD, OK_JSON
from test_captcha_stop import CHALLENGE, HOME
from test_duet2_r2 import BOUNDARY

STATUSES = (200, 403, 429, 500, 503)
P, H, F, U, OK = 'permanent', 'hold', 'fail', 'unauth', 'ok'
# body kind: 200, 403, 429, 500, 503
TABLE = {
    'logged_in':        (OK, P, F, F, F),
    'logged_in_widget': (OK, P, H, H, H),
    'logged_out':       (U, P, F, F, F),
    'strong':           (P, P, P, P, P),
    'widget':           (H, P, H, H, H),
    'widget_login':     (U, P, H, H, H),
    'jsd':              (H, P, F, F, F),
    'unreadable':       (H, P, H, H, H),
    'oversized':        (H, P, H, H, H),
    'truncated':        (F, P, F, F, F),
    'empty':            (H, P, F, F, F),
    'other':            (H, P, F, F, F),
}


def test_table_covers_every_kind():
    assert set(TABLE) == set(HOME_BODY_KINDS)


@pytest.mark.parametrize('status', STATUSES)
@pytest.mark.parametrize('body', sorted(TABLE))
def test_home_classification_table(status, body):
    assert classify_home(status, body) == TABLE[body][STATUSES.index(status)]


@pytest.mark.parametrize('status', [301, 404, 408, 425, 429, 500, 502, 503, 504])
@pytest.mark.parametrize('body', ['widget', 'widget_login', 'logged_in_widget'])
def test_non200_widget_is_never_normal(status, body):
    assert classify_home(status, body) not in (OK, F, U)


# ------------------------------------------------------------ the same table on the wire (non-200 bodies)

LOGIN = b'<a href="/login">login</a>'
WIRE_BODIES = {
    'logged_in': (b'<html>' + HOME + b'</html>', {}),
    'logged_out': (b'<html>' + LOGIN + b'</html>', {}),
    'strong': (b'<html>' + CHALLENGE + b'</html>', {}),
    'widget': (b'<html>' + TURNSTILE + b'</html>', {}),
    'widget_login': (b'<html>' + TURNSTILE + LOGIN + b'</html>', {}),
    'logged_in_widget': (BOUNDARY, {}),
    'jsd': (b'<html><head>' + JSD + b'</head><body>error</body></html>', {}),
    'unreadable': (b'\x1b\x00garbage', {'headers': 'Content-Encoding: br\r\n'}),
    'truncated-length': (b'<html>' + TURNSTILE, {'length': 4096}),
    'truncated-gzip': (gzip.compress(b'<html>' + TURNSTILE + b'</html>')[:6],
                       {'headers': 'Content-Encoding: gzip\r\n'}),
    'empty-gzip': (b'', {'headers': 'Content-Encoding: gzip\r\n'}),
    'encoded-empty': (gzip.compress(b''), {'headers': 'Content-Encoding: gzip\r\n'}),
    'short-trailer': (gzip.compress(TURNSTILE + LOGIN)[:-3], {'headers': 'Content-Encoding: gzip\r\n'}),
    'empty': (b'', {}),
}
WIRE_KIND = {'truncated-length': 'truncated', 'truncated-gzip': 'truncated', 'empty-gzip': 'empty'}
WIRE_KIND.update({'encoded-empty': 'empty', 'short-trailer': 'truncated'})


@pytest.mark.parametrize('status', [429, 500, 503])
@pytest.mark.parametrize('case', sorted(WIRE_BODIES))
def test_home_wire_follows_table(tmp_path, monkeypatch, status, case):
    body, extra = WIRE_BODIES[case]
    expect = classify_home(status, WIRE_KIND.get(case, case))
    profile = Profile(tmp_path)
    reply = lambda p: (status, 'text/html', body, extra) if p == '/' else (200, 'application/json', OK_JSON, {})
    with reader_for(profile, monkeypatch, reply, Clock(), limit=1, verified=False) as (reader, sends):
        with pytest.raises(PixivReadError):
            reader.require_identity()
        assert len(sends) == 1
        assert home_verification.pending() == (expect == H), case
        reader._verified_identity = '55'
        if expect == F and status == 429:
            pass  # the ordinary 429 retry policy owns what follows (own limit: restart route)
        elif expect == F:
            assert get_json(reader, '/ajax/illust/125/pages') == {'id': '55'}
            assert len(sends) == 2
        else:
            with pytest.raises(PixivReadError):
                get_json(reader)
            assert len(sends) == 1
    assert blocked_403(profile) == (expect == P)


def test_200_logout_stays_unauthenticated(tmp_path, monkeypatch):
    from pixivvault_nicegui.pixiv_read_client import AuthenticationMissing
    profile = Profile(tmp_path)
    with reader_for(profile, monkeypatch, lambda _: (200, 'text/html', b'<html>' + LOGIN + b'</html>', {}),
                    Clock(), verified=False) as (reader, _):
        with pytest.raises(AuthenticationMissing):
            reader.require_identity()
    assert not home_verification.pending()


# ------------------------------------------------------------ release route per stop state

def binding_for(profile):
    from pixivvault_nicegui.native_profile import NativeProfileStore
    from pixivvault_nicegui.native_startup import NativeProfileBinding
    binding = NativeProfileBinding(NativeProfileStore(profile.local.root))
    binding.managed_network_stop_scope = profile.local
    binding.shared_network_stop_scope = profile.shared
    binding.auth_stop_required = binding.auth_shared_stop_required = True
    binding.import_cookie = lambda *_a, **_k: None  # the production bootstrap enables Cookie import
    return binding


def settings_button(profile):
    """What NativeProfileView.refresh_recovery_button decides, then pressing the button."""
    binding = binding_for(profile)
    view = binding.create_view(allow_auth=True)
    visible = bool(view.recovery_available()) if view.recovery_observed() else False
    visible = visible and view.verify_auth is not None

    def press():
        try:
            return asyncio.run(view.verify_auth(profile.cookie, _publish=False))
        finally:
            binding.close()
    return visible, press


def home_ok(p):
    return (200, 'text/html', b'<html>' + HOME + b'</html>', {}) if p == '/' else (200, 'application/json', OK_JSON, {})


@pytest.mark.asyncio
async def test_embedded_settings_releases_hold(tmp_path, monkeypatch):
    from nicegui import Client, ui
    profile = Profile(tmp_path)
    binding = binding_for(profile)
    client = Client(ui.page('/_hold_recovery'))
    try:
        with client:
            view = binding.create_view()
            view.build(embedded=True)
            view.draft_cookie = profile.cookie
            await view.refresh_recovery_button()
            assert not view.auth_button.visible
            with pytest.raises(PixivReadError):
                home_verification.hold()
            await view.refresh_recovery_button()
            assert view.auth_button.visible and view.auth_actions.visible
            with reader_for(profile, monkeypatch, home_ok, Clock()) as (_, sends):
                assert await view.check_auth(), view.status.text
                assert [path for _, path in sends] == ['/', '/ajax/user/extra']
            assert not home_verification.pending()
            assert not view.auth_button.visible and not view.auth_actions.visible
    finally:
        client.delete()
        binding.close()


def test_release_startup_hold_by_settings_button(tmp_path, monkeypatch, nicegui_unit_client):
    profile = Profile(tmp_path)
    with reader_for(profile, monkeypatch, lambda _: (200, 'text/html', b'<html>' + TURNSTILE + b'</html>', {}),
                    Clock(), verified=False) as (reader, _):
        with pytest.raises(PixivReadError):
            reader.require_identity()
    assert home_verification.pending()
    visible, press = settings_button(profile)
    assert visible, 'the settings auth check must be offered during the hold'
    with reader_for(profile, monkeypatch, home_ok, Clock()) as (_, sends):
        result = press()
        assert sends and sends[0][1] == '/'
    assert result.ok, result
    assert not home_verification.pending()


@pytest.mark.parametrize('limit', [1, 3])
def test_release_429_hold_waits_then_settings_button(tmp_path, monkeypatch, limit, nicegui_unit_client):
    clock = Clock()
    patch_clocks(monkeypatch, clock)
    profile = Profile(tmp_path)
    policy = clock.policy(limit)
    reply = lambda p: ((429, 'text/html', b'<html>' + TURNSTILE + b'</html>', {'headers': 'Retry-After: 120\r\n'})
                       if p == '/' else (200, 'application/json', OK_JSON, {}))
    with reader_for(profile, monkeypatch, reply, clock, limit=limit, verified=False, policy=policy) as (reader, sends):
        with pytest.raises(PixivReadError):
            reader.require_identity()
        assert len(sends) == 1
    assert home_verification.pending()
    assert not policy._rate_stopped, 'a 429 hold must not latch the irreversible process stop'
    text = retry_status_text(policy.progress_snapshot(), limit=None)
    assert '待機' in text
    # Before the deadline: offered, but it waits and sends nothing.
    visible, press = settings_button(profile)
    assert visible
    with reader_for(profile, monkeypatch, home_ok, clock) as (_, sends):
        result = press()
        assert sends == []
    assert result.code == 'rate_limited'
    assert home_verification.pending()
    clock.sleep(130)
    text = retry_status_text(policy.progress_snapshot(), limit=None)
    assert '設定' in text and '待機' not in text
    visible, press = settings_button(profile)
    assert visible
    with reader_for(profile, monkeypatch, home_ok, clock) as (_, sends):
        result = press()
        assert sends and sends[0][1] == '/'
    assert result.ok, result
    assert not home_verification.pending()
    assert not policy.progress_snapshot()


@pytest.mark.parametrize('limit', [1, 3])
def test_release_retry_after_beyond_deadline_without_restart(tmp_path, monkeypatch, limit):
    clock = Clock()
    patch_clocks(monkeypatch, clock)
    profile = Profile(tmp_path)
    policy = clock.policy(limit)
    reply = lambda _: (429, 'application/json', b'{}', {'headers': 'Retry-After: 120\r\n'})
    with reader_for(profile, monkeypatch, reply, clock, limit=limit, policy=policy) as (reader, sends):
        with pytest.raises(RetryAfterPending):
            get_json(reader)  # 5 s deadline < 120 s: only this operation is refused
        assert len(sends) == 1
        assert not policy._rate_stopped
        clock.sleep(30)
        with pytest.raises(PixivReadError):
            get_json(reader)
        assert len(sends) == 1, 'no send before the deadline'
    records = policy.progress_snapshot()
    text = retry_status_text(records, limit=None, compact=True)
    assert 'Retry-After' in text and '特定できません' not in text
    clock.sleep(100)
    with reader_for(profile, monkeypatch, lambda _: (200, 'application/json', OK_JSON, {}), clock,
                    policy=policy) as (reader, sends):
        assert get_json(reader) == {'id': '55'} and len(sends) == 1


def test_compact_details_name_retry_after_and_verification_429():
    from pixivvault_nicegui.ui.request_status_view import _rate_stop_reason
    for cause in ('retry_after', 'verification_429'):
        text = _rate_stop_reason(dict(phase='stopped', attempt=1, limit=3, status=429, stop_cause=cause))
        assert '特定できません' not in text and 'Retry-After' in text


def test_release_permanent_403_by_settings_button(tmp_path, monkeypatch, nicegui_unit_client):
    profile = Profile(tmp_path)
    with reader_for(profile, monkeypatch, lambda _: (200, 'text/html', b'<html>' + CHALLENGE + b'</html>', {}),
                    Clock(), verified=False) as (reader, _):
        with pytest.raises(PixivReadError):
            reader.require_identity()
    assert blocked_403(profile)
    visible, press = settings_button(profile)
    assert visible
    with reader_for(profile, monkeypatch, home_ok, Clock()) as (_, sends):
        result = press()
        assert sends and sends[0][1] == '/'
    assert result.ok, result
    assert not blocked_403(profile)


def test_release_permanent_429_by_deadline_after_restart(tmp_path, monkeypatch):
    clock = Clock()
    patch_clocks(monkeypatch, clock)
    profile = Profile(tmp_path)
    with reader_for(profile, monkeypatch, lambda _: (429, 'application/json', b'{}',
                                                     {'headers': 'Retry-After: 600\r\n'}), clock) as (reader, _):
        with pytest.raises(PixivReadError):
            get_json(reader)
    out = restart_sends(tmp_path, clock.wall() + 700)
    assert out['ok'] and out['sends'] == 1, out


def test_release_process_rate_stop_by_restart(tmp_path, monkeypatch):
    clock = Clock()
    patch_clocks(monkeypatch, clock)
    profile = Profile(tmp_path)
    policy = clock.policy(1)
    with reader_for(profile, monkeypatch, lambda _: (429, 'application/json', b'{}', {}), clock,
                    policy=policy) as (reader, _):
        with pytest.raises(PixivReadError):
            get_json(reader)
    assert policy._rate_stopped
    text = retry_status_text(policy.progress_snapshot(), limit=None)
    assert '起動し直した' in text or '再起動' in text  # the screen names the release route
    out = restart_sends(tmp_path, clock.wall() + 10)
    assert out['ok'] and out['sends'] == 1, out


# ------------------------------------------------------------ out-duet2sweep (C) and (B) row 1

@pytest.mark.parametrize('shaft', [False, True])
def test_shaft_transport_respects_selected_history_retry_after(tmp_path, monkeypatch, shaft):
    from contextlib import nullcontext
    from pixivvault_nicegui.retry_after import shaft_request
    from pixivvault_nicegui import managed_network_stop_gate as gate
    from pixivvault_nicegui.managed_network_stop_integration import ManagedNetworkStopIntegration
    from pixivvault_nicegui.managed_network_stop_startup import attach_selected_histories
    from test_managed_network_stop_integration import _owned_root
    from test_shared_get_faults import borrowed_request
    from test_captcha_stop import wire
    from pixivvault_nicegui import external_vault_transport as vault
    profile = Profile(tmp_path)
    owner = ManagedNetworkStopIntegration(_owned_root(tmp_path))
    now = [1000., 200.]
    monkeypatch.setattr(gate, '_retry_clocks', lambda: tuple(now))
    with (shaft_request() if shaft else nullcontext()), owner.gate._exclusive():
        owner.gate._record_retry_locked(30, tuple(now))
    attach_selected_histories(profile.shared, (('images', owner.root),))
    state = wire(monkeypatch, 200, b'{"error":false,"body":{}}')
    with pytest.raises((vault.VaultError, PixivReadError, RetryAfterPending)):
        borrowed_request(profile.shared, vault.ACCOUNT if shaft else vault.RANKING)
    assert sum(p.startswith((b'GET ', b'POST ')) for p in state.sends) == 0


@pytest.mark.parametrize('content_type, body', [('application/json', b'{"ok":true}'), ('text/plain', b''),
                                                ('application/octet-stream', b'\x00\x01')])
def test_200_non_html_home_is_held(tmp_path, monkeypatch, content_type, body):
    profile = Profile(tmp_path)
    reply = lambda p: (200, content_type, body, {}) if p == '/' else (200, 'application/json', OK_JSON, {})
    with reader_for(profile, monkeypatch, reply, Clock(), verified=False) as (reader, sends):
        with pytest.raises(PixivReadError):
            reader.require_identity()
        assert home_verification.pending()
        reader._verified_identity = '55'
        with pytest.raises(PixivReadError):
            get_json(reader)
        assert len(sends) == 1
