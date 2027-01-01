"""Acceptance for Duet 2 (2026-12-25) M1-M3. Synthetic wire only; observes sends and stop state.

M1: ordinary pages (with the Cloudflare JavaScript Detections include) and ordinary errors never stop;
    a real challenge (cf-mitigated: challenge, _cf_chl_opt) still stops.
M2: a home-page challenge (full page and widget kinds, 200/403/503) is followed by zero sends;
    normal, logged-out and interrupted home reads stay distinct.
M3: 429 Retry-After (seconds, HTTP date, none, boundaries) is honoured: no send before the deadline
    by manual, automatic or post-restart actions, across clock changes and repeated actions.
"""

import email.utils
import gzip
import io
import time
from contextlib import closing, contextmanager
from threading import Event
from urllib.parse import urlsplit

import pytest

from pixivvault_nicegui import owned_https
from pixivvault_nicegui.managed_network_stop_auth_recovery import recover_draft_auth
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped
from pixivvault_nicegui.managed_network_stop_profile_scope import ManagedProfileNetworkStopScope
from pixivvault_nicegui.managed_network_stop_shared_transport import create_shared_profile_reader
from pixivvault_nicegui.pixiv_read_client import AuthenticationMissing, PixivReadError
from pixivvault_nicegui.pixiv_write_client import PixivWriteClient
from pixivvault_nicegui.preferences import RequestPreferences
from pixivvault_nicegui.request_policy import RequestRetryPolicy
from stage5_generated_shared_owner import generated_shared_scope
from test_captcha_stop import CHALLENGE, HOME, read, wire
from test_stage5_r1_shared_stop_transport import generated_owners
from test_uc050_single_work_403 import WireFile

JSD = (b'<script>(function(){function c(){var b=a.contentDocument||a.contentWindow.document;if(b){'
       b'var d=b.createElement("script");d.innerHTML="window.__CF$cv$params={r:\'8f0a1b2c3d4e5f60\','
       b't:\'MTczNTA4MDAwMC4wMDAwMDA=\'};var a=document.createElement(\'script\');a.nonce=\'\';'
       b'a.src=\'/cdn-cgi/challenge-platform/scripts/jsd/main.js\';'
       b'document.getElementsByTagName(\'head\')[0].appendChild(a);";'
       b'b.getElementsByTagName("head")[0].appendChild(d)}}var a=document.createElement("iframe");'
       b'a.height=1;a.width=1;a.style.position="absolute";a.style.top=0;a.style.left=0;'
       b'a.style.border="none";a.style.visibility="hidden";document.body.appendChild(a);c()})();</script>')
OK_JSON = b'{"error":false,"body":{"id":"55"}}'


class Clock:
    """Fake monotonic and wall clocks; sleeping advances both."""

    def __init__(self, wall=None):
        self.base = time.monotonic()
        self.wall0 = time.time() if wall is None else wall
        self.elapsed = 0.0
        self.offset = 0.0  # a user clock change moves only the wall clock

    def monotonic(self):
        return self.base + self.elapsed

    def wall(self):
        return self.wall0 + self.elapsed + self.offset

    def sleep(self, seconds):
        assert seconds >= 0
        self.elapsed += seconds
        if self.elapsed > 10 ** 6:
            raise RuntimeError('fake clock spun')

    def policy(self, limit):
        return RequestRetryPolicy(lambda: RequestPreferences(.6, limit, 5.0),
                                  clock=self.monotonic, sleep=self.sleep, jitter=lambda *_: 0)


class Profile:
    """Generated on-disk owners that can be reopened as a new process would."""

    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.local, _, _, self.cookie = generated_owners(tmp_path)
        self.shared = generated_shared_scope(tmp_path)

    def restart(self):
        self.local = ManagedProfileNetworkStopScope(self.tmp_path / 'generated-native-profile')
        self.shared = generated_shared_scope(self.tmp_path)


