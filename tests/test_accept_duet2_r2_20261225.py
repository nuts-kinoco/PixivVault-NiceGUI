"""Acceptance for Duet 2d (out-duet2d.md C1-C7 and B). Synthetic wire only.

Observed: sends (count and fake time), the durable stop (gate snapshots), the text a screen shows
(queue_failure / job_failure_text / retry_status_text), and sqlite user_version + DDL of the owner DBs.
No product-internal function names are assumed beyond what the existing wire tests already use.
"""

import gzip
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Event

import pytest

from pixivvault_nicegui.managed_network_stop_auth_recovery import recover_draft_auth
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped
from pixivvault_nicegui.managed_network_stop_public_cdn import bind_public_cdn_shared_stop
from pixivvault_nicegui.managed_network_stop_write import write_admission
from pixivvault_nicegui.pixiv_read_client import AuthenticationMissing, PixivReadError, PublicImageReadClient
from pixivvault_nicegui.pixiv_write_client import PixivWriteClient, WriteIntent
from pixivvault_nicegui.ui.network_stop_message import stop_message
from pixivvault_nicegui.ui.queue_feedback import queue_failure
from pixivvault_nicegui.ui.request_status_view import retry_status_text
from test_accept_duet2_20261225 import (
    JSD, OK_JSON, Clock as _Clock, Profile as _Profile, is_stopped, reader_for as _reader_for,
)


_REAL_MONOTONIC = time.monotonic
_REAL_TIME = time.time


class Clock(_Clock):
    """Fake clocks that also move with real time, so real lock waits still end."""

    def monotonic(self):
        return _REAL_MONOTONIC() + self.elapsed


def patch_clocks(monkeypatch, clock):
    """Point every wall and monotonic source at the fake clock, whatever module imported it."""
    monkeypatch.setattr(time, 'time', clock.wall)
    monkeypatch.setattr(time, 'monotonic', clock.monotonic)
    for name, module in list(sys.modules.items()):
        if not name.startswith('pixivvault_nicegui') or module is None:
            continue
        for attr, real, fake in (('monotonic', _REAL_MONOTONIC, clock.monotonic), ('time', _REAL_TIME, clock.wall)):
            if getattr(module, attr, None) is real:
                monkeypatch.setattr(module, attr, fake)


def ui_confirm(profile):
    """The settings button: NativeProfileBinding.check_selected_authentication on the selected Cookie."""
    import asyncio
    from pixivvault_nicegui.native_profile import NativeProfileStore
    from pixivvault_nicegui.native_startup import NativeProfileBinding
    binding = NativeProfileBinding(NativeProfileStore(profile.local.root))
    binding.managed_network_stop_scope = profile.local
    binding.shared_network_stop_scope = profile.shared
    binding.auth_stop_required = binding.auth_shared_stop_required = True
    try:
        return asyncio.run(binding.check_selected_authentication(profile.cookie, _publish=False))
    except Exception as error:
        return error
    finally:
        binding.close()


class Profile(_Profile):
    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        # Long-lived generated cookie so day-long fake waits do not expire it.
        text = self.cookie.read_text(encoding='utf-8').split('\t')
        text[4] = str(int(time.time()) + 90 * 86400)
        self.cookie.write_text('\t'.join(text), encoding='utf-8')


@contextmanager
def reader_for(profile, monkeypatch, reply, clock, **options):
    policy = options.pop('policy', None)
    with _reader_for(profile, monkeypatch, reply, clock, **options) as (reader, sends):
        if policy is not None:  # one process-wide policy, as ApplicationServices shares it
            reader.set_retry_policy(policy)
        reader._accept_clock = clock  # test-side note only: deadlines follow the fake clock
        yield reader, sends


def get_json(reader, path='/ajax/illust/124/pages'):
    policy = getattr(reader, '_accept_clock', None)
    now = policy.monotonic() if policy else time.monotonic()
    return reader._json('pages', 'https://www.pixiv.net' + path, deadline=now + 5)
