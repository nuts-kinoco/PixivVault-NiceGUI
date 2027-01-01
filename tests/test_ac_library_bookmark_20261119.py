import asyncio

import pytest
from nicegui import Client, core, ui
from test_managed_download_services import FakeSource

from pixivvault_nicegui.bookmark_state import BookmarkState
from pixivvault_nicegui.models import Artwork
from pixivvault_nicegui.ui.bookmark_view import BookmarkView
from pixivvault_nicegui.ui.library_view import LibraryView
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.preferences import SPEC_BY_KEY
from pixivvault_nicegui.library_repository import ReadonlyLibraryRepository
import sqlite3


def test_automatic_saved_list_restore_keeps_existing_default():
    spec = SPEC_BY_KEY['bookmark_auto_refresh']
    assert spec.default == '1'


@pytest.mark.asyncio
async def test_bookmark_text_and_paging():
    client = Client(ui.page('/_ac_bookmark'))
    state = BookmarkState(cached_remote=[Artwork(str(i), f'title {i}', 'author') for i in range(60)])
    state.loaded_at = '2026-11-19T12:34:56'
    try:
        with client:
            view = BookmarkView(state, on_enqueue=lambda *a, **k: None)
            view.render()
            assert view.freshness.text == '最終更新: 2026-11-19 12:34'
            assert view.counter.text == '60 件中 50 件を表示 / 全 60 件'
            assert view.download_button.text == '選択をダウンロード'
            view.more()
            assert view.counter.text == '60 件 / 全 60 件'
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_standalone_bookmarks_build_viewer_state_only_when_opened(monkeypatch):
    from pixivvault_nicegui.library_models import LibrarySnapshot, LibraryWork

    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = ApplicationServices(live_client=FakeSource())
    client = Client(ui.page('/_standalone_bookmark'))
    try:
        await services.refresh_bookmark_cache()
        saved = Artwork('101', 'saved work', 'saved author')
        services.library = LibrarySnapshot((LibraryWork(saved, '17'),))
        with client:
            view = LibraryView(services, navigation_view='bookmarks', opening_bookmarks=True)
            view.set_active(True)
            refresh = view.bookmarks.refresh
            redraws = []

            def record_redraw(**kwargs):
                redraws.append(kwargs.get('reset_controls', False))
                refresh(**kwargs)

            monkeypatch.setattr(view.bookmarks, 'refresh', record_redraw)
            newly_saved = Artwork('303', 'another saved work', 'saved author')
            services.library = LibrarySnapshot((*services.library.works, LibraryWork(newly_saved, '17')))
            view._refresh_bookmark_projection()
            assert redraws == [False]
            assert '202' in view.bookmarks.cards
            assert not view.author_cards
            assert not view._viewer_state.artworks

            view.open_bookmark('202')
            assert view._viewer_state.selected_id == '202'
            assert saved in view._viewer_state.artworks
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_standalone_bookmarks_publish_card_once_on_first_activation(monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = ApplicationServices(live_client=FakeSource())
    client = Client(ui.page('/_standalone_bookmark_initial'))
    built = []
    make_card = BookmarkView._make_card

    def record_card(view, item):
        built.append(item.work_id)
        return make_card(view, item)

    monkeypatch.setattr(BookmarkView, '_make_card', record_card)
    try:
        await services.refresh_bookmark_cache()
        with client:
            view = LibraryView(services, navigation_view='bookmarks', opening_bookmarks=True)
            view.set_active(True)
            assert '202' in view.bookmarks.cards
            assert built == list(view.bookmarks.cards)
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_missing_cache_first_open_and_reopen_wait_for_manual_update(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    source = FakeSource()
    services = ApplicationServices(live_client=source, preferences_root=tmp_path/'preferences')
    client = Client(ui.page('/_ac_bookmark_miss'))
    view = None

    async def wait_for_refresh():
        async with asyncio.timeout(5):
            while view._bookmark_refreshing:
                await asyncio.sleep(.005)

    try:
        with client:
            view = LibraryView(services)
            view.show_subview('bookmarks')
            await wait_for_refresh()
            assert view.bookmark_state.status == 'unloaded'
            assert view.bookmarks.retry.visible
            assert view.bookmarks.retry.text == '更新'
            assert source.calls == []

            view.show_subview('downloaded')
            view.show_subview('bookmarks')
            await wait_for_refresh()
            assert source.calls == []
            assert view.bookmark_state.status == 'unloaded'

            view.bookmarks.request_refresh()
            await wait_for_refresh()
            assert source.calls == ['identity', ('bookmarks', 'show'), ('novels', 'show'),
                                    ('bookmarks', 'hide'), ('novels', 'hide')]
            assert {card.work_id for card in view.bookmark_state.items} == {'202', '203'}
    finally:
        if view is not None:
            view.close()
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_stop_gate_prevents_automatic_fetch_and_keeps_cache():
    services = ApplicationServices()
    before = services.bookmark_remote_snapshot()
    class Reader:
        def verify_identity(self):
            raise AssertionError('network must not be attempted')
    class Gate:
        def require_allowed(self):
            raise RuntimeError('stopped')
    services.live_client = Reader()
    services.managed_network_stop = Gate()
    try:
        with pytest.raises(RuntimeError, match='stopped'):
            await services.refresh_bookmark_cache()
        assert services.bookmark_remote_snapshot() == before
    finally:
        services.live_client = None
        services.close()


@pytest.mark.asyncio
async def test_service_automatic_path_never_lists_bookmarks_when_cache_missing(tmp_path):
    source = FakeSource()
    services = ApplicationServices(live_client=source, preferences_root=tmp_path/'preferences')
    assert services.bookmark_auto_refresh_enabled()
    try:
        remote, _ = await services.refresh_bookmark_cache(automatic=True)
        assert remote is None
        assert source.calls == []
    finally:
        services.close()


def test_legacy_timestamp_is_read_only(tmp_path):
    path = tmp_path / 'library.sqlite'
    with sqlite3.connect(path) as db:
        db.executescript('CREATE TABLE works(work_id TEXT,title TEXT,page_count INTEGER,user_id TEXT,tags TEXT,is_deleted INTEGER);'
                         'CREATE TABLE following_users(user_id TEXT,name TEXT);'
                         'CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);')
        db.execute('INSERT INTO settings VALUES (?,?)', ('bookmark_cache_fetched_at', '2026-11-19T12:34:56'))
    before = path.read_bytes()
    repository = ReadonlyLibraryRepository(path)
    try:
        assert repository.bookmark_cache_fetched_at() == '2026-11-19T12:34:56'
    finally:
        repository.close()
    assert path.read_bytes() == before


@pytest.mark.asyncio
async def test_stale_in_memory_list_is_shown_without_request_on_repeated_open(monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    source = FakeSource()
    services = ApplicationServices(live_client=source)
    services.bookmark_auto_refresh_enabled = lambda: True
    clients = [Client(ui.page(f'/_ac_shared_{i}')) for i in range(2)]
    views = []
    try:
        cache, _ = await services.refresh_bookmark_cache()
        timestamp = services.bookmark_cache_fetched_at = '2020-01-01T00:00:00'
        stamp_token = services.bookmark_snapshot_token()
        source.calls.clear()
        for client in clients:
            with client:
                view = LibraryView(services)
                views.append(view)
                for _ in range(2):
                    view.show_subview('bookmarks')
                    # Drain any auto task so a cache-first render cannot conceal
                    # a full background re-enumeration.
                    async with asyncio.timeout(5):
                        while view._bookmark_refreshing:
                            await asyncio.sleep(.005)
                    assert view.bookmark_state.status == 'ready'
                    assert view.bookmarks.retry.visible
                    assert view.bookmark_state.remote_cache == cache
                    assert view.bookmark_state.loaded_at == timestamp
                    assert view.bookmarks.freshness.text == '最終更新: 2020-01-01 00:00'
                    view.show_subview('downloaded')
        assert services.bookmark_snapshot_token() is stamp_token
        assert source.calls == []
    finally:
        for view in views:
            view.close()
        for client in clients:
            client.delete()
        services.close()


@pytest.mark.asyncio
async def test_double_click_manual_update_only_lists_once(tmp_path, monkeypatch):
    from threading import Event

    class HeldSource(FakeSource):
        def __init__(self):
            super().__init__()
            self.waiting, self.resume = Event(), Event()

        def verify_identity(self):
            self.waiting.set()
            assert self.resume.wait(5)
            return super().verify_identity()

    async def wait_until(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(.005)

    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    source = HeldSource()
    services = ApplicationServices(live_client=source, preferences_root=tmp_path/'preferences')
    # This test isolates explicit update; the automatic-on route is covered separately.
    services.preferences.set_setting('bookmark_auto_refresh', '0')
    client = Client(ui.page('/_ac_bookmark_double'))
    view = None
    try:
        with client:
            view = LibraryView(services)
            view.show_subview('bookmarks')
            view.bookmarks.request_refresh()
            await wait_until(source.waiting.is_set)
            view.bookmarks.request_refresh()
            source.resume.set()
            await wait_until(lambda: not view._bookmark_refreshing)
            assert view.bookmark_state.status == 'ready'
            assert source.calls == ['identity', ('bookmarks', 'show'), ('novels', 'show'),
                                    ('bookmarks', 'hide'), ('novels', 'hide')]
    finally:
        source.resume.set()
        if view is not None:
            view.close()
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_other_view_manual_update_defers_open_viewers_projection(monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    source = FakeSource()
    services = ApplicationServices(live_client=source)
    clients = [Client(ui.page(f'/_ac_other_update_{i}')) for i in range(2)]
    views = []
    try:
        await services.refresh_bookmark_cache()
        source.calls.clear()
        for client in clients:
            with client:
                view = LibraryView(services, navigation_view='bookmarks', opening_bookmarks=True)
                views.append(view)
                view.set_active(True)
        watcher, updater = views
        with clients[0]:
            watcher.bookmarks.search_input.set_value('202')
            watcher.open_bookmark('202')
            assert watcher.bookmark_state.query == '202'
            assert watcher._viewer_state.viewer_open
            provider = watcher._image_provider
            viewer = watcher._viewer_state
            old_token = watcher._bookmark_snapshot_token
        with clients[1]:
            updater.bookmarks.request_refresh()
            async with asyncio.timeout(5):
                while updater._bookmark_refreshing:
                    await asyncio.sleep(.005)
            assert services.bookmark_snapshot_token() is not old_token
        with clients[0]:
            # Reactivation observes the shared snapshot without taking ownership
            # of the other view's explicit transaction.
            watcher.set_active(True)
            assert watcher._bookmark_snapshot_token is services.bookmark_snapshot_token()
            assert watcher._bookmark_projection_pending
            assert watcher.bookmark_state.query == '202'
            assert watcher._viewer_state is viewer and viewer.viewer_open
            assert watcher._image_provider is provider
            watcher.close_viewer()
            assert not watcher._bookmark_projection_pending
            assert watcher._image_provider is not provider
            assert watcher.bookmark_state.query == '202'
            assert [card.work_id for card in watcher.bookmark_state.visible_items] == ['202']
        assert source.calls == ['identity', ('bookmarks', 'show'), ('novels', 'show'),
                                ('bookmarks', 'hide'), ('novels', 'hide')]
    finally:
        for view in views:
            view.close()
        for client in clients:
            client.delete()
        services.close()