@contextmanager
def reader_for(profile, monkeypatch, reply, clock, *, limit=1, verified=True):
    """The session() wire of test_uc050 with reusable owners and send times."""
    sends = []

    def wire_file(path):
        sends.append((clock.monotonic(), urlsplit(path).path))
        status, content_type, body, extra = reply(sends[-1][1])
        size = extra.get('length', len(body))
        headers = (f'HTTP/1.1 {status} Synthetic\r\nContent-Type: {content_type}\r\n'
                   f'Content-Length: {size}\r\nConnection: close\r\n'
                   f'{extra.get("headers", "")}\r\n').encode('ascii')

        def on_body():
            if extra.get('interrupt'):
                raise ConnectionResetError('synthetic body interrupted')

        return WireFile(headers + body, on_body)

    class Socket:
        def settimeout(self, timeout):
            pass

        def sendall(self, data):
            self.path = data.split(b' ', 2)[1].decode('ascii')

        def makefile(self, *_):
            return wire_file(self.path)

        def close(self):
            pass

    def connect(connection):
        connection.auto_open = 0
        connection.sock = Socket()

    monkeypatch.setattr(owned_https.OwnedHTTPSConnection, 'connect', connect)
    reader = create_shared_profile_reader(profile.local, profile.cookie, profile.shared.gate,
                                          shared_owner_check=profile.shared._check_owner)
    reader._verified_identity = '55' if verified else None
    reader.set_retry_policy(clock.policy(limit))
    try:
        yield reader, sends
    finally:
        reader.close()


def get_json(reader, path='/ajax/illust/124/pages'):
    return reader._json('pages', 'https://www.pixiv.net' + path, deadline=time.monotonic() + 5)


def allowed(profile):
    profile.local.gate.require_allowed()
    profile.shared.require_allowed()


def is_stopped(profile):
    return profile.local.gate.snapshot().blocked or profile.shared.gate.snapshot().blocked


# ---------------------------------------------------------------- M1

M1_NORMAL = {
    'home-jsd': (200, 'text/html', b'<html><head>' + JSD + b'</head>' + HOME + b'</html>'),
    'home-jsd-gzip': (200, 'text/html', gzip.compress(b'<html>' + HOME + b' ' * 200000 + JSD + b'</html>')),
    'home-jsd-late': (200, 'text/html', b'<html>' + HOME + b' ' * 300000 + JSD + b'</html>'),
    'home-jsd-body-end': (200, 'text/html', b'<html><body>' + HOME + b'<p>ok</p>' + JSD + b'</body></html>'),
}


@pytest.mark.parametrize('case', sorted(M1_NORMAL))
def test_m1_normal_home_with_jsd_is_not_stopped(tmp_path, monkeypatch, case):
    status, content_type, body = M1_NORMAL[case]
    extra = {'headers': 'Content-Encoding: gzip\r\n'} if case.endswith('gzip') else {}
    profile = Profile(tmp_path)

    def reply(path):
        if path == '/':
            return status, content_type, body, extra
        return 200, 'application/json', OK_JSON, {}

    with reader_for(profile, monkeypatch, reply, Clock(), verified=False) as (reader, sends):
        assert reader.require_identity() == '55'
        with closing(PixivWriteClient(reader)) as writer:
            assert writer._csrf_token('55') == '0123456789abcdef0123456789abcdef'
        assert get_json(reader) == {'id': '55'}
    assert not is_stopped(profile)
    allowed(profile)


@pytest.mark.parametrize('status', [404, 500, 502, 503])
@pytest.mark.parametrize('route', ['home', 'json'])
def test_m1_ordinary_error_with_jsd_is_not_stopped(tmp_path, monkeypatch, status, route):
    page = b'<html><head><title>Error</title>' + JSD + b'</head><body>Service unavailable</body></html>'
    profile = Profile(tmp_path)

    def reply(path):
        if path == '/ajax/illust/125/pages':
            return 200, 'application/json', OK_JSON, {}
        return status, 'text/html', page, {}

    with reader_for(profile, monkeypatch, reply, Clock(), verified=route != 'home') as (reader, sends):
        with pytest.raises(PixivReadError) as failed:
            reader.require_identity() if route == 'home' else get_json(reader)
        assert not isinstance(failed.value, ManagedNetworkStopped)
        assert not is_stopped(profile)
        # The next ordinary request is still sent.
        reader._verified_identity = '55'
        assert get_json(reader, '/ajax/illust/125/pages') == {'id': '55'}
    allowed(profile)


