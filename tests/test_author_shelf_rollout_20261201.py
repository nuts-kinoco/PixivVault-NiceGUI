from pixivvault_nicegui.author_shelf import (
    ShelfReadingPosition, shelf_neighbors, shelf_position_key, resolve_shelf_page,
)
from pixivvault_nicegui.preferences import PreferencesStore


def test_restart_recovers_the_same_source_page_not_the_same_index(tmp_path):
    path = tmp_path / 'preferences.sqlite3'
    p = PreferencesStore(path)
    position = ShelfReadingPosition(2, 'stable-content')
    p.save_author_reading_position('9', '12', position)
    p.close()
    p = PreferencesStore(path)
    try:
        remembered = p.author_reading_position('9', '12')
        assert remembered == position
        assert p.author_reading_position('10', '12') is None
        assert resolve_shelf_page(remembered, [3, 2], lambda i: ['other', 'stable-content'][i]) == 1
        assert resolve_shelf_page(remembered, [2, 3], lambda i: 'rewritten') is None
        assert resolve_shelf_page(remembered, [3], lambda i: 'stable-content') is None
    finally:
        p.close()


def test_shelf_neighbor_priority_is_bounded_and_does_not_repeat_displayed_page():
    order = ('12', '13')
    assert shelf_neighbors('12', 1, {'12': 3, '13': 2}, order) == (('12', 2), ('12', 0), ('13', 0))
    assert shelf_neighbors('12', 2, {'12': 3, '13': 2}, order) == (('13', 0), ('12', 1))
    assert shelf_neighbors('unknown', 0, {}, order) == ()
    assert shelf_position_key('9', '12') != shelf_position_key('91', '2')



def _fixture_shelf(tmp_path, *, third_page=False):
    from zipfile import ZipFile
    from types import SimpleNamespace
    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
    from pixivvault_nicegui.library_models import LibrarySnapshot, LibraryWork
    from pixivvault_nicegui.local_media_adapter import ReadonlyLocalMediaCatalog
    from pixivvault_nicegui.media import DemoImageCatalog
    from pixivvault_nicegui.models import Artwork
    from pixivvault_nicegui.shared_image_cache import SharedImageCache
    from test_local_media_adapter import png

    folder = tmp_path / 'Shelf(91)'
    folder.mkdir()
    (folder / 'Art(102)_1.png').write_bytes(png('green'))
    with ZipFile(tmp_path / 'Archive(92).zip', 'w') as archive:
        archive.writestr('Art(101)/101_p0.png', png('red'))
        archive.writestr('Art(101)/101_p1.png', png('blue'))
        if third_page:
            archive.writestr('Art(101)/101_p2.png', png('yellow'))
    snapshot = LibrarySnapshot((
        LibraryWork(Artwork('101', 'ZIP', 'Archive', author_id='92', page_count=2 + third_page), '92'),
        LibraryWork(Artwork('102', 'Folder', 'Shelf', author_id='91'), '91'),
    ))
    prefs = PreferencesStore(tmp_path / 'shelf.sqlite3')
    cache = SharedImageCache(max_bytes=4096)
    catalog = ReadonlyLocalMediaCatalog(tmp_path, snapshot)
    registry = LibraryImageRegistry(DemoImageCatalog(()), shared_cache=cache)
    registry.publish(catalog, None)
    svc = SimpleNamespace(artworks=(), images=registry, managed_downloads=None,
                          live_client=None, library_snapshot=lambda: snapshot,
                          preferences=prefs)
    return svc, catalog, cache