from test_captcha_stop import CHALLENGE, HOME, IMAGE

TESTS = Path(__file__).resolve().parent
DAY = 24 * 3600
BUSY = stop_message('network_gate_busy')
UNKNOWN = stop_message('network_gate_unavailable')
TURNSTILE = (b'<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async defer></script>'
             b'<div class="cf-turnstile" data-sitekey="0x4"></div>')


def blocked_403(profile):
    return 403 in (profile.local.gate.snapshot().status_code, profile.shared.gate.snapshot().status_code)


def reason(error):
    return queue_failure(error)[0]


def write_post(reader, profile, monkeypatch):
    with closing(PixivWriteClient(reader)) as writer:
        writer._post_admission = lambda: write_admission(reader, profile.local, profile.shared)
        monkeypatch.setattr(writer, '_csrf_token', lambda _: 'x' * 32)
        return writer.execute(WriteIntent('test', '55', '123', 'bookmark_add', author_id='99'))


def run_job(reader, profile, tmp_path):
    from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
    from pixivvault_nicegui.job_service import JobService
    from pixivvault_nicegui.managed_downloads import ManagedPixivDownloads
    records = {'123': RemoteBookmark('123', 'illustration', 'show', 'Generated', '24',
                                     'Generated Author', (), '', '2026-12-11', 1, 0, 0)}
    writer = ManagedPixivDownloads(tmp_path / 'managed', reader, resolve_record=records.get)
    queue = JobService(writer.run, storage=tmp_path / 'jobs.sqlite', dispatch_admission=profile.shared.admit_job)
    try:
        queue.enqueue('pixiv-illust', '123', 'Auto', operation_id='auto-%d' % time.monotonic_ns())
        with queue._condition:
            settled = queue._condition.wait_for(
                lambda: all(j.state in {'done', 'error', 'paused', 'stopped'} for j in queue.snapshot()),
                timeout=10)
        return settled, queue.snapshot()
    finally:
        queue.close()
        writer.close()