def test_m1_logged_out_home_with_jsd_is_auth_not_stop(tmp_path, monkeypatch):
    page = b'<html><head><title>pixiv</title>' + JSD + b'</head><body><a href="/login">login</a></body></html>'
    profile = Profile(tmp_path)
    with reader_for(profile, monkeypatch, lambda _: (200, 'text/html', page, {}), Clock(),
                    verified=False) as (reader, sends):
        with pytest.raises(AuthenticationMissing):
            reader.require_identity()
    assert not is_stopped(profile)


@pytest.mark.parametrize('status', [200, 403, 503])
@pytest.mark.parametrize('kind', ['cf-mitigated', 'cf-chl-opt', 'cf-chl-opt-with-jsd'])
@pytest.mark.parametrize('route', ['home', 'json'])
def test_m1_real_challenge_still_stops(tmp_path, monkeypatch, status, kind, route):
    if kind == 'cf-mitigated':
        body, extra = b'<html><body></body></html>', {'headers': 'cf-mitigated: challenge\r\n'}
    else:
        body = b'<html><title>Just a moment...</title>' + CHALLENGE
        body += JSD if kind.endswith('jsd') else b''
        extra = {}
    profile = Profile(tmp_path)
    with reader_for(profile, monkeypatch, lambda _: (status, 'text/html', body, extra), Clock(), limit=3,
                    verified=route != 'home') as (reader, sends):
        with pytest.raises(PixivReadError):
            reader.require_identity() if route == 'home' else get_json(reader)
        with pytest.raises(PixivReadError):
            get_json(reader)
        assert len(sends) == 1
    assert is_stopped(profile)


# ---------------------------------------------------------------- M2

M2_CHALLENGES = {
    'full-page': b'<!DOCTYPE html><html><head><title>Just a moment...</title></head><body>'
                 b'<script>window._cf_chl_opt={cvId:"3",cType:"managed"};</script></body></html>',
    'turnstile-widget': b'<html><head><script src="https://challenges.cloudflare.com/turnstile/v0/api.js"'
                        b' async defer></script></head><body><div class="cf-turnstile" data-sitekey="0x4"></div>'
                        b'</body></html>',
    'chl-widget-div': b'<html><body><div id="cf-chl-widget-a1b2c"></div>'
                      b'<input type="hidden" name="cf-turnstile-response"></body></html>',
    'orchestrate-script': b'<html><body><script src="/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1'
                          b'?ray=8f0a1b2c3d4e5f60"></script></body></html>',
    'challenge-iframe': b'<html><body><iframe src="https://challenges.cloudflare.com/cdn-cgi/challenge-platform/'
                        b'h/b/turnstile/if/ov2/av0/rcv/abc"></iframe></body></html>',
}


@pytest.mark.parametrize('limit', [1, 3])
@pytest.mark.parametrize('status', [200, 403, 503])
@pytest.mark.parametrize('kind', sorted(M2_CHALLENGES))
def test_m2_home_challenge_no_followup_send(tmp_path, monkeypatch, limit, status, kind):
    body = M2_CHALLENGES[kind]
    profile = Profile(tmp_path)
    with reader_for(profile, monkeypatch, lambda _: (status, 'text/html', body, {}), Clock(), limit=limit,
                    verified=False) as (reader, sends):
        with pytest.raises(PixivReadError):
            reader.require_identity()
        for _ in range(3):  # identity retry, a data GET and the CSRF home are all refused
            with pytest.raises(PixivReadError):
                reader.require_identity()
            reader._verified_identity = '55'
            with pytest.raises(PixivReadError):
                get_json(reader)
            reader._verified_identity = None
        assert sends and len(sends) == 1, sends
    profile.restart()
    with reader_for(profile, monkeypatch, lambda _: (200, 'application/json', OK_JSON, {}), Clock()) as (r2, s2):
        with pytest.raises(PixivReadError):
            get_json(r2)
        assert s2 == []