def test_saved_cache_warm_real_archive_is_offline_and_does_not_evict(tmp_path):
    from pathlib import Path
    svc, catalog, cache = _fixture_shelf(tmp_path)
    pin = svc.images.acquire()
    path = tmp_path / 'Archive(92).zip'
    before = path.read_bytes()
    try:
        assert catalog.peek('101', 1, 'view') is None
        assert pin.warm_shelf_page('101', 1, lambda: True)
        warmed = catalog.peek('101', 1, 'view')
        assert warmed is not None
        assert pin.get('101', 1).etag == warmed.etag
        assert not pin.warm_shelf_page('101', 0, lambda: False)
        assert catalog.peek('101', 0, 'view') is None
        cache.configure(len(warmed.data))
        assert not pin.warm_shelf_page('101', 0, lambda: True)
        assert cache.stats()['bytes'] <= cache.stats()['limit']
        assert catalog.peek('101', 1, 'view') is not None
        assert Path(path).read_bytes() == before
    finally:
        pin.close()
        svc.images.close()
        svc.preferences.close()
        cache.close()


import pytest


@pytest.mark.asyncio
async def test_sqlite_progress_write_does_not_block_the_next_page_and_drains_on_shutdown(tmp_path):
    import asyncio
    from threading import Event, get_ident
    from types import SimpleNamespace
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView

    svc, catalog, cache = _fixture_shelf(tmp_path)
    prefs = svc.preferences
    entered, release = Event(), Event()
    ui_thread = get_ident()

    class WriteProbe:
        def __init__(self, connection):
            self.connection = connection

        def __getattr__(self, name):
            return getattr(self.connection, name)

        def execute(self, sql, *args):
            if sql.startswith(('BEGIN IMMEDIATE', 'INSERT INTO author_reading_positions')):
                assert get_ident() != ui_thread
                entered.set()
                assert release.wait(5)
            return self.connection.execute(sql, *args)

    prefs._conn = WriteProbe(prefs._conn)
    client = Client(ui.page('/_author_shelf_async_position'))
    try:
        with client:
            hub = AuthorBrowseView(svc, None)
            hub.show_saved('92', 'Archive')
            shelf = hub.saved_gallery
            shelf.open('101', 0)
            assert catalog.get('101', 0).data
            shelf._image_loaded(SimpleNamespace(args=shelf._image_url))
            assert await asyncio.to_thread(entered.wait, 5)
            shelf.move_page(1)
            assert catalog.get('101', 1).data
            shelf._image_loaded(SimpleNamespace(args=shelf._image_url))
            assert shelf.positions['101'].source_page == 1
            hub.close()
        release.set()
        await asyncio.to_thread(prefs.close)
        restored = PreferencesStore(prefs.path)
        try:
            assert restored.author_reading_position('92', '101').source_page == 1
        finally:
            restored.close()
    finally:
        release.set()
        client.delete()
        svc.images.close()
        await asyncio.to_thread(prefs.close)
        cache.close()


@pytest.mark.asyncio
async def test_confirmed_zip_page_is_saved_when_the_shelf_closes_immediately(tmp_path):
    from types import SimpleNamespace
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView

    svc, catalog, cache = _fixture_shelf(tmp_path)
    client = Client(ui.page('/_author_shelf_immediate_close'))
    try:
        with client:
            hub = AuthorBrowseView(svc, None)
            hub.show_saved('92', 'Archive')
            shelf = hub.saved_gallery
            shelf.open('101', 1)
            assert catalog.get('101', 1).data
            shelf._image_loaded(SimpleNamespace(args=shelf._image_url))
            hub.hide()
            if shelf._lookahead is not None:
                await shelf._lookahead
            assert shelf.local_pin is None
            assert catalog.peek('101', 0, 'view') is None
            pref_path = svc.preferences.path
            svc.preferences.close()
            svc.preferences = PreferencesStore(pref_path)
            hub.show_saved('92', 'Archive')
            await shelf.resume('101', shelf.state, shelf.local_pin)
            assert shelf.state.selected_page == 1
            hub.close()
    finally:
        client.delete()
        svc.images.close()
        svc.preferences.close()
        cache.close()


