"""Regression cases from the four stop/recovery review findings. Synthetic HTTP only."""
import json

import pytest

from pixivvault_nicegui import home_verification, managed_network_stop_gate as gates
from pixivvault_nicegui.managed_downloads import ManagedPixivDownloads
from pixivvault_nicegui.managed_network_stop_startup import (
    open_or_initialize_windows_user_stop, selected_history_guard,
)
from pixivvault_nicegui.native_profile import NativeProfileStore
from pixivvault_nicegui.pixiv_read_client import PixivReadError
from pixivvault_nicegui.retry_after import _path as retry_path
from test_accept_duet2_20261225 import JSD, OK_JSON
from test_accept_duet2_r2_20261225 import Clock, Profile, get_json, reader_for
from test_duet3_stop_recovery import isolated, native  # noqa: F401


def media_gate(native):
    root = native.roots['pixiv_download_root']
    ManagedPixivDownloads(root, None, resolve_record=lambda _: None).close()
    return gates.ManagedNetworkStopGate(root / '.pixivvault-network-stop.sqlite3')


@pytest.mark.parametrize('existing', [True, False])
def test_clean_selected_gate_starts_and_still_guards_later_stops(native, existing):
    if existing:
        open_or_initialize_windows_user_stop()
    gate = media_gate(native)
    before = gate.path.read_bytes()

    async def check(shell, binding, panels):
        assert not panels and binding.shared_network_stop_scope is not None
        assert (await binding.check_authentication(native.cookie)).ok
        shell.open_preferences()
        assert shell.profile_view.folder_button.enabled
        assert gate.path.read_bytes() == before
        gate.trip(403)
        sent = len(native.wire.requests)
        assert not (await binding.check_authentication(native.cookie)).ok
        assert len(native.wire.requests) == sent

    native.launch(check)


def test_clean_selected_gate_does_not_lock_offline_cookie_repair(native):
    media_gate(native)
    native.cookie.rename(native.cookie.with_suffix('.offline'))

    async def check(shell, binding, panels):
        shell.open_preferences()
        assert shell.profile_view.folder_button.enabled
        assert not native.wire.requests

    native.launch(check)


def test_clean_gate_with_wait_opens_settings_but_cannot_send_early(native):
    gate = media_gate(native)
    path = retry_path(gate.path, False)
    path.write_bytes(b'{')

    async def check(shell, binding, panels):
        assert not panels
        assert not (await binding.check_authentication(native.cookie)).ok
        assert not native.wire.requests
        native.now[:] = [1005., 55.]
        assert (await binding.check_authentication(native.cookie)).ok
        assert path.read_bytes() == b'{'

    native.launch(check)


@pytest.mark.parametrize('clear', [True, False])
def test_lost_save_parent_can_be_replaced_or_cleared_offline(native, clear):
    old = NativeProfileStore.peek(native.local.root).save_parent
    old.rename(old.with_name('disconnected'))
    new = old.with_name('new')
    new.mkdir()

    async def check(shell, binding, panels):
        shell.open_preferences()
        view = shell.profile_view
        assert view.folder_button.enabled
        if clear:
            await view.clear_folder()
        else:
            view.pick_folder = lambda: new
            await view.choose_folder()
        assert NativeProfileStore.peek(native.local.root).save_parent == (None if clear else new)
        assert not native.wire.requests and not old.exists()

    native.launch(check)


@pytest.mark.parametrize('where', ['legacy', 'shared', 'profile'])
@pytest.mark.parametrize('rollback', [False, True])
def test_migration_wait_expires_once_without_losing_old_stop(native, where, rollback):
    gate = media_gate(native)
    gate.trip(429)
    shared = open_or_initialize_windows_user_stop()
    database = dict(legacy=gate, shared=shared.gate, profile=native.local.gate)[where].path
    path = retry_path(database, False)
    data = b'{' if not rollback else json.dumps(
        dict(written_wall=9000., due_wall=9030., delay=30.)).encode()
    path.write_bytes(data)
    before = gate.path.read_bytes()
    delay = 30 if rollback else 5

    async def check(shell, binding, panels):
        panel, = panels
        panel.open()
        panel.open_migration()
        view = panel.migration_view
        for elapsed in (0, delay - 1):
            native.now[:] = [1000. + elapsed, 50. + elapsed]
            await view.preview()
            assert view.plan is None and '待機' in view.status.text
        native.now[:] = [1000. + delay, 50. + delay]
        await view.preview()
        assert view.plan is not None, view.status.text
        view.confirm.set_value(True)
        await view.execute()
        assert '完了' in view.status.text
        assert shared.gate.snapshot().status_code == 429 and not native.wire.requests
        assert gate.path.read_bytes() == before
        if where == 'legacy':
            assert path.read_bytes() == data

    native.launch(check)


