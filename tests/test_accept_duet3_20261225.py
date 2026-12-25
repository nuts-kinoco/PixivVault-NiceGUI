"""Acceptance for Duet 3 (RESULT3.md M2/M3/A1/A2, plus a small M1 regression). Synthetic wire only.

Observed: sends, durable stop status, whether the screen offers its buttons, and that no evidence file
disappears. The owners, the native binding and the recovery view are driven as the application does.
A stop may end only through the settings check succeeding; nothing may be sent before a deadline.
"""

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopGate
from pixivvault_nicegui.managed_network_stop_profile_scope import ManagedProfileNetworkStopScope
from pixivvault_nicegui.managed_network_stop_startup import open_or_initialize_windows_user_stop
from pixivvault_nicegui.managed_network_stop_storage_binding import (
    bind_new_native_storage, prepare_native_storage_binding,
)
from pixivvault_nicegui.native_profile import NativeProfileStore, plan_storage, provision_storage
from pixivvault_nicegui.native_startup import NativeProfileBinding
from pixivvault_nicegui.pixiv_read_client import PixivReadError
from pixivvault_nicegui.pixiv_write_client import PixivWriteClient
from pixivvault_nicegui.preferences import RequestPreferences
from pixivvault_nicegui.request_policy import RequestRetryPolicy
from test_accept_duet2_20261225 import JSD, OK_JSON, is_stopped
from test_accept_duet2_r2_20261225 import Clock, Profile, get_json, patch_clocks, reader_for
from test_captcha_stop import HOME
try:  # the bootstrap harness arrived together with the recovery paths
    from test_duet3_stop_recovery import isolated, native  # noqa: F401
except ImportError:
    pass

TESTS = Path(__file__).resolve().parent
HOME_PAGE = b'<html>' + HOME + b'</html>'


def ok_reply(path):
    if path == '/':
        return 200, 'text/html', HOME_PAGE, {}
    return 200, 'application/json', OK_JSON, {}


def denied(status, header=''):
    return lambda _: (status, 'application/json', b'{}', {'headers': header})


def statuses(profile):
    return profile.local.gate.snapshot().status_code, profile.shared.gate.snapshot().status_code


def auto_sends(profile, monkeypatch, clock):
    """One ordinary GET, as any automatic work would issue it. Returns (sent, succeeded)."""
    with reader_for(profile, monkeypatch, ok_reply, clock) as (reader, sends):
        try:
            done = get_json(reader) == {'id': '55'}
        except PixivReadError:
            done = False
        return len(sends), done


def open_binding(profile):
    binding = NativeProfileBinding(NativeProfileStore(profile.local.root))
    binding.managed_network_stop_scope = profile.local
    binding.shared_network_stop_scope = profile.shared
    binding.auth_stop_required = binding.auth_shared_stop_required = True
    return binding


def screen(profile, monkeypatch, reply, clock, *, record=True, auth=True):
    """What a user can do: press the retire-record button if offered, then the auth check if offered."""
    from nicegui import Client
    from nicegui.page import page as Page
    from pixivvault_nicegui.ui.shared_get_recovery_view import SharedGetRecoveryView

    seen = {'record': False, 'auth': False, 'result': None}

    async def press_record(binding):
        client = Client(Page('/accept-duet3'))
        try:
            with client:
                view = SharedGetRecoveryView(profile.shared, can_check_auth=binding.can_check_auth_recovery)  # as the shell
                await view.open()
                if view.confirm_button.visible:
                    view.acknowledge.set_value(True)
                    assert view.confirm_button.enabled
                    seen['record'] = True
                    await view.recover()
                view.close()
        finally:
            client.delete()

    with reader_for(profile, monkeypatch, reply, clock) as (_, sends):
        binding = open_binding(profile)
        try:
            if record:
                asyncio.run(press_record(binding))
                assert sends == [], 'retiring a record must not send'
            # The settings page shows its button only while both conditions hold.
            seen['auth'] = bool(binding.can_check_auth_recovery() and binding.auth_recovery_observed())
            if auth and seen['auth']:
                seen['result'] = asyncio.run(binding.check_selected_authentication(profile.cookie, _publish=False))
        finally:
            binding.close()
        seen['sends'] = len(sends)
    return seen