def restart_sends(tmp_path, wall, *, reply='json200', action='json'):
    """A fresh interpreter reopens the owners at a given wall time and tries one action."""
    script = r'''
import json, sys, time
sys.path[:0] = [sys.argv[1]]
import pytest
from pathlib import Path
from test_accept_duet2_20261225 import Clock, Profile, reader_for, get_json, OK_JSON
from test_captcha_stop import HOME
tmp, wall, reply, action = Path(sys.argv[2]), float(sys.argv[3]), sys.argv[4], sys.argv[5]
mp = pytest.MonkeyPatch()
clock = Clock(wall=wall)
mp.setattr(time, 'time', clock.wall)
profile = Profile.__new__(Profile)
profile.tmp_path = tmp
profile.cookie = tmp / 'generated-credential' / 'synthetic-cookie.txt'
profile.restart()
def answer(path):
    if reply == 'json200':
        return (200, 'text/html', b'<html>' + HOME + b'</html>', {}) if path == '/' else (200, 'application/json', OK_JSON, {})
    return 429, 'application/json', b'{}', {'headers': 'Retry-After: 3600\r\n'}
out = {}
with reader_for(profile, mp, answer, clock, verified=action != 'home') as (reader, sends):
    try:
        reader.require_identity() if action == 'home' else get_json(reader)
        out['ok'] = True
    except Exception as error:
        out['ok'] = False; out['error'] = type(error).__name__
    out['sends'] = len(sends)
mp.undo()
print(json.dumps(out))
'''
    done = subprocess.run([sys.executable, '-B', '-c', script, str(TESTS), str(tmp_path), repr(wall), reply, action],
                          capture_output=True, text=True, timeout=60, env=os.environ.copy(),
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


# ------------------------------------------------------------ C1 no false stop

def boundary_home():
    head = b'<html><body>' + HOME
    filler = '作品'.encode() * ((256 * 1024 - len(head)) // 6 + 1)
    page = head + filler
    # make sure a 3-byte character straddles the 256 KiB boundary
    cut = 256 * 1024
    while page[cut] & 0xC0 != 0x80:
        page = b' ' + page
    return page + b'</body></html>'


C1_HOME = {
    'jsd': (200, b'<html><head>' + JSD + b'</head>' + HOME + b'</html>', {}, 'ok'),
    'widget-with-identity': (200, b'<html>' + TURNSTILE + HOME + b'</html>', {}, 'ok'),
    'multibyte-256k': (200, boundary_home(), {}, 'ok'),
    'en-login': (200, b'<html><head><title>pixiv</title></head><body><a href="/en/login">Login</a>'
                      b'</body></html>', {}, 'auth'),
    'js-redirect-logout': (200, b'<html><head><script>window.location.href="https://accounts.pixiv.net/login'
                                b'?return_to=https%3A%2F%2Fwww.pixiv.net%2F";</script></head></html>', {}, 'auth'),
    'error-500-jsd': (500, b'<html><head>' + JSD + b'</head><body>Internal error</body></html>', {}, 'fail'),
    'error-503': (503, b'<html><body>Service unavailable</body></html>', {}, 'fail'),
    'interrupted': (200, b'<html>' + b' ' * 300000 + HOME + b'</html>', {'interrupt': True}, 'fail'),
}


@pytest.mark.parametrize('case', sorted(C1_HOME))
def test_c1_no_false_stop(tmp_path, monkeypatch, case):
    status, body, extra, expect = C1_HOME[case]
    profile = Profile(tmp_path)

    def reply(path):
        if path == '/':
            return status, 'text/html', body, extra
        return 200, 'application/json', OK_JSON, {}

    with reader_for(profile, monkeypatch, reply, Clock(), verified=False) as (reader, sends):
        if expect == 'ok':
            assert reader.require_identity() == '55'
        else:
            with pytest.raises(PixivReadError) as failed:
                reader.require_identity()
            assert not isinstance(failed.value, ManagedNetworkStopped)
            assert isinstance(failed.value, AuthenticationMissing) == (expect == 'auth')
        # Not held either: the next ordinary request is sent.
        before = len(sends)
        reader._verified_identity = '55'
        assert get_json(reader, '/ajax/illust/125/pages') == {'id': '55'}
        assert len(sends) == before + 1
    assert not is_stopped(profile)


# ------------------------------------------------------------ C2 certain challenge -> permanent stop

C2_CHALLENGE = {
    'cf-mitigated': (b'<html></html>', 'cf-mitigated: challenge\r\n'),
    'chl-opt-comma': (b'<html><script>!function(){}(),window._cf_chl_opt={cvId:"3",cType:"managed"};'
                      b'</script></html>', ''),
    'chl-opt-plain': (b'<html><title>Just a moment...</title>' + CHALLENGE, ''),
    'challenge-script': (b'<html><script src="/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1?ray=1">'
                         b'</script></html>', ''),
    'challenge-iframe': (b'<html><iframe src="https://challenges.cloudflare.com/cdn-cgi/challenge-platform/'
                         b'h/b/turnstile/if/ov2/av0/rcv/abc"></iframe></html>', ''),
    'challenge-form': (b'<html><form id="challenge-form" action="/?__cf_chl_f_tk=abc" method="POST">'
                       b'<input type="hidden" name="md" value="x"></form></html>', ''),
}


@pytest.mark.parametrize('status', [200, 403, 503])
@pytest.mark.parametrize('kind', sorted(C2_CHALLENGE))
def test_c2_certain_challenge_stops_permanently(tmp_path, monkeypatch, status, kind):
    body, header = C2_CHALLENGE[kind]
    profile = Profile(tmp_path)
    with reader_for(profile, monkeypatch, lambda _: (status, 'text/html', body, {'headers': header}),
                    Clock(), limit=3, verified=False) as (reader, sends):
        with pytest.raises(PixivReadError):
            reader.require_identity()
        reader._verified_identity = '55'
        with pytest.raises(PixivReadError):
            get_json(reader)
        assert len(sends) == 1, sends
    assert blocked_403(profile)


# ------------------------------------------------------------ C3 hold blocks every route, no loop

C3_HOLD = {
    'widget-only': (b'<html><body>' + TURNSTILE + b'</body></html>', {}),
    'brotli': (b'\x1b\x00\xf8\xa5\x00\x00\x00\x00garbage', {'headers': 'Content-Encoding: br\r\n'}),
    'oversize': (b'<html>' + b' ' * (8 * 1024 * 1024 + 16) + b'</html>', {}),
    'unknown-html': (b'<html><body><div id="root"></div></body></html>', {}),
}
C3_FOLLOW = ['same-reader', 'other-worker', 'cdn', 'post', 'job']


@pytest.mark.parametrize('follow', C3_FOLLOW)
@pytest.mark.parametrize('kind', sorted(C3_HOLD))
def test_c3_hold_blocks_followups(tmp_path, monkeypatch, kind, follow):
    body, extra = C3_HOLD[kind]
    profile = Profile(tmp_path)

    def reply(path):
        if path == '/':
            return 200, 'text/html', body, extra
        if path.endswith('.png'):
            return 200, 'image/png', b'\x89PNG\r\n\x1a\n', {}
        return 200, 'application/json', OK_JSON, {}

    with reader_for(profile, monkeypatch, reply, Clock(), verified=False) as (reader, sends):
        with pytest.raises(PixivReadError) as first:
            reader.require_identity()
        assert not isinstance(first.value, AuthenticationMissing)
        assert len(sends) == 1
        reader._verified_identity = '55'
        if follow == 'same-reader':
            with pytest.raises(PixivReadError):
                get_json(reader)
        elif follow == 'other-worker':
            with reader_for(profile, monkeypatch, reply, Clock()) as (peer, peer_sends):
                with pytest.raises(PixivReadError):
                    get_json(peer)
                sends.extend(peer_sends)
        elif follow == 'cdn':
            with reader_for(profile, monkeypatch, reply, Clock()) as (_, cdn_sends):
                public = PublicImageReadClient()
                bind_public_cdn_shared_stop(public, profile.shared)
                with closing(public), pytest.raises(PixivReadError):
                    public.get_image_bytes(IMAGE)
                sends.extend(cdn_sends)
        elif follow == 'post':
            result = write_post(reader, profile, monkeypatch)
            assert result.status != 'done'
        else:
            settled, _ = run_job(reader, profile, tmp_path)
            assert settled
        assert len(sends) == 1, sends


@pytest.mark.parametrize('kind', sorted(C3_HOLD))
def test_c3_borrowed_direct_pixiv_blocked_during_hold(tmp_path, monkeypatch, kind):
    from pixivvault_nicegui import external_vault_transport as vault
    from test_shared_get_faults import borrowed_request
    from test_captcha_stop import wire
    body, extra = C3_HOLD[kind]
    profile = Profile(tmp_path)
    with reader_for(profile, monkeypatch, lambda _: (200, 'text/html', body, extra), Clock(),
                    verified=False) as (reader, sends):
        with pytest.raises(PixivReadError):
            reader.require_identity()
    state = wire(monkeypatch, 200, b'{"error":false,"body":{}}')
    try:
        borrowed_request(profile.shared)
    except vault.VaultError:
        pass
    assert sum(p.startswith((b'GET ', b'POST ')) for p in state.sends) == 0


# ------------------------------------------------------------ C4 hold reason and release

def held(tmp_path, monkeypatch, profile, clock):
    body, extra = C3_HOLD['widget-only']
    return reader_for(profile, monkeypatch, lambda p: (200, 'text/html', body, extra) if p == '/' else
                      (200, 'application/json', OK_JSON, {}), clock, verified=False)


def test_c4_hold_reason_is_dedicated_and_pinned(tmp_path, monkeypatch):
    profile = Profile(tmp_path)
    clock = Clock()
    with held(tmp_path, monkeypatch, profile, clock) as (reader, sends):
        policy = clock.policy(1)
        reader.set_retry_policy(policy)
        with pytest.raises(PixivReadError):
            reader.require_identity()
        reader._verified_identity = '55'
        texts = []
        for _ in range(3):
            with pytest.raises(PixivReadError) as refused:
                get_json(reader)
            texts.append(reason(refused.value))
            clock.sleep(120)  # past any transient notice lifetime
        assert texts[0] and len(set(texts)) == 1
        assert texts[0] not in (BUSY, UNKNOWN, stop_message('network_stopped'))
        status = retry_status_text(policy.progress_snapshot())
        assert status, 'hold reason vanished from the request status view'
        assert len(sends) == 1


def test_c4_cookie_change_does_not_release(tmp_path, monkeypatch):
    profile = Profile(tmp_path)
    with held(tmp_path, monkeypatch, profile, Clock()) as (reader, sends):
        with pytest.raises(PixivReadError):
            reader.require_identity()
    text = profile.cookie.read_text(encoding='utf-8').replace('55_generatedonly', '55_changedcookie')
    profile.cookie.write_text(text, encoding='utf-8')
    with reader_for(profile, monkeypatch, lambda _: (200, 'application/json', OK_JSON, {}), Clock()) as (r2, s2):
        with pytest.raises(PixivReadError):
            get_json(r2)
        assert s2 == []


@pytest.mark.parametrize('outcome', ['success', 'failure'])
def test_c4_auth_confirm_releases_only_on_success(tmp_path, monkeypatch, outcome):
    profile = Profile(tmp_path)
    with held(tmp_path, monkeypatch, profile, Clock()) as (reader, sends):
        with pytest.raises(PixivReadError):
            reader.require_identity()

    def confirm_reply(path):
        if outcome == 'failure':
            return 200, 'text/html', C3_HOLD['widget-only'][0], {}
        if path == '/':
            return 200, 'text/html', b'<html>' + HOME + b'</html>', {}
        return 200, 'application/json', OK_JSON, {}

    with reader_for(profile, monkeypatch, confirm_reply, Clock()) as (_, confirm_sends):
        ui_confirm(profile)
        confirm = list(confirm_sends)
    assert confirm and confirm[0][1] == '/', 'the confirmation exchange itself must be let through'
    with reader_for(profile, monkeypatch, lambda _: (200, 'application/json', OK_JSON, {}), Clock()) as (r2, s2):
        if outcome == 'success':
            assert get_json(r2) == {'id': '55'} and len(s2) == 1
        else:
            with pytest.raises(PixivReadError):
                get_json(r2)
            assert s2 == []


def test_c4_restart_releases_hold(tmp_path, monkeypatch):
    profile = Profile(tmp_path)
    with held(tmp_path, monkeypatch, profile, Clock()) as (reader, sends):
        with pytest.raises(PixivReadError):
            reader.require_identity()
    out = restart_sends(tmp_path, time.time(), action='home')
    assert out['ok'] and out['sends'] >= 1, out
    assert not is_stopped(profile)


# ------------------------------------------------------------ C5/C6 Retry-After

def owner_files(tmp_path):
    return {p: p.read_bytes() for p in tmp_path.rglob('*')
            if p.is_file() and 'credential' not in str(p) and p.suffix not in ('.txt',)}


def trip_429(tmp_path, monkeypatch, header, clock, *, limit=1, policy=None):
    patch_clocks(monkeypatch, clock)
    profile = Profile(tmp_path)
    reply = lambda _: (429, 'application/json', b'{}', {'headers': header})
    with reader_for(profile, monkeypatch, reply, clock, limit=limit, policy=policy) as (reader, sends):
        with pytest.raises(PixivReadError) as failed:
            get_json(reader)
        assert len(sends) == 1
    return profile, failed.value


C5_FORMS = {  # header, seconds until due (None: configured wait), cap
    'seconds-120': ('Retry-After: 120\r\n', 120),
    'date-600': ('date', 600),
    'none': ('', 5),
    'zero': ('Retry-After: 0\r\n', 0),
    'negative': ('Retry-After: -5\r\n', 5),
    'huge-14-digits': ('Retry-After: 99999999999999\r\n', DAY),
}


def header_for(form, clock):
    import email.utils
    header, _ = C5_FORMS[form]
    if header == 'date':
        return f'Retry-After: {email.utils.formatdate(clock.wall() + 600, usegmt=True)}\r\n'
    return header


@pytest.mark.parametrize('form', sorted(C5_FORMS))
def test_c5_in_process_due_then_released(tmp_path, monkeypatch, form):
    clock = Clock()
    shared_policy = clock.policy(1)
    profile, _ = trip_429(tmp_path, monkeypatch, header_for(form, clock), clock, policy=shared_policy)
    due = C5_FORMS[form][1]
    reply = lambda _: (200, 'application/json', OK_JSON, {})
    if form in ('none', 'negative'):
        # No usable server deadline: the app's single policy refuses every worker until restart,
        # and the default wait still applies after a restart (finite).
        with reader_for(profile, monkeypatch, reply, clock, policy=shared_policy) as (reader, sends):
            for _ in range(3):
                clock.sleep(1)
                with pytest.raises(PixivReadError):
                    get_json(reader)
            assert sends == []
        # Duet third review (M3): an unspecified wait also survives a restart,
        # and stays finite (never longer than the 24 hour cap).
        out = restart_sends(tmp_path, clock.wall() + 1)
        assert out['sends'] == 0, out
        out = restart_sends(tmp_path, clock.wall() + 24 * 3600 + 1)
        assert out['ok'] and out['sends'] == 1, out
        return
    with reader_for(profile, monkeypatch, reply, clock) as (reader, sends):
        if due > 2:
            clock.sleep(due - 2)
            with pytest.raises(PixivReadError):
                get_json(reader)
            assert sends == []
        clock.sleep(4 + (due == DAY) * 60)
    # A new worker after the due time (same process) is not stopped for ever.
    with reader_for(profile, monkeypatch, reply, clock) as (reader, sends):
        assert get_json(reader) == {'id': '55'} and len(sends) == 1


@pytest.mark.parametrize('form', ['seconds-120', 'huge-14-digits'])
def test_c5_manual_confirm_respects_due(tmp_path, monkeypatch, form):
    clock = Clock()
    profile, _ = trip_429(tmp_path, monkeypatch, header_for(form, clock), clock)
    clock.sleep(10)
    with reader_for(profile, monkeypatch, lambda _: (200, 'text/html', b'<html>' + HOME + b'</html>', {}),
                    clock) as (_, sends):
        ui_confirm(profile)
        assert sends == []


def test_c5_corrupt_due_file_is_finite(tmp_path, monkeypatch):
    before_profile_files = None
    clock = Clock()
    patch_clocks(monkeypatch, clock)
    profile = Profile(tmp_path)
    before_profile_files = owner_files(tmp_path)
    with reader_for(profile, monkeypatch, lambda _: (429, 'application/json', b'{}',
                                                     {'headers': 'Retry-After: 3600\r\n'}), clock) as (r, s):
        with pytest.raises(PixivReadError):
            get_json(r)
    after = owner_files(tmp_path)
    changed = [p for p, data in after.items()
               if before_profile_files.get(p) != data and not data.startswith(b'SQLite format 3\x00')
               and not p.name.endswith(('-wal', '-shm', '-journal'))]
    assert changed, 'no durable Retry-After record outside the gate DBs'
    for path in changed:
        path.write_bytes(b'\x00garbage{')
    wall = clock.wall() + 10
    assert restart_sends(tmp_path, wall)['sends'] == 0
    assert restart_sends(tmp_path, wall + DAY + 60)['sends'] == 1


@pytest.mark.parametrize('when', ['before', 'after'])
def test_c6_restart_before_and_after_due(tmp_path, monkeypatch, when):
    clock = Clock()
    trip_429(tmp_path, monkeypatch, 'Retry-After: 600\r\n', clock)
    wall = clock.wall() + (300 if when == 'before' else 601)
    out = restart_sends(tmp_path, wall)
    if when == 'before':
        assert out['sends'] == 0, out
    else:
        assert out['ok'] and out['sends'] == 1, out


def test_c6_clock_forward_in_process(tmp_path, monkeypatch):
    clock = Clock()
    profile, _ = trip_429(tmp_path, monkeypatch, 'Retry-After: 600\r\n', clock)
    clock.sleep(5)
    clock.offset += 7200
    with reader_for(profile, monkeypatch, lambda _: (200, 'application/json', OK_JSON, {}), clock) as (r, s):
        with pytest.raises(PixivReadError):
            get_json(r)
        assert s == []


def test_c6_clock_rollback_resets_once_without_endless_extension(tmp_path, monkeypatch):
    clock = Clock()
    trip_429(tmp_path, monkeypatch, 'Retry-After: 600\r\n', clock)
    back = clock.wall() - 30 * DAY
    assert restart_sends(tmp_path, back)['sends'] == 0
    assert restart_sends(tmp_path, back + 60)['sends'] == 0  # not re-extended to "now + limit"
    assert restart_sends(tmp_path, back + DAY + 60)['sends'] == 1


# ------------------------------------------------------------ C7 old-version DB and classification

def db_shape(tmp_path):
    shape = {}
    for path in sorted(tmp_path.rglob('*')):
        if not path.is_file() or path.suffix in ('.txt', '-wal', '-shm') or path.name.endswith(('-wal', '-shm')):
            continue
        with open(path, 'rb') as handle:
            if handle.read(16) != b'SQLite format 3\x00':
                continue
        with closing(sqlite3.connect(f'file:{path.as_posix()}?mode=ro', uri=True)) as db:
            shape[path.relative_to(tmp_path).as_posix()] = (
                db.execute('PRAGMA user_version').fetchone()[0],
                tuple(db.execute('SELECT type, name, sql FROM sqlite_master ORDER BY name').fetchall()))
    return shape


@pytest.mark.parametrize('header', ['Retry-After: 600\r\n', ''])
def test_c7_user_version_and_ddl_unchanged(tmp_path, monkeypatch, header):
    clock = Clock()
    patch_clocks(monkeypatch, clock)
    profile = Profile(tmp_path)
    with reader_for(profile, monkeypatch, lambda _: (200, 'application/json', OK_JSON, {}), clock) as (r, s):
        get_json(r)
    before = db_shape(tmp_path)
    assert before
    with reader_for(profile, monkeypatch, lambda _: (429, 'application/json', b'{}', {'headers': header}),
                    clock) as (r, s):
        with pytest.raises(PixivReadError):
            get_json(r)
    profile.restart()
    after = db_shape(tmp_path)
    assert {k: after.get(k) for k in before} == before


def test_c7_wait_refusal_is_not_busy_or_unknown_and_does_not_loop(tmp_path, monkeypatch):
    clock = Clock()
    profile, _ = trip_429(tmp_path, monkeypatch, 'Retry-After: 600\r\n', clock)
    with reader_for(profile, monkeypatch, lambda _: (200, 'application/json', OK_JSON, {}), clock) as (r, s):
        with pytest.raises(PixivReadError) as refused:
            get_json(r)
        text = reason(refused.value)
        assert text and text not in (BUSY, UNKNOWN), text
        started = _REAL_MONOTONIC()
        try:
            admitted = profile.shared.admit_job(object())
        except PixivReadError as refusal:
            admitted = False
            assert reason(refusal) not in (BUSY, UNKNOWN), reason(refusal)
            from pixivvault_nicegui.job_failure import job_failure_code, job_failure_text
            assert job_failure_text(job_failure_code(refusal)) not in (BUSY, UNKNOWN, '')
        assert _REAL_MONOTONIC() - started < 2 and admitted is False
        settled, jobs = run_job(r, profile, tmp_path)
        assert settled and s == []
