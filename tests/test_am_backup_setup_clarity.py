"""AM UI checks. No browser, display, credentials, or work media."""
import asyncio
from types import SimpleNamespace

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.lightweight_backup import LightweightBackupError, list_valid_backups
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.native_profile_view import NativeProfileView
from pixivvault_nicegui.ui.preferences_view import PreferencesView


def _element(view, testid):
    return next(node for node in view.dialog.descendants()
                if node._props.get('data-testid') == testid)


@pytest.mark.asyncio
async def test_am_native_candidate_is_not_presented_as_saved_parent(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    client = Client(ui.page('/_am_native_parent'))
    try:
        with client:
            profile = NativeProfileView(SimpleNamespace(root=tmp_path))
            profile.import_cookie = object()
            profile.default_parent = tmp_path / 'suggested'
            profile.folder_value = ui.label()
            profile._sync_values()
            assert profile.folder_value.text.startswith('未設定')
            assert str(profile.default_parent) not in profile.folder_value.text
            profile.draft_parent = tmp_path / 'chosen'
            profile._sync_values()
            assert profile.folder_value.text == str(profile.draft_parent)
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_am_backup_copy_and_closed_restore_guide_preserve_real_backup(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = ApplicationServices(1, preferences_root=tmp_path / 'preferences')
    dest = tmp_path / 'destination'
    dest.mkdir()
    kept = dest / 'keep.txt'
    kept.write_text('unchanged', encoding='utf-8')
    client = Client(ui.page('/_am_backup_copy'))
    try:
        with client:
            view = PreferencesView(services.preferences, create_backup=services.create_lightweight_backup)
            view.open()
            description = _element(view, 'preferences-backup-description').text
            excludes = _element(view, 'preferences-backup-exclusions').text
            assert 'アプリの設定' in description
            assert '画像ファイル本体' in excludes and 'ログイン情報' in excludes
            assert not any(word in description + excludes for word in ('台帳', '索引', '世代', 'ジョブ履歴', '軽量データ', 'manifest'))
            guide = _element(view, 'preferences-backup-restore-guide')
            advanced = _element(view, 'preferences-backup-restore-advanced')
            assert not guide.value and not advanced.value
            view.backup_destination_input.set_value(str(dest))
            await view.run_data_backup()
            assert view.backup_status.text.startswith('[完了]')
            assert '作成したファイルを確認しました' in view.backup_status.text
            assert 'manifest' not in view.backup_status.text
            assert '復元のしかた' in view.backup_status.text
            assert not guide.value and not advanced.value
            # A guide opened by the user stays open after another backup.
            guide.set_value(True)
            await view.run_data_backup()
            assert guide.value and not advanced.value
        assert len(list_valid_backups(dest)) == 2
        assert kept.read_text(encoding='utf-8') == 'unchanged'
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_am_failed_verification_keeps_safe_retry_and_plain_reason(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = ApplicationServices(1, preferences_root=tmp_path / 'preferences')
    client = Client(ui.page('/_am_backup_error'))
    def failed(_):
        raise LightweightBackupError('verification_failed', 'manifest のハッシュ照合に失敗しました。', cleanup_failed=True)
    try:
        with client:
            view = PreferencesView(services.preferences, create_backup=failed)
            view.open()
            view.backup_destination_input.set_value(str(tmp_path))
            await view.run_data_backup()
            assert view.backup_failed
            assert '作成したファイルの確認に失敗しました' in view.backup_status.text
            assert '使わないでください' in view.backup_status.text
            assert 'manifest' not in view.backup_status.text and 'ハッシュ' not in view.backup_status.text
    finally:
        client.delete()
        services.close()


@pytest.mark.parametrize(('detail', 'plain'), (
    ('リンクやreparse pointを含む保存先は移動できません。', '特殊なファイルやフォルダー'),
    ('参照先を確認できないハードリンクが含まれています。', '別の場所と共有されているファイル'),
    ('元の保存先の所有バインディングが一致しません。', '保存先の管理記録'),
    ('コピー後のハッシュ検証に失敗しました。', 'ファイル内容の照合'),
))
@pytest.mark.asyncio
async def test_am_unmovable_source_keeps_choice_and_explains_blocker(tmp_path, monkeypatch, detail, plain):
    from pixivvault_nicegui.native_storage_move import StorageMoveError
    from pixivvault_nicegui.ui import native_profile_view as panel

    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    old, new = tmp_path / 'old', tmp_path / 'new'
    def refuse(*_args, **_kwargs):
        raise StorageMoveError(detail)
    monkeypatch.setattr(panel, 'has_existing_storage_data', lambda parent: parent == old)
    monkeypatch.setattr(panel, 'inspect_storage_move', refuse)
    client = Client(ui.page('/_am_storage_message'))
    try:
        with client:
            view = panel.NativeProfileView(SimpleNamespace(root=tmp_path))
            view.snapshot = SimpleNamespace(save_parent=old)
            view.draft_parent = old
            view.status = ui.label()
            view._active = True
            async def pick(_):
                return new
            view._choose = pick
            view.move_profile_storage = lambda *_args: pytest.fail('failed preview must not copy')
            await view.choose_storage_move()
            assert plain in view.status.text
            assert detail not in view.status.text
            assert view.draft_parent == old and view.move_dialog is None
            assert not old.exists() and not new.exists()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_ordinary_folder_selection_skips_move_inspection(tmp_path, monkeypatch):
    from pixivvault_nicegui.ui import native_profile_view as panel

    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    old, new = tmp_path / 'old', tmp_path / 'new'
    monkeypatch.setattr(panel, 'has_existing_storage_data',
                        lambda *_: pytest.fail('ordinary selection must not inventory the old folder'))
    monkeypatch.setattr(panel, 'inspect_storage_move',
                        lambda *_: pytest.fail('ordinary selection must not enter migration preflight'))
    client = Client(ui.page('/_am_storage_switch'))
    try:
        with client:
            view = panel.NativeProfileView(SimpleNamespace(root=tmp_path))
            view.snapshot = SimpleNamespace(save_parent=old)
            view.draft_parent = old
            view.status = ui.label()
            view._active = True
            saved = []
            async def pick(_):
                return new
            async def save():
                saved.append(view.draft_parent)
            view._choose = pick
            view._save_folder = save
            await view.choose_folder()
            assert saved == [new]
            assert view.move_dialog is None
            assert not old.exists() and not new.exists()
    finally:
        client.delete()