@pytest.mark.asyncio
async def test_author_overlay_reopens_offline_zip_at_recorded_page(tmp_path):
    from types import SimpleNamespace
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView

    svc, catalog, cache = _fixture_shelf(tmp_path)
    client = Client(ui.page('/_author_shelf_rollout'))
    try:
        with client:
            hub = AuthorBrowseView(svc, None)
            hub.show_saved('92', 'Archive')
            saved = hub.saved_gallery
            assert hub.saved_tab.props['aria-pressed'] == 'true'
            assert tuple(saved.cards) == ('101',)
            assert saved._viewer_active
            await hub._show_public_tab()
            assert 'オフライン' in hub.status.text and saved._viewer_active
            saved.open('101', 1)
            assert saved._viewer_state.selected_page == 1
            assert catalog.get('101', 1).data
            saved._image_loaded(SimpleNamespace(args=saved._image_url))
            if saved._lookahead is not None:
                await saved._lookahead
            assert svc.preferences.author_reading_position('92', '101').source_page == 1
            hub.hide()
            assert saved.local_pin is None
            pref_path = svc.preferences.path
            svc.preferences.close()
            svc.preferences = PreferencesStore(pref_path)
            hub.show_saved('92', 'Archive')
            await saved.resume('101', saved.state, saved.local_pin)
            assert saved._viewer_state.selected_page == 1
            from zipfile import ZipFile
            from test_local_media_adapter import png
            from pixivvault_nicegui.local_media_adapter import ReadonlyLocalMediaCatalog
            replacement = tmp_path / 'replacement.zip'
            with ZipFile(replacement, 'w') as archive:
                archive.writestr('Art(101)/101_p0.png', png('yellow'))
                archive.writestr('Art(101)/101_p1.png', png('green'))
            replacement.replace(tmp_path / 'Archive(92).zip')
            svc.images.publish(ReadonlyLocalMediaCatalog(tmp_path, svc.library_snapshot()), None)
            hub.show_saved('92', 'Archive')
            await saved.resume('101', saved.state, saved.local_pin)
            assert saved._viewer_state.selected_page == 0
            assert '最初のページ' in hub.status.text
            hub.show_saved('91', 'Shelf')
            assert tuple(saved.cards) == ('102',)
            assert '101' not in saved.positions
            hub.close()
    finally:
        client.delete()
        svc.images.close()
        svc.preferences.close()
        cache.close()


def test_shelf_pin_refuses_speculation_after_library_publish(tmp_path):
    from pixivvault_nicegui.local_media_adapter import ReadonlyLocalMediaCatalog
    svc, catalog, cache = _fixture_shelf(tmp_path)
    old = svc.images.acquire()
    active = ReadonlyLocalMediaCatalog(tmp_path, svc.library_snapshot())
    try:
        assert old.shelf_is_current()
        svc.images.publish(active, None)
        assert not old.shelf_is_current()
        assert old.shelf_source_page('101', 0) is None
        assert not old.warm_shelf_page('101', 1, lambda: True)
        assert catalog.peek('101', 1, 'view') is None
    finally:
        old.close()
        svc.images.close()
        svc.preferences.close()
        cache.close()


@pytest.mark.asyncio
async def test_library_author_card_opens_the_same_shelf_offline(tmp_path):
    from nicegui import Client, ui
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ui.library_view import LibraryView

    fixture, catalog, cache = _fixture_shelf(tmp_path)
    services = ApplicationServices(0)
    services.library = fixture.library_snapshot()
    services.images.publish(catalog, None)
    client = Client(ui.page('/_offline_library_author_card'))
    try:
        with client:
            library = LibraryView(services)
            author = library.author_cards['92']
            assert next(item for item in author['menu'] if item['key'] == 'author')['enabled']
            await library._author_grid_event({
                'work_id': '92', 'action': 'author', 'epoch': library.author_grid.render_epoch,
            })
            assert library.state.selected_author_id == '92'
            assert {page.work.work_id for page in library.state._pages} == {'101'}
            library.close()
    finally:
        client.delete()
        services.close()
        fixture.preferences.close()
        fixture.images.close()
        cache.close()


