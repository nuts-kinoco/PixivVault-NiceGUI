import asyncio
import logging
from threading import Event
from types import SimpleNamespace

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.ui import managed_download_view
from test_managed_download_view import FakeServices, record
from test_managed_download_services import FakeSource


@pytest.mark.asyncio
async def test_real_service_logs_progress_at_default_warning_level(tmp_path, caplog):
    from pixivvault_nicegui.services import ApplicationServices
    services = ApplicationServices(live_client=FakeSource(), pixiv_download_root=tmp_path / 'managed')
    try:
        with caplog.at_level(logging.WARNING):
            await services.refresh_bookmark_cache_with_progress(checkpoint=lambda: None, progress=lambda _: None)
        assert 'bookmark refresh stage=network' in caplog.text
    finally:
        await asyncio.to_thread(services.close)


def test_bookmark_route_iteration_honours_checkpoint():
    from pixivvault_nicegui.bookmark_remote_adapter import fetch_all_bookmarks
    class Source:
        def get_bookmarked_works(self, *_args, **_kwargs):
            for _ in range(1000):
                yield {'id': '1', 'user_id': '1', 'title': 'synthetic', 'user_name': 'synthetic',
                       'type': 0, 'thumb_url': 'https://i.pximg.net/synthetic.jpg', 'page_count': 1}
        get_bookmarked_novels = get_bookmarked_works
    calls = []
    def checkpoint():
        calls.append(1)
        if len(calls) >= 3:
            raise InterruptedError()
    from pixivvault_nicegui.request_policy import request_scope
    with pytest.raises(InterruptedError):
        with request_scope(checkpoint=checkpoint):
            fetch_all_bookmarks(Source(), '1')


@pytest.mark.asyncio
async def test_refresh_timeout_requests_stop_and_keeps_previous_list(monkeypatch, caplog):
    services = FakeServices([record(1)])
    pending = asyncio.Event()
    observed = []
    async def refresh(*, checkpoint, progress):
        progress('network')
        await pending.wait()
        checkpoint()
    services.refresh_bookmark_cache_with_progress = refresh
    monkeypatch.setattr(managed_download_view, 'BOOKMARK_REFRESH_TIMEOUT', .05, raising=False)
    client = Client(ui.page('/f3-refresh-timeout'))
    try:
        with client:
            view = managed_download_view.ManagedDownloadView(services)
            with caplog.at_level(logging.WARNING):
                assert not await view.refresh_bookmarks()
            assert '時間' in view.notice.text
            assert 'stage=network' in caplog.text and 'type=TimeoutError' in caplog.text
            assert view.refreshing and tuple(view.records) == ('1',)
            pending.set()
            for _ in range(30):
                await asyncio.sleep(.01)
                if not view.refreshing:
                    break
            assert not view.refreshing
            view.close()
    finally:
        pending.set()
        client.delete()


@pytest.mark.asyncio
async def test_refresh_can_be_cancelled_and_reports_current_stage():
    services = FakeServices([record(1)])
    entered, pending = asyncio.Event(), asyncio.Event()
    async def refresh(*, checkpoint, progress):
        progress('catalog')
        entered.set()
        await pending.wait()
        checkpoint()
    services.refresh_bookmark_cache_with_progress = refresh
    client = Client(ui.page('/f3-refresh-cancel'))
    try:
        with client:
            view = managed_download_view.ManagedDownloadView(services)
            task = asyncio.create_task(view.refresh_bookmarks())
            await asyncio.wait_for(entered.wait(), 1)
            assert view.refresh_button.text == '更新を中断'
            await view._refresh_event(SimpleNamespace(args={'epoch': str(view.epoch)}))
            assert not await asyncio.wait_for(task, 1)
            assert '中断' in view.notice.text
            pending.set()
            for _ in range(30):
                await asyncio.sleep(.01)
                if not view.refreshing:
                    break
            assert not view.refreshing
            view.close()
    finally:
        pending.set()
        client.delete()


@pytest.mark.asyncio
async def test_real_service_timeout_does_not_publish_late_catalog(tmp_path, monkeypatch):
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui import managed_download_catalog
    source = FakeSource()
    services = ApplicationServices(live_client=source, pixiv_download_root=tmp_path / 'managed')
    entered, release = Event(), Event()
    original = managed_download_catalog.build_managed_library
    def delayed(writer):
        entered.set()
        assert release.wait(5)
        return original(writer)
    monkeypatch.setattr(managed_download_catalog, 'build_managed_library', delayed)
    monkeypatch.setattr(managed_download_view, 'BOOKMARK_REFRESH_TIMEOUT', .2)
    client = Client(ui.page('/f3-refresh-real-service'))
    try:
        with client:
            view = managed_download_view.ManagedDownloadView(services)
            before = services.bookmark_remote_snapshot()
            task = asyncio.create_task(view.refresh_bookmarks())
            assert await asyncio.to_thread(entered.wait, 3)
            assert not await asyncio.wait_for(task, 2)
            assert '保存済みデータ検証' in view.notice.text
            release.set()
            for _ in range(200):
                await asyncio.sleep(.01)
                if not view.refreshing:
                    break
            assert not view.refreshing
            assert services.bookmark_remote_snapshot() == before
            view.close()
    finally:
        release.set()
        client.delete()
        await asyncio.to_thread(services.close)


@pytest.mark.asyncio
async def test_slow_cache_revision_is_interruptible_without_network(tmp_path, monkeypatch):
    from pixivvault_nicegui.services import ApplicationServices
    root = tmp_path / 'preferences'
    root.mkdir()
    source = FakeSource()
    services = ApplicationServices(live_client=source, preferences_root=root)
    entered, release = Event(), Event()
    original = services._bookmark_cache_store.revision
    def delayed():
        entered.set()
        assert release.wait(5)
        return original()
    monkeypatch.setattr(services._bookmark_cache_store, 'revision', delayed)
    monkeypatch.setattr(managed_download_view, 'BOOKMARK_REFRESH_TIMEOUT', .2)
    client = Client(ui.page('/f3-refresh-cache-revision'))
    try:
        with client:
            view = managed_download_view.ManagedDownloadView(services)
            task = asyncio.create_task(view.refresh_bookmarks())
            assert await asyncio.to_thread(entered.wait, 3)
            assert not await asyncio.wait_for(task, 2)
            assert services._library_refresh_lock.locked()
            assert view.refreshing and not view.refresh_button.enabled
            release.set()
            for _ in range(200):
                await asyncio.sleep(.01)
                if not view.refreshing:
                    break
            assert not view.refreshing and not source.calls
            view.close()
    finally:
        release.set()
        client.delete()
        await asyncio.to_thread(services.close)


@pytest.mark.asyncio
async def test_close_during_cache_revision_stops_before_network(tmp_path, monkeypatch):
    from pixivvault_nicegui.services import ApplicationServices
    root = tmp_path / 'preferences'
    root.mkdir()
    source = FakeSource()
    services = ApplicationServices(live_client=source, preferences_root=root)
    entered, release = Event(), Event()
    original = services._bookmark_cache_store.revision
    def delayed():
        entered.set()
        assert release.wait(5)
        return original()
    monkeypatch.setattr(services._bookmark_cache_store, 'revision', delayed)
    try:
        task = asyncio.create_task(services.refresh_bookmark_cache())
        assert await asyncio.to_thread(entered.wait, 3)
        services.closing = True
        release.set()
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(task, 3)
        assert not source.calls
    finally:
        release.set()
        services.closing = False
        await asyncio.to_thread(services.close)
