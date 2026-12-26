"""Exercise the real HTTPS parsers and durable gates against synthetic wire data."""

import gzip
from http.client import IncompleteRead
import subprocess
import sys
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event

import pytest

from pixivvault_nicegui import external_vault_transport as vault
from pixivvault_nicegui.managed_network_stop_auth_recovery import recover_draft_auth
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped
from pixivvault_nicegui.managed_network_stop_public_cdn import bind_public_cdn_shared_stop
from pixivvault_nicegui.managed_network_stop_shared_transport import create_shared_profile_reader
from pixivvault_nicegui.managed_network_stop_write import write_admission
from pixivvault_nicegui.media_parity_policy import parse_ugoira_manifest
from pixivvault_nicegui.pixiv_read_client import (
    HTTPStatusRejected, InvalidPayload, PixivReadError, PublicImageReadClient,
)
from pixivvault_nicegui.pixiv_write_client import PixivWriteClient, WriteIntent
from pixivvault_nicegui.preferences import RequestPreferences
from pixivvault_nicegui.request_policy import RequestRetryPolicy, request_scope
from stage5_generated_shared_owner import generated_shared_scope
from test_external_vault import profile
from test_shared_get_faults import fake_wire
from test_stage5_r1_shared_stop_transport import IMAGE, generated_owners
from test_t_dl_engine_20261117 import FakePort, engine_for, env, wait_for
from test_uc050_single_work_403 import WireFile, get, session, wait_jobs


# A Cloudflare page: the only kind that also stops the HTML home page.
CHALLENGE = b'<html><script>window._cf_chl_opt={};</script><div class="cf-turnstile"></div></html>'
PLAIN = b'<html><body>temporary maintenance</body></html>'
RECAPTCHA = b'<script src="https://www.google.com/recaptcha/api.js"></script><div class="g-recaptcha"></div>'
PROMPTS = [
    b'<html><title>CAPTCHA</title></html>',
    b'\xef\xbb\xbf   <!DOCTYPE html><body>Are you human?</body>',
    b'<html><body>Please verify you are not a robot.</body></html>',
    b'<html><body>Please complete the CAPTCHA.</body></html>',
    b'<html><h1>Verify that you are human</h1></html>',
    '<html><body>人間であることを確認します</body></html>'.encode(),
    b'<html><title>Verify you are <b>human</b>',
    b'Verify you are human',
]
HOME = (b'<html><meta id="meta-global-data" content=\'{"userData":{"id":"55"},'
        b'"token":"0123456789abcdef0123456789abcdef"}\'>')
ZIP = 'https://i.pximg.net/img-zip-ugoira/offline/123_ugoira.zip'


def retry_policy(limit, *, initial_clock=None):
    now = time.monotonic() if initial_clock is None else initial_clock

    def advance(seconds):
        nonlocal now
        now += seconds

    return RequestRetryPolicy(lambda: RequestPreferences(.6, limit, 5.0),
                              clock=lambda: now, sleep=advance, jitter=lambda *_: 0)


