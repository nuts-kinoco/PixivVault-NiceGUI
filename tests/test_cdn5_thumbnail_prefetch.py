"""List thumbnails use the same catalog and in-flight read as the browser."""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Event, Lock
from time import monotonic
import asyncio

from PIL import Image
import pytest

from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
from pixivvault_nicegui.remote_media import RemoteBookmarkImages
from pixivvault_nicegui.shared_image_cache import SharedImageCache
from test_fix_notice_round7_20261122 import linked_owners
from test_fix_notice_round9_20261122 import guarded_reader


@pytest.mark.asyncio
async def test_list_prefetch_has_eight_workers_joins_browser_and_stops_on_leave(tmp_path):
    payload = BytesIO()
    Image.new('RGB', (32, 32)).save(payload, format='PNG')
    eight_started, release = Event(), Event()
    events = []
    lock = Lock()

    def wire(request, *_):
        assert request.full_url.startswith('https://i.pximg.net/')
        with lock:
            events.append(request.full_url.rsplit('/', 1)[-1])
            if len(events) == 8:
                eight_started.set()
        assert release.wait(5)
        return payload.getvalue()

    records = tuple(RemoteBookmark(str(wid), 'illustration', 'show', str(wid), '55', '', (),
                                  f'https://i.pximg.net/generated/{wid}.png', '', 1, 0, 0)
                    for wid in range(1, 20))
    local, shared, credential = linked_owners(tmp_path)
    with guarded_reader(local, shared, credential, wire) as reader:
        cache = SharedImageCache(max_bytes=32 * 1024)
        registry = LibraryImageRegistry(RemoteBookmarkImages(reader, ()), shared_cache=cache)
        pin = registry.acquire_catalog(RemoteBookmarkImages(reader, records))
        browser_pin = registry.acquire_catalog(RemoteBookmarkImages(reader, records))
        owner = object()
        try:
            pin.prefetch_thumbnails(owner, (record.work_id for record in records))
            with ThreadPoolExecutor(1) as browser:
                try:
                    assert await asyncio.to_thread(eight_started.wait, 3)
                    assert set(events) == {f'{wid}.png' for wid in range(1, 9)}
                    image = browser.submit(browser_pin.get, '1', 0, 'thumb')
                    assert not image.done()
                    registry.cancel_thumbnail_prefetch(owner)
                finally:
                    release.set()
                assert image.result(5).media_type == 'image/png'
            await asyncio.gather(*(asyncio.wrap_future(future)
                                   for future in tuple(registry._thumbnail_prefetch.workers)))
            assert len(events) == 8
        finally:
            release.set()
            pin.close()
            browser_pin.close()
            registry.close()
            cache.close()


@pytest.mark.asyncio
async def test_navigation_discards_a_thumbnail_waiting_for_the_send_gate(tmp_path, monkeypatch):
    api_sent, release_api, thumbnail_entered = Event(), Event(), Event()
    sent = []

    def wire(request, *_):
        sent.append(request.full_url)
        if not request.full_url.startswith('https://i.pximg.net/'):
            api_sent.set()
            assert release_api.wait(5)
        return b'fixture'

    local, shared, credential = linked_owners(tmp_path)
    record = RemoteBookmark('1', 'illustration', 'show', 'work', '55', '', (),
                            'https://i.pximg.net/generated/1.png', '', 1, 0, 0)
    with guarded_reader(local, shared, credential, wire) as reader:
        registry = LibraryImageRegistry(RemoteBookmarkImages(reader, ()))
        pin = registry.acquire_catalog(RemoteBookmarkImages(reader, (record,)))
        owner = object()
        display = reader._transport.cdn
        join = display._join

        def joined(deadline):
            exchange = join(deadline)
            thumbnail_entered.set()
            return exchange

        monkeypatch.setattr(display, '_join', joined)
        try:
            with ThreadPoolExecutor(1) as api:
                get = api.submit(reader._get, 'home', 'https://www.pixiv.net/', deadline=monotonic() + 15)
                try:
                    assert await asyncio.to_thread(api_sent.wait, 3)
                    pin.prefetch_thumbnails(owner, ('1',))
                    assert await asyncio.to_thread(thumbnail_entered.wait, 3)
                    registry.cancel_thumbnail_prefetch(owner)
                finally:
                    release_api.set()
                assert get.result(5) == b'fixture'
            await asyncio.gather(*(asyncio.wrap_future(future)
                                   for future in tuple(registry._thumbnail_prefetch.workers)))
            assert sent == ['https://www.pixiv.net/']
            assert shared.preview_uncertain_get_recovery() is None
        finally:
            pin.close()
            registry.close()
