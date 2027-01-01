"""Queue publication through the real writer and headless NiceGUI views."""

import asyncio
from base64 import b64decode
from threading import Event, get_ident
from types import SimpleNamespace
from urllib.parse import urlsplit

from nicegui import Client, ui
import pytest
import pytest_asyncio

from pixivvault_nicegui import managed_download_catalog
from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.library_view import LibraryView
from pixivvault_nicegui.ui.managed_download_view import ManagedDownloadView
from pixivvault_nicegui.ui.unified_download_view import UnifiedDownloadView


# Fixed, valid one-pixel fixture. The source makes no network calls.
PNG = b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII=')


def record(wid):
    illustration_type = 1 if wid == '203' else 0
    return RemoteBookmark(wid, 'illustration', 'show', f'Synthetic sample {wid}', '91',
                          'Synthetic author', (), f'https://i.pximg.net/{wid}.png', '', 1, illustration_type, 0)


class Source:
    def __init__(self):
        self.hold = {}

    def verify_identity(self):
        return '12'

    def get_artwork_download_record(self, wid):
        return record(wid)

    def get_artwork_original_pages(self, wid):
        return (f'https://i.pximg.net/img-original/img/2026/10/01/12/00/00/{wid}_p0.png',)

    def get_image_bytes(self, url):
        wid = urlsplit(url).path.rsplit('/', 1)[-1].split('_')[0]
        if wid in self.hold:
            assert self.hold[wid].wait(10), 'test did not release source'
        return PNG

    def close(self):
        pass


@pytest_asyncio.fixture
async def managed(tmp_path):
    source = Source()
    services = ApplicationServices(live_client=source, pixiv_download_root=tmp_path / 'managed')
    client = Client(ui.page('/_managed_library_refresh'))
    with client:
        download = ManagedDownloadView(services)
        library = LibraryView(services, navigation_view='downloaded')
    try:
        yield services, source, client, download, library
    finally:
        for gate in source.hold.values():
            gate.set()
        client.delete()
        await asyncio.to_thread(services.close)


async def enqueue(download, wid):
    download.direct_input.set_value(wid)
    assert await download.lookup_work_id(), download.notice.text
    download.select(wid, True)
    assert await download.submit()


async def wait_for(predicate):
    async with asyncio.timeout(10):
        while not predicate():
            await asyncio.sleep(.01)


async def completed(services, revision):
    await wait_for(lambda: services.settled_managed_save_revision() == revision)
    assert sum(job.state == 'done' for job in services.static_jobs.snapshot()) == revision


async def tick(library):
    # Invoke the registered timer callback in its NiceGUI slot without a browser.
    await library._managed_refresh_timer._invoke_callback()


def work_ids(snapshot):
    return {work.work_id for work in snapshot.works}


async def test_old_timer_stops_before_reading_closed_preferences(tmp_path):
    services = ApplicationServices(live_client=Source(), pixiv_download_root=tmp_path / 'managed',
                                   preferences_root=tmp_path / 'preferences')
    client = Client(ui.page('/_retired_library'))
    try:
        with client:
            library = LibraryView(services, navigation_view='downloaded')
            timer = library._managed_refresh_timer
            await asyncio.to_thread(services.close)
            assert services.closed and library.active and not library.closed
            # Call directly so NiceGUI cannot intercept PreferencesError.
            await timer.callback()
            assert timer._is_canceled
    finally:
        client.delete()
        if not services.closed:
            await asyncio.to_thread(services.close)


async def test_old_timer_rechecks_generation_after_unread_wait(managed, monkeypatch):
    services, _, client, _, library = managed
    services._unread_revision += 1

    async def switch():
        await asyncio.sleep(0)
        monkeypatch.setattr(services, '_save_drain_admission', object(), raising=False)

    monkeypatch.setattr(library, '_refresh_new_unread', switch)
    monkeypatch.setattr(services, 'settled_managed_save_revision',
                        lambda: pytest.fail('read retired generation'))
    with client:
        await library._managed_refresh_timer.callback()
        assert library._managed_refresh_timer._is_canceled


async def test_timer_only_ignores_preferences_error_if_close_raced_read(managed, monkeypatch):
    from pixivvault_nicegui.preferences import PreferencesError

    services, _, client, _, library = managed
    timer = library._managed_refresh_timer

    def failed_read():
        raise PreferencesError('synthetic')

    def closing_read():
        services.close()
        failed_read()

    with client:
        monkeypatch.setattr(services, 'saved_tag_status', failed_read)
        with pytest.raises(PreferencesError):
            await timer.callback()
        assert not timer._is_canceled
        monkeypatch.setattr(services, 'saved_tag_status', closing_read)
        await timer.callback()
        assert timer._is_canceled


async def test_work_id_queue_publication_appears_on_return(managed):
    services, _, client, download, library = managed
    with client:
        library.set_active(False)
        assert not library.author_cards
        await enqueue(download, '202')
        await completed(services, 1)
        await tick(library)
        assert not library.author_cards
        assert work_ids(services.library_snapshot()) == set()
        library.set_active(True)
    await tick(library)
    assert set(library.author_cards) == {'91'}
    assert work_ids(library.state.snapshot) == {'202'}


