import asyncio
import json
from threading import RLock
from http.cookiejar import CookieJar
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.discovery_learning import DiscoveryLearningService
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected, LivePixivReadClient
from pixivvault_nicegui.recommendation_media import RecommendationMediaSnapshot
from pixivvault_nicegui.recommendation_state import RecommendationWork
from pixivvault_nicegui.request_policy import RequestAdmission
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.recommend_view import RecommendView
from pixivvault_nicegui.ui.view_history_view import ViewHistoryView
from test_gpuarb_remote_media import png


WORK = '36001'
AUTHOR = '7201'
CDN = 'https://i.pximg.net'
PAGES = (f'{CDN}/fixture-flow/view/{WORK}.png', f'{CDN}/fixture-flow/view/{WORK}-2.png')
THUMB = f'{CDN}/fixture-flow/thumb/{WORK}.png'


class Clock:
    now = 0.0

    def sleep(self, seconds):
        self.now += seconds


def reader_with_clock(monkeypatch, *, count=2, regular=PAGES[0], cdn_error=None):
    clock = Clock()
    calls = []

    def transport(request, *_):
        path = urlsplit(request.full_url).path
        if path == f'/ajax/illust/{WORK}':
            calls.append(('detail', clock.now))
            response = dict(id=WORK, userId=AUTHOR, title='Work', userName='Author',
                            pageCount=count, illustType=0, xRestrict=0, url=THUMB,
                            urls={'regular': regular, 'small': THUMB})
        elif path == f'/ajax/illust/{WORK}/pages':
            calls.append(('pages', clock.now))
            response = [{'urls': {'regular': url}} for url in PAGES[:count]]
        elif cdn_error and request.full_url == regular:
            calls.append(('detail-url-error', clock.now))
            raise HTTPStatusRejected(cdn_error)
        else:
            assert request.full_url in PAGES[:count]
            calls.append((f'image-{PAGES.index(request.full_url)}', clock.now))
            return png()
        return json.dumps({'error': False, 'body': response}).encode()

    reader = LivePixivReadClient.__new__(LivePixivReadClient)
    reader._closed = False
    reader._identity_lock = RLock()
    reader._expiry_cancel_lock = RLock()
    reader._verified_identity = None
    reader._auth_epoch = 0
    reader._cookies = CookieJar()
    reader._transport = transport
    reader.set_request_admission(RequestAdmission(
        lambda: 0.6, clock=lambda: clock.now, sleep=clock.sleep, jitter=lambda *_: 0.66,
    ))
    monkeypatch.setattr(reader, 'require_identity', lambda: '55')
    return reader, calls