def confirm(profile, monkeypatch, reply, clock):
    """The auth check itself, whatever the button state (a click already in flight)."""
    with reader_for(profile, monkeypatch, reply, clock) as (_, sends):
        binding = open_binding(profile)
        try:
            result = asyncio.run(binding.check_selected_authentication(profile.cookie, _publish=False))
        finally:
            binding.close()
        return len(sends), result


CHILD = r'''
import json, os, sys, time
import pytest
from pathlib import Path
import test_accept_duet3_20261225 as t
tmp, wall, action = Path(sys.argv[1]), float(sys.argv[2]), sys.argv[3]
mp = pytest.MonkeyPatch()
clock = t.Clock(wall=wall)
t.patch_clocks(mp, clock)
profile = t.Profile.__new__(t.Profile)
profile.tmp_path, profile.cookie = tmp, tmp / 'generated-credential' / 'synthetic-cookie.txt'
profile.restart()
if action.startswith('crash-mid-'):
    # The status line has been received; the process dies while the response is being closed.
    import test_accept_duet2_20261225 as wire
    class Dying(wire.WireFile):
        def close(self):
            os._exit(7)
    wire.WireFile = Dying
def reply(path):
    if action == 'crash-before-answer' or action == 'crash-second' and path != '/':
        os._exit(7)
    if action.startswith('crash-mid-'):
        return int(action[-3:]), 'text/html', b'<html></html>', {'headers': os.environ.get('ACCEPT_HEADER', '')}
    return t.ok_reply(path)
sent, result = t.confirm(profile, mp, reply, clock)
print(json.dumps({'sends': sent, 'ok': bool(result.ok)}))
'''


