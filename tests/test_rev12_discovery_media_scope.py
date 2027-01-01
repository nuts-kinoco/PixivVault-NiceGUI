"""Native register_pages + real Discovery storage/image registry; synthetic fixtures only."""
import asyncio
import socket
from threading import Event
from types import SimpleNamespace
from io import BytesIO
from urllib.parse import urlsplit, parse_qs

from nicegui import Client, app, core, ui
from nicegui.app.app import State
from nicegui.elements.timer import Timer
from PIL import Image
import pytest

from pixivvault_nicegui import bootstrap, native_lifecycle, services as sv, notifications, saved_folders
from pixivvault_nicegui import managed_network_stop_profile_scope as scopes
from pixivvault_nicegui import managed_network_stop_startup as stop_startup
from pixivvault_nicegui.discovery_learning import DiscoveryLearningService
from pixivvault_nicegui.native_profile import NativeProfileStore
from pixivvault_nicegui.native_startup import NativeProfileBinding
from pixivvault_nicegui.request_policy import request_checkpoint
from test_rev5_discovery_intent import Reader, ScopeShape, OWNER, click, settled
from z_learning_support_20261118 import candidate, seed_candidates


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ('unverified', 'leave', 'epoch', 'owner', 'prefetch-epoch',
                                  'prefetch-leave', 'prefetch-reentry'))
