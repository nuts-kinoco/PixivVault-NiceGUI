import pytest
import asyncio
from nicegui import Client, core, ui

from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.library_view import LibraryView
from test_managed_download_services import FakeSource


@pytest.mark.asyncio
async def test_same_verified_account_restores_snapshot_and_timestamp(tmp_path):
    root = tmp_path / 'preferences'
    first = ApplicationServices(live_client=FakeSource(), preferences_root=root)
    try:
        await first.refresh_bookmark_cache()
        expected = first.bookmark_remote_snapshot()
        timestamp = first.bookmark_cache_fetched_at
    finally:
        first.close()
    source = FakeSource()
    second = ApplicationServices(live_client=source, preferences_root=root)
    try:
        assert second.bookmark_remote_snapshot() is None
        assert await second.restore_bookmark_cache()
        assert second.bookmark_remote_snapshot() == expected
        assert second.bookmark_cache_fetched_at == timestamp
        assert source.calls == ['identity']
        await second.refresh_bookmark_cache(automatic=True)
        assert source.calls == ['identity']
    finally:
        second.close()


@pytest.mark.asyncio
async def test_other_account_and_stopped_gate_never_publish_old_cache(tmp_path):
    root = tmp_path / 'preferences'
    first = ApplicationServices(live_client=FakeSource(), preferences_root=root)
    try:
        await first.refresh_bookmark_cache()
    finally:
        first.close()
    class Other(FakeSource):
        def verify_identity(self):
            self.calls.append('identity')
            self._verified_identity = '13'
            return self._verified_identity
    source = Other()
    other = ApplicationServices(live_client=source, preferences_root=root)
    try:
        assert not await other.restore_bookmark_cache()
        assert other.bookmark_remote_snapshot() is None
        assert other.bookmark_cache_fetched_at is None
    finally:
        other.close()
    source = FakeSource()
    stopped = ApplicationServices(live_client=source, preferences_root=root)
    class Gate:
        def require_allowed(self): raise RuntimeError('stopped')
    stopped.managed_network_stop = Gate()
    try:
        with pytest.raises(RuntimeError, match='stopped'):
            await stopped.restore_bookmark_cache()
        assert source.calls == []
        assert stopped.bookmark_remote_snapshot() is None
    finally:
        stopped.close()


@pytest.mark.asyncio
async def test_failed_refresh_preserves_durable_snapshot_and_empty_success_replaces(tmp_path):
    root = tmp_path / 'preferences'
    source = FakeSource()
    services = ApplicationServices(live_client=source, preferences_root=root)
    try:
        await services.refresh_bookmark_cache()
        expected, stamp = services.bookmark_remote_snapshot(), services.bookmark_cache_fetched_at
        source.fail = True
        with pytest.raises(RuntimeError): await services.refresh_bookmark_cache()
    finally:
        services.close()
    source = FakeSource()
    services = ApplicationServices(live_client=source, preferences_root=root)
    try:
        assert await services.restore_bookmark_cache()
        assert services.bookmark_remote_snapshot() == expected
        assert services.bookmark_cache_fetched_at == stamp
        source.get_bookmarked_works = lambda *a, **k: iter(())
        await services.refresh_bookmark_cache()
        assert services.bookmark_remote_snapshot() == ()
    finally:
        services.close()
    services = ApplicationServices(live_client=FakeSource(), preferences_root=root)
    try:
        assert await services.restore_bookmark_cache()
        assert services.bookmark_remote_snapshot() == ()
    finally:
        services.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(('empty', 'already_verified'), [(False, False), (False, True), (True, False)])