@pytest.mark.asyncio
async def test_unified_author_hub_reads_public_only_on_explicit_tab(tmp_path):
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView
    from test_p3_viewer_author import Images, Reader

    svc, catalog, cache = _fixture_shelf(tmp_path)
    reader = svc.live_client = Reader()
    svc.acquire_ranking_images = lambda records: Images()
    client = Client(ui.page('/_author_shelf_public_tab'))
    try:
        with client:
            hub = AuthorBrowseView(svc, reader)
            hub.show_saved('92', 'Archive')
            saved_pin = hub.saved_gallery.local_pin
            assert reader.authors == reader.details == []
            await hub._show_public_tab()
            assert hub.author_id == '92'
            assert hub.public_tab.props['aria-pressed'] == 'true'
            assert reader.authors == [('92', 'interactive')]
            assert saved_pin.closed and hub.gallery._viewer_active
            hub._show_saved_tab()
            assert hub.saved_tab.props['aria-pressed'] == 'true'
            assert not hub.gallery._viewer_active
            assert reader.authors == [('92', 'interactive')]
            hub.close()
    finally:
        client.delete()
        svc.images.close()
        svc.preferences.close()
        cache.close()


def test_shelf_probe_does_not_promote_speculation_above_displayed_page(tmp_path):
    svc, catalog, cache = _fixture_shelf(tmp_path)
    pin = svc.images.acquire()
    try:
        displayed = catalog.get_fresh('101', 0)
        speculative = catalog.get_fresh('101', 1)
        next_view = catalog.get_fresh('102', 0)
        cache.configure(len(displayed.data) + max(len(speculative.data), len(next_view.data)))
        assert pin.get('101', 0).etag == displayed.etag
        assert pin.warm_shelf_page('101', 1, lambda: True)
        key = ('101', 1, 'view')
        assert catalog._shared_cache.peek_memory(key).etag == speculative.etag
        assert pin.warm_shelf_page('101', 1, lambda: True)
        assert pin.get('102', 0).etag == next_view.etag
        assert catalog._shared_cache.peek_memory(('101', 0, 'view')) is not None
        assert catalog._shared_cache.peek_memory(key) is None
        assert cache.stats()['bytes'] <= cache.stats()['limit']
    finally:
        pin.close()
        svc.images.close()
        svc.preferences.close()
        cache.close()


