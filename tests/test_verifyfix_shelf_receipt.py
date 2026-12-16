from types import SimpleNamespace
from zipfile import ZipFile

import pytest


def _replace_zip(root):
    from test_local_media_adapter import png

    with ZipFile(root / 'Archive(92).zip', 'w') as archive:
        archive.writestr('Art(101)/101_p0.png', png('white'))
        archive.writestr('Art(101)/101_p1.png', png('black'))


@pytest.mark.asyncio
@pytest.mark.parametrize('page,quality', [(0, 'view'), (1, 'view'), (1, 'original')])
async def test_shelf_decode_records_the_requested_zip(tmp_path, page, quality):
    from nicegui import Client, ui
    from pixivvault_nicegui.author_shelf import ShelfReadingPosition
    from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView
    from test_author_shelf_rollout_20261201 import _fixture_shelf

    services, catalog, cache = _fixture_shelf(tmp_path)
    client = Client(ui.page('/_shelf_pending_zip_decode'))
    try:
        with client:
            hub = AuthorBrowseView(services, None)
            try:
                hub.show_saved('92', 'Archive')
                shelf = hub.saved_gallery
                shelf.open('101', page)
                if quality == 'original':
                    shelf._quality = quality
                    shelf.request_image()
                original = ShelfReadingPosition(*shelf.local_pin.shelf_source_page('101', page))
                served = catalog.get('101', page, quality).data
                portable = shelf.local_pin.shelf_reading_page('101', page,
                    expected=(original.source_page, original.identity))
                expected_position = ShelfReadingPosition(*(portable or
                    (original.source_page, original.identity)))
                _replace_zip(tmp_path)
                assert original.identity != shelf.local_pin.shelf_source_page('101', page)[1]
                assert served != catalog.get_fresh('101', page, quality).data
                shelf._image_loaded(SimpleNamespace(args=shelf._image_url))
                assert services.preferences.author_reading_position('92', '101') == expected_position
                shelf.close_viewer()
                await shelf.resume('101', shelf.state, shelf.local_pin)
                assert shelf.state.selected_page == 0
            finally:
                hub.close()
                if hub.saved_gallery._lookahead is not None:
                    await hub.saved_gallery._lookahead
    finally:
        client.delete()
        services.images.close()
        services.preferences.close()
        cache.close()


@pytest.mark.asyncio
async def test_shelf_replacement_rejects_old_preload_and_stale_cache(tmp_path):
    import httpx
    from fastapi import FastAPI
    from nicegui import Client, ui
    from pixivvault_nicegui.media_routes import register_media_routes
    from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView
    from test_author_shelf_rollout_20261201 import _fixture_shelf

    services, catalog, cache = _fixture_shelf(tmp_path)
    app = FastAPI()
    register_media_routes(app, services.images)
    client = Client(ui.page('/_shelf_replaced_cached_zip'))
    try:
        with client:
            hub = AuthorBrowseView(services, None)
            try:
                hub.show_saved('92', 'Archive')
                shelf = hub.saved_gallery
                pin = shelf.local_pin
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                             base_url='http://127.0.0.1') as media:
                    assert pin.warm_shelf_page('101', 1, lambda: True)
                    old_preload = shelf._shelf_preload_url(pin, '101', 1)
                    previous = await media.get(old_preload)
                    assert previous.status_code == 200

                    _replace_zip(tmp_path)
                    shelf.open('101', 1)
                    current = await media.get(shelf._image_url)
                    assert current.status_code == 200
                    assert current.content != previous.content
                    assert current.content == catalog.get_fresh('101', 1).data
                    assert (await media.get(old_preload)).status_code == 404
            finally:
                hub.close()
    finally:
        client.delete()
        services.images.close()
        services.preferences.close()
        cache.close()
