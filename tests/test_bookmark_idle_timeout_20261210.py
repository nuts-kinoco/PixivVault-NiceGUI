import asyncio
import json
import time
from threading import Event, Lock
from urllib.parse import parse_qs, urlsplit

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui import managed_download_view
from stage5_generated_shared_owner import generated_shared_scope


def _reader(tmp_path, transport):
    cookie = tmp_path / 'synthetic-cookie.txt'
    cookie.write_text('# Netscape HTTP Cookie File\n.pixiv.net\tTRUE\t/\tTRUE\t4102444800\tPHPSESSID\t55_fake\n', encoding='ascii')
    scope = generated_shared_scope(tmp_path)
    reader = scope.create_reader(cookie, transport=transport)
    reader._verified_identity = '55'
    reader.verify_identity = lambda: '55'
    return reader, scope


@pytest.mark.asyncio
async def test_real_page_crawl_keeps_progress_beyond_old_overall_limit(tmp_path, monkeypatch):
    from pixivvault_nicegui import pixiv_read_client
    class Clock:
        def __init__(self):
            self.value = time.monotonic()
            self.lock = Lock()
        def now(self):
            with self.lock:
                return self.value
        def advance(self, seconds):
            with self.lock:
                self.value += seconds
    clock = Clock()
    calls = []
    def transport(request, timeout, *_):
        assert 0 < timeout <= 10
        url = urlsplit(request.full_url)
        params = parse_qs(url.query)
        offset = int(params['offset'][0])
        calls.append((url.path.rsplit('/', 2)[-2], params['rest'][0], offset))
        if '/illusts/' in url.path and params['rest'][0] == 'show' and offset < 960:
            clock.advance(7)
            works = [{'id': str(offset + 1), 'userId': '55', 'title': 'synthetic',
                      'userName': 'synthetic', 'url': 'https://i.pximg.net/synthetic.jpg',
                      'illustType': 0, 'pageCount': 1}]
        else:
            works = []
        return json.dumps({'error': False, 'body': {'works': works}}).encode()
    reader, scope = _reader(tmp_path, transport)
    services = ApplicationServices(live_client=reader, shared_network_stop_scope=scope, pixiv_download_root=tmp_path / 'managed')
    monkeypatch.setattr(managed_download_view, 'monotonic', clock.now)
    class VirtualTime:
        monotonic = staticmethod(clock.now)
        def __getattr__(self, name):
            return getattr(time, name)
    monkeypatch.setattr(pixiv_read_client, 'time', VirtualTime())
    client = Client(ui.page('/f9-bookmark-progress'))
    try:
        with client:
            view = managed_download_view.ManagedDownloadView(services)
            start = clock.now()
            assert await asyncio.wait_for(view.refresh_bookmarks(), 5)
            assert clock.now() - start > 120
            assert len(services.bookmark_remote_snapshot()) == 20
            assert len(calls) == 24
            view.close()
    finally:
        client.delete()
        await asyncio.to_thread(services.close)


@pytest.mark.asyncio
async def test_each_completed_page_rearms_real_async_idle_timer(tmp_path, monkeypatch):
    def transport(request, *_):
        url = urlsplit(request.full_url)
        params = parse_qs(url.query)
        offset = int(params['offset'][0])
        if '/illusts/' in url.path and params['rest'][0] == 'show' and offset < 240:
            time.sleep(.08)
            works = [{'id': str(offset + 1), 'userId': '55', 'title': 'synthetic',
                      'userName': 'synthetic', 'url': 'https://i.pximg.net/synthetic.jpg',
                      'illustType': 0, 'pageCount': 1}]
        else:
            works = []
        return json.dumps({'error': False, 'body': {'works': works}}).encode()
    reader, scope = _reader(tmp_path, transport)
    services = ApplicationServices(live_client=reader, shared_network_stop_scope=scope, pixiv_download_root=tmp_path / 'managed')
    monkeypatch.setattr(managed_download_view, 'BOOKMARK_REFRESH_TIMEOUT', .25)
    client = Client(ui.page('/f9-bookmark-real-idle-clock'))
    try:
        with client:
            view = managed_download_view.ManagedDownloadView(services)
            start = time.monotonic()
            assert await asyncio.wait_for(view.refresh_bookmarks(), 5)
            assert time.monotonic() - start > .35
            assert len(services.bookmark_remote_snapshot()) == 5
            view.close()
    finally:
        client.delete()
        await asyncio.to_thread(services.close)


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel', [False, True])
async def test_real_page_crawl_can_stop_while_next_page_is_stalled(tmp_path, monkeypatch, cancel):
    entered, release = Event(), Event()
    def transport(request, *_):
        offset = int(parse_qs(urlsplit(request.full_url).query)['offset'][0])
        if offset == 0:
            return json.dumps({'error': False, 'body': {'works': [
                {'id': '1', 'userId': '55', 'title': 'synthetic', 'userName': 'synthetic',
                 'url': 'https://i.pximg.net/synthetic.jpg', 'illustType': 0, 'pageCount': 1}]}}).encode()
        entered.set()
        assert release.wait(4)
        return b'{"error":false,"body":{"works":[]}}'
    reader, scope = _reader(tmp_path, transport)
    services = ApplicationServices(live_client=reader, shared_network_stop_scope=scope, pixiv_download_root=tmp_path / 'managed')
    monkeypatch.setattr(managed_download_view, 'BOOKMARK_REFRESH_TIMEOUT', .15)
    client = Client(ui.page('/f9-bookmark-stalled-' + str(cancel)))
    try:
        with client:
            view = managed_download_view.ManagedDownloadView(services)
            task = asyncio.create_task(view.refresh_bookmarks())
            assert await asyncio.to_thread(entered.wait, 2)
            await asyncio.sleep(.01)
            assert '1頁取得' in view.notice.text
            if cancel:
                view.cancel_bookmark_refresh()
            assert not await asyncio.wait_for(task, 1)
            assert ('中断' if cancel else '時間') in view.notice.text
            release.set()
            for _ in range(100):
                if not view.refreshing:
                    break
                await asyncio.sleep(.01)
            assert not view.refreshing
            view.close()
    finally:
        release.set()
        client.delete()
        await asyncio.to_thread(services.close)


@pytest.mark.asyncio
async def test_page_progress_does_not_bypass_persisted_stop(tmp_path):
    from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected
    calls = []
    def transport(request, *_):
        offset = int(parse_qs(urlsplit(request.full_url).query)['offset'][0])
        calls.append(offset)
        if offset:
            raise HTTPStatusRejected(401)
        return json.dumps({'error': False, 'body': {'works': [
            {'id': '1', 'userId': '55', 'title': 'synthetic', 'userName': 'synthetic',
             'url': 'https://i.pximg.net/synthetic.jpg', 'illustType': 0, 'pageCount': 1}]}}).encode()
    reader, scope = _reader(tmp_path, transport)
    services = ApplicationServices(live_client=reader, shared_network_stop_scope=scope, pixiv_download_root=tmp_path / 'managed')
    client = Client(ui.page('/f9-bookmark-stop'))
    try:
        with client:
            view = managed_download_view.ManagedDownloadView(services)
            before = services.bookmark_remote_snapshot()
            assert not await asyncio.wait_for(view.refresh_bookmarks(), 5)
            assert calls == [0, 48]
            assert scope.gate.snapshot().status_code == 401
            assert services.bookmark_remote_snapshot() == before
            view.close()
    finally:
        client.delete()
        await asyncio.to_thread(services.close)