def child(tmp_path, wall, action, header=''):
    """The settings check in a fresh process. Crash actions end that process abruptly (exit 7)."""
    done = subprocess.run([sys.executable, '-B', '-c', CHILD, str(tmp_path), repr(wall), action],
                          capture_output=True, text=True, timeout=90,
                          env={**os.environ, 'ACCEPT_HEADER': header},
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if action.startswith('crash'):
        assert done.returncode == 7, done.stderr[-2000:]
        return None
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


# ---------------------------------------------------------------- M1 regression

def inline(code, kind=b''):
    return b'<script' + kind + b'>' + code + b'</script>'


def loader(url):
    return (b'(function(){var s=document.createElement("script");s.src="' + url +
            b'";s.async=true;document.head.appendChild(s);})();')


ORCHESTRATE = b'/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1?ray=8f0a1b2c3d4e5f60'
TURNSTILE_API = b'https://challenges.cloudflare.com/turnstile/v0/api.js'

M1_PAGES = {
    'home-jsd': (200, HOME_PAGE + JSD, True),
    'home-lazy-login-captcha': (200, HOME_PAGE + inline(loader(b'https://www.google.com/recaptcha/enterprise.js')), True),
    'error-503-jsd': (503, b'<html><head>' + JSD + b'</head><body>Service unavailable</body></html>', False),
    'error-503-plain-script': (503, b'<html>' + inline(loader(b'https://s.pximg.net/error.js')) + b'</html>', False),
    'error-503-json-data': (503, b'<html>' + inline(b'{"doc":"' + TURNSTILE_API + b'"}', b' type="application/json"')
                            + b'<p>Service unavailable</p></html>', False),
}


@pytest.mark.parametrize('case', sorted(M1_PAGES))
def test_m1_ordinary_page_is_not_stopped(tmp_path, monkeypatch, case):
    status, page, ok = M1_PAGES[case]
    profile = Profile(tmp_path)

    def reply(path):
        return (status, 'text/html', page, {}) if path == '/' else ok_reply(path)

    with reader_for(profile, monkeypatch, reply, Clock(), verified=False) as (reader, sends):
        if ok:
            assert reader.require_identity() == '55'
        else:
            with pytest.raises(PixivReadError):
                reader.require_identity()
        reader._verified_identity = '55'
        assert get_json(reader) == {'id': '55'}
    assert not is_stopped(profile)


# ---------------------------------------------------------------- M2 script-loaded verification pages

M2_KINDS = {
    'orchestrate': inline(loader(ORCHESTRATE)),
    'turnstile': inline(loader(TURNSTILE_API)),
    'turnstile-escaped': inline(loader(TURNSTILE_API.replace(b'/', b'\\/'))),
    'turnstile-import': inline(b'import("' + TURNSTILE_API + b'").then(function(){});', b' type="module"'),
    'turnstile-write': inline(b"document.write('<script src=\"" + TURNSTILE_API + b"\"><\\/script>');"),
    'hcaptcha': inline(loader(b'https://js.hcaptcha.com/1/api.js')),
    'recaptcha': inline(loader(b'https://www.google.com/recaptcha/api.js')),
    'jsd-and-orchestrate': JSD + inline(loader(ORCHESTRATE)),
}


@pytest.mark.parametrize('status', [200, 403, 500, 503])
@pytest.mark.parametrize('kind', sorted(M2_KINDS))
def test_m2_script_loaded_challenge_is_followed_by_no_send(tmp_path, monkeypatch, status, kind):
    page = b'<html><head><title>pixiv</title></head><body><div id="c"></div>' + M2_KINDS[kind] + b'</body></html>'
    profile = Profile(tmp_path)

    def reply(path):
        return (status, 'text/html', page, {}) if path == '/' else ok_reply(path)

    with reader_for(profile, monkeypatch, reply, Clock(), limit=3, verified=False) as (reader, sends):
        for _ in range(3):
            with pytest.raises(PixivReadError):
                reader.require_identity()
        reader._verified_identity = '55'
        with closing(PixivWriteClient(reader)) as writer, pytest.raises(PixivReadError):
            writer._csrf_token('55')
        try:
            get_json(reader)
        except PixivReadError:
            pass
        assert len(sends) == 1, [path for _, path in sends]
    # Another worker of the same process is refused as well.
    assert auto_sends(profile, monkeypatch, Clock()) == (0, False)


# ---------------------------------------------------------------- M3 429 without a usable Retry-After

M3_FORMS = {'none': '', 'negative': 'Retry-After: -5\r\n', 'garbage': 'Retry-After: soon\r\n'}


def policy_for(clock, wait):
    return RequestRetryPolicy(lambda: RequestPreferences(.6, 1, wait), clock=clock.monotonic,
                              sleep=clock.sleep, jitter=lambda *_: 0)


def rate_limited(tmp_path, monkeypatch, clock, origin, header, wait=5.0):
    """A 429 seen by an ordinary GET, or by the settings check of an already stopped profile."""
    patch_clocks(monkeypatch, clock)
    profile = Profile(tmp_path)
    if origin == 'ordinary':
        with reader_for(profile, monkeypatch, denied(429, header), clock,
                        policy=policy_for(clock, wait)) as (reader, sends):
            with pytest.raises(PixivReadError):
                get_json(reader)
            assert len(sends) == 1
    else:
        profile.local.gate.trip(403)
        profile.shared.gate.trip(403)
        sent, result = confirm(profile, monkeypatch, denied(429, header), clock)
        assert sent == 1 and not result.ok
    return profile


@pytest.mark.parametrize('origin', ['ordinary', 'confirm'])
@pytest.mark.parametrize('form', sorted(M3_FORMS))
def test_m3_repeated_manual_confirm_waits(tmp_path, monkeypatch, form, origin):
    clock = Clock()
    profile = rate_limited(tmp_path, monkeypatch, clock, origin, M3_FORMS[form])
    before = statuses(profile)
    sent = []
    for _ in range(4):  # 0, 1, 2 and 3 seconds after the response
        sent.append(confirm(profile, monkeypatch, ok_reply, clock)[0])
        clock.sleep(1)
    assert sent == [0, 0, 0, 0]
    assert statuses(profile) == before
    clock.sleep(2.5)  # the refused presses must not have extended the wait
    sent, result = confirm(profile, monkeypatch, ok_reply, clock)
    assert sent >= 1 and result.ok


@pytest.mark.parametrize('after,sends', [(1, 0), (3, 0), (6, 1)])
def test_m3_restart_waits_before_an_ordinary_get(tmp_path, monkeypatch, after, sends):
    from test_accept_duet2_r2_20261225 import restart_sends
    clock = Clock()
    rate_limited(tmp_path, monkeypatch, clock, 'ordinary', '')
    assert restart_sends(tmp_path, clock.wall() + after)['sends'] == sends


@pytest.mark.parametrize('origin', ['ordinary', 'confirm'])
@pytest.mark.parametrize('after', [1, 6])
def test_m3_restart_waits_before_a_manual_confirm(tmp_path, monkeypatch, origin, after):
    clock = Clock()
    rate_limited(tmp_path, monkeypatch, clock, origin, '')
    out = child(tmp_path, clock.wall() + after, 'confirm')
    assert out['ok'] is (after == 6) and bool(out['sends']) is (after == 6), out


@pytest.mark.parametrize('after,sends', [(20, 0), (31, 1)])
def test_m3_uses_the_configured_wait(tmp_path, monkeypatch, after, sends):
    from test_accept_duet2_r2_20261225 import restart_sends
    clock = Clock()
    rate_limited(tmp_path, monkeypatch, clock, 'ordinary', '', wait=30.0)
    assert restart_sends(tmp_path, clock.wall() + after)['sends'] == sends


@pytest.mark.parametrize('origin', ['ordinary', 'confirm'])
def test_m3_given_deadline_still_holds(tmp_path, monkeypatch, origin):
    clock = Clock()
    profile = rate_limited(tmp_path, monkeypatch, clock, origin, 'Retry-After: 120\r\n')
    clock.sleep(110)
    assert confirm(profile, monkeypatch, ok_reply, clock)[0] == 0
    assert child(tmp_path, clock.wall(), 'confirm')['sends'] == 0
    clock.sleep(11)
    sent, result = confirm(profile, monkeypatch, ok_reply, clock)
    assert sent >= 1 and result.ok


# ---------------------------------------------------------------- A1 crash during the manual confirmation

CRASHES = ['crash-before-answer', 'crash-second', 'crash-mid-403', 'crash-mid-429']


def crashed(tmp_path, monkeypatch, stop, crash, header=''):
    clock = Clock()
    patch_clocks(monkeypatch, clock)
    profile = Profile(tmp_path)
    profile.local.gate.trip(stop)
    profile.shared.gate.trip(stop)
    child(tmp_path, clock.wall(), crash, header)
    profile.restart()
    return profile, clock


def evidence(profile):
    """Contents of the non-database records a crash left beside the shared stop."""
    return sorted(data for path in profile.shared.gate.path.parent.rglob('*') if path.is_file()
                  and 'inflight' in path.name and (data := path.read_bytes()))


def kept(profile, records):
    present = [path.read_bytes() for path in profile.shared.gate.path.parent.rglob('*')
               if path.is_file() and not path.name.endswith('.lock')]
    return all(record in present for record in records)


def recovered(profile, monkeypatch, seen, clock):
    assert seen['auth'], 'the screen offers no auth check'
    assert seen['result'].ok, seen['result']
    assert statuses(profile) == (None, None)
    profile.restart()
    assert auto_sends(profile, monkeypatch, clock) == (1, True)


@pytest.mark.parametrize('stop', [403, 429])
@pytest.mark.parametrize('crash', CRASHES)
def test_a1_stop_is_kept_after_crash_and_record_retirement(tmp_path, monkeypatch, crash, stop):
    profile, clock = crashed(tmp_path, monkeypatch, stop, crash)
    clock.sleep(60)
    assert auto_sends(profile, monkeypatch, clock) == (0, False)
    records = evidence(profile)
    assert records, 'the crash left no record'
    screen(profile, monkeypatch, ok_reply, clock, auth=False)
    assert all(status in (403, 429) for status in statuses(profile))
    profile.restart()
    assert auto_sends(profile, monkeypatch, clock) == (0, False)
    assert kept(profile, records)


@pytest.mark.parametrize('stop', [403, 429])
@pytest.mark.parametrize('crash', CRASHES)
def test_a1_screen_can_recover_after_crash(tmp_path, monkeypatch, crash, stop):
    profile, clock = crashed(tmp_path, monkeypatch, stop, crash)
    clock.sleep(60)
    assert auto_sends(profile, monkeypatch, clock) == (0, False)
    records = evidence(profile)
    seen = screen(profile, monkeypatch, ok_reply, clock)
    recovered(profile, monkeypatch, seen, clock)
    assert kept(profile, records)


@pytest.mark.parametrize('stop', [403, 429])
@pytest.mark.parametrize('answer', [403, 429, 500])
def test_a1_failed_check_keeps_the_stop_and_can_be_repeated(tmp_path, monkeypatch, stop, answer):
    profile, clock = crashed(tmp_path, monkeypatch, stop, 'crash-before-answer')
    clock.sleep(60)
    auto_sends(profile, monkeypatch, clock)
    seen = screen(profile, monkeypatch, denied(answer), clock)
    assert seen['auth'], 'the screen offers no auth check'
    assert seen['sends'] >= 1 and not seen['result'].ok
    assert all(status in (403, 429) for status in statuses(profile))
    clock.sleep(60)
    profile.restart()
    assert auto_sends(profile, monkeypatch, clock) == (0, False)
    recovered(profile, monkeypatch, screen(profile, monkeypatch, ok_reply, clock), clock)


@pytest.mark.parametrize('stop', [403, 429])
def test_a1_crash_after_retry_after_still_waits(tmp_path, monkeypatch, stop):
    profile, clock = crashed(tmp_path, monkeypatch, stop, 'crash-mid-429', 'Retry-After: 600\r\n')
    clock.sleep(300)
    auto_sends(profile, monkeypatch, clock)
    assert screen(profile, monkeypatch, ok_reply, clock)['sends'] == 0
    assert all(status in (403, 429) for status in statuses(profile))
    clock.sleep(301)
    recovered(profile, monkeypatch, screen(profile, monkeypatch, ok_reply, clock), clock)


@pytest.mark.parametrize('stop', [403, 429])
def test_a1_second_crash_is_recoverable_too(tmp_path, monkeypatch, stop):
    profile, clock = crashed(tmp_path, monkeypatch, stop, 'crash-before-answer')
    clock.sleep(60)
    auto_sends(profile, monkeypatch, clock)
    screen(profile, monkeypatch, ok_reply, clock, auth=False)
    child(tmp_path, clock.wall(), 'crash-second')
    profile.restart()
    clock.sleep(60)
    auto_sends(profile, monkeypatch, clock)
    recovered(profile, monkeypatch, screen(profile, monkeypatch, ok_reply, clock), clock)


# ---------------------------------------------------------------- A2 stop left in an old storage folder

ROOTS = {'images': 'pixiv_download_root', 'novel': 'novel_download_root', 'ugoira': 'ugoira_root'}
OLD_GATE = '.pixivvault-network-stop.sqlite3'


def marker_file(kind):
    from pixivvault_nicegui.managed_downloads import IDENTITY, MARKER
    from pixivvault_nicegui.managed_novel_jobs import _MARKER
    from pixivvault_nicegui.managed_ugoira import MARKER as UGOIRA, _IDENTITY
    return {'images': (MARKER, json.dumps(IDENTITY).encode()), 'novel': ('.pixivvault-novel-jobs.json', _MARKER),
            'ugoira': (UGOIRA, _IDENTITY)}[kind]


class Installed(Profile):
    """A native profile whose save folder was used by an older version; the product opens the shared owner."""

    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.shared = None
        self.saves('save')

    def saves(self, name):
        parent = self.tmp_path / name
        parent.mkdir()
        store = NativeProfileStore(self.local.root)
        try:
            snapshot = store.update(save_parent=parent, expected_revision=store.snapshot().revision)
            prepare_native_storage_binding(self.local, parent)
            self.paths = provision_storage(snapshot, store.root)
            bind_new_native_storage(self.local, parent)
        finally:
            store.close()

    def folder(self, kind, *, gate=True):
        root = self.paths[ROOTS[kind]]
        root.mkdir(exist_ok=True)
        name, data = marker_file(kind)
        (root / name).write_bytes(data)
        return ManagedNetworkStopGate(root / OLD_GATE) if gate else root

    def start(self):
        """Startup as bootstrap does it. False when the product stays in its offline recovery screen."""
        self.local = ManagedProfileNetworkStopScope(self.local.root)
        store = NativeProfileStore(self.local.root)
        try:
            paths = plan_storage(store.snapshot(), store.root)
        finally:
            store.close()
        self.shared, opened = None, []
        try:
            self.shared = open_or_initialize_windows_user_stop(
                selected_roots=[(kind, paths.get(key)) for kind, key in ROOTS.items()], profile_scope=self.local,
                on_open=opened.append, review_legacy=True)
        except Exception as error:
            self.refusal, self.refused_owner = error, opened[-1] if opened else None
            return False
        self.local.shared_owner = self.shared
        return True

    def start_with_screen(self):
        """If startup is refused, use the migration the offline screen offers, then start again."""
        if self.start():
            return
        binding = NativeProfileBinding(NativeProfileStore(self.local.root))
        binding.managed_network_stop_scope = self.local
        if type(self.refusal).__name__ == 'LegacyStopMigrationRequired':  # as bootstrap hands it over
            binding.legacy_migration_owner = self.refused_owner
        try:
            service = binding.create_migration_service()
            result = service.execute(service.preview(), confirmed=True)
        finally:
            binding.close()
        assert result.status == 'completed', result
        assert self.start(), repr(self.refusal)


def write_wait(gate, clock, delay):
    """The wait record exactly as earlier versions leave it on disk."""
    wall = clock.wall()
    gate.path.with_name(gate.path.name + '.retry-after-pixiv.json').write_text(
        json.dumps(dict(written_wall=wall, due_wall=wall + delay, delay=delay)), encoding='ascii')


def old_files(profile):
    """Everything an older version left in the save folder, except the wait record (a finished one may be zeroed)."""
    return {path: path.read_bytes() for root in profile.paths.values() if root.exists()
            for path in root.rglob('*') if path.is_file() and 'retry-after' not in path.name}


def untouched(profile, before):
    """New files may be added beside the old records; none of the old ones may change or disappear."""
    now = old_files(profile)
    return before and all(now.get(path) == data for path, data in before.items())


def installed(tmp_path, monkeypatch, status, *, kind='images', owner='existing', wait=0):
    clock = Clock()
    patch_clocks(monkeypatch, clock)
    profile = Installed(tmp_path)
    gate = profile.folder(kind)
    if owner == 'existing':
        assert profile.start()
    gate.trip(status)
    if wait:
        write_wait(gate, clock, wait)
    return profile, gate, clock


@pytest.mark.parametrize('owner', ['first-use', 'existing'])
@pytest.mark.parametrize('kind,status', [('images', 401), ('images', 403), ('images', 429),
                                         ('novel', 403), ('ugoira', 429)])
def test_a2_screen_can_resume_and_restart_stays_open(tmp_path, monkeypatch, kind, status, owner):
    profile, gate, clock = installed(tmp_path, monkeypatch, status, kind=kind, owner=owner)
    before = old_files(profile)
    assert before
    profile.start_with_screen()
    assert auto_sends(profile, monkeypatch, clock) == (0, False)
    seen = screen(profile, monkeypatch, ok_reply, clock)
    assert seen['auth'], 'the screen offers no auth check'
    assert seen['result'].ok, seen['result']
    assert auto_sends(profile, monkeypatch, clock) == (1, True)
    assert profile.start(), repr(profile.refusal)
    assert auto_sends(profile, monkeypatch, clock) == (1, True), 'the old stop latched again'
    assert untouched(profile, before)


@pytest.mark.parametrize('owner', ['first-use', 'existing'])
@pytest.mark.parametrize('answer', [403, 429])
def test_a2_failed_check_keeps_the_stop(tmp_path, monkeypatch, owner, answer):
    profile, gate, clock = installed(tmp_path, monkeypatch, 403, owner=owner)
    before = old_files(profile)
    profile.start_with_screen()
    auto_sends(profile, monkeypatch, clock)
    seen = screen(profile, monkeypatch, denied(answer), clock)
    assert seen['auth'] and not seen['result'].ok
    assert seen['sends'] == 1, 'the check never reached the server'
    clock.sleep(60)
    assert profile.start()
    assert auto_sends(profile, monkeypatch, clock) == (0, False)
    assert untouched(profile, before)


@pytest.mark.parametrize('owner', ['first-use', 'existing'])
def test_a2_old_deadline_is_respected(tmp_path, monkeypatch, owner):
    profile, gate, clock = installed(tmp_path, monkeypatch, 429, owner=owner, wait=600)
    clock.sleep(300)
    if profile.start():
        assert auto_sends(profile, monkeypatch, clock) == (0, False)
        assert confirm(profile, monkeypatch, ok_reply, clock)[0] == 0
        assert 429 in statuses(profile)
    clock.sleep(301)
    profile.start_with_screen()
    auto_sends(profile, monkeypatch, clock)
    seen = screen(profile, monkeypatch, ok_reply, clock)
    assert seen['auth'] and seen['result'].ok, seen


@pytest.mark.parametrize('owner', ['first-use', 'existing'])
@pytest.mark.parametrize('where', ['same-folder', 'other-folder'])
def test_a2_new_stop_after_recovery_stops_again(tmp_path, monkeypatch, owner, where):
    clock = Clock()
    patch_clocks(monkeypatch, clock)
    profile = Installed(tmp_path)
    gate, other = profile.folder('images'), profile.folder('novel')
    if owner == 'existing':
        assert profile.start()
    gate.trip(403)
    profile.start_with_screen()
    auto_sends(profile, monkeypatch, clock)
    seen = screen(profile, monkeypatch, ok_reply, clock)
    assert seen['auth'] and seen['result'].ok, seen
    if where == 'other-folder':
        other.trip(403)
    else:  # an older version cleared its own gate and was stopped again
        with closing(sqlite3.connect(gate.path)) as db, db:
            changed = db.execute('UPDATE gate SET status=429, revision=revision+2').rowcount
        assert changed == 1
    assert not profile.start() or auto_sends(profile, monkeypatch, clock) == (0, False)


async def try_other_folders(shell, binding, folder):
    """Every way the settings page has to leave the current save folder."""
    shell.open_preferences()
    view = shell.profile_view

    async def pick():
        return folder

    view.pick_folder = pick
    await view.choose_folder()
    await view.clear_folder()
    if view.snapshot is not None:
        view.draft_parent = folder
        done = view.save()
        if asyncio.iscoroutine(done):
            await done


@pytest.mark.parametrize('owner', ['first-use', 'existing'])
@pytest.mark.parametrize('stage,status,wait', [
    ('offline', 403, 0), ('offline', 403, 600), ('offline', 429, 600),
    ('enrolled', 403, 0), ('enrolled', 403, 600), ('enrolled', 429, 600), ('wait-only', 429, 600)])
def test_a2_changing_the_save_folder_keeps_stop_and_deadline(native, tmp_path, stage, owner, status, wait):
    """The real bootstrap and settings page: whichever way the folder change ends, stop and deadline survive."""
    source = native.roots['pixiv_download_root']
    from pixivvault_nicegui.managed_downloads import ManagedPixivDownloads
    ManagedPixivDownloads(source, None, resolve_record=lambda _: None).close()
    gate = ManagedNetworkStopGate(source / OLD_GATE)
    if owner == 'existing':
        open_or_initialize_windows_user_stop()
    if stage != 'wait-only':
        gate.trip(status)

    def old_wait():
        if wait:
            gate.path.with_name(gate.path.name + '.retry-after-pixiv.json').write_text(json.dumps(
                dict(written_wall=native.now[0], due_wall=native.now[0] + wait, delay=wait)), encoding='ascii')

    def later(seconds):
        native.now[:] = [value + seconds for value in native.now]

    other = tmp_path / 'other-save'
    other.mkdir()
    old = {path: path.read_bytes() for path in source.rglob('*') if path.is_file()}

    async def enroll(shell, binding, panels):
        service = binding.create_migration_service()
        assert service.execute(service.preview(), confirmed=True).status == 'completed'

    async def change(shell, binding, panels):
        await try_other_folders(shell, binding, other)

    async def early(shell, binding, panels):
        # Neither the start itself, an automatic check nor the user's own check may send yet.
        await binding.check_authentication(native.cookie)
        if wait:
            await binding.check_selected_authentication(native.cookie)

    async def finish(shell, binding, panels):
        result = await binding.check_selected_authentication(native.cookie)
        assert result.ok, result

    if stage == 'enrolled':
        native.launch(enroll)
    old_wait()
    native.launch(change)
    assert native.wire.requests == [], 'sent while changing the folder'
    later(10)
    native.launch(early)
    assert native.wire.requests == [], 'the stop or the old deadline was lost with the folder'
    later(wait + 1)
    if stage == 'offline':
        native.launch(enroll)
        assert native.wire.requests == []
    native.launch(finish)
    assert native.wire.requests
    assert all(path.read_bytes() == data for path, data in old.items())


@pytest.mark.parametrize('kind', ['novel', 'ugoira'])
@pytest.mark.parametrize('status', [None, 403, 429])
def test_a2_existing_folder_without_a_gate_can_start(tmp_path, monkeypatch, status, kind):
    clock = Clock()
    patch_clocks(monkeypatch, clock)
    profile = Installed(tmp_path)
    gate = profile.folder('images')
    if status:
        gate.trip(status)
    profile.folder(kind, gate=False)
    before = old_files(profile)
    profile.start_with_screen()
    if status:
        assert auto_sends(profile, monkeypatch, clock) == (0, False)
        seen = screen(profile, monkeypatch, ok_reply, clock)
        assert seen['auth'] and seen['result'].ok, seen
        assert profile.start(), repr(profile.refusal)
    assert auto_sends(profile, monkeypatch, clock) == (1, True)
    assert untouched(profile, before)
