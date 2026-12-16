from types import SimpleNamespace

import pytest
from nicegui import Client, ui

from pixivvault_nicegui import image_original
from pixivvault_nicegui.local_media_adapter import ReadonlyLocalMediaCatalog
from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView
from test_author_shelf_rollout_20261201 import _fixture_shelf


@pytest.mark.asyncio
@pytest.mark.parametrize('composite', [False, True])
async def test_cold_resume_hashes_confirmed_png_before_request_and_decodes_only_for_display(tmp_path, monkeypatch, composite):
    svc, _, cache = _fixture_shelf(tmp_path, third_page=True)
    client = Client(ui.page('/_cold_resume_decode_order'))
    try:
        with client:
            hub = AuthorBrowseView(svc, None)
            try:
                hub.show_saved('92', 'Archive')
                shelf = hub.saved_gallery
                shelf.open('101', 2)
                displayed = shelf.local_pin.get('101', 2).data
                shelf._image_loaded(SimpleNamespace(args=shelf._image_url))
                assert shelf.positions['101'].identity.startswith('content-v1:')
                hub.hide()
                fresh = ReadonlyLocalMediaCatalog(tmp_path, svc.library_snapshot())
                if composite:
                    from pixivvault_nicegui.composite_library import compose_library, CompositeLocalCatalog
                    from pixivvault_nicegui.library_models import LibrarySnapshot
                    snapshot = svc.library_snapshot()
                    composition = compose_library(snapshot, LibrarySnapshot(()),
                        tuple(w.artwork for w in snapshot.works), (),
                        managed_source_pages={}, managed_original_page_counts={})
                    fresh = CompositeLocalCatalog(composition, legacy_catalog=fresh, managed_catalog=None)
                svc.images.publish(fresh, None)
                hub.show_saved('92', 'Archive')
                shelf = hub.saved_gallery
                decoded = []
                verify = image_original.verified_view_blob
                def counted(*args, **kwargs):
                    decoded.append(True)
                    return verify(*args, **kwargs)
                monkeypatch.setattr(image_original, 'verified_view_blob', counted)
                bytes_before = cache.stats()['bytes']
                await shelf.resume('101', shelf.state, shelf.local_pin)
                assert shelf.state.selected_page == 2
                assert not decoded, 'cold matching must finish without decoding the PNG'
                assert cache.stats()['bytes'] == bytes_before
                assert shelf.local_pin.get('101', 2).data == displayed
                assert decoded == [True]
                assert cache.stats()['bytes'] <= cache.stats()['limit']
            finally:
                hub.close()
    finally:
        client.delete()
        svc.images.close()
        svc.preferences.close()
        cache.close()

@pytest.mark.asyncio
async def test_changed_archive_during_content_hash_falls_back_to_first_page(tmp_path, monkeypatch):
    from zipfile import ZipFile
    from test_local_media_adapter import png
    svc, _, cache = _fixture_shelf(tmp_path, third_page=True)
    client = Client(ui.page('/_resume_hash_race'))
    try:
        with client:
            hub = AuthorBrowseView(svc, None)
            try:
                hub.show_saved('92', 'Archive')
                shelf = hub.saved_gallery
                shelf.open('101', 2)
                shelf.local_pin.get('101', 2)
                shelf._image_loaded(SimpleNamespace(args=shelf._image_url))
                hub.hide()
                fresh = ReadonlyLocalMediaCatalog(tmp_path, svc.library_snapshot())
                original = fresh.reading_content_etag
                def replace_after_hash(*args):
                    digest = original(*args)
                    with ZipFile(tmp_path / 'Archive(92).zip', 'w') as z:
                        for page in range(3):
                            z.writestr(f'Art(101)/101_p{page}.png', png('yellow'))
                    return digest
                monkeypatch.setattr(fresh, 'reading_content_etag', replace_after_hash)
                svc.images.publish(fresh, None)
                hub.show_saved('92', 'Archive')
                await shelf.resume('101', shelf.state, shelf.local_pin)
                assert shelf.state.selected_page == 0
                assert '最初のページ' in hub.status.text
            finally:
                hub.close()
    finally:
        client.delete()
        svc.images.close()
        svc.preferences.close()
        cache.close()


@pytest.mark.asyncio
async def test_bmp_resume_keeps_converted_content_verification(tmp_path, monkeypatch):
    from io import BytesIO
    from zipfile import ZipFile
    from PIL import Image
    svc, _, cache = _fixture_shelf(tmp_path, third_page=True)
    pixels = BytesIO()
    Image.new('RGB', (32, 32), 'green').save(pixels, format='BMP')
    with ZipFile(tmp_path / 'Archive(92).zip', 'w') as z:
        for page in range(3):
            z.writestr(f'Art(101)/101_p{page}.png', pixels.getvalue())
    client = Client(ui.page('/_bmp_resume_compatibility'))
    try:
        with client:
            hub = AuthorBrowseView(svc, None)
            try:
                hub.show_saved('92', 'Archive')
                shelf = hub.saved_gallery
                shelf.open('101', 2)
                shown = shelf.local_pin.get('101', 2).data
                assert shown.startswith(b'\x89PNG')
                shelf._image_loaded(SimpleNamespace(args=shelf._image_url))
                hub.hide()
                fresh = ReadonlyLocalMediaCatalog(tmp_path, svc.library_snapshot())
                svc.images.publish(fresh, None)
                hub.show_saved('92', 'Archive')
                from hashlib import sha256
                assert fresh.reading_content_etag('101', 2) == '"' + sha256(shown).hexdigest() + '"'
                await shelf.resume('101', shelf.state, shelf.local_pin)
                assert shelf.state.selected_page == 2
                assert shelf.local_pin.get('101', 2).data == shown
            finally:
                hub.close()
    finally:
        client.delete()
        svc.images.close()
        svc.preferences.close()
        cache.close()