@pytest.mark.parametrize('limit', [1, 3])
@pytest.mark.parametrize('status', [200, 503])
def test_ten_waiting_works(tmp_path, monkeypatch, limit, status):
    def reply(path):
        return status, 'text/html', CHALLENGE, {}

    with session(tmp_path, monkeypatch, reply) as (reader, local, shared, paths, _):
        reader.set_retry_policy(retry_policy(limit))
        for wid in range(123, 133):
            with pytest.raises(PixivReadError):
                reader.get_artwork_pages(str(wid))
        assert len(paths) == 1
        assert local.snapshot().status_code == shared.snapshot().status_code == 403
    # Check the persisted result in a fresh process without making any request.
    script = """
import sys
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped
from pixivvault_nicegui.managed_network_stop_shared_scope import ManagedUserNetworkStopScope
try:
    ManagedUserNetworkStopScope(sys.argv[1]).require_allowed()
except ManagedNetworkStopped as error:
    sys.exit(0 if error.status_code == 403 else 2)
sys.exit(1)
"""
    subprocess.run([sys.executable, '-B', '-c', script, str(shared.path.parent)],
                   check=True, timeout=20, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


def wire(monkeypatch, status, body=CHALLENGE, extra=''):
    headers = (f'HTTP/1.1 {status} Synthetic\r\nContent-Type: text/html\r\n'
               f'{extra}Content-Length: {len(body)}\r\nConnection: close\r\n\r\n')
    return fake_wire(monkeypatch, headers.encode() + body)


def assert_stopped(tmp_path, cookie, state):
    # Reopen the sealed on-disk owner with a new reader and no in-memory policy.
    restarted = generated_shared_scope(tmp_path)
    assert restarted.gate.snapshot().status_code == 403
    with restarted.create_reader(cookie) as reader:
        with pytest.raises(ManagedNetworkStopped) as stopped:
            reader.get_artwork_pages('999')
        assert stopped.value.status_code == 403
    assert sum(part.startswith((b'GET ', b'POST ')) for part in state.sends) == 1


def read(reader, route):
    if route == 'cookie-home':
        return reader.require_identity()
    if route == 'cookie-extra':
        return get(reader, 'identity', '/ajax/user/extra')
    if route in ('show', 'hide'):
        return get(reader, 'bookmarks', '/ajax/user/55/illusts/bookmarks'
                   f'?tag=&offset=0&limit=48&rest={route}&lang=ja')
    if route == 'novel':
        return reader.get_novel_payload('123', '99')
    if route == 'ugoira-meta':
        return reader.get_ugoira_manifest('123')
    if route == 'zip':
        manifest = parse_ugoira_manifest(
            dict(originalSrc=ZIP, frames=[dict(file='000000.jpg', delay=100)]), work_id='123')
        return reader.get_ugoira_archive(manifest)
    if route == 'public-zip':
        return reader.get_ugoira_archive(ZIP)
    if route in ('display', 'public-display'):
        return reader.get_display_image_bytes(IMAGE)
    if route in ('image', 'public-image'):
        return reader.get_image_bytes(IMAGE)
    raise AssertionError(route)


@pytest.mark.parametrize('limit', [1, 3])
@pytest.mark.parametrize('status', [200, 503])
@pytest.mark.parametrize('route', [
    'cookie-home', 'cookie-extra', 'show', 'hide', 'novel', 'ugoira-meta', 'zip',
    'image', 'display', 'public-image', 'public-display', 'public-zip',
    'csrf', 'bookmark_add', 'bookmark_delete', 'follow', 'unfollow', 'reauth',
])
def test_managed_routes(tmp_path, monkeypatch, limit, status, route):
    local, _, _, cookie = generated_owners(tmp_path)
    shared = generated_shared_scope(tmp_path)
    state = wire(monkeypatch, status)
    if route == 'reauth':
        local.gate.trip(401)
        with pytest.raises(HTTPStatusRejected) as denied:
            recover_draft_auth(local, shared, cookie, None, lambda: None, Event())
        assert denied.value.status_code == 403
    else:
        if route.startswith('public-'):
            reader = PublicImageReadClient()
            bind_public_cdn_shared_stop(reader, shared)
        else:
            reader = create_shared_profile_reader(local, cookie, shared.gate,
                                                  shared_owner_check=shared._check_owner)
            if route != 'cookie-home':
                reader._verified_identity = '55'
        reader.set_retry_policy(retry_policy(limit))
        with closing(reader):
            if route in ('csrf', 'bookmark_add', 'bookmark_delete', 'follow', 'unfollow'):
                with closing(PixivWriteClient(reader)) as writer:
                    writer._post_admission = lambda: write_admission(reader, local, shared)
                    # Isolate the POST: exercise the preceding CSRF GET separately.
                    if route != 'csrf':
                        monkeypatch.setattr(writer, '_csrf_token', lambda _: 'x' * 32)
                    if route == 'bookmark_delete':
                        monkeypatch.setattr(writer, '_bookmark_receipt', lambda _: '1234')
                    action = 'follow' if route == 'csrf' else route
                    result = writer.execute(WriteIntent('test', '55', '123', action, author_id='99'))
                    assert result.status == ('rejected' if route == 'csrf' else 'indeterminate')
                    assert state.sends[0].startswith(b'GET ' if route == 'csrf' else b'POST ')
            else:
                with pytest.raises(ManagedNetworkStopped) as denied:
                    read(reader, route)
                assert denied.value.status_code == 403
    if not route.startswith('public-'):
        assert local.gate.snapshot().status_code == 403
    assert_stopped(tmp_path, cookie, state)


@pytest.mark.parametrize('limit', [1, 3])
@pytest.mark.parametrize('status', [200, 503])
@pytest.mark.parametrize('route', [
    'https://www.pixiv.net/ajax/illust/123', 'https://www.pixiv.net/ajax/illust/123/pages',
    *vault.APP_READ_ROUTES, vault.OAUTH, vault.ACCOUNT, vault.ONLINE, vault.INVALID,
])
def test_vault_routes(tmp_path, monkeypatch, limit, status, route):
    _, _, _, cookie = generated_owners(tmp_path)
    shared = generated_shared_scope(tmp_path)
    transport = vault.ShaftTransport(vault.UrlopenVaultRequest(), oauth_profiles=[profile()])
    transport.bind_shared_pixiv_stop(shared)
    transport.bind_premium_authorization(lambda: None)
    transport.bind_process_send_admission(retry_policy(limit).require_new_send_open)
    state = wire(monkeypatch, status)
    shaft = route in (vault.ACCOUNT, vault.INVALID, vault.ONLINE)
    post = route == vault.OAUTH or shaft
    with transport.session_guard(lambda: True):
        if shaft:
            with pytest.raises(vault.VaultError, match='shaft-verification'):
                transport._request('POST', route, {}, body=b'{}')
            assert sum(p.startswith(b'POST ') for p in state.sends) == 1
            shared.require_allowed()
            generated_shared_scope(tmp_path).require_allowed()
            return
        with pytest.raises(vault.VaultError, match='pixiv-network-stopped'):
            transport._request('POST' if post else 'GET', route, {}, body=b'{}' if post else None)
    assert_stopped(tmp_path, cookie, state)


@pytest.mark.parametrize('page', [
    b'<html><form action="/captcha"><input name="answer"></form></html>',
    b'<html><div class="g-recaptcha"></div></html>',
    b'<html><script src="/cdn-cgi/challenge-platform/h/g"></script></html>',
    b'<html><title>Just a moment...</title><script>window._cf_chl_opt = {};</script></html>',
    b'<html><script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>',
    pytest.param(b'<html><script>' + b' ' * 65545 + b'window._cf_chl_opt={};', id='unfinished-script'),
    pytest.param(b'<html>' + b' ' * 65524 + b'<script src="/cdn-cgi/challenge-platform/h/g">',
                 id='split-tag'),
])
def test_gzip_verification_page(tmp_path, monkeypatch, page):
    def reply(path):
        return 503, 'text/html', gzip.compress(page), {'headers': 'Content-Encoding: gzip\r\n'}

    with session(tmp_path, monkeypatch, reply) as (reader, local, shared, paths, _):
        with pytest.raises(ManagedNetworkStopped):
            get(reader)
        assert local.snapshot().status_code == shared.snapshot().status_code == 403
        assert len(paths) == 1


def test_retryable_429_with_verification_page_stops_before_wait(tmp_path, monkeypatch):
    def reply(path):
        return 429, 'text/html', CHALLENGE, {}

    with session(tmp_path, monkeypatch, reply) as (reader, local, shared, paths, _):
        policy = retry_policy(3)
        reader.set_retry_policy(policy)
        before = policy.clock()
        with pytest.raises(ManagedNetworkStopped):
            get(reader)
        assert local.snapshot().status_code == shared.snapshot().status_code == 403
        assert len(paths) == 1 and policy.clock() == before


@pytest.mark.parametrize('status,content_type,body', [
    (200, 'application/json', b'{"error":false,"body":{"tags":["captcha"],'
                              b'"content":"<title>CAPTCHA</title> Verify you are human"}}'),
    (200, 'image/png', b'\x89PNG\r\n\x1a\n' + CHALLENGE),
    (200, 'application/zip', b'PK\x03\x04' + CHALLENGE),
    (503, 'text/html', b'<html><title>Maintenance</title><p>Service unavailable</p></html>'),
])
def test_non_challenges(tmp_path, monkeypatch, status, content_type, body):
    def reply(path):
        return status, content_type, body, {}

    with session(tmp_path, monkeypatch, reply) as (reader, local, shared, paths, _):
        reader.set_retry_policy(retry_policy(3))
        if status == 503:
            with pytest.raises(HTTPStatusRejected) as failed:
                get(reader)
            assert failed.value.status_code == 503
            assert len(paths) == 3
        elif content_type == 'application/json':
            assert get(reader)['tags'] == ['captcha']
        else:
            assert reader.get_image_bytes(IMAGE) == body
        local.require_allowed()
        shared.require_allowed()


@pytest.mark.parametrize('route', ['write', 'vault'])
@pytest.mark.parametrize('status,body', [
    (200, b'{"error":false,"body":{"tags":["captcha"],"title":"Verify you are human"}}'),
    (503, b'<html><title>Service unavailable</title><p>Please try again later</p></html>'),
])
def test_non_challenge_write_and_vault(tmp_path, monkeypatch, route, status, body):
    from test_shared_get_faults import borrowed_request, owned_post

    scope = generated_shared_scope(tmp_path)
    state = wire(monkeypatch, status, body)
    if route == 'write':
        assert owned_post(scope).status == status
    elif status == 503:
        with pytest.raises(vault.VaultError, match='pixiv-outcome-uncertain'):
            borrowed_request(scope)
    else:
        assert borrowed_request(scope).body['body']['tags'] == ['captcha']
    scope.require_allowed()
    assert sum(part.startswith((b'GET ', b'POST ')) for part in state.sends) == 1


@pytest.mark.parametrize('markup', [
    '<article>作品　私はロボットではありません　人間であることを確認</article>'.encode(),
    b'<script src="https://www.google.com/recaptcha/api.js"></script>',
    b'<iframe src="https://www.google.com/recaptcha/api2/anchor"></iframe>',
    b'<div class="g-recaptcha"></div>' + b' ' * 300000,
], ids=['title', 'script', 'iframe', 'widget-before-identity'])
def test_normal_home_and_csrf(tmp_path, monkeypatch, markup):
    def reply(path):
        if path == '/':
            return 200, 'text/html', b'<html>' + markup + HOME + b'</html>', {}
        assert path == '/ajax/user/extra'
        return 200, 'application/json', b'{"error":false,"body":{"id":"55"}}', {}

    with session(tmp_path, monkeypatch, reply, verified=False) as (reader, local, shared, paths, _):
        assert reader.require_identity() == '55'
        with closing(PixivWriteClient(reader)) as writer:
            assert writer._csrf_token('55') == '0123456789abcdef0123456789abcdef'
        assert paths == ['/', '/ajax/user/extra', '/']
        local.require_allowed()
        shared.require_allowed()


@pytest.mark.parametrize('page', PROMPTS)
def test_no_permanent_stop_for_words(tmp_path, monkeypatch, page):
    def reply(path):
        if path.endswith('/125/pages'):
            return 200, 'application/json', b'{"error":false,"body":{}}', {}
        return 503, 'text/html', gzip.compress(page), {'headers': 'Content-Encoding: gzip\r\n'}

    with session(tmp_path, monkeypatch, reply) as (reader, local, shared, paths, _):
        reader.set_retry_policy(retry_policy(3))
        with pytest.raises(HTTPStatusRejected) as failed:
            get(reader)
        assert failed.value.status_code == 503 and len(paths) == 3
        local.require_allowed()
        shared.require_allowed()
        assert get(reader, path='/ajax/illust/125/pages') == {}


@pytest.mark.parametrize('route', ['home', 'json', 'image', 'zip', 'write', 'vault'])
@pytest.mark.parametrize('status', [200, 503])
@pytest.mark.parametrize('encoding,body', [
    ('gzip', gzip.compress(CHALLENGE)),
    ('deflate', zlib.compress(CHALLENGE)),
    ('deflate', zlib.compress(CHALLENGE, wbits=-15)),
], ids=['gzip', 'zlib', 'raw-deflate'])
def test_encoded_challenge(tmp_path, monkeypatch, route, status, encoding, body):
    from test_shared_get_faults import borrowed_request, owned_post
    header = f'Content-Encoding: {encoding}\r\n'
    if route in ('write', 'vault'):
        scope = generated_shared_scope(tmp_path)
        state = wire(monkeypatch, status, body, header)
        with pytest.raises((vault.VaultError, HTTPStatusRejected)):
            (owned_post if route == 'write' else borrowed_request)(scope)
        assert generated_shared_scope(tmp_path).gate.snapshot().status_code == 403
        assert sum(p.startswith((b'POST ', b'GET ')) for p in state.sends) == 1
        return

    def reply(path):
        return status, 'text/html', body, {'headers': header}

    with session(tmp_path, monkeypatch, reply, verified=route != 'home') as (reader, local, shared, paths, _):
        with pytest.raises(ManagedNetworkStopped):
            if route == 'json':
                get(reader)
            else:
                read(reader, 'cookie-home' if route == 'home' else route)
        assert local.snapshot().status_code == shared.snapshot().status_code == 403
        assert len(paths) == 1


@pytest.mark.parametrize('status,extra', [
    (200, 'CF-Mitigated: challenge\r\n'),
    (503, 'cf-mitigated: challenge\r\n'),
    (302, 'Location: /cdn-cgi/challenge-platform/h/g/abc\r\n'),
    (302, 'Location: https://www.pixiv.net/captcha?next=/\r\n'),
])
def test_challenge_headers(tmp_path, monkeypatch, status, extra):
    def reply(path):
        return status, 'text/html', b'', {'headers': extra}

    with session(tmp_path, monkeypatch, reply) as (reader, local, shared, paths, _):
        with pytest.raises(ManagedNetworkStopped):
            get(reader)
        assert local.snapshot().status_code == shared.snapshot().status_code == 403
        assert len(paths) == 1


@pytest.mark.parametrize('status', [200, 503])
@pytest.mark.parametrize('case', ['large', 'truncated', 'partial', 'reset'])
def test_prefix_survives_body_failure(tmp_path, monkeypatch, status, case):
    size = 3 * 1024 * 1024
    def reply(path):
        body = CHALLENGE + (b' ' * size if case == 'large' else b'')
        return status, 'text/html', body, {'length': len(body) if case == 'large' else 1000}

    read = WireFile.read1
    count = 0

    def count_read(stream, n):
        nonlocal count
        if case == 'partial':
            raise IncompleteRead(CHALLENGE)
        if case == 'reset' and count:
            raise ConnectionResetError()
        chunk = read(stream, n)
        count += len(chunk)
        return chunk

    monkeypatch.setattr(WireFile, 'read1', count_read)
    with session(tmp_path, monkeypatch, reply) as (reader, local, shared, paths, _):
        reader.set_retry_policy(retry_policy(3))
        with pytest.raises(ManagedNetworkStopped):
            get(reader)
        assert local.snapshot().status_code == shared.snapshot().status_code == 403
        assert len(paths) == 1 and count <= 256 * 1024


@pytest.mark.parametrize('status', [200, 503])
def test_large_post_response(tmp_path, monkeypatch, status):
    from test_shared_get_faults import owned_post
    scope = generated_shared_scope(tmp_path)
    wire(monkeypatch, status, CHALLENGE + b' ' * (150 * 1024))
    with pytest.raises(HTTPStatusRejected) as stopped:
        owned_post(scope)
    assert stopped.value.status_code == 403
    assert generated_shared_scope(tmp_path).gate.snapshot().status_code == 403


@pytest.mark.parametrize('route', ['write', 'vault'])
@pytest.mark.parametrize('status,header', [
    (302, 'Location: /cdn-cgi/challenge-platform/h/g/abc\r\n'),
    (200, 'cf-mitigated: challenge\r\n'),
])
def test_post_and_vault_challenge_headers(tmp_path, monkeypatch, route, status, header):
    from test_shared_get_faults import borrowed_request, owned_post
    scope = generated_shared_scope(tmp_path)
    state = wire(monkeypatch, status, b'', header)
    with pytest.raises((vault.VaultError, HTTPStatusRejected)):
        (owned_post if route == 'write' else borrowed_request)(scope)
    assert generated_shared_scope(tmp_path).gate.snapshot().status_code == 403
    assert sum(p.startswith((b'POST ', b'GET ')) for p in state.sends) == 1


def test_large_ordinary_error_reads_only_prefix(tmp_path, monkeypatch):
    def reply(path):
        return 503, 'text/html', b'<html>maintenance' + b' ' * (1024 * 1024), {}

    read = WireFile.read1
    count = 0

    def count_read(stream, n):
        nonlocal count
        chunk = read(stream, n)
        count += len(chunk)
        return chunk

    monkeypatch.setattr(WireFile, 'read1', count_read)
    with session(tmp_path, monkeypatch, reply) as (reader, local, shared, paths, _):
        with pytest.raises(HTTPStatusRejected) as failed:
            get(reader)
        assert failed.value.status_code == 503
        assert 0 < count <= 256 * 1024
        local.require_allowed()
        shared.require_allowed()


@pytest.mark.parametrize('encoding', ['gzip'])
def test_late_widget_in_compressed_prefix(tmp_path, monkeypatch, encoding):
    page = b'<html>' + b' ' * 150000 + CHALLENGE + b' ' * 3000000
    packed = gzip.compress(page)

    def reply(path):
        return 200, 'text/html', packed, {'headers': f'Content-Encoding: {encoding}\r\n'}

    with session(tmp_path, monkeypatch, reply) as (reader, local, shared, paths, _):
        with pytest.raises(ManagedNetworkStopped):
            get(reader)
        assert local.snapshot().status_code == shared.snapshot().status_code == 403
        assert len(paths) == 1


@pytest.mark.parametrize('limit', [1, 3])
@pytest.mark.parametrize('route', [
    'cookie-extra', 'show', 'hide', 'novel', 'ugoira-meta', 'zip', 'image', 'display',
    'public-image', 'public-display', 'public-zip', 'bookmark_add', 'bookmark_delete', 'follow', 'unfollow',
])
def test_plain_html_200_stops_routes_expecting_data(tmp_path, monkeypatch, limit, route):
    """Design 2c: a 200 HTML page where JSON, an image or an archive was expected."""
    local, _, _, cookie = generated_owners(tmp_path)
    shared = generated_shared_scope(tmp_path)
    state = wire(monkeypatch, 200, PLAIN)
    if route.startswith('public-'):
        reader = PublicImageReadClient()
        bind_public_cdn_shared_stop(reader, shared)
    else:
        reader = create_shared_profile_reader(local, cookie, shared.gate, shared_owner_check=shared._check_owner)
        reader._verified_identity = '55'
    reader.set_retry_policy(retry_policy(limit))
    with closing(reader):
        if route in ('bookmark_add', 'bookmark_delete', 'follow', 'unfollow'):
            with closing(PixivWriteClient(reader)) as writer:
                writer._post_admission = lambda: write_admission(reader, local, shared)
                monkeypatch.setattr(writer, '_csrf_token', lambda _: 'x' * 32)
                if route == 'bookmark_delete':
                    monkeypatch.setattr(writer, '_bookmark_receipt', lambda _: '1234')
                result = writer.execute(WriteIntent('test', '55', '123', route, author_id='99'))
                assert result.status == 'indeterminate'
        else:
            with pytest.raises(ManagedNetworkStopped) as denied:
                read(reader, route)
            assert denied.value.status_code == 403
    if not route.startswith('public-'):
        assert local.gate.snapshot().status_code == 403
    assert_stopped(tmp_path, cookie, state)


@pytest.mark.parametrize('route', ['write', 'vault', 'oauth'])
def test_plain_html_200_stops_mutation_and_vault(tmp_path, monkeypatch, route):
    from test_shared_get_faults import borrowed_request, owned_post
    scope = generated_shared_scope(tmp_path)
    state = wire(monkeypatch, 200, PLAIN)
    if route == 'write':
        with pytest.raises(HTTPStatusRejected) as stopped:
            owned_post(scope)
        assert stopped.value.status_code == 403
    else:
        with pytest.raises(vault.VaultError, match='pixiv-network-stopped'):
            borrowed_request(scope, vault.OAUTH if route == 'oauth' else vault.RANKING)
    assert generated_shared_scope(tmp_path).gate.snapshot().status_code == 403
    assert sum(part.startswith((b'POST ', b'GET ')) for part in state.sends) == 1


# Finding 1: GET / keeps its own outcome unless the page is a Cloudflare page.
@pytest.mark.parametrize('case', ['logged-out', 'interrupted', 'truncated', 'deadline', 'error-503'])
def test_home_recaptcha_never_latches_stop(tmp_path, monkeypatch, case):
    from pixivvault_nicegui.pixiv_read_client import AuthenticationMissing

    anonymous = b'<html><head><title>pixiv</title></head><body>' + RECAPTCHA + b'<a href="/login">login</a></body></html>'
    logged_in = b'<html>' + RECAPTCHA + b' ' * 300000 + HOME + b'</html>'

    def reply(path):
        assert path == '/'
        if case == 'logged-out':
            return 200, 'text/html', anonymous, {}
        if case == 'interrupted':
            return 200, 'text/html', logged_in, {'interrupt': True}
        if case == 'truncated':
            return 200, 'text/html', logged_in[:200000], {'length': len(logged_in)}
        if case == 'deadline':
            return 200, 'text/html', logged_in, {}
        return 503, 'text/html', anonymous, {}

    if case == 'deadline':
        from pixivvault_nicegui import pixiv_read_client as client
        real = client._check_time
        calls = 0

        def expire(deadline):
            nonlocal calls
            calls += 1
            if calls > 3:
                raise client.ReadDeadlineExceeded()
            return real(deadline)
        monkeypatch.setattr(client, '_check_time', expire)

    with session(tmp_path, monkeypatch, reply, verified=False) as (reader, local, shared, paths, _):
        with pytest.raises(PixivReadError) as failed:
            reader.require_identity()
        assert not isinstance(failed.value, ManagedNetworkStopped)
        assert getattr(failed.value, 'status_code', None) != 403
        if case == 'logged-out':
            assert isinstance(failed.value, AuthenticationMissing)
        if case == 'error-503':
            assert failed.value.status_code == 503
        assert paths == ['/']
        local.require_allowed()
        shared.require_allowed()


@pytest.mark.parametrize('status', [200, 503])
def test_home_cloudflare_page_stops(tmp_path, monkeypatch, status):
    def reply(path):
        return status, 'text/html', b'<html><title>Just a moment...</title>' + CHALLENGE, {}

    with session(tmp_path, monkeypatch, reply, verified=False) as (reader, local, shared, paths, _):
        with pytest.raises(ManagedNetworkStopped):
            reader.require_identity()
        assert local.snapshot().status_code == shared.snapshot().status_code == 403
        assert paths == ['/']


# Findings 2 and 3: the waiting queue and a bulk add use the existing 403 stop and its text.
@pytest.mark.parametrize('status,body', [(200, PLAIN), (200, CHALLENGE), (503, CHALLENGE)])
def test_waiting_queue_not_sent_after_stop_and_reason_shown(tmp_path, monkeypatch, status, body):
    import io
    from PIL import Image
    from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
    from pixivvault_nicegui.job_failure import job_failure_text
    from pixivvault_nicegui.job_service import JobService
    from pixivvault_nicegui.managed_downloads import ManagedPixivDownloads
    from test_uc050_single_work_403 import PAGE, assert_blocked

    png = io.BytesIO()
    Image.new('RGB', (16, 16), (12, 24, 36)).save(png, 'PNG')

    def reply(path):
        if path == '/':
            return 200, 'text/html', HOME, {}
        if path == '/ajax/user/extra':
            return 200, 'application/json', b'{"error":false,"body":{"id":"55"}}', {}
        if path == '/ajax/user/24/profile/illusts':
            return 200, 'application/json', b'{"error":false,"body":{"works":{}}}', {}
        if path == '/ajax/illust/123/pages':
            return status, 'text/html', body, {}
        if path == '/ajax/illust/124/pages':
            return 200, 'application/json', PAGE, {}
        return 200, 'image/png', png.getvalue(), {}

    with session(tmp_path, monkeypatch, reply, verified=False) as (reader, local, shared, paths, _):
        reader.set_retry_policy(retry_policy(3))
        records = {wid: RemoteBookmark(wid, 'illustration', 'show', 'Generated', '24',
                                       'Generated Author', (), '', '2026-12-11', 1, 0, 0)
                   for wid in ('123', '124')}
        writer = ManagedPixivDownloads(tmp_path / 'managed', reader, resolve_record=records.get)
        scope = generated_shared_scope(tmp_path)
        queue = JobService(writer.run, storage=tmp_path / 'jobs.sqlite', dispatch_admission=scope.admit_job)
        try:
            queue.enqueue('pixiv-illust', '123', 'First', operation_id='first')
            queue.enqueue('pixiv-illust', '124', 'Second', operation_id='second')
            states = {'123': 'error', '124': 'paused'}
            jobs = wait_jobs(queue, states)
            assert jobs['123'].error_code == 'network_stopped'
            assert '取得停止' in job_failure_text(jobs['123'].error_code)
            assert jobs['124'].error_code == 'admission_blocked'
            # Resume does not lift the stop: the row pauses again without a send.
            assert queue.control(jobs['124'].job_id, 'resume', jobs['124'].revision)
            assert wait_jobs(queue, states)['124'].error_code == 'admission_blocked'
            assert_blocked(local, shared)
            assert paths == ['/', '/ajax/user/extra', '/ajax/user/24/profile/illusts', '/ajax/illust/123/pages']
        finally:
            queue.close()
            writer.close()


@pytest.mark.parametrize('status,body', [(200, PLAIN), (503, CHALLENGE)])
def test_bulk_add_stops_after_first_refusal_with_reason(tmp_path, monkeypatch, status, body):
    from pixivvault_nicegui.ui.queue_feedback import queue_failure

    def reply(path):
        return status, 'text/html', body, {}

    with session(tmp_path, monkeypatch, reply) as (reader, local, shared, paths, _):
        reader.set_retry_policy(retry_policy(3))
        reasons = []
        for wid in range(123, 133):  # the bookmark selection loop: stop on the first stop
            try:
                get(reader, path=f'/ajax/illust/{wid}/pages')
            except PixivReadError as error:
                reason, stop = queue_failure(error)
                reasons.append(reason)
                if stop:
                    break
        assert len(reasons) == 1 and '取得停止' in reasons[0] and '403' in reasons[0]
        assert len(paths) == 1
        # A later attempt is refused by the gate with the same reason and no send.
        with pytest.raises(ManagedNetworkStopped) as again:
            get(reader, path='/ajax/illust/200/pages')
        assert queue_failure(again.value)[1] and len(paths) == 1


def test_already_waiting_reader_must_not_send_after_stop(tmp_path, monkeypatch):
    waiting, resume = Event(), Event()

    def admission(deadline):
        if not waiting.is_set():
            waiting.set()
            assert resume.wait(5)

    def reply(path):
        return 200, 'text/html', PLAIN, {}

    with session(tmp_path, monkeypatch, reply) as (reader, local, shared, paths, _):
        reader.set_request_admission(admission)
        with ThreadPoolExecutor(max_workers=1) as executor:
            peer = executor.submit(get, reader)
            try:
                assert waiting.wait(5)
                with pytest.raises(ManagedNetworkStopped):
                    get(reader)
            finally:
                resume.set()
            with pytest.raises(ManagedNetworkStopped):
                peer.result(timeout=5)
        assert len(paths) == 1
        assert local.snapshot().status_code == shared.snapshot().status_code == 403


def test_author_batch_pauses_on_stop_and_resume_does_not_send(tmp_path, monkeypatch, env):
    from pixivvault_nicegui.unified_download_state import status_text

    def reply(path):
        return 200, 'text/html', PLAIN, {}

    with session(tmp_path, monkeypatch, reply) as (reader, local, shared, paths, _):
        class Port(FakePort):
            def list_author(self, aid, target, *, expected_account):
                get(reader)
                return super().list_author(aid, target, expected_account=expected_account)

        ledger, _ = env
        engine = engine_for(Port({'41': (), '42': ()}), env)
        handle = engine.start(('41', '42'))
        try:
            assert wait_for(lambda: ledger.run(handle.run_id).state == 'paused')
            reason = ledger.run(handle.run_id).error_code
            assert reason == 'network_stopped'
            assert '停止' in status_text('paused', pause_reason=reason)
            assert len(paths) == 1
            engine.resume(handle)
            time.sleep(.2)
            assert len(paths) == 1
            assert local.snapshot().status_code == shared.snapshot().status_code == 403
        finally:
            if engine.active:
                engine.stop(handle)
            assert engine.join(5)


def test_optional_revision_html_stops_before_pages(tmp_path, monkeypatch):
    from pixivvault_nicegui.managed_downloads import ManagedPixivDownloads
    from test_managed_downloads import Context, Job, record

    def reply(path):
        if path == '/':
            return 200, 'text/html', HOME, {}
        if path == '/ajax/user/extra':
            return 200, 'application/json', b'{"error":false,"body":{"id":"55"}}', {}
        return 200, 'text/html', PLAIN, {}

    with session(tmp_path, monkeypatch, reply) as (reader, local, shared, paths, _):
        with closing(ManagedPixivDownloads(tmp_path / 'managed', reader, resolve_record=lambda _: record())) as writer:
            with pytest.raises(Exception):
                writer.run(Job(), Context())
        assert paths[-1].endswith('/profile/illusts') and len(paths) == 3
        assert local.snapshot().status_code == shared.snapshot().status_code == 403


# Finding 4: a borrowed-service page is an ordinary borrowed failure, never a latch.
@pytest.mark.usefixtures('synthetic_vault_device_settings')
def test_shaft_challenge_is_ordinary_borrow_failure(tmp_path, monkeypatch):
    from pixivvault_nicegui.premium_read import BorrowedReadUnavailable, PremiumSearch, unavailable_message
    from test_premium_borrow_routes import OwnReader
    from test_premium_rotation import pool

    service, _, _, _, _ = pool(tmp_path, [])
    with closing(service):
        scope = generated_shared_scope(tmp_path)
        service.transport.request = vault.UrlopenVaultRequest()
        service.transport.bind_shared_pixiv_stop(scope)
        state = wire(monkeypatch, 503, b'', 'cf-mitigated: challenge\r\n')
        own = OwnReader()
        search = PremiumSearch(service, own)
        for attempt in (1, 2):
            with pytest.raises(BorrowedReadUnavailable, match='shaft-verification') as unavailable:
                search.search('sample')
            assert unavailable.value.may_use_own and not own.calls
            # Not latched: the next borrowed attempt is sent again.
            assert sum(p.startswith(b'POST ') for p in state.sends) == attempt
        assert unavailable_message('shaft-verification')
        assert search.search('sample', own_once=True)['_read_route'] == 'own'
        scope.require_allowed()


def test_shaft_challenge_does_not_disable_later_requests(tmp_path, monkeypatch):
    scope = generated_shared_scope(tmp_path)
    transport = vault.ShaftTransport(vault.UrlopenVaultRequest(), oauth_profiles=[profile()])
    transport.bind_shared_pixiv_stop(scope)
    transport.bind_premium_authorization(lambda: None)
    state = wire(monkeypatch, 503, gzip.compress(CHALLENGE), 'Content-Encoding: gzip\r\n')
    with transport.session_guard(lambda: True):
        with pytest.raises(vault.VaultError, match='shaft-verification'):
            transport.fetch_account(55, 'fixture', {}, 2000)
        with pytest.raises(vault.VaultError, match='shaft-verification'):
            transport.fetch_account(55, 'fixture', {}, 2001)
    assert sum(p.startswith(b'POST ') for p in state.sends) == 2
    scope.require_allowed()
