"""Exercise the real HTTPS parsers and durable gates against synthetic wire data."""

import gzip
import subprocess
import sys
import time
from contextlib import closing
from threading import Event

import pytest

from pixivvault_nicegui import external_vault_transport as vault
from pixivvault_nicegui.managed_network_stop_auth_recovery import recover_draft_auth_401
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
from pixivvault_nicegui.request_policy import RequestRetryPolicy
from stage5_generated_shared_owner import generated_shared_scope
from test_external_vault import profile
from test_shared_get_faults import fake_wire
from test_stage5_r1_shared_stop_transport import IMAGE, generated_owners
from test_uc050_single_work_403 import get, session


CHALLENGE = b'<html><title>CAPTCHA</title><body>Verify you are human</body></html>'
ZIP = 'https://i.pximg.net/img-zip-ugoira/offline/123_ugoira.zip'


def retry_policy(limit):
    now = time.monotonic()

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


def wire(monkeypatch, status, body=CHALLENGE):
    headers = (f'HTTP/1.1 {status} Synthetic\r\nContent-Type: text/html\r\n'
               f'Content-Length: {len(body)}\r\nConnection: close\r\n\r\n')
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
            recover_draft_auth_401(local, shared, cookie, None, lambda: None, Event())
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
    post = route in (vault.OAUTH, vault.ACCOUNT, vault.INVALID, vault.ONLINE)
    with transport.session_guard(lambda: True):
        with pytest.raises(vault.VaultError, match='pixiv-network-stopped'):
            transport._request('POST' if post else 'GET', route, {}, body=b'{}' if post else None)
    assert_stopped(tmp_path, cookie, state)


@pytest.mark.parametrize('page', [
    b'<html><title>CAPTCHA</title></html>',
    b'<html><form action="/captcha"><input name="answer"></form></html>',
    b'<html><div class="g-recaptcha"></div></html>',
    b'<html><script src="/cdn-cgi/challenge-platform/h/g"></script></html>',
    b'<html><title>Just a moment...</title><script>window._cf_chl_opt = {};</script></html>',
    b'\xef\xbb\xbf   <!DOCTYPE html><body>Are you human?</body>',
    b'<html><body>Please verify you are not a robot.</body></html>',
    b'<html><body>Please complete the CAPTCHA.</body></html>',
    b'<html><h1>Verify that you are human</h1></html>',
    '<html><body>人間であることを確認します</body></html>'.encode(),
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
    (200, 'text/html', b'<html><article>captcha</article><a href="/tags/captcha">captcha</a>'
                       b'<script>const prompt = "Verify you are human"</script></html>'),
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
        elif content_type == 'text/html':
            with pytest.raises(InvalidPayload):
                get(reader)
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
