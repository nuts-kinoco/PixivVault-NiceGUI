"""1. サムネール→画像表示の速度: クロス・ピン共有キャッシュとアカウント分離のテスト。"""
from __future__ import annotations

import io
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui.remote_media import RemoteBookmarkImages
from pixivvault_nicegui.shared_image_cache import SharedImageCache


def _jpeg(color=(50, 100, 150)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (320, 240), color).save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _record(wid: str = "800001") -> RemoteBookmark:
    return RemoteBookmark(
        wid, "illustration", "show", f"Work {wid}", "10", "Author", ("art",),
        f"https://i.pximg.net/c/250x250_80_a2/{wid}.jpg", "2026-11-01",
        1, 0, 0, page_count_known=True,
    )


class CountingClient:
    def __init__(self, raw: bytes):
        self.raw = raw
        self.page_calls = 0
        self.image_calls = 0

    def get_artwork_pages(self, wid):
        self.page_calls += 1
        return [f"https://i.pximg.net/img-master/img/{wid}_p0_master1200.jpg"]

    def get_image_bytes(self, url):
        self.image_calls += 1
        return self.raw


def test_remote_view_shares_cache_across_pins_for_same_client_alive_and_after_close():
    raw = _jpeg()
    client = CountingClient(raw)
    cache = SharedImageCache(max_bytes=8 * 1024 * 1024)
    pin1 = RemoteBookmarkImages(client, (_record("800001"),))
    pin2 = RemoteBookmarkImages(client, (_record("800001"),))
    pin3 = RemoteBookmarkImages(client, (_record("800001"),))
    try:
        pin1.configure_cache(cache)
        pin2.configure_cache(cache)
        pin3.configure_cache(cache)

        b1 = pin1.get("800001", 0, "view")
        assert client.page_calls == 1 and client.image_calls == 1

        # ピン1が生存中でもピン2は再通信せずメモリヒット
        assert pin2.peek_with_variant("800001", 0, "view") is None
        b2 = pin2.get("800001", 0, "view")
        assert b2.data == b1.data
        assert client.page_calls == 1 and client.image_calls == 1

        # ピン1・ピン2を閉じた後のピン3でも再通信せずメモリヒット
        pin1.close()
        pin2.close()
        b3 = pin3.get("800001", 0, "view")
        assert b3.data == b1.data
        assert client.page_calls == 1 and client.image_calls == 1

        # clear() すれば確実に消去される
        cache.clear()
        pin4 = RemoteBookmarkImages(client, (_record("800001"),))
        pin4.configure_cache(cache)
        pin4.get("800001", 0, "view")
        assert client.page_calls == 2 and client.image_calls == 2
        pin4.close()
    finally:
        pin3.close()
        cache.close()


def test_remote_cross_pin_cache_is_isolated_across_different_clients():
    raw_a = _jpeg((200, 10, 10))
    raw_b = _jpeg((10, 10, 200))
    client_a = CountingClient(raw_a)
    client_b = CountingClient(raw_b)
    cache = SharedImageCache(max_bytes=8 * 1024 * 1024)
    pin_a = RemoteBookmarkImages(client_a, (_record("800001"),))
    pin_b = RemoteBookmarkImages(client_b, (_record("800001"),))
    try:
        pin_a.configure_cache(cache)
        pin_b.configure_cache(cache)
        ba = pin_a.get("800001", 0, "view")
        bb = pin_b.get("800001", 0, "view")
        assert ba.data == raw_a
        assert bb.data == raw_b
        assert client_a.image_calls == 1
        assert client_b.image_calls == 1
    finally:
        pin_a.close()
        pin_b.close()
        cache.close()


@pytest.mark.asyncio
async def test_viewer_preload_url_can_only_read_verified_pages():
    from fastapi import FastAPI
    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
    from pixivvault_nicegui.media_routes import register_media_routes
    from pixivvault_nicegui.ui.viewer_controller import ViewerController

    class TwoPages(CountingClient):
        def get_artwork_pages(self, wid):
            return super().get_artwork_pages(wid) + [f'https://i.pximg.net/img-master/img/{wid}_p1_master1200.jpg']

    reader = TwoPages(_jpeg())
    record = replace(_record(), page_count=2)
    cache = SharedImageCache(max_bytes=8 * 1024 * 1024)
    registry = LibraryImageRegistry(SimpleNamespace(close=lambda: None, configure_cache=lambda _: None),
                                    shared_cache=cache)
    pin = registry.acquire_catalog(RemoteBookmarkImages(reader, (record,)))
    app = FastAPI()
    register_media_routes(app, registry)
    sources = []
    ctl = SimpleNamespace(
        _viewer_state=SimpleNamespace(closed=False, viewer_open=True, selected_artwork=record.as_artwork(),
                                      selected_page=0),
        _viewer_active=True, _quality='view', _request_serial=1, _decoded_generation=None,
        _image_provider=pin, services=SimpleNamespace(images=pin),
        viewer=SimpleNamespace(client=SimpleNamespace(has_socket_connection=True)),
        viewer_image=SimpleNamespace(set_preload_source=sources.append),
    )
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://offline.invalid') as web:
            page = pin.url(record.work_id, 1, 'view')
            ViewerController._prefetch_next_view_page(ctl, before_decode=True)
            assert sources == []
            assert (await web.get(page + '&verified_view=1')).status_code == 404
            assert (reader.page_calls, reader.image_calls) == (0, 0)

            assert (await web.get(pin.url(record.work_id, 0, 'view'))).status_code == 200
            ViewerController._prefetch_next_view_page(ctl, before_decode=True)
            assert sources == [page + '&verified_view=1']
            assert (await web.get(sources[0])).content == reader.raw
            assert (await web.get(page)).content == reader.raw
            assert (reader.page_calls, reader.image_calls) == (1, 2)

            cache.clear()
            assert (await web.get(sources[0])).status_code == 404
            assert (reader.page_calls, reader.image_calls) == (1, 2)
    finally:
        pin.close()
        registry.close()
        cache.close()
