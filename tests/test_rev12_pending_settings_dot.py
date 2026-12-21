"""Registered Native settings stay read-only while the media check is held."""
import asyncio
import socket
from threading import Event

import pytest
from httpx import ASGITransport, AsyncClient
from nicegui import Client, app, core

from pixivvault_nicegui import bootstrap, native_lifecycle, notifications
from pixivvault_nicegui.managed_network_stop_shared_transport import create_shared_profile_reader
from pixivvault_nicegui.managed_network_stop_storage_binding import bind_new_native_storage, prepare_native_storage_binding
from pixivvault_nicegui.native_profile import provision_storage
from pixivvault_nicegui.services import _APP_KEY
from test_h2_401_recovery import recovery


@pytest.mark.asyncio
@pytest.mark.parametrize('media_fails', [False, True])
async def test_registered_native_pending_settings_has_one_reason_and_never_writes(
        tmp_path, recovery, monkeypatch, media_fails):
    binding, local, shared, saved, _, sends, _, wire = recovery
    parent = tmp_path / 'save'
    parent.mkdir()
    snapshot = binding.store.update(save_parent=parent, expected_revision=binding.store.snapshot().revision)
    binding.launch_snapshot = snapshot
    local.shared_owner = shared
    prepare_native_storage_binding(local, parent)
    paths = provision_storage(snapshot, binding.store.root)
    bind_new_native_storage(local, parent)
    reader = create_shared_profile_reader(local, saved, shared.gate, transport=wire,
                                          shared_owner_check=shared._check_owner)
    forbidden = []

    def deny(*_args, **_kwargs):
        forbidden.append(True)
        raise AssertionError('unexpected physical network')

    monkeypatch.setattr(socket, 'getaddrinfo', deny)
    monkeypatch.setattr(socket.socket, 'connect', deny)
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    monkeypatch.setattr(native_lifecycle, 'bind_native_tray', lambda *_a, **_k: None)
    monkeypatch.setattr(notifications, 'windows_notifications_available', lambda: False)
    monkeypatch.setattr(bootstrap, '_registered', False)
    monkeypatch.setattr(app.state, _APP_KEY, None, raising=False)
    monkeypatch.setattr(app, 'config', type(app.config)())
    app.config.add_run_config(reload=False, title='PixivVault', viewport='width=device-width',
                              favicon=None, dark=False, language='ja', binding_refresh_interval=None,
                              reconnect_timeout=3.0, message_history_length=100,
                              tailwind=False, unocss=None, prod_js=False,
                              show_welcome_message=False, markdown=False)
    routes_count = len(app.router.routes)
    handler_count = len(app._shutdown_handlers)
    startup_count = len(app._startup_handlers)
    old_clients = frozenset(Client.instances)
    entered, release = Event(), Event()
    service = client = shell = finishing = None

    def hold_media():
        entered.set()
        assert release.wait(10), 'media verification test gate was not released'
        if media_fails:
            raise OSError('generated verification failure')

    def item(testid):
        return next(element for element in client.elements.values()
                    if element.props.get('data-testid') == testid)

    try:
        bootstrap.register_pages(desktop_enabled=True, native_profile=binding,
                                 managed_network_stop_scope=local, shared_network_stop_scope=shared,
                                 live_client=reader, pixiv_download_root=paths['pixiv_download_root'],
                                 preferences_root=paths['preferences_root'], startup_tab='download')
        service = getattr(app.state, _APP_KEY)
        service.media_startup.checks.append(hold_media)
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://pv.test') as http:
            assert (await http.get('/')).status_code == 200
        client = next(value for key, value in Client.instances.items()
                      if key not in old_clients and hasattr(value, 'pixivvault_shell'))
        shell = client.pixivvault_shell

        async def finish_startup():
            with client:
                await shell._finish_startup()
        with client:
            finishing = asyncio.create_task(finish_startup())
            assert await asyncio.to_thread(entered.wait, 2)
            assert not service.media_startup.ready
            before = service.preferences.snapshot()
            shell.open_preferences()
            pending = shell._startup_preferences_view
            assert pending.opened and pending.native_profile is None and pending.following_sync is None
            assert pending.enabled_keys == frozenset()
            assert pending.controls and all(not control.enabled for control in pending.controls.values())
            assert not hasattr(pending.store, 'update')
            assert pending.pending_changes() == {}
            matching = [element for element in client.elements.values()
                        if getattr(element, 'text', '').startswith(('保存作品を確認中', '保存作品の確認中'))
                        and element is not shell._startup_notice]
            assert len(matching) == 1
            label = item('preferences-readonly-reason')
            assert matching == [label]
            assert label.text == '保存作品を確認中のため、今は設定を見るだけです。'
            assert label.props['role'] == 'status'
            assert not any(str(element.props.get('data-testid', '')).startswith('preference-unavailable-')
                           for element in client.elements.values())
            assert service.preferences.snapshot() == before
            assert not sends and not forbidden

            release.set()
            await asyncio.wait_for(finishing, 7)
            if media_fails:
                assert service.media_startup.failed and pending.opened
                failure_text = '保存作品を確認できなかったため、設定は閲覧のみです。'
                assert label.text == failure_text
                pending.close_dialog()
                shell.open_preferences()
                assert item('preferences-readonly-reason').text == failure_text
                assert all(not control.enabled for control in pending.controls.values())
                assert service.preferences.snapshot() == before
                return
            assert service.media_startup.ready and pending.opened
            assert label.text == '保存作品の確認が終わりました。変更するには設定を開き直してください。'
            assert all(not control.enabled for control in pending.controls.values())
            pending.close_dialog()
            shell.open_preferences()
            normal = shell.preferences_view
            assert normal.opened and normal.native_profile is not None
            key = 'meta_backfill_enabled'
            assert key in normal.enabled_keys and normal.controls[key].enabled
            normal.controls[key].value = '0'
            assert normal.save()
            assert service.preferences.snapshot().values[key] == '0'
            assert not any(element.props.get('data-testid') == 'preferences-readonly-reason'
                           for element in normal.dialog.descendants())
            assert not forbidden
    finally:
        release.set()
        if finishing is not None:
            await asyncio.gather(finishing, return_exceptions=True)
        if shell is not None:
            shell.close()
        if client is not None:
            client.delete()
        if service is not None:
            await binding.drain_profile_checks()
            await asyncio.to_thread(service.close)
        del app.router.routes[routes_count:]
        del app._shutdown_handlers[handler_count:]
        del app._startup_handlers[startup_count:]
