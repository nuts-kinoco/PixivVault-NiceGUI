"""P4 from actual register_pages + UI lifecycle; controlled stub counts only."""
import asyncio
import inspect
import socket
import pytest
from nicegui import Client, app, core, ui
from nicegui.app.app import State
from nicegui.elements.timer import Timer

from pixivvault_nicegui import bootstrap, native_lifecycle, services as sv, notifications, saved_folders
from pixivvault_nicegui import managed_network_stop_profile_scope as scopes
from pixivvault_nicegui import managed_network_stop_startup as stop_startup
from pixivvault_nicegui.auth_status import AuthHeaderStatus, GREEN
from pixivvault_nicegui.discovery_learning import DiscoveryLearningService
from pixivvault_nicegui.native_profile import NativeProfileStore
from pixivvault_nicegui.native_startup import NativeProfileBinding

OWNER = '51'


class Reader:
    _closed = False
    _auth_epoch = 0

    def __init__(self, verified):
        self._verified_identity = OWNER if verified else None

    def close(self):
        self._closed = True


class ScopeShape:
    def __init__(self, root):
        self.root = root


async def settled(predicate, *, deadline=3):
    async with asyncio.timeout(deadline):
        while not predicate():
            await asyncio.sleep(.005)


def click(control):
    listener, = [item for item in control._event_listeners.values() if item.type == 'click' and item.handler]
    control._handle_event({'listener_id': listener.id, 'args': []})