@pytest.mark.asyncio
async def test_shelf_next_page_only_reaches_existing_renderer_slot_after_cache_admission(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView

    svc, catalog, cache = _fixture_shelf(tmp_path, third_page=True)
    client = Client(ui.page('/_author_shelf_cache_only'))
    try:
        with client:
            hub = AuthorBrowseView(svc, None)
            hub.show_saved('92', 'Archive')
            shelf = hub.saved_gallery
            first = catalog.get('101', 0, 'view')
            cache.configure(len(first.data))
            monkeypatch.setattr(type(shelf.viewer.client), 'has_socket_connection', property(lambda _: True))
            shelf.open('101', 0)
            shelf._image_loaded(SimpleNamespace(args=shelf._image_url))
            await shelf._lookahead
            assert shelf.viewer_image.props['preload_src'] == ''
            assert catalog.peek('101', 0, 'view', promote=False) is first
            assert catalog.peek('101', 1, 'view', promote=False) is None

            cache.configure(4096)
            shelf.close_viewer()
            shelf.open('101', 0)
            shelf._image_loaded(SimpleNamespace(args=shelf._image_url))
            await shelf._lookahead
            assert shelf.viewer_image.props['preload_src'].endswith('&verified_view=1')
            token = shelf.local_pin.token
            warmed = catalog.peek('101', 1, 'view', promote=False)
            assert svc.images.get_versioned(token, '101', 1, 'view', verified_view=True) is warmed
            shelf.move_page(1)
            shelf._image_loaded(SimpleNamespace(args=shelf._image_url))
            await shelf._lookahead
            assert '/101/2/view.png' in shelf.viewer_image.props['preload_src']
            assert '/101/0/view.png' in shelf.viewer_image.props['alternate_preload_src']
            assert shelf.viewer_image.props['alternate_preload_step'] == -1
            shelf.move_page(-1)
            assert shelf.viewer_image.props['use_preload'] is True
            assert shelf.viewer_image.props['alternate_preload_src'] == ''
            # Page one is already cached. Offer it with the foreground request
            # instead of waiting for a browser paint and a second socket update.
            assert '/101/1/view.png' in shelf.viewer_image.props['preload_src']
            shelf._image_loaded(SimpleNamespace(args=shelf._image_url))
            await shelf._lookahead
            shelf.close_viewer()
            shelf.open('101', 0)
            shelf._image_loaded(SimpleNamespace(args=shelf._image_url))
            await shelf._lookahead
            shelf.move_page(1)
            # On revisiting the point where the reader turned back, use the same
            # slot for that page. The forward control can still choose page two.
            assert '/101/0/view.png' in shelf.viewer_image.props['preload_src']
            assert '/101/2/view.png' in shelf.viewer_image.props['alternate_preload_src']
            assert shelf.viewer_image.props['alternate_preload_step'] == 1
            shelf._image_loaded(SimpleNamespace(args=shelf._image_url))
            await shelf._lookahead
            assert '/101/0/view.png' in shelf.viewer_image.props['preload_src']
            shelf.move_page(-1)
            shelf._image_loaded(SimpleNamespace(args=shelf._image_url))
            await shelf._lookahead
            shelf.move_page(1)
            # From here the reader has continued navigating without reopening.
            assert '/101/2/view.png' in shelf.viewer_image.props['preload_src']
            shelf._image_loaded(SimpleNamespace(args=shelf._image_url))
            await shelf._lookahead
            shelf.move_page(1)
            shelf.close_viewer()
            shelf.open('101', 0)
            shelf.move_page(1)
            assert '/101/2/view.png' in shelf.viewer_image.props['preload_src']
            cache.clear()
            with pytest.raises(ValueError):
                svc.images.get_versioned(token, '101', 1, 'view', verified_view=True)
            assert cache.stats()['entries'] == 0
            hub.close()
    finally:
        client.delete()
        svc.images.close()
        svc.preferences.close()
        cache.close()


@pytest.mark.parametrize('composite', [False, True])
def test_shelf_prefetch_uses_managed_cache_through_the_published_catalog(composite):
    from pixivvault_nicegui.composite_library import CompositeLocalCatalog, compose_library
    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
    from pixivvault_nicegui.library_models import LibrarySnapshot
    from pixivvault_nicegui.managed_download_catalog import build_managed_library
    from pixivvault_nicegui.media import DemoImageCatalog
    from pixivvault_nicegui.shared_image_cache import SharedImageCache
    from test_managed_download_catalog import FakeWriter
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState, VERIFIED

    writer = FakeWriter()
    writer._media_verification = MediaVerificationState()
    for relative, receipt, digest in writer.rows:
        writer._media_verification.mark('image', receipt['work_id'], VERIFIED,
                                        generation=(relative, digest))
    snapshot, catalog, _ = build_managed_library(writer)
    source = catalog
    if composite:
        composition = compose_library(LibrarySnapshot(()), snapshot, (), (),
            managed_source_pages=catalog.source_pages,
            managed_original_page_counts={work.work_id: work.page_count for work in snapshot.works})
        source = CompositeLocalCatalog(composition, managed_catalog=catalog)
    cache = SharedImageCache(max_bytes=4096)
    registry = LibraryImageRegistry(DemoImageCatalog(()), shared_cache=cache)
    registry.publish(source, None)
    pin = registry.acquire()
    try:
        assert pin.warm_shelf_page('1', 0, lambda: True)
        warmed = catalog.peek('1', 0, 'view', promote=False)
        assert warmed is not None
        assert registry.get_versioned(pin.token, '1', 0, 'view', verified_view=True) is warmed
        with pytest.raises(ValueError):
            registry.get_versioned(pin.token, '2', 0, 'view', verified_view=True)
        assert cache.stats()['entries'] == 1
    finally:
        pin.close()
        registry.close()
        cache.close()


@pytest.mark.asyncio
async def test_closing_viewer_rejects_inflight_warm_cache_write(tmp_path, monkeypatch):
    import asyncio
    from threading import Event
    from types import SimpleNamespace
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView

    svc, catalog, cache = _fixture_shelf(tmp_path)
    entered, release = Event(), Event()
    get = catalog.get

    def pause_next(work_id, page, variant):
        if (work_id, page, variant) == ('101', 1, 'view'):
            entered.set()
            assert release.wait(5)
        return get(work_id, page, variant)

    monkeypatch.setattr(catalog, 'get', pause_next)
    client = Client(ui.page('/_author_shelf_cancel_inflight'))
    try:
        with client:
            hub = AuthorBrowseView(svc, None)
            hub.show_saved('92', 'Archive')
            shelf = hub.saved_gallery
            shelf.open('101', 0)
            get('101', 0, 'view')
            shelf._image_loaded(SimpleNamespace(args=shelf._image_url))
            warm = shelf._lookahead
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                shelf.close_viewer()
            finally:
                release.set()
                await warm
            assert shelf._viewer_active and not shelf.state.viewer_open
            assert catalog.peek('101', 1, 'view', promote=False) is None
            assert shelf.viewer_image.props['preload_src'] == ''
            hub.close()
    finally:
        client.delete()
        svc.images.close()
        svc.preferences.close()
        cache.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('leave', ['saved', 'hide', 'close', 'other-author', 'retry'])
async def test_retiring_public_read_stops_its_next_batch(tmp_path, leave):
    import asyncio
    from threading import Event
    from nicegui import Client, ui
    from pixivvault_nicegui.request_policy import request_send_checkpoint
    from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView
    from test_p3_viewer_author import Images, Reader

    entered, release = Event(), Event()
    calls = []

    class BatchReader(Reader):
        def get_user_work_batches(self, author_id, on_batch, *, lane):
            request_send_checkpoint()
            calls.append((author_id, 'first'))
            if not entered.is_set():
                entered.set()
                assert release.wait(5)
            request_send_checkpoint()
            calls.append((author_id, 'next'))
            return self.get_user_works(author_id, lane=lane)

    svc, _, cache = _fixture_shelf(tmp_path)
    reader = svc.live_client = BatchReader()
    svc.acquire_ranking_images = lambda records: Images()
    client = Client(ui.page('/_author_shelf_cancel_public'))
    try:
        with client:
            hub = AuthorBrowseView(svc, reader)
            hub.show_saved('92', 'Archive')
            loading = asyncio.create_task(hub._show_public_tab())
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                if leave == 'saved':
                    hub._show_saved_tab()
                elif leave == 'hide':
                    hub.hide()
                elif leave == 'close':
                    hub.close()
                elif leave == 'other-author':
                    await hub.show('91', 'Other')
                else:
                    await hub.retry_load()
            finally:
                release.set()
                await loading
            expected = [('92', 'first')]
            if leave in ('other-author', 'retry'):
                current = '91' if leave == 'other-author' else '92'
                expected += [(current, 'first'), (current, 'next')]
                assert hub.gallery._viewer_active
                assert set(hub.cache) == {current}
            else:
                assert not hub.cache and not hub.gallery._viewer_active
            assert calls == expected
            if leave == 'saved':
                assert hub.saved_gallery._viewer_active
                await hub._show_public_tab()
                assert calls == expected + [('92', 'first'), ('92', 'next')]
                assert hub.gallery._viewer_active
            hub.close()
    finally:
        client.delete()
        svc.images.close()
        svc.preferences.close()
        cache.close()