async def test_retained_discovery_media_requires_current_voluntary_native_open(tmp_path, monkeypatch, mode):
    real_network = []
    stub_dispatch = []
    def deny(*a, **k):
        real_network.append('physical network')
        pytest.fail('physical network forbidden')
    for hook in ('connect', 'connect_ex', 'sendto'):
        monkeypatch.setattr(socket.socket, hook, deny)
    monkeypatch.setattr(socket, 'getaddrinfo', deny)
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    async def no_browser_timer(self):
        return False
    monkeypatch.setattr(Timer, '_can_start', no_browser_timer)
    monkeypatch.setattr(app, '_state', State.STARTED)
    monkeypatch.setattr(app.state, sv._APP_KEY, None, raising=False)
    monkeypatch.setattr(bootstrap, '_registered', False)
    monkeypatch.delenv('PV_SYNTHETIC_BROWSER_OWNER_NONCE', raising=False)
    monkeypatch.setattr(app, 'get', lambda *a, **k: lambda f: f)
    monkeypatch.setattr(app, 'post', lambda *a, **k: lambda f: f)
    monkeypatch.setattr(app, 'on_startup', lambda _: None)
    monkeypatch.setattr(app, 'on_shutdown', lambda _: None)
    monkeypatch.setattr(notifications, 'windows_notifications_available', lambda: False)
    monkeypatch.setattr(native_lifecycle, 'bind_native_tray', lambda *a, **k: None)
    monkeypatch.setattr(saved_folders, 'desktop_saved_roots', lambda *a: ())
    monkeypatch.setattr(scopes, 'ManagedProfileNetworkStopScope', ScopeShape)
    monkeypatch.setattr(stop_startup, 'attach_selected_histories', lambda *a: None)
    pixiv = Reader(mode != 'unverified')
    stream = BytesIO()
    Image.new('RGB', (16, 8), (4, 8, 16)).save(stream, format='PNG')
    png = stream.getvalue()
    entered, release = Event(), Event()
    def get_pages(wid):
        request_checkpoint()
        if wid == '1001' and mode.startswith('prefetch-'):
            entered.set()
            assert release.wait(8)
            request_checkpoint()
        stub_dispatch.append(('pages', wid))
        return (f'https://i.pximg.net/non-network/{wid}.png',)
    def get_image(url):
        request_checkpoint()
        stub_dispatch.append(('image', url))
        return png
    pixiv.get_artwork_pages = get_pages
    pixiv.get_image_bytes = get_image
    async def no_initial(self, _, *, is_current):
        return None
    monkeypatch.setattr(DiscoveryLearningService, 'initialize_once', no_initial)
    real_page = ui.page
    pages = {}
    def register_page(route, **kw):
        def capture(handler):
            pages[route] = handler
            return real_page(route)(handler)
        return capture
    monkeypatch.setattr(ui, 'page', register_page)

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
    bootstrap.register_pages(live_client=pixiv, discovery_root=tmp_path / 'discovery',
        preferences_root=tmp_path / 'preferences', pixiv_download_root=tmp_path / 'managed',
        startup_tab='download', native_profile=profile, managed_network_stop_scope=scope,
        shared_network_stop_scope=shared, desktop_enabled=True)
    service = sv.get_services(app)
    seed_candidates(service.discovery, [candidate(i) for i in range(2)])
    client = Client(real_page('/_rev12_discovery'))
    shell = None
    try:
        with client:
            await pages['/']()
            shell = client.pixivvault_shell
            connected = next(fn for fn in client.connect_handlers if getattr(fn,'__name__','') == '_finish_startup')
            await connected()
            assert service.media_startup.ready
            click(shell.buttons['learning'])
            view = shell.learning
            await settled(lambda: view._storage_ready and not view._storage_busy)
            assert view.state.current_artwork.work_id == '1000'

            def token_from_url():
                return parse_qs(urlsplit(view._image_url).query)['catalog'][0]
            if mode == 'unverified':
                view.refresh()
                view.request_image()
                view.refresh_prefetch()
                assert not view.picture.visible and not view._image_url
                assert view._prefetch is None and not stub_dispatch
                pixiv._verified_identity = OWNER
                pixiv._auth_epoch += 1
                view.discovery_auth_changed()
            assert view._image_url and view.picture.visible
            token = token_from_url()
            blob = await asyncio.to_thread(service.images.get_versioned, token, '1000', 0, 'view')
            assert blob.media_type == 'image/png'
            approved = list(stub_dispatch)
            assert any(kind == 'image' for kind, _ in approved)

            if mode.startswith('prefetch-'):
                view._on_loaded(SimpleNamespace(args=view._image_url))
                assert await asyncio.to_thread(entered.wait, 3), 'real prefetch never started'
                owned_task = view._prefetch_task
                if mode == 'prefetch-epoch':
                    pixiv._auth_epoch += 1
                else:
                    src, request_id = view.picture.props['src'], view.picture.props['request_id']
                    click(shell.buttons['download'])
                    if mode == 'prefetch-reentry':
                        click(shell.buttons['learning'])
                        assert shell.learning is view and view.picture.visible
                        assert (view.picture.props['src'], view.picture.props['request_id']) == (src, request_id)
                        assert view.buttons['like'].enabled
                        with pytest.raises((ValueError, RuntimeError)):
                            await asyncio.to_thread(service.images.get_versioned, token, '1000', 0, 'view')
                release.set()
                await asyncio.wait_for(owned_task, 4)
                assert stub_dispatch == approved
                assert not real_network
                print({'mode':mode,'stop_before_send':True,'physical_network':real_network})
                return

            if mode == 'leave':
                click(shell.buttons['download'])
            elif mode == 'epoch':
                pixiv._auth_epoch += 1
            elif mode == 'owner':
                pixiv._verified_identity = '53'
                pixiv._auth_epoch += 1
            else:
                assert not real_network
                return

            # No auth/header callback runs between invalidating scope and this
            # subsequent provider read. Existing owned aliases fail closed.
            with pytest.raises((ValueError, RuntimeError)):
                await asyncio.to_thread(service.images.get_versioned, token, '1000', 0, 'view')
            view.discovery_auth_changed()
            view.refresh_prefetch()
            assert not view._image_url and view._prefetch is None
            assert stub_dispatch == approved
            if mode == 'leave':
                click(shell.buttons['learning'])
                assert view.picture.visible and token_from_url() != token
                await asyncio.to_thread(service.images.get_versioned, token_from_url(), '1000', 0, 'view')
            elif mode == 'owner':
                click(shell.buttons['download'])
                click(shell.buttons['learning'])
                assert not view.picture.visible and not view._image_url
            assert not real_network
            print({'mode':mode,'initial_work':'1000','allowed_stub':approved,
                   'remaining_stub':stub_dispatch,'physical_network':real_network})
    finally:
        release.set()
        if shell is not None and not shell.closed:
            shell.close()
        client.delete()
        await profile.drain_profile_checks()
        service.close()
        profile.close()