@pytest.mark.parametrize('shelf,count', [('superlike', 1), ('certain', 2)])
async def test_recommend_first_image_does_not_wait_for_second_api_slot(monkeypatch, shelf, count):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    reader, calls = reader_with_clock(monkeypatch, count=count)
    services = ApplicationServices(count=0)
    services.live_client = reader
    client = Client(ui.page('/_recommend_first_image'))
    try:
        with client:
            view = RecommendView(services)
            view.active = True
            view._media = RecommendationMediaSnapshot(services, (RecommendationWork(WORK),))
            view._viewer_lists = {(shelf, 'fixture'): (WORK,)}
            await view.open_work(WORK, generation=view._render_generation)
            selection = view._recommend_viewer.selection
            assert selection is not None
            assert selection.artwork.page_count == count
            assert selection.images.get(WORK, 0).media_type == 'image/png'
            assert calls == [('detail', 0), ('image-0', 0)]
            if count == 2:
                assert selection.images.prefetch_view_url(WORK, 1, before_decode=True) is None
                viewer = view._recommend_viewer
                with monkeypatch.context() as patch:
                    patch.setattr(Client, 'has_socket_connection', property(lambda _: True))
                    before = asyncio.all_tasks()
                    viewer._image_loaded(SimpleNamespace(args=viewer._image_url))
                    await asyncio.gather(*(asyncio.all_tasks() - before))
                assert calls[2:] == [('pages', pytest.approx(0.66))]
                assert 'verified_view=1' in viewer.viewer_image.props['preload_src']
                assert selection.images.get(WORK, 1).media_type == 'image/png'
                assert calls[2:] == [('pages', pytest.approx(0.66)), ('image-1', pytest.approx(0.66))]
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.parametrize('regular,status,stages', [
    (None, None, ['detail', 'pages', 'image-0']),
    ('https://invalid.example/regular.png', None, ['detail', 'pages', 'image-0']),
    (f'{CDN}/expired.png', 404, ['detail', 'detail-url-error', 'pages', 'image-0']),
    (f'{CDN}/blocked.png', 403, ['detail', 'detail-url-error']),
])
def test_first_image_falls_back_only_when_the_validated_detail_url_is_missing_or_404(
        monkeypatch, regular, status, stages):
    reader, calls = reader_with_clock(monkeypatch, count=1, regular=regular, cdn_error=status)
    services = ApplicationServices(count=0)
    services.live_client = reader
    try:
        media = RecommendationMediaSnapshot(services, (RecommendationWork(WORK),))
        try:
            selection = media.select(WORK, media.read_detail(WORK))
            try:
                assert selection.images.prefetch_view_url(WORK, 0, before_decode=True) is None
                if status == 403:
                    with pytest.raises(RuntimeError, match='remote image unavailable'):
                        selection.images.get(WORK, 0)
                else:
                    assert selection.images.get(WORK, 0).media_type == 'image/png'
                assert [stage for stage, _ in calls] == stages
            finally:
                selection.close()
        finally:
            media.close()
    finally:
        services.close()


async def test_legacy_history_first_image_reuses_detail_response(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    reader, calls = reader_with_clock(monkeypatch)
    discovery = DiscoveryLearningService(tmp_path / 'discovery', reader)
    discovery._legacy_history[WORK] = {'source': 'following'}
    services = ApplicationServices(count=0)
    services.live_client = reader
    client = Client(ui.page('/_history_first_image'))
    try:
        with client:
            parent = SimpleNamespace(services=services, discovery=discovery, root=ui.column(),
                                     state=SimpleNamespace(generation=1), active=True,
                                     status=SimpleNamespace(set_text=lambda _: None))
            history = ViewHistoryView(parent, discovery)
            history.timer.cancel()
            history.initial.cancel()
            await history.open_work(WORK)
            selection = history.viewer.selection
            assert selection is not None
            assert selection.images.get(WORK, 0).media_type == 'image/png'
            assert calls == [('detail', 0), ('image-0', 0)]
            await history.open_work(WORK)
            assert history.viewer.selection is selection
            history.close()
    finally:
        client.delete()
        await asyncio.to_thread(discovery.close)
        services.close()


def test_borrowed_public_viewer_reuses_first_url_when_detail_is_required():
    from pixivvault_nicegui.viewer_metadata import ViewerRead
    from test_borrow_viewer_stage2 import FakeVault, WORK as wid, AUTHOR as aid, CDN as base

    class Vault(FakeVault):
        def public_illust(self, work, *, pages=False):
            result = super().public_illust(work, pages=pages)
            if not pages:
                result['urls'] = {'regular': base + 'p0.jpg'}
            return result

    vault = Vault()
    reader = ViewerRead(vault, None, wid, aid, restriction=0)
    assert reader.prepare_pages(0) == (base + 'p0.jpg',)
    assert reader.page_count == 2 and not reader.pages_complete
    assert vault.calls == [('public', wid, False)]
    assert reader.get_artwork_pages(wid) == (base + 'p0.jpg', base + 'p1.jpg')

    vault.calls.clear()
    known_manga = ViewerRead(vault, None, wid, aid, restriction=0, known_multiple=True)
    assert known_manga.prepare_pages(0) == (base + 'p0.jpg', base + 'p1.jpg')
    assert vault.calls == [('public', wid, True)]
