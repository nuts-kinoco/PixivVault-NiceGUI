"""In-process callbacks and generated STOP owners only. No browser or network."""
import asyncio
import socket
from threading import Event

import pytest
import pytest_asyncio
from nicegui import Client, core, ui

from pixivvault_nicegui.managed_network_stop_shared_transport import create_shared_profile_reader
from pixivvault_nicegui.native_profile_activation import NativeMediaStartup
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected
from pixivvault_nicegui.native_profile import provision_storage
from pixivvault_nicegui.managed_network_stop_storage_binding import prepare_native_storage_binding, bind_new_native_storage
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.shell import DemoShell
from test_h2_401_recovery import HOME, IDENTITY, recovery


@pytest_asyncio.fixture(autouse=True)
async def offline(monkeypatch):
    forbidden = []

    def deny(*_, **__):
        forbidden.append(True)
        raise AssertionError('unexpected physical socket/DNS')

    monkeypatch.setattr(socket, 'getaddrinfo', deny)
    monkeypatch.setattr(socket.socket, 'connect', deny)
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    yield
    assert not forbidden


async def wait_until(predicate, timeout=18):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.005)


@pytest.mark.asyncio
@pytest.mark.parametrize('scenario', ('configured', 'first-open', 'setting-off', 'media-failure', 'unknown-intent', 'fresh-429', 'transient-503', 401, 403, 429))
async def test_native_bookmark_open_local_only_and_explicit_refresh_uses_normal_saved_reader(tmp_path, recovery, scenario):
    binding, local, shared, saved, _, _, _, payload = recovery
    routes = []
    if type(scenario) is int:
        held = shared.gate.trip(scenario)
    if scenario == 'unknown-intent':
        from pixivvault_nicegui.managed_network_stop_shared_scope import _INFLIGHT_BYTES
        shared.gate.inflight_path.write_bytes(_INFLIGHT_BYTES)

    def wire(request, *args):
        if request.full_url in (HOME, IDENTITY):
            return payload(request, *args)
        assert request.get_method() == 'GET' and '/bookmarks?' in request.full_url
        routes.append('route')
        if scenario == 'transient-503' and len(routes) == 1:
            raise HTTPStatusRejected(503)
        if scenario == 'fresh-429':
            raise HTTPStatusRejected(429)
        return b'{"error":false,"body":{"works":[],"total":0}}'

    parent = tmp_path / 'generated-save'
    parent.mkdir()
    snapshot = binding.store.update(save_parent=parent, expected_revision=binding.store.snapshot().revision)
    local.shared_owner = shared
    prepare_native_storage_binding(local, parent)
    paths = provision_storage(snapshot, binding.store.root)
    bind_new_native_storage(local, parent)
    reader = create_shared_profile_reader(local, saved, shared.gate, transport=wire,
                                          shared_owner_check=shared._check_owner)
    services = ApplicationServices(1, preferences_root=tmp_path / 'prefs', live_client=reader,
                                   pixiv_download_root=paths['pixiv_download_root'],
                                   managed_network_stop_scope=local, shared_network_stop_scope=shared)

    services.native_profile = binding

    services.startup_tab = 'download' if scenario == 'first-open' else 'bookmarks'
    services.media_startup = NativeMediaStartup()
    if scenario == 'setting-off':
        services.preferences.set_setting('bookmark_auto_refresh', '0')

    def verify_media():
        if scenario == 'media-failure':
            raise OSError('fixture media failure')

    services.media_startup.checks.append(verify_media)
    client = Client(ui.page('/_rev40_startup_bookmarks'))
    shell = None
    try:
        with client:
            shell = DemoShell(services)
            assert shell.active_tab == services.startup_tab and not routes
            await shell._finish_startup()
            if scenario == 'media-failure':
                assert not services.media_startup.ready and shell.active_tab == services.startup_tab and not routes
                return
            if scenario == 'first-open':
                assert shell.active_tab == 'download' and shell.bookmarks_host is None and not routes
                shell.show('bookmarks')  # normal first navigation, never Refresh
            assert shell.active_tab == 'bookmarks'
            view = shell.bookmarks_host
            await wait_until(lambda: not view._bookmark_refreshing)
            # Landing and ordinary tab navigation are cache-only. Test the
            # existing stop/refusal behavior on the deliberate Update action.
            assert not routes and not view.bookmark_state.has_remote_cache
            assert not view.bookmark_state.fetch_failed
            if scenario == 'unknown-intent':
                assert shared.gate.inflight_path.read_bytes() == _INFLIGHT_BYTES
            view.bookmarks.request_refresh()
            await wait_until(lambda: not view._bookmark_refreshing)
            if scenario == 'unknown-intent':
                assert not routes and not view.bookmark_state.has_remote_cache
                assert view.bookmark_state.fetch_failed and shared.gate.inflight_path.read_bytes() == _INFLIGHT_BYTES
            elif scenario == 'fresh-429':
                assert routes == ['route'] and not view.bookmark_state.has_remote_cache
                assert view.bookmark_state.fetch_failed and services.process_rate_stopped
                view.bookmarks.request_refresh()
                await wait_until(lambda: not view._bookmark_refreshing)
                assert routes == ['route']  # latched 429 cannot send again
            elif scenario == 'transient-503':
                # Four unique routes, one failure, no hidden repeat of the failed route.
                assert routes == ['route'] * 4 and view.bookmark_state.fetch_failed
                assert not view.bookmark_state.has_remote_cache
                view.bookmarks.request_refresh()  # deliberate retry, never tab open
                await wait_until(lambda: not view._bookmark_refreshing)
                assert routes == ['route'] * 8 and view.bookmark_state.status == 'empty'
            elif type(scenario) is int:
                assert not routes and not view.bookmark_state.has_remote_cache
                assert view.bookmark_state.fetch_failed and shared.gate.snapshot() == held
            else:
                assert routes == ['route'] * 4 and view.bookmark_state.has_remote_cache
                assert view.bookmark_state.status == 'empty'  # actual known zero
    finally:
        if shell is not None:
            shell.close()
        await binding.drain_profile_checks()
        client.delete()
        services.close()

