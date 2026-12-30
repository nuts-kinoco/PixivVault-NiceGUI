"""Reproducing tests for E04-A first-display latency, foreground similarity yield, and product-wide redundant redraws (2026-12-30)."""
from __future__ import annotations

import asyncio
from pathlib import Path
from threading import Event
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock
from zipfile import ZIP_DEFLATED, ZipFile

from nicegui import Client, ui
import pytest

from pixivvault_nicegui import author_zip_catalog
from pixivvault_nicegui.managed_download_catalog import build_managed_library
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.shared_image_cache import DiskThumbnailCache, SharedImageCache
from pixivvault_nicegui.similarity_worker import SimilarityWorker
from pixivvault_nicegui.ui.card_grid import CardGrid
from pixivvault_nicegui.ui.library_view import LibraryView
from pixivvault_nicegui.ui.shell import DemoShell
from pixivvault_nicegui.ui.unified_download_view import UnifiedDownloadView
from test_author_storage_20261219 import open_writer
from test_image_loading_browser import ORIGIN, PICTURE, UI, image_page, resolve, take_request  # noqa: F401
from test_local_thumb_cache_opt2 import _jpeg_bytes
from z_learning_support_20261118 import open_discovery_view


def _make_client():
    return Client(ui.page('/_test_e04_a_' + str(monotonic()).replace('.', '_')), request=None)


# ---------------------------------------------------------------------------
# 1. Shared CardGrid: skip redundant prop assignment / Socket.IO update
# ---------------------------------------------------------------------------


def test_card_grid_publish_skips_redundant_update_when_cards_unchanged():
    client = _make_client()
    try:
        with client:
            grid = CardGrid(lambda _: None)
            cards = [
                {'work_id': 'a1', 'src': '/media/1', 'title': 'One'},
                {'work_id': 'a2', 'src': '/media/2', 'title': 'Two'},
            ]
            grid.publish(cards, action_fields=('src',), context=('q',))
            update_spy = Mock(wraps=grid.update)
            grid.update = update_spy

            # Re-publishing identical cards in a fresh list must not push a redundant update.
            same_cards = [dict(c) for c in cards]
            retired = grid.publish(same_cards, action_fields=('src',), context=('q',))
            assert not retired
            update_spy.assert_not_called()

            # Changing any displayed field must immediately publish and update.
            changed_cards = [dict(cards[0], title='One Updated'), dict(cards[1])]
            retired = grid.publish(changed_cards, action_fields=('src',), context=('q',))
            assert not retired
            assert update_spy.call_count >= 1
            assert grid.props['cards'][0]['title'] == 'One Updated'
    finally:
        client.delete()


# ---------------------------------------------------------------------------
# 2. Library A path: no duplicate set_active / scroll JS / empty filter clears
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_library_first_show_avoids_duplicate_activation_and_empty_filter_clears(monkeypatch):
    services = ApplicationServices()
    services.saved_library_media = lambda: ('illustration', 'novel', 'ugoira')
    client = _make_client()
    try:
        js_calls = []
        monkeypatch.setattr(client, 'run_javascript', lambda code, *a, **k: js_calls.append(code))
        monkeypatch.setattr(type(client), 'has_socket_connection', property(lambda self: True))
        with client:
            shell = DemoShell(services, track_client=False)
            js_calls.clear()
            shell.show('library')
            lib = shell.library.views['illustration']

            # _restore_scroll must not be sent twice on first library open.
            scroll_calls = [code for code in js_calls if '__pvLibraryScroll' in code]
            assert len(scroll_calls) <= 1, f'expected at most 1 scroll restore, got {len(scroll_calls)}'

            # Calling set_active(True) again while already active must not churn epoch or send JS.
            epoch_before = lib.root.props['data-zip-export-epoch']
            js_before = len(js_calls)
            shell.library.set_active(True)
            assert lib.root.props['data-zip-export-epoch'] == epoch_before
            assert len(js_calls) == js_before

            # Filter panel refresh with unchanged empty filters must not call clear() on empty containers.
            tags_clear = Mock(wraps=lib.filter_panel.tags.clear)
            now_clear = Mock(wraps=lib.filter_panel.now.clear)
            author_clear = Mock(wraps=lib.filter_panel.author_chips.clear)
            monkeypatch.setattr(lib.filter_panel.tags, 'clear', tags_clear)
            monkeypatch.setattr(lib.filter_panel.now, 'clear', now_clear)
            monkeypatch.setattr(lib.filter_panel.author_chips, 'clear', author_clear)
            lib.filter_panel.invalidate()
            tags_clear.assert_not_called()
            now_clear.assert_not_called()
            author_clear.assert_not_called()

            # Repeated _refresh_new_unread() with unchanged None must not mutate unchanged widgets.
            set_text_spy = Mock(wraps=lib.new_unread_filter.set_text)
            monkeypatch.setattr(lib.new_unread_filter, 'set_text', set_text_spy)
            await lib._refresh_new_unread()
            set_text_spy.assert_not_called()

            shell.close()
    finally:
        client.delete()
        services.close()