def test_selected_wait_keeps_longer_local_deadline_and_rechecks_replacement(native):
    gate = media_gate(native)
    with gate._exclusive():
        gate._record_retry_locked(20, tuple(native.now))
    path = retry_path(gate.path, False)
    path.write_bytes(b'{')
    roots = [('images', gate.path.parent)]
    shared = open_or_initialize_windows_user_stop(selected_roots=roots)
    for elapsed in (0, 5, 19):
        native.now[:] = [1000. + elapsed, 50. + elapsed]
        with pytest.raises(gates.RetryAfterPending), selected_history_guard(shared):
            pytest.fail('admitted before the original deadline')
    native.now[:] = [1020., 70.]
    with selected_history_guard(shared):
        assert path.read_bytes() == b'{'
    path.write_bytes(b'[]')
    with pytest.raises(gates.RetryAfterPending), selected_history_guard(shared):
        pytest.fail('a new broken record reused the old deadline')


# A written orchestration script is a certain challenge: see test_duet3_review2.
# A script whose target cannot be read is an ordinary error, not a hold (M1).
@pytest.mark.parametrize('code', [
    b"s.setAttribute('src','https://challenges.cloudflare.com/turnstile/v0/api.js')",
    b's.src=`https://js.hcaptcha.com/1/api.js`',
    b"""document.writeln('<script src="https://www.google.com/recaptcha/api.js"><\\/script>')""",
])
@pytest.mark.parametrize('status', [500, 503])
def test_unknown_active_home_error_holds_followup_sends(tmp_path, monkeypatch, code, status):
    profile = Profile(tmp_path)
    page = b'<html>' + JSD + b'<script>' + code + b'</script></html>'
    reply = lambda p: (status, 'text/html', page, {}) if p == '/' else (200, 'application/json', OK_JSON, {})
    with reader_for(profile, monkeypatch, reply, Clock(), limit=3, verified=False) as (reader, sends):
        with pytest.raises(PixivReadError):
            reader.require_identity()
        reader._verified_identity = '55'
        with pytest.raises(PixivReadError):
            get_json(reader)
        assert len(sends) == 1 and home_verification.pending()


@pytest.mark.parametrize('code', [
    b"/* widget.src='/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1'; */ window.ready=true;",
    b"""const help="widget.src='/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1'";""",
    b'var s=document.createElement("script");s.src="https://s.pximg.net/error.js";document.head.appendChild(s);',
    b"const help='example';window.ready=true;",
    b'const u=makeUrl(); load(u);',
    b"a.src='/cdn-cgi/challenge-platform/h/b/scripts/jsd/main.js';",
    JSD.removeprefix(b'<script>').removesuffix(b'</script>').replace(b'c()', b'inject()'),
])
def test_ordinary_home_error_script_allows_next_request(tmp_path, monkeypatch, code):
    profile = Profile(tmp_path)
    page = b'<html><script>' + code + b'</script></html>'
    reply = lambda p: (503, 'text/html', page, {}) if p == '/' else (200, 'application/json', OK_JSON, {})
    with reader_for(profile, monkeypatch, reply, Clock(), limit=1, verified=False) as (reader, sends):
        with pytest.raises(PixivReadError):
            reader.require_identity()
        reader._verified_identity = '55'
        assert get_json(reader) == {'id': '55'}
        assert len(sends) == 2 and not home_verification.pending()


def test_injected_jsd_does_not_exempt_another_loader_in_same_script(tmp_path, monkeypatch):
    page = JSD.replace(b'(function(){', b"(function(){s.setAttribute('src','https://js.hcaptcha.com/1/api.js');")
    profile = Profile(tmp_path)
    with reader_for(profile, monkeypatch, lambda _: (503, 'text/html', page, {}),
                    Clock(), limit=3, verified=False) as (reader, sends):
        with pytest.raises(PixivReadError):
            reader.require_identity()
        assert len(sends) == 1 and home_verification.pending()
