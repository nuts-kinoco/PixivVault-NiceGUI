import asyncio
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.author_shelf import ShelfReadingPosition
from pixivvault_nicegui.library_models import LibrarySnapshot
from pixivvault_nicegui.local_media_adapter import ReadonlyLocalMediaCatalog
from pixivvault_nicegui.preferences import PreferencesStore
from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView
from test_author_shelf_rollout_20261201 import _fixture_shelf
from test_local_media_adapter import png


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['rescan', 'copy', 'changed', 'missing', 'missing_page', 'repacked', 'legacy_copy', 'legacy_same'])
async def test_restart_and_rescan_resume_the_confirmed_zip_page(tmp_path, monkeypatch, change):
    original_root = tmp_path / 'original'
    original_root.mkdir()
    svc, _, cache = _fixture_shelf(original_root, third_page=True)
    snapshot = svc.library_snapshot()
    snapshot = LibrarySnapshot(tuple(
        replace(w, artwork=replace(w.artwork, page_count=24)) if w.work_id == '101' else w
        for w in snapshot.works))
    svc.library_snapshot = lambda: snapshot
    archive = original_root / 'Archive(92).zip'
    with ZipFile(archive, 'w') as z:
        for page in range(24):
            z.writestr(f'Art(101)/101_p{page}.png', png('blue' if page == 2 else 'red'))
    original_bytes = archive.read_bytes()
    svc.images.publish(ReadonlyLocalMediaCatalog(original_root, snapshot), None)
    client = Client(ui.page('/_zip_reading_identity'))
    prefs_path = svc.preferences.path
    try:
        with client:
            hub = AuthorBrowseView(svc, None)
            hub.show_saved('92', 'Archive')
            shelf = hub.saved_gallery
            shelf.open('101', 2)
            displayed = shelf.local_pin.get('101', 2, 'view')
            shelf._image_loaded(SimpleNamespace(args=shelf._image_url))
            assert shelf.positions['101'].source_page == 2
            if change.startswith('legacy'):
                svc.preferences.save_author_reading_position('92', '101',
                    ShelfReadingPosition(*shelf._request_media_receipt[3]))
            hub.close()
        await asyncio.to_thread(svc.preferences.close)
        svc.preferences = PreferencesStore(prefs_path)
        saved = svc.preferences.author_reading_position('92', '101')
        root = original_root
        if change not in ('rescan', 'legacy_same'):
            root = tmp_path / 'relocated'
            root.mkdir()
            if change != 'missing':
                (root / archive.name).write_bytes(original_bytes)
            if change in ('changed', 'missing_page', 'repacked'):
                with ZipFile(root / archive.name, 'w', compression=8) as z:
                    for page in range(24):
                        if change == 'missing_page' and page == 2:
                            continue
                        color = 'green' if change == 'changed' else ('blue' if page == 2 else 'red')
                        z.writestr(f'Art(101)/101_p{page}.png', png(color))
            if change in ('copy', 'legacy_copy'):
                assert (root / archive.name).read_bytes() == original_bytes
        # This is the same publication used by a normal library rescan/source change.
        rescanned = ReadonlyLocalMediaCatalog(root, snapshot)
        fresh_reads = []
        original_fresh = rescanned.get_fresh
        def observed_fresh(wid, page, variant):
            fresh_reads.append((wid, page, variant))
            return original_fresh(wid, page, variant)
        monkeypatch.setattr(rescanned, 'get_fresh', observed_fresh)
        svc.images.publish(rescanned, None)
        with client:
            restarted = AuthorBrowseView(svc, None)
            try:
                restarted.show_saved('92', 'Archive')
                shelf = restarted.saved_gallery
                await shelf.resume('101', shelf.state, shelf.local_pin)
                expected = 2 if change in ('rescan', 'copy', 'repacked', 'legacy_same') else 0
                assert shelf.state.selected_page == expected
                assert svc.preferences.author_reading_position('92', '101') == saved
                assert all(item == ('101', 2, 'view') for item in fresh_reads)
                assert len(fresh_reads) <= 1
                if expected == 2:
                    assert shelf.local_pin.get('101', 2, 'view').data == displayed.data
                else:
                    assert '最初のページ' in restarted.status.text
                assert archive.read_bytes() == original_bytes
                assert cache.stats()['bytes'] <= cache.stats()['limit']
                print(change, 'page', shelf.state.selected_page + 1, '/24',
                      'original ZIP', sha256(original_bytes).hexdigest())
            finally:
                restarted.close()
    finally:
        client.delete()
        svc.images.close()
        svc.preferences.close()
        cache.close()

def test_reading_identity_uses_confirmed_cached_bytes_without_io(tmp_path, monkeypatch):
    svc, catalog, cache = _fixture_shelf(tmp_path, third_page=True)
    with ZipFile(tmp_path / 'Archive(92).zip', 'w') as archive:
        for page in range(3):
            archive.writestr(f'Art(101)/101_p{page}.png', png('red'))
    pin = svc.images.acquire()
    try:
        pin.get('101', 0, 'view')
        media = pin.shelf_source_page('101', 0)
        stats = cache.stats()
        def unexpected(*args, **kwargs):
            pytest.fail('recording confirmed progress must not read or decode again')
        with monkeypatch.context() as guard:
            guard.setattr(catalog, 'image_token', unexpected)
            guard.setattr(catalog, 'get_fresh', unexpected)
            guard.setattr(catalog, 'get', unexpected)
            identity = pin.shelf_reading_page('101', 0, expected=media)
            assert identity[0] == 0 and identity[1].startswith('content-v1:')
            assert pin.shelf_reading_page('101', 0, expected=(0, 'obsolete-media')) is None
        assert cache.stats()['bytes'] == stats['bytes']
        # Page 0 and page 1 have different source indices. Matching bytes are
        # still tied to the exact original page.
        portable = pin.shelf_reading_page('101', 0, load=True)
        assert portable == identity
        assert pin.get('101', 0, 'view').data == pin.get('101', 1, 'view').data
        assert pin.shelf_reading_page('101', 1, load=True) != portable
        svc.images.publish(ReadonlyLocalMediaCatalog(tmp_path, svc.library_snapshot()), None)
        assert pin.shelf_reading_page('101', 0, expected=media) is None
    finally:
        pin.close()
        svc.images.close()
        svc.preferences.close()
        cache.close()