# ---------------------------------------------------------------------------
# 3. Library A browser: saved author grid admits eager/near without flooding far offscreen
# ---------------------------------------------------------------------------


def test_saved_author_grid_admits_eager_and_near_without_flooding_far_offscreen(image_page):
    page, pending, expect = image_page
    page.evaluate("""() => {
        window.path_prefix = '';
        const cards = Array.from({length: 50}, (_, i) => ({
            work_id: 'a' + i, title: 'Author ' + i, saved_thumb: true,
            representative_id: 'w' + i, src: '/media/author-' + i,
            work_count: 10, view_count: 1, capacity: '1.0 MiB',
        }));
        window.props = Vue.reactive({
            layout: 'library-author', grid_active: true, render_epoch: 1, retry_epoch: 0, cards,
        });
        Vue.createApp({render: () => Vue.h('div', {
            class: 'pv-gallery-scroll',
            style: 'height:500px; overflow-y:auto; position:relative',
        }, [
            Vue.h(CardGrid, {
                ...props, class: 'pv-grid',
                style: 'display:grid; grid-template-columns:repeat(4, 1fr); gap:12px',
            })
        ])}).use(Quasar).mount('#app');
    }""")
    # Card 0 still gets priority first (existing pendingCover contract).
    resolve(page, pending, 'author-0')
    page.wait_for_timeout(120)

    # Eager cards (0..11 for 4 cols * 3 rows) must be admitted immediately.
    admitted_indices = page.evaluate("""() =>
        Array.from(document.querySelectorAll('.pv-library-author-card img'))
            .map((img, i) => img.getAttribute('src') ? i : null)
            .filter(i => i !== null)
    """)
    assert 0 in admitted_indices and 1 in admitted_indices and 11 in admitted_indices
    # Far off-screen cards (e.g. index 45..49) must NOT flood HTTP before scrolling near them.
    assert 49 not in admitted_indices, f'off-screen card 49 flooded immediately (admitted={len(admitted_indices)})'

    # Scrolling to the bottom must immediately admit and load the bottom card.
    page.evaluate("document.querySelector('.pv-gallery-scroll').scrollTop = 99999")
    resolve(page, pending, 'author-49')
    expect(page.locator('.pv-library-author-card img').nth(49)).to_have_attribute('src', '/media/author-49')


# ---------------------------------------------------------------------------
# 4. Author ZIP warm disk-cache probe avoids reparsing full central directory
# ---------------------------------------------------------------------------