@pytest.mark.parametrize('case', ['normal', 'logged-out', 'interrupted', 'truncated'])
def test_m2_home_non_challenges_stay_distinct(tmp_path, monkeypatch, case):
    page = b'<html>' + b' ' * 300000 + HOME + b'</html>'
    profile = Profile(tmp_path)

    def reply(path):
        if path != '/':
            return 200, 'application/json', OK_JSON, {}
        if case == 'normal':
            return 200, 'text/html', page, {}
        if case == 'logged-out':
            return 200, 'text/html', b'<html><title>pixiv</title><a href="/login">login</a></html>', {}
        if case == 'interrupted':
            return 200, 'text/html', page, {'interrupt': True}
        return 200, 'text/html', page[:200000], {'length': len(page)}

    with reader_for(profile, monkeypatch, reply, Clock(), verified=False) as (reader, sends):
        if case == 'normal':
            assert reader.require_identity() == '55'
        else:
            with pytest.raises(PixivReadError) as failed:
                reader.require_identity()
            assert not isinstance(failed.value, ManagedNetworkStopped)
            if case == 'logged-out':
                assert isinstance(failed.value, AuthenticationMissing)
    assert not is_stopped(profile)
    allowed(profile)


# ---------------------------------------------------------------- M3

def retry_after(form, clock):
    if form == 'none':
        return '', 5.0  # the configured wait still applies
    if form.startswith('date+'):
        seconds = int(form[5:])
        stamp = email.utils.formatdate(clock.wall() + seconds, usegmt=True)
        return f'Retry-After: {stamp}\r\n', seconds - 1  # one-second date resolution
    if form in ('invalid', 'negative'):
        return f'Retry-After: {"soon" if form == "invalid" else "-5"}\r\n', 5.0
    return f'Retry-After: {form}\r\n', float(form)


M3_FORMS = ['none', '0', '1', '30', '120', '3600', '86400', 'date+120', 'date+3600', 'invalid', 'negative']
LONG = ['3600', '86400', 'date+3600']  # deadline beyond any test: every later send is early


def later_sends_respect(sends, first, wait):
    return all(at >= first + wait for at, _ in sends[1:])


@pytest.mark.parametrize('limit', [1, 3])
@pytest.mark.parametrize('form', M3_FORMS)
def test_m3_retry_after_in_process(tmp_path, monkeypatch, limit, form):
    clock = Clock()
    monkeypatch.setattr(time, 'time', clock.wall)
    header, wait = retry_after(form, clock)
    profile = Profile(tmp_path)
    with reader_for(profile, monkeypatch, lambda _: (429, 'application/json', b'{}', {'headers': header}),
                    clock, limit=limit) as (reader, sends):
        with pytest.raises(PixivReadError):
            get_json(reader)
        first = sends[0][0]
        # Repeated manual actions, one second apart.
        for _ in range(5):
            clock.sleep(1)
            with pytest.raises(PixivReadError):
                get_json(reader)
        assert later_sends_respect(sends, first, wait), (sends, first, wait)


@pytest.mark.parametrize('route', ['json', 'image', 'zip', 'auth-confirm', 'auto-queue'])
@pytest.mark.parametrize('form', LONG)
def test_m3_no_send_after_restart_before_deadline(tmp_path, monkeypatch, route, form):
    clock = Clock()
    monkeypatch.setattr(time, 'time', clock.wall)
    header, _ = retry_after(form, clock)
    profile = Profile(tmp_path)
    reply = lambda _: (429, 'application/json', b'{}', {'headers': header})
    with reader_for(profile, monkeypatch, reply, clock) as (reader, sends):
        with pytest.raises(PixivReadError):
            get_json(reader)
        assert len(sends) == 1
    clock.sleep(60)  # the process exits and restarts a minute later
    profile.restart()
    restarted = Clock(wall=clock.wall())
    monkeypatch.setattr(time, 'time', restarted.wall)
    with reader_for(profile, monkeypatch, reply, restarted) as (reader, sends):
        attempt_route(reader, profile, route, tmp_path)
        assert sends == [], sends