async def test_ui_cold_start_restores_stale_cache_without_network_listing(
        tmp_path, monkeypatch, empty, already_verified):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    root = tmp_path / 'preferences'
    timestamp = '2020-01-01T00:00:00'
    first = ApplicationServices(live_client=FakeSource(), preferences_root=root)
    try:
        await first.refresh_bookmark_cache()
        store = first._bookmark_cache_store
        assert store.write('12', timestamp, () if empty else first._remote_records,
                           expected_revision=store.revision())
    finally:
        first.close()
    source = FakeSource()
    if already_verified:
        source._verified_identity = '12'
    services = ApplicationServices(live_client=source, preferences_root=root)
    client = Client(ui.page('/_ac_persist_restore'))
    view = None

    async def wait_for_refresh():
        async with asyncio.timeout(5):
            while view._bookmark_refreshing:
                await asyncio.sleep(.005)

    try:
        with client:
            view = LibraryView(services, navigation_view='bookmarks', opening_bookmarks=True)
            view.set_active(True)
            await wait_for_refresh()
            assert view.bookmark_state.has_remote_cache
            assert view.bookmark_state.status == ('empty' if empty else 'ready')
            assert {c.work_id for c in view.bookmark_state.items} == (set() if empty else {'202', '203'})
            assert view.bookmarks.freshness.text == '最終更新: 2020-01-01 00:00'
            assert source.calls == ([] if already_verified else ['identity'])

            view.set_active(False)
            view.set_active(True)
            await wait_for_refresh()
            assert view.bookmark_state.loaded_at == timestamp
            assert source.calls == ([] if already_verified else ['identity'])
    finally:
        if view:
            view.close()
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_disabled_setting_does_not_verify_or_expose_cache(tmp_path):
    root = tmp_path / 'preferences'
    services = ApplicationServices(live_client=FakeSource(), preferences_root=root)
    try:
        await services.refresh_bookmark_cache()
        services.preferences.set_setting('bookmark_auto_refresh', '0')
    finally:
        services.close()
    source = FakeSource()
    services = ApplicationServices(live_client=source, preferences_root=root)
    try:
        assert not await services.restore_bookmark_cache()
        assert source.calls == [] and services.bookmark_remote_snapshot() is None
    finally:
        services.close()


@pytest.mark.asyncio
async def test_cache_compare_and_swap_rejects_stale_writer(tmp_path):
    root = tmp_path / 'preferences'
    services = ApplicationServices(live_client=FakeSource(), preferences_root=root)
    try:
        await services.refresh_bookmark_cache()
        store = services._bookmark_cache_store
        previous = store.revision()
        assert store.write('12', '2020-01-01T00:00:00', (), expected_revision=previous)
        assert not store.write('12', '2021-01-01T00:00:00', services._remote_records,
                               expected_revision=previous)
        assert store.read('12') == ((), '2020-01-01T00:00:00')
    finally:
        services.close()


@pytest.mark.asyncio
async def test_unowned_cache_is_not_modified_and_does_not_block_refresh(tmp_path):
    root = tmp_path / 'preferences'
    root.mkdir()
    path = root / 'bookmark-cache.sqlite3'
    original = b'unowned data'
    path.write_bytes(original)
    services = ApplicationServices(live_client=FakeSource(), preferences_root=root)
    try:
        assert services.bookmark_cache_persist_failed
        await services.refresh_bookmark_cache()
        assert services.bookmark_remote_snapshot()
        assert path.read_bytes() == original
    finally:
        services.close()


@pytest.mark.asyncio
async def test_two_cold_views_share_durable_restore_and_dont_list(tmp_path, monkeypatch):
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
    root = tmp_path / 'preferences'
    initial = ApplicationServices(live_client=FakeSource(), preferences_root=root)
    try:
        await initial.refresh_bookmark_cache()
        store = initial._bookmark_cache_store
        stamp = '2020-01-01T00:00:00'
        assert store.write('12', stamp, initial._remote_records, expected_revision=store.revision())
    finally:
        initial.close()
    source = HeldSource()
    services = ApplicationServices(live_client=source, preferences_root=root)
    clients = [Client(ui.page(f'/_ac_cold_views_{i}')) for i in range(2)]
    views = []
    try:
        for client in clients:
            with client:
                view = LibraryView(services, navigation_view='bookmarks', opening_bookmarks=True)
                views.append(view)
                view.set_active(True)
        await wait_until(source.waiting.is_set)
        assert all(view._bookmark_refreshing for view in views)
        source.resume.set()
        await wait_until(lambda: all(not view._bookmark_refreshing for view in views))
        assert source.calls == ['identity']
        for view in views:
            assert view.bookmark_state.loaded_at == stamp
            assert {card.work_id for card in view.bookmark_state.items} == {'202', '203'}
    finally:
        source.resume.set()
        for view in views:
            view.close()
        for client in clients:
            client.delete()
        services.close()
