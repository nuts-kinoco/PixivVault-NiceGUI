import asyncio
import time
from types import SimpleNamespace
from threading import Event

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.bookmark_remote_adapter import fetch_all_bookmarks
from pixivvault_nicegui.pixiv_read_client import LivePixivReadClient, ReadDeadlineExceeded, CookieSourceRejected, ClientClosed
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateStorageError, ManagedNetworkGateBusy
from pixivvault_nicegui.queue_log import QueueLog
from pixivvault_nicegui.request_policy import request_scope
from pixivvault_nicegui.ui.shared_log_view import SharedLogView
from pixivvault_nicegui.ui.managed_download_view import BookmarkRefreshInterrupted


@pytest.mark.parametrize('interruption', [ReadDeadlineExceeded, BookmarkRefreshInterrupted])
def test_deadline_during_identity_does_not_revoke_existing_session(tmp_path, interruption):
    cookie = tmp_path / 'isolated.txt'
    cookie.write_text('# Netscape HTTP Cookie File\n.pixiv.net\tTRUE\t/\tTRUE\t4102444800\tPHPSESSID\t1_fake\n', encoding='ascii')
    reader = LivePixivReadClient(cookie, transport=lambda *_: b'')
    reader._verified_identity = '1'
    before = reader._auth_epoch
    def interrupted():
        raise interruption()
    try:
        with request_scope(checkpoint=interrupted), pytest.raises(interruption):
            reader.verify_identity()
        assert reader._verified_identity == '1' and reader._auth_epoch == before
    finally:
        reader.close()


def test_authentication_failure_stops_bookmark_routes():
    from pixivvault_nicegui.pixiv_read_client import AuthenticationMissing
    calls = []
    class Source:
        def get_bookmarked_works(self, *_args, **_kwargs):
            calls.append(1)
            raise AuthenticationMissing()
        get_bookmarked_novels = get_bookmarked_works
    with pytest.raises(AuthenticationMissing):
        fetch_all_bookmarks(Source(), '1')
    assert len(calls) == 1


def test_network_stop_does_not_try_other_routes():
    from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped
    calls = []
    class Source:
        def get_bookmarked_works(self, *_args, **_kwargs):
            calls.append(1)
            raise ManagedNetworkStopped(429)
        get_bookmarked_novels = get_bookmarked_works
    with pytest.raises(ManagedNetworkStopped):
        fetch_all_bookmarks(Source(), '1')
    assert len(calls) == 1


@pytest.mark.parametrize('error_type', [
    ManagedNetworkGateStorageError, ManagedNetworkGateBusy, CookieSourceRejected, ClientClosed,
])
def test_fail_closed_errors_do_not_try_other_routes(error_type):
    calls = []
    class Source:
        def get_bookmarked_works(self, *_args, **_kwargs):
            calls.append(1)
            raise error_type()
        get_bookmarked_novels = get_bookmarked_works
    with pytest.raises(error_type):
        fetch_all_bookmarks(Source(), '1')
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_cancel_while_real_service_waits_for_lock_releases_ui(tmp_path):
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ui.managed_download_view import ManagedDownloadView
    from test_managed_download_services import FakeSource
    services = ApplicationServices(live_client=FakeSource(), pixiv_download_root=tmp_path / 'managed')
    client = Client(ui.page('/f4-refresh-lock'))
    await services._library_refresh_lock.acquire()
    try:
        with client:
            view = ManagedDownloadView(services)
            task = asyncio.create_task(view.refresh_bookmarks())
            await asyncio.sleep(.05)
            view.set_active(False)
            view.set_active(True)
            view.cancel_bookmark_refresh()
            assert not await asyncio.wait_for(task, 1)
            await asyncio.sleep(.05)
            assert not view.refreshing and view.refresh_button.enabled
            assert services._library_refresh_lock.locked()
            view.close()
    finally:
        services._library_refresh_lock.release()
        client.delete()
        await asyncio.to_thread(services.close)


@pytest.mark.asyncio
async def test_cancel_while_real_service_waits_for_publication_lock(tmp_path):
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ui.managed_download_view import ManagedDownloadView
    from test_managed_download_services import FakeSource
    source = FakeSource()
    entered, release = Event(), Event()
    original = source.get_bookmarked_works
    def delayed(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        return original(*args, **kwargs)
    source.get_bookmarked_works = delayed
    services = ApplicationServices(live_client=source, pixiv_download_root=tmp_path / 'managed')
    client = Client(ui.page('/f5-publication-lock'))
    locked = False
    try:
        with client:
            view = ManagedDownloadView(services)
            task = asyncio.create_task(view.refresh_bookmarks())
            assert await asyncio.to_thread(entered.wait, 2)
            await services._library_refresh_lock.acquire()
            locked = True
            release.set()
            for _ in range(100):
                await asyncio.sleep(.01)
                if services._library_refresh_lock._waiters:
                    break
            assert services._library_refresh_lock._waiters
            view.cancel_bookmark_refresh()
            assert not await asyncio.wait_for(task, 1)
            await asyncio.sleep(.01)
            assert not view.refreshing and services._library_refresh_lock.locked()
            view.close()
    finally:
        release.set()
        if locked:
            services._library_refresh_lock.release()
        client.delete()
        await asyncio.to_thread(services.close)


@pytest.mark.asyncio
async def test_real_service_applies_deadline_inside_reader_thread(tmp_path):
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.pixiv_read_client import _READ_DEADLINE
    from test_managed_download_services import FakeSource
    source = FakeSource()
    original = source.verify_identity
    observed = []
    def verify():
        observed.append(_READ_DEADLINE.get())
        return original()
    source.verify_identity = verify
    services = ApplicationServices(live_client=source, pixiv_download_root=tmp_path / 'managed')
    def checkpoint():
        pass
    checkpoint.deadline = time.monotonic() + 30
    try:
        await services.refresh_bookmark_cache_with_progress(checkpoint=checkpoint, progress=lambda _: None)
        assert observed and all(value == checkpoint.deadline for value in observed)
    finally:
        await asyncio.to_thread(services.close)


@pytest.mark.asyncio
async def test_submit_is_disabled_during_refresh():
    from pixivvault_nicegui.ui.managed_download_view import ManagedDownloadView
    from test_managed_download_view import FakeServices, record
    services = FakeServices([record(1)])
    services.hold = asyncio.Event()
    client = Client(ui.page('/f5-submit-during-refresh'))
    try:
        with client:
            view = ManagedDownloadView(services)
            view.select('1', True)
            task = asyncio.create_task(view.refresh_bookmarks())
            await asyncio.sleep(.01)
            assert not view.submit_button.enabled
            assert not await view.submit()
            assert not services.accepted
            services.hold.set()
            await task
            assert view.submit_button.enabled
            view.close()
    finally:
        services.hold.set()
        client.delete()