async def test_consecutive_publications_share_one_off_loop_read(managed, monkeypatch):
    services, source, client, download, library = managed
    reads = []
    loop_thread = get_ident()
    build = managed_download_catalog.build_managed_library

    def tracked(writer):
        reads.append(get_ident())
        return build(writer)

    monkeypatch.setattr(managed_download_catalog, 'build_managed_library', tracked)
    first = source.hold['202'] = Event()
    second = source.hold['203'] = Event()
    with client:
        other = LibraryView(services, navigation_view='downloaded')
        await enqueue(download, '202')
        await enqueue(download, '203')
        first.set()
        await wait_for(lambda: any(j.target_id == '202' and j.state == 'done'
                                   for j in services.static_jobs.snapshot()))
        await tick(library)
        assert reads == []
        second.set()
        await completed(services, 2)
    await asyncio.gather(tick(library), tick(other))
    await tick(library)
    assert len(reads) == 1 and reads[0] != loop_thread
    assert work_ids(library.state.snapshot) == work_ids(other.state.snapshot) == {'202', '203'}
    assert {work.work_type for work in library.state.snapshot.works} == {'illust', 'manga'}


async def test_failed_read_preserves_state_and_retries_on_next_open(managed, monkeypatch):
    services, _, client, download, library = managed
    build = managed_download_catalog.build_managed_library
    attempts = 0

    def fail_once(writer):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError('synthetic read failure')
        return build(writer)

    monkeypatch.setattr(managed_download_catalog, 'build_managed_library', fail_once)
    with client:
        library.search('Synthetic')
        await enqueue(download, '202')
        await completed(services, 1)
        old_state = library.state
        await tick(library)
        assert library.state is old_state
        assert library.error_row.visible
        assert services.managed_library_revision == 0
        await tick(library)
        assert attempts == 1
        library.set_active(False)
        library.set_active(True)
    await tick(library)
    assert attempts == 2
    assert not library.error_row.visible
    assert library.state.query == 'Synthetic'
    assert work_ids(library.state.snapshot) == {'202'}


async def test_publication_during_read_remains_pending(managed, monkeypatch):
    services, _, client, download, library = managed
    build = managed_download_catalog.build_managed_library
    captured, release = Event(), Event()

    def hold_first(writer):
        result = build(writer)
        if not captured.is_set():
            captured.set()
            assert release.wait(10), 'test did not release the catalog read'
        return result

    monkeypatch.setattr(managed_download_catalog, 'build_managed_library', hold_first)
    with client:
        await enqueue(download, '202')
        await completed(services, 1)
        refresh = asyncio.create_task(tick(library))
        try:
            assert await asyncio.to_thread(captured.wait, 5)
            await enqueue(download, '203')
            await completed(services, 2)
        finally:
            release.set()
            await refresh
        assert work_ids(library.state.snapshot) == {'202'}
        assert services.managed_library_revision == 1
    await tick(library)
    assert work_ids(library.state.snapshot) == {'202', '203'}


async def test_refresh_preserves_viewer_then_restores_search_selection_and_scroll(managed, monkeypatch):
    services, _, client, download, library = managed
    scrolls = []
    with client:
        await enqueue(download, '202')
        await completed(services, 1)
        await tick(library)
        library.search('Synthetic')
        library.open_author('91')
        library.open_page('202', 0)
        library._image_loaded(SimpleNamespace(args=library._image_url))
        assert library.viewer.is_open
        viewer_state = library._viewer_state
        viewer_url = library._image_url
        monkeypatch.setattr(library, '_restore_scroll',
                            lambda element, *, reset=False: scrolls.append((element, reset)))

        await enqueue(download, '203')
        await completed(services, 2)
        await tick(library)
        assert work_ids(services.library_snapshot()) == {'202', '203'}
        assert library.viewer.is_open and library._viewer_state is viewer_state
        assert library._image_url == viewer_url
        assert library._viewer_state.selected_page == 0
        assert work_ids(library.state.snapshot) == {'202'}
        assert not scrolls
        library.close_viewer()
    assert work_ids(library.state.snapshot) == {'202', '203'}
    assert library.state.selected_author_id == '91'
    assert library.state.query == 'Synthetic'
    assert scrolls == [(library.pages_scroll, False)]


async def test_queue_updates_author_count_and_bookmark_badge(managed, monkeypatch):
    services, _, client, download, _ = managed
    author = dict(user_id='91', name='Synthetic author', follow_order=0,
                  is_favorite=False, is_zipped=False, last_downloaded='2026-12-01T00:00:00Z')
    monkeypatch.setattr(services, 'unified_download_author_snapshot', lambda: (None, (author,)))
    services._cached_remote_bookmarks = (record('202').as_artwork(),)
    with client:
        authors = UnifiedDownloadView(services)
        assert await authors.reload()
        row = authors._rows['91']
        assert row['count'].text == '0'
        bookmarks = LibraryView(services, navigation_view='bookmarks', opening_bookmarks=True)
        bookmarks.bookmarks.select('202', True)
        assert bookmarks.bookmarks.cards['202']['storage_label'] == '未保存'
        await enqueue(download, '202')
        await completed(services, 1)
        authors.tick()
        await authors._counts_task
        await tick(bookmarks)
    assert authors._rows['91'] is row and row['count'].text == '1'
    assert row['author']['last_downloaded'] == author['last_downloaded']
    assert bookmarks.bookmark_state.selected_ids == {'202'}
    assert bookmarks.bookmarks.cards['202']['storage_label'] == '保存済み'