def test_author_zip_thumb_disk_key_uses_local_header_without_reparsing_central_directory(tmp_path, monkeypatch):
    img_dir = tmp_path / 'imgs'
    img_dir.mkdir()
    zip_path = img_dir / 'Author(701).zip'
    with ZipFile(zip_path, 'w', compression=ZIP_DEFLATED) as archive:
        for i in range(20):
            archive.writestr(f'Work{i}({7000 + i}).jpg', _jpeg_bytes((40 + i * 7, 100, 180), size=(256, 256)))

    disk = DiskThumbnailCache(tmp_path / 'disk', max_bytes=16 * 1024 * 1024)
    writer1 = open_writer(img_dir)
    shared1 = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
    try:
        snap1, _, _ = writer1.catalog_snapshot_priority()
        _, cat1, _ = build_managed_library(writer1, snapshot=snap1)
        cat1.configure_cache(shared1)
        expected = cat1.get('7000', 0, 'thumb')
        cat1.close()
    finally:
        shared1.disk = None
        shared1.close()
        writer1.close()

    writer2 = open_writer(img_dir)
    shared2 = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
    try:
        snap2, _, _ = writer2.catalog_snapshot_priority()
        _, cat2, _ = build_managed_library(writer2, snapshot=snap2)
        cat2.configure_cache(shared2)
        monkeypatch.setattr(
            author_zip_catalog, '_open_checked_directory',
            lambda *a, **k: pytest.fail('standard ZIP warm disk probe must not reparse full central directory'),
        )
        warm = cat2.get('7000', 0, 'thumb')
        assert warm.data == expected.data
        assert warm.etag == expected.etag
        cat2.close()
    finally:
        shared2.close()
        writer2.close()


# ---------------------------------------------------------------------------
# 5. Bookmarks: tab re-entry must not call bookmarks.refresh() twice when unchanged
# ---------------------------------------------------------------------------


def test_bookmark_tab_reentry_does_not_refresh_twice_when_unchanged(monkeypatch):
    services = ApplicationServices()
    client = _make_client()
    try:
        with client:
            view = LibraryView(services, navigation_view='bookmarks', opening_bookmarks=True)
            view.set_active(False)
            refresh_spy = Mock(wraps=view.bookmarks.refresh)
            monkeypatch.setattr(view.bookmarks, 'refresh', refresh_spy)

            view.set_active(True)
            assert refresh_spy.call_count == 1, f'expected 1 bookmark refresh on re-entry, got {refresh_spy.call_count}'
            view.close()
    finally:
        client.delete()
        services.close()


# ---------------------------------------------------------------------------
# 6. Download: UnifiedDownloadView skips redundant chip_list.clear() & loading flash
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unified_download_skips_redundant_target_clear_and_loading_flash_on_reentry(monkeypatch):
    rows = [
        {'user_id': '101', 'name': 'Author A', 'is_favorite': True, 'follow_order': 0, 'account_id': '1'},
        {'user_id': '102', 'name': 'Author B', 'is_favorite': False, 'follow_order': 1, 'account_id': '1'},
    ]
    services = SimpleNamespace(
        unified_download_author_snapshot=lambda: ('1', [dict(r) for r in rows]),
        saved_author_counts=lambda: {'101': 5, '102': 3},
        bookmark_layout=lambda: {'hierarchical': False, 'work_folder': False},
        batch_runs=None,
        closing=False,
    )
    client = _make_client()
    try:
        with client:
            view = UnifiedDownloadView(services)
            await view.reload(force_counts=True)
            view.toggle_pick('101')
            assert len(view.targets) == 1
            first_chip = view._chips['101']['row']

            clear_spy = Mock(wraps=view.chip_list.clear)
            monkeypatch.setattr(view.chip_list, 'clear', clear_spy)
            count_texts = []
            orig_set_text = view.count_label.set_text
            monkeypatch.setattr(
                view.count_label, 'set_text',
                lambda text: (count_texts.append(text), orig_set_text(text))[1],
            )

            # Re-entering Download tab with unchanged authors & targets must neither clear chips nor flash loading text.
            view.set_active(False)
            view.set_active(True)
            if view._reload_task is not None:
                await view._reload_task
            clear_spy.assert_not_called()
            assert view._chips['101']['row'] is first_chip
            assert '作者一覧を読み込み中…' not in count_texts

            # Actual target bulk change still updates chip_list properly.
            view.select_all_shown()
            assert set(view._chips) == {'101', '102'}
            view.close()
    finally:
        client.delete()