@pytest.mark.asyncio
@pytest.mark.parametrize(('native', 'startup_tab', 'verified', 'manual'), [
    (False, 'download', True, False),
    (False, 'learning', True, False),
    (True, 'download', True, False),
    (True, 'learning', True, False),
    (True, 'learning', False, False),
    (True, 'learning', True, True),
])
async def test_p4_only_intentional_verified_open_or_existing_manual_route(
        tmp_path, monkeypatch, native, startup_tab, verified, manual):
    tally = []
    def deny(*args, **kwargs):
        pytest.fail('physical network boundary accessed')
    for hook in ('connect', 'connect_ex', 'sendto'):
        monkeypatch.setattr(socket.socket, hook, deny)
    monkeypatch.setattr(socket, 'getaddrinfo', deny)
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    async def no_browser_timer(self):
        return False  # no websocket in this in-process page test
    monkeypatch.setattr(Timer, '_can_start', no_browser_timer)
    monkeypatch.setattr(app, '_state', State.STARTED)
    monkeypatch.setattr(app.state, sv._APP_KEY, None, raising=False)
    monkeypatch.setattr(bootstrap, '_registered', False)
    monkeypatch.setattr(sv, 'generate_demo_artworks', lambda _: ())
    monkeypatch.delenv('PV_SYNTHETIC_BROWSER_OWNER_NONCE', raising=False)
    monkeypatch.setattr(app, 'get', lambda *args, **kwargs: lambda callback: callback)
    monkeypatch.setattr(app, 'post', lambda *args, **kwargs: lambda callback: callback)
    startup_hooks, shutdown_hooks = [], []
    monkeypatch.setattr(app, 'on_startup', startup_hooks.append)
    monkeypatch.setattr(app, 'on_shutdown', shutdown_hooks.append)
    monkeypatch.setattr(notifications, 'windows_notifications_available', lambda: False)
    monkeypatch.setattr(native_lifecycle, 'bind_native_tray', lambda *a, **k: None)
    monkeypatch.setattr(saved_folders, 'desktop_saved_roots', lambda *args: ())
    monkeypatch.setattr(scopes, 'ManagedProfileNetworkStopScope', ScopeShape)
    monkeypatch.setattr(stop_startup, 'attach_selected_histories', lambda *args: None)

    reader = Reader(verified)
    async def initial_discovery(self, _, *, is_current):
        if is_current():
            tally.append('initial')
        return None
    async def fetch(self, *, is_current):
        if is_current():
            tally.append('manual')
        return None
    async def context(self):
        tally.append('context')
    monkeypatch.setattr(DiscoveryLearningService, 'initialize_once', initial_discovery)
    monkeypatch.setattr(DiscoveryLearningService, 'fetch_candidates', fetch)
    monkeypatch.setattr(sv.ApplicationServices, 'refresh_discovery_context', context)

    real_page = ui.page
    pages = {}
    def register_page(route, **kw):
        def capture(handler):
            pages[route] = handler
            return real_page(route)(handler)
        return capture
    monkeypatch.setattr(ui, 'page', register_page)

    profile = None
    options = {}
    if native:
        profile = NativeProfileBinding(NativeProfileStore(tmp_path / 'profile'))
        scope, shared = ScopeShape(profile.store.root), object()
        factory = sv.get_services
        def isolated_stop_factory(app_arg=None, **kwargs):
            if kwargs:
                assert kwargs['managed_network_stop_scope'] is scope
                assert kwargs['shared_network_stop_scope'] is shared
                kwargs.update(managed_network_stop_scope=None, shared_network_stop_scope=None)
            return factory(app_arg, **kwargs)
        from pixivvault_nicegui.ui import shell as shellmod
        monkeypatch.setattr(sv, 'get_services', isolated_stop_factory)
        monkeypatch.setattr(shellmod, 'get_services', isolated_stop_factory)
        options.update(native_profile=profile, managed_network_stop_scope=scope,
                       shared_network_stop_scope=shared, desktop_enabled=True,
                       pixiv_download_root=tmp_path / 'managed')

    bootstrap.register_pages(live_client=reader, discovery_root=tmp_path / 'discovery',
                             preferences_root=tmp_path / 'preferences',
                             startup_tab=startup_tab, **options)
    service = sv.get_services(app)
    assert service.discovery is not None
    client = Client(real_page('/_p4_route_proof'))
    shell = None
    try:
        # Run the real app-start scheduling hook if registered by the old build;
        # other startup apps are explicitly outside this dispatch counter.
        warmup = [fn for fn in startup_hooks if getattr(fn, '__name__', '') == 'start_discovery_initial_load']
        for fn in warmup:
            fn()
        if service._startup_discovery_task is not None:
            await service._startup_discovery_task
        assert not warmup and not tally, 'ordinary ASGI start scheduled Discovery'
        with client:
            opened = pages['/']()
            if inspect.isawaitable(opened):
                await opened
            shell = client.pixivvault_shell
            if service.media_startup is not None:
                startup_connect = next(fn for fn in client.connect_handlers if getattr(fn,'__name__','') == '_finish_startup')
                await startup_connect()
                assert service.media_startup.ready
            if service._startup_discovery_task is not None:
                await service._startup_discovery_task
            assert not tally, 'Native recovery promotion scheduled Discovery'
            assert shell.active_tab == startup_tab
            if startup_tab == 'learning':
                initial_view = shell.learning
                await settled(lambda: initial_view._storage_ready)
                await asyncio.sleep(.02)
                assert not tally, 'configured Discovery landing issued a first batch'
                assert 'まだ始めていません' in initial_view.title.text
            if manual:
                await shell.learning.fetch_discovery()
                await settled(lambda: not shell.learning._storage_busy)
                await asyncio.sleep(.02)
                assert tally == ['context', 'manual']
                return
            click(shell.buttons['learning'])
            assert shell.active_tab == 'learning'
            view = shell.learning
            await settled(lambda: view._storage_ready)
            if not verified:
                await asyncio.sleep(.02)
                assert not tally, 'unverified active reader allowed the initial batch'
                status = AuthHeaderStatus('valid', 'separate draft result', GREEN, ok=True, user_id=OWNER)
                shell._render_auth_status(status)
                await asyncio.sleep(.02)
                assert not tally, 'draft header was incorrectly used as live authority'
                reader._verified_identity = OWNER
                shell._render_auth_status(status)
            await settled(lambda: tally == ['initial'])
    finally:
        if shell is not None:
            shell.close()
        client.delete()
        if shutdown_hooks:
            await shutdown_hooks[-1]()
        else:
            service.close()