def attempt_route(reader, profile, route, tmp_path):
    if route == 'json':
        with pytest.raises(PixivReadError):
            get_json(reader)
    elif route in ('image', 'zip'):
        with pytest.raises(PixivReadError):
            read(reader, route)
    elif route == 'auth-confirm':
        try:
            recover_draft_auth(profile.local, profile.shared, profile.cookie, None, lambda: None, Event())
        except Exception:
            pass
    else:
        from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
        from pixivvault_nicegui.job_service import JobService
        from pixivvault_nicegui.managed_downloads import ManagedPixivDownloads
        records = {'123': RemoteBookmark('123', 'illustration', 'show', 'Generated', '24',
                                         'Generated Author', (), '', '2026-12-11', 1, 0, 0)}
        writer = ManagedPixivDownloads(tmp_path / 'managed', reader, resolve_record=records.get)
        queue = JobService(writer.run, storage=tmp_path / 'jobs.sqlite',
                           dispatch_admission=profile.shared.admit_job)
        try:
            queue.enqueue('pixiv-illust', '123', 'Auto', operation_id='auto')
            with queue._condition:
                queue._condition.wait_for(
                    lambda: all(j.state in {'done', 'error', 'paused', 'stopped'} for j in queue.snapshot()),
                    timeout=10)
        finally:
            queue.close()
            writer.close()


@pytest.mark.parametrize('route', ['json', 'auth-confirm'])
def test_m3_manual_auth_confirm_in_process(tmp_path, monkeypatch, route):
    clock = Clock()
    monkeypatch.setattr(time, 'time', clock.wall)
    profile = Profile(tmp_path)
    reply = lambda _: (429, 'application/json', b'{}', {'headers': 'Retry-After: 3600\r\n'})
    with reader_for(profile, monkeypatch, reply, clock) as (reader, sends):
        with pytest.raises(PixivReadError):
            get_json(reader)
        clock.sleep(10)
        attempt_route(reader, profile, route, tmp_path)
        assert len(sends) == 1, sends


@pytest.mark.parametrize('change', [+7200, -86400])
@pytest.mark.parametrize('restart', [False, True])
def test_m3_clock_change(tmp_path, monkeypatch, change, restart):
    clock = Clock()
    monkeypatch.setattr(time, 'time', clock.wall)
    profile = Profile(tmp_path)
    reply = lambda _: (429, 'application/json', b'{}', {'headers': 'Retry-After: 3600\r\n'})
    with reader_for(profile, monkeypatch, reply, clock) as (reader, sends):
        with pytest.raises(PixivReadError):
            get_json(reader)
        clock.sleep(5)
        clock.offset += change  # the user moves the system clock
        if not restart:
            for _ in range(3):
                with pytest.raises(PixivReadError):
                    get_json(reader)
            assert len(sends) == 1, sends
            return
    if change > 0:
        pytest.skip('after a restart only the wall clock exists; a forward jump is not detectable')
    profile.restart()
    restarted = Clock(wall=clock.wall())
    monkeypatch.setattr(time, 'time', restarted.wall)
    with reader_for(profile, monkeypatch, reply, restarted) as (reader, sends):
        with pytest.raises(PixivReadError):
            get_json(reader)
        assert sends == []


@pytest.mark.parametrize('route', ['write', 'vault'])
@pytest.mark.parametrize('restart', [False, True])
def test_m3_write_and_borrow(tmp_path, monkeypatch, route, restart):
    from pixivvault_nicegui import external_vault_transport as vault
    from test_shared_get_faults import borrowed_request, owned_post
    clock = Clock()
    monkeypatch.setattr(time, 'time', clock.wall)
    scope = generated_shared_scope(tmp_path)
    state = wire(monkeypatch, 429, b'{}', 'Retry-After: 3600\r\n')
    send = owned_post if route == 'write' else borrowed_request

    def sent():
        return sum(p.startswith((b'POST ', b'GET ')) for p in state.sends)

    try:
        send(scope)
    except Exception:
        pass
    assert sent() == 1
    clock.sleep(10)
    target = generated_shared_scope(tmp_path) if restart else scope
    for _ in range(3):
        try:
            send(target)
        except (Exception, vault.VaultError):
            pass
    assert sent() == 1, state.sends
