"""AR: closed details must not hide actionable information or break controls."""
import asyncio

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.preferences_view import PreferencesView


def _find(view, testid):
    return next(node for node in view.dialog.descendants()
                if node._props.get('data-testid') == testid)


@pytest.mark.asyncio
@pytest.mark.parametrize("chooser", [True, False])
async def test_single_create_action_retains_visible_destination_and_restore_precautions(
        chooser, tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = ApplicationServices(1, preferences_root=tmp_path / 'preferences')
    dest = tmp_path / 'destination'
    dest.mkdir()
    client = Client(ui.page(f'/_ar_backup_{chooser}'))
    try:
        with client:
            view = PreferencesView(services.preferences,
                                   pick_backup_folder=(lambda: dest) if chooser else None,
                                   create_backup=services.create_lightweight_backup)
            view.open()
            summary = _find(view, 'preferences-backup-restore-summary')
            actions = ['終了', 'バックアップのコピー', '確認', '今のデータ一式', '退避', '差し替え']
            indices = [summary.text.index(action) for action in actions]
            assert indices == sorted(indices)
            assert '旧ライブラリ' in _find(view, 'preferences-backup-exclusions').text
            assert '取得' in _find(view, 'preferences-backup-description').text
            assert summary not in view.backup_restore_guide.descendants()
            details = _find(view, 'preferences-backup-destination-details')
            assert details.value is (not chooser)
            assert view.backup_pick_button in details.descendants()
            assert view.backup_button not in details.descendants()
            assert not view.backup_retry_folder_button.visible
            if not chooser:
                view.backup_destination_input.set_value(str(dest))
                details.close()
            await view.run_data_backup()
            assert view.backup_status.text.startswith('[完了]')
            assert not details.value
            selected = _find(view, 'preferences-backup-current')
            assert selected.visible and str(dest) in selected.text
            guidance = ''.join(getattr(n, 'text', '') for n in view.backup_restore_guide.descendants())
            for label in ('作成したファイルを確認しました', '保存した内容'):
                assert label in guidance and label in view.backup_status.text
            view.backup_destination_input.set_value('')
            assert not selected.visible
            assert not view.backup_restore_guide.value
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_specialist_controls_out_of_daily_path_but_available(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = ApplicationServices(1, preferences_root=tmp_path / 'preferences')
    client = Client(ui.page('/_ar_preferences'))
    try:
        with client:
            view = PreferencesView(services.preferences, visual_service=services)
            view.open()
            assert not view._visual_group.value
            assert '解析データだけ' in view.visual_clear.text
            network = _find(view, 'preferences-network-details')
            assert not network.value
            hidden = {key for key, field in view.controls.items() if field in network.descendants()}
            assert hidden == {'api_retry_count', 'download_interval', 'api_retry_wait',
                              'display_image_concurrency'}
            assert view.controls['auto_following_sync'] not in network.descendants()
            view.close_dialog()
            view.open(focus_key='api_retry_count')
            assert _find(view, 'preferences-network-details').value
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_folder_summary_tracks_active_not_just_selected_destination(tmp_path, monkeypatch):
    from pixivvault_nicegui.native_profile import NativeProfileStore
    from pixivvault_nicegui.native_startup import NativeProfileBinding

    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    store = NativeProfileStore(tmp_path / 'profile')
    active = tmp_path / 'configured'
    new = tmp_path / 'selected'
    active.mkdir()
    new.mkdir()
    store.update(save_parent=active, expected_revision=store.snapshot().revision)
    binding = NativeProfileBinding(store)
    client = Client(ui.page('/_ar_active_folder'))
    try:
        with client:
            view = binding.create_view(allow_auth=False)
            view.pick_folder = lambda: new
            view.open()
            assert '保存フォルダーの設定' in {getattr(n, 'text', '') for n in view.dialog.descendants()}
            # Originals now live directly in the selected folder.
            current = _find(view, 'native-profile-active-folder')
            change = _find(view, 'native-profile-change-folder')
            pending = _find(view, 'native-profile-pending-folder')
            assert current.text == str(active)
            assert not change.value and not pending.visible
            assert view.folder_button in change.descendants()
            change.open()
            await view.choose_folder()
            change.close()
            assert store.snapshot().save_parent == new
            assert current.text == str(active)
            assert pending.visible and str(new) in pending.text
            assert pending not in change.descendants()
            binding.launch_snapshot = store.snapshot()
            view._sync_values()
            assert current.text == str(new)
            assert not pending.visible
    finally:
        client.delete()
        binding.close()
        store.close()


@pytest.mark.asyncio
async def test_cancelled_backup_chooser_never_starts_or_reuses_a_backup(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = ApplicationServices(1, preferences_root=tmp_path / 'preferences')
    calls = []
    client = Client(ui.page('/_ar_cancelled'))
    try:
        with client:
            view = PreferencesView(services.preferences, create_backup=calls.append,
                                   pick_backup_folder=lambda: None)
            view.open()
            await view.run_data_backup()
            assert calls == [] and view.backup_destination == ''
            assert not view.backup_busy and not view.backup_failed
            assert not view.backup_status.text and view.backup_button.enabled
            assert not _find(view, 'preferences-backup-current').visible
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('has_source', [True, False])
async def test_native_expert_export_is_available_without_competing_with_backup(tmp_path, monkeypatch, has_source):
    from pixivvault_nicegui.native_profile import NativeProfileStore
    from pixivvault_nicegui.native_startup import NativeProfileBinding

    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = ApplicationServices(1, preferences_root=tmp_path / 'preferences')
    store = NativeProfileStore(tmp_path / 'profile')
    binding = NativeProfileBinding(store)
    client = Client(ui.page('/_ar_native_export'))
    try:
        with client:
            view = PreferencesView(services.preferences, native_profile=binding.create_view(allow_auth=False),
                                   create_backup=services.create_lightweight_backup,
                                   export_metadata=(lambda: None) if has_source else None)
            view.open()
            details = _find(view, 'preferences-export-details')
            assert _find(view, 'preferences-export-heading').text == 'エクスポート'
            assert not details.value
            assert view.backup_button not in details.descendants()
            assert view.export_metadata_button in details.descendants()
            assert _find(view, 'native-profile-active-folder').text == '未設定'
            assert _find(view, 'native-profile-change-folder').value
            details.open()
            assert view.export_metadata_button.enabled
            assert not view.export_images.value
            if not has_source:
                assert not view.export_button.enabled
                await view.run_metadata_export()
                assert view.export_status.text == "[失敗] データベースファイルが見つかりません（db_path=''）"
                assert view.export_metadata_button.enabled
                assert not (tmp_path / 'preferences' / 'exports').exists()
    finally:
        client.delete()
        binding.close()
        store.close()
        services.close()
