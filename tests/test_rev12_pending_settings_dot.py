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
from pixivvault_nicegui.native_profile_activation import NativeMediaStartup
from pixivvault_nicegui.saved_media_guard import CORRUPT
from pixivvault_nicegui.services import _APP_KEY
from test_h2_401_recovery import recovery


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['healthy', 'failed', 'known_corruption', 'novel_only_unknown'])
async def test_registered_native_pending_settings_has_one_reason_and_never_writes(
        tmp_path, recovery, monkeypatch, outcome):
    media_fails = outcome == 'failed'
    binding, local, shared, saved, _, sends, _, wire = recovery
    parent = tmp_path / 'save'
    parent.mkdir()
    history = (tmp_path / 'unmounted-old',) if outcome == 'novel_only_unknown' else ()
    snapshot = binding.store.update(save_parent=parent, previous_save_parents=history,
                                    expected_revision=binding.store.snapshot().revision)
    binding.launch_snapshot = snapshot
    local.shared_owner = shared
    prepare_native_storage_binding(local, parent)
    paths = provision_storage(snapshot, binding.store.root)
    bind_new_native_storage(local, parent)
    if outcome == 'novel_only_unknown':
        from test_native_novel_startup_isolation import seed
        seed(paths['novel_download_root'], 'ledger_mismatch')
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
        if outcome == 'known_corruption':
            service.media_startup.media_verification.mark('image', '123', CORRUPT,
                                                          generation=('receipt', 'digest'))

    def item(testid):
        return next(element for element in client.elements.values()
                    if element.props.get('data-testid') == testid)

    try:
        bootstrap.register_pages(desktop_enabled=True, native_profile=binding,
                                 managed_network_stop_scope=local, shared_network_stop_scope=shared,
                                 live_client=reader, pixiv_download_root=paths['pixiv_download_root'],
                                 preferences_root=paths['preferences_root'], startup_tab='download')
        service = getattr(app.state, _APP_KEY)
        monkeypatch.setattr(service, 'legacy_metadata_export_available', lambda: True)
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
            assert not item('preferences-backup-create').enabled
            assert not item('preferences-export-metadata').enabled
            assert pending.enabled_keys == frozenset()
            assert pending.controls and all(not control.enabled for control in pending.controls.values())
            assert not hasattr(pending.store, 'update')
            assert pending.pending_changes() == {}
            matching = [element for element in client.elements.values()
                        if getattr(element, 'text', '').startswith('保存データを確認中です。')
                        and element is not shell._startup_notice]
            assert len(matching) == 1
            label = item('preferences-readonly-reason')
            assert matching == [label]
            assert label.text == '保存データを確認中です。確認が終わるまで設定は閲覧のみになります'
            assert label.props['role'] == 'status'
            assert not any(str(element.props.get('data-testid', '')).startswith('preference-unavailable-')
                           for element in client.elements.values())
            assert service.preferences.snapshot() == before
            assert not sends and not forbidden

            key = 'meta_backfill_enabled'
            held_control = pending.controls[key]
            held_dialog = pending.dialog
            if not media_fails:
                concurrent = service.preferences.update({key: '0'}, expected_revision=before.revision)
            release.set()
            await asyncio.wait_for(finishing, 7)
            if media_fails:
                assert service.media_startup.failed and pending.opened
                failure_text = ('起動時の保存作品の確認に失敗しました。'
                                ' 設定は閲覧のみです。保存先の接続と状態を確認して再起動してください。')
                assert label.text == failure_text
                pending.close_dialog()
                shell.open_preferences()
                assert item('preferences-readonly-reason').text == failure_text
                assert all(not control.enabled for control in pending.controls.values())
                assert service.preferences.snapshot() == before
                return
            assert service.media_startup.ready and pending.opened
            assert label.text == '保存作品の確認が終わりました。このまま設定を変更できます'
            assert pending.dialog is held_dialog and pending.controls[key] is held_control
            assert item('preferences-backup-create').enabled
            assert item('preferences-export-metadata').enabled
            assert item('preferences-export-db').enabled
            assert callable(pending.export_legacy)
            assert callable(pending.pick_backup_folder)
            assert callable(pending.pick_external_viewer)
            assert pending.native_profile is not None and pending.following_sync is not None
            assert item('native-convert-zip').enabled
            assert item('preferences-automation-heading')
            assert not item('preferences-backup-unavailable').visible
            if outcome == 'novel_only_unknown':
                assert '台帳' in item('preferences-novel-notice').text
            assert held_control.enabled and held_control.value == concurrent.values[key]
            destination = tmp_path / 'backup'
            destination.mkdir()
            pending.backup_destination_input.set_value(str(destination))
            held_control.value = '1'
            original_generation = service.media_startup
            native = pending.native_profile
            picked_folders = []
            monkeypatch.setattr(native, 'pick_folder', lambda: picked_folders.append(True))
            next_generation = service.media_startup = NativeMediaStartup()
            next_generation.ready = True
            try:
                # The generation guard applies before the next UI timer tick.
                await pending.run_data_backup()
                await pending.run_metadata_export()
                await native.choose_folder()
                assert not list(destination.iterdir()) and not pending.export_message
                assert not picked_folders
                shell._sync_startup_preferences()
                assert not held_control.enabled and held_control.value == '1'
                assert not item('preferences-backup-create').enabled
                assert not item('preferences-export-metadata').enabled
                assert not pending.save()
                assert not hasattr(pending.store, 'update')
                assert pending.native_profile is None and pending.following_sync is None
                assert original_generation.settings_generation(service) is None
                next_generation.background_cancelled = True
                shell._sync_startup_preferences()
                assert not held_control.enabled and not pending.save()
                assert service.preferences.snapshot().values[key] == '0'
                replacement = service.media_startup = NativeMediaStartup()
                replacement.ready = replacement.background_done = True
                replacement.media_verification.finish_initialization()
                with monkeypatch.context() as no_sources:
                    def unavailable_backup():
                        if outcome == 'known_corruption':
                            raise PermissionError
                        return False
                    no_sources.setattr(service, 'lightweight_backup_available', unavailable_backup)
                    no_sources.setattr(service, 'legacy_metadata_export_available', lambda: False)
                    shell._sync_startup_preferences()
                    assert held_control.enabled and held_control.value == '1'
                    assert not item('preferences-backup-create').enabled
                    assert not item('preferences-export-metadata').enabled
                    assert not item('preferences-export-db').enabled
                    assert item('preferences-backup-unavailable').visible
                    assert ('読み取り権限' in item('preferences-backup-unavailable').text) == (outcome == 'known_corruption')
                assert pending.backup_destination_input.value == str(destination)
            finally:
                service.media_startup = original_generation
                shell._sync_startup_preferences()
            assert pending.save(), pending.status.text
            assert service.preferences.snapshot().values[key] == '1'
            await pending.run_data_backup()
            assert pending.backup_message.startswith('[完了]')
            assert list(destination.iterdir())
            opened_automation = []
            monkeypatch.setattr(shell.automation, 'open', lambda key, **options: opened_automation.append((key, options)))
            await shell._open_automation_from_settings('scheduler')
            assert not pending.opened and opened_automation == [('scheduler', {'from_settings': True})]
            shell.open_preferences()
            normal = shell.preferences_view
            assert normal.opened and normal.native_profile is not None
            assert callable(normal.create_backup)
            assert callable(normal.native_profile.convert_storage)
            assert item('native-convert-zip').enabled
            if outcome == 'novel_only_unknown':
                assert callable(normal.native_profile.change_save_folder)
                assert '台帳' in item('preferences-novel-notice').text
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