@pytest.mark.asyncio
async def test_bookmark_wait_reports_stage_times_out_without_publishing_or_sending_next_route(tmp_path, monkeypatch):
    from pixivvault_nicegui.bookmark_state import BOOKMARK_TIMEOUT_MESSAGE, BOOKMARK_WAIT_MESSAGES
    from pixivvault_nicegui.ui.library_view import LibraryView

    entered_identity, release_identity, entered_network, release_network = (Event() for _ in range(4))
    from pixivvault_nicegui import bookmark_remote_adapter
    completed_network = Event()
    retired_worker = Event()
    actual_fetch = bookmark_remote_adapter.fetch_all_bookmarks

    def trace_retirement(*args, **kwargs):
        try:
            return actual_fetch(*args, **kwargs)
        finally:
            retired_worker.set()

    monkeypatch.setattr(bookmark_remote_adapter, 'fetch_all_bookmarks', trace_retirement)
    calls = []

    class EmptyTransport:
        _closed = False
        _verified_identity = None

        def verify_identity(self):
            calls.append('identity')
            entered_identity.set()
            assert release_identity.wait(5)
            self._verified_identity = '55'
            return self._verified_identity

        def get_bookmarked_works(self, *_args, **_kwargs):
            calls.append('route')
            entered_network.set()
            assert release_network.wait(5)
            completed_network.set()
            return iter(())

        def get_bookmarked_novels(self, *_args, **_kwargs):
            pytest.fail('previous timed-out view must not start a later route')

        def close(self):
            self._closed = True

    source = EmptyTransport()
    services = ApplicationServices(1, live_client=source, preferences_root=tmp_path / 'prefs')
    client = Client(ui.page('/_rev40_bookmark_timeout'))
    view = None
    try:
        with client:
            monkeypatch.setattr(LibraryView, '_bookmark_view_timeout', 0.75)
            view = LibraryView(services)
            view.show_subview('bookmarks')
            await wait_until(lambda: not view._bookmark_refreshing)
            assert not calls and not view.bookmark_state.has_remote_cache
            view.bookmarks.request_refresh()  # timeout contract on deliberate Update
            assert await asyncio.to_thread(entered_identity.wait, 1)
            await wait_until(lambda: view.bookmark_state.fetch_stage == 'identity')
            assert view.bookmarks.message.text == BOOKMARK_WAIT_MESSAGES['identity']
            release_identity.set()
            assert await asyncio.to_thread(entered_network.wait, 1)
            await wait_until(lambda: view.bookmark_state.fetch_stage == 'network')
            assert view.bookmarks.message.text == BOOKMARK_WAIT_MESSAGES['network']
            assert not view.bookmark_state.has_remote_cache
            await wait_until(lambda: not view._bookmark_refreshing, 2)
            assert view.bookmark_state.fetch_refusal_notice == BOOKMARK_TIMEOUT_MESSAGE
            assert not view.bookmark_state.loading and not view.bookmark_state.has_remote_cache
            release_network.set()
            assert await asyncio.to_thread(completed_network.wait, 1)
            assert await asyncio.to_thread(retired_worker.wait, 1)
            assert calls == ['identity', 'route'] and services.bookmark_remote_snapshot() is None
    finally:
        release_identity.set()
        release_network.set()
        if view is not None:
            view.close()
        client.delete()
        services.close()