# ---------------------------------------------------------------------------
# 7. Learning: _render_summary skips redundant clear() when content unchanged
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_learning_summary_skips_redundant_clear_when_content_unchanged(tmp_path, monkeypatch):
    view, _, _, cleanup = await open_discovery_view(tmp_path, monkeypatch, count=3)
    try:
        with view.client:
            view._summary_open = True
            view._summary_width = 360
            view._summary_height = 240
            view._summary_cols = 1
            view._summary_rows = 10
            view._summary_page = 0
            view._summary_pages = (
                ((SimpleNamespace(text='テスト概要1', url=None, external=False),),),
                ((SimpleNamespace(text='テスト概要2', url=None, external=False),),),
            )
            view._render_summary()
            clear_spy = Mock(wraps=view.summary_body.clear)
            monkeypatch.setattr(view.summary_body, 'clear', clear_spy)

            # Identical summary state must not clear/rebuild DOM.
            view._render_summary()
            clear_spy.assert_not_called()

            # Advancing page must clear and render the new page.
            view._summary_page = 1
            view._render_summary()
            assert clear_spy.call_count == 1
            assert 'テスト概要2' in view._summary_page_text
    finally:
        await cleanup()


# ---------------------------------------------------------------------------
# 8. SimilarityWorker yields during foreground UI burst and resumes automatically
# ---------------------------------------------------------------------------


def test_similarity_worker_yields_during_foreground_ui_burst_and_resumes_automatically():
    services = ApplicationServices()
    first_done = Event()
    all_done = Event()
    processed = []
    pages = [('w1', 1), ('w2', 1), ('w3', 1), ('w4', 1)]

    def analyze(wid, page, *, is_current=None):
        processed.append((wid, page))
        if len(processed) == 1:
            services.note_foreground_ui_activity(0.25)
            first_done.set()
        if len(processed) == len(pages):
            all_done.set()
        return True

    worker = SimilarityWorker(
        lambda: iter(pages),
        analyze,
        idle_seconds=60,
        yield_when=services._similarity_yield_needed,
    )
    services._similarity_worker = worker
    try:
        worker.start()
        assert first_done.wait(timeout=3.0)
        assert services._similarity_yield_needed() is True
        # While foreground UI burst is active, worker must stay yielded and not process more pages.
        t_hold = monotonic()
        while monotonic() - t_hold < 0.12:
            assert len(processed) == 1
        # Once the short burst expires, worker automatically resumes and finishes all pages identically.
        assert all_done.wait(timeout=3.0)
        assert processed == pages
    finally:
        worker.stop(timeout=10)
        services.close()


# ---------------------------------------------------------------------------
# 9. Author ZIP catalog: discover() reuses unchanged ZIP entries & detects edits
# ---------------------------------------------------------------------------


def test_author_zip_discover_skips_unchanged_zip_reparse_and_detects_edits(tmp_path, monkeypatch):
    img_dir = tmp_path / 'imgs'
    img_dir.mkdir()
    zip_path = img_dir / 'TestAuthor(777).zip'
    with ZipFile(zip_path, 'w', compression=ZIP_DEFLATED) as zf:
        zf.writestr('WorkOne(10001).jpg', _jpeg_bytes((40, 100, 180), size=(64, 64)))

    writer = open_writer(img_dir)
    try:
        storage = writer.author_storage
        assert storage is not None
        calls = []
        orig_open_dir = author_zip_catalog._open_checked_directory

        def spy_open_dir(stream):
            calls.append(1)
            return orig_open_dir(stream)

        monkeypatch.setattr(author_zip_catalog, '_open_checked_directory', spy_open_dir)

        first = author_zip_catalog.discover(storage, set())
        assert '10001' in first
        assert len(calls) == 1

        # Unchanged ZIP must reuse parsed entries without re-parsing the central directory.
        second = author_zip_catalog.discover(storage, set())
        assert set(second) == {'10001'}
        assert len(calls) == 1
        assert second['10001'][0][2] == first['10001'][0][2]

        # Updating the ZIP must immediately miss the cache and re-parse the new directory.
        with ZipFile(zip_path, 'w', compression=ZIP_DEFLATED) as zf:
            zf.writestr('WorkOne(10001).jpg', _jpeg_bytes((40, 100, 180), size=(64, 64)))
            zf.writestr('WorkTwo(10002).jpg', _jpeg_bytes((120, 60, 200), size=(64, 64)))
        third = author_zip_catalog.discover(storage, set())
        assert set(third) == {'10001', '10002'}
        assert len(calls) == 2
    finally:
        writer.close()
