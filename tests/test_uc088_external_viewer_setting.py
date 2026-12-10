"""UC-088 acceptance tests: configurable external viewer with failure reason, settings link, and retry."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.desktop_integration import (
    DesktopActionRejected,
    DesktopIntegration,
    ExternalViewerError,
)
from pixivvault_nicegui.library_models import LibrarySnapshot, LibraryWork
from pixivvault_nicegui.local_media_adapter import ReadonlyLocalMediaCatalog
from pixivvault_nicegui.models import Artwork
from pixivvault_nicegui.preferences import SPEC_BY_KEY, PreferencesStore
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.library_view import LibraryView
from pixivvault_nicegui.ui.preferences_view import PreferencesView
from pixivvault_nicegui.ui.viewer_backup_view import ViewerBackupView
from test_ac_library_cover_20261119 import png


class RecordingRunner:
    """Mock launcher runner: never spawns real processes."""

    def __init__(self, *, fail_with=None):
        self.calls = []
        self.fail_with = fail_with

    def open_default(self, target):
        self.calls.append(('default', Path(target)))
        if self.fail_with is not None:
            raise self.fail_with

    def open_with(self, executable, target):
        self.calls.append(('with', Path(executable), Path(target)))
        if self.fail_with is not None:
            raise self.fail_with


def _setup_saved_work(tmp_path: Path, *, with_zip: bool = False):
    images_root = tmp_path / 'images'
    author_dir = images_root / 'Author(42)'
    author_dir.mkdir(parents=True)
    image_file = author_dir / 'Sample(101).png'
    image_file.write_bytes(png('blue'))
    target = image_file
    if with_zip:
        archive = images_root / 'Author(42).zip'
        with ZipFile(archive, 'w') as zf:
            zf.writestr('Sample(101).png', png('red'))
        target = archive
    return images_root, author_dir, target


def test_default_external_viewer_setting_preserves_legacy_lookup(tmp_path):
    assert SPEC_BY_KEY['external_viewer_path'].default == ''

    images_root, author_dir, zip_target = _setup_saved_work(tmp_path, with_zip=True)
    png_target = author_dir / 'Sample(101).png'
    program_files = tmp_path / 'ProgramFiles'
    honeyview = program_files / 'Honeyview' / 'Honeyview.exe'
    honeyview.parent.mkdir(parents=True)
    honeyview.write_bytes(b'MZ-stub')

    runner = RecordingRunner()
    desktop = DesktopIntegration(
        allowed_roots=(images_root,),
        launcher=runner,
        environment={'ProgramFiles': str(program_files)},
        external_viewer='',
    )
    desktop.open_saved(zip_target)
    desktop.open_saved(png_target)
    desktop.open_saved(author_dir)
    assert runner.calls == [
        ('with', honeyview, zip_target),
        ('default', png_target),
        ('default', author_dir),
    ]

    # Without Honeyview installed, ZIP falls back to OS default as before.
    runner_fallback = RecordingRunner()
    desktop_fallback = DesktopIntegration(
        allowed_roots=(images_root,),
        launcher=runner_fallback,
        environment={},
        external_viewer='',
    )
    desktop_fallback.open_saved(zip_target)
    assert runner_fallback.calls == [('default', zip_target)]


def test_invalid_external_viewer_paths_report_explicit_reasons(tmp_path):
    images_root, author_dir, png_target = _setup_saved_work(tmp_path, with_zip=False)
    missing = tmp_path / 'missing-viewer.exe'
    folder = tmp_path / 'viewer-dir'
    folder.mkdir()
    not_exe = tmp_path / 'readme.txt'
    not_exe.write_text('not executable', encoding='utf-8')
    valid_exe = tmp_path / 'viewer.exe'
    valid_exe.write_bytes(b'MZ-stub')

    for bad_path, expected_fragment in (
        (str(missing), '見つかりません'),
        (str(folder), 'フォルダではなく実行ファイル'),
        (str(not_exe), '実行ファイル'),
        ('relative\\viewer.exe', '絶対パス'),
    ):
        runner = RecordingRunner()
        desktop = DesktopIntegration(
            allowed_roots=(images_root,),
            launcher=runner,
            external_viewer=bad_path,
        )
        with pytest.raises(ExternalViewerError) as exc_info:
            desktop.open_saved(png_target)
        assert expected_fragment in str(exc_info.value)
        assert runner.calls == []
        # Opening a folder still uses OS default even if the external viewer path is broken.
        desktop.open_saved(author_dir)
        assert runner.calls == [('default', author_dir)]

    # Launch failure on a configured viewer reports an actionable ExternalViewerError.
    denied_runner = RecordingRunner(fail_with=PermissionError('access denied'))
    desktop_denied = DesktopIntegration(
        allowed_roots=(images_root,),
        launcher=denied_runner,
        external_viewer=str(valid_exe),
    )
    with pytest.raises(ExternalViewerError) as exc_info:
        desktop_denied.open_saved(png_target)
    assert '権限' in str(exc_info.value)

    oserr_runner = RecordingRunner(fail_with=OSError('bad binary'))
    desktop_oserr = DesktopIntegration(
        allowed_roots=(images_root,),
        launcher=oserr_runner,
        external_viewer=str(valid_exe),
    )
    with pytest.raises(ExternalViewerError) as exc_info:
        desktop_oserr.open_saved(png_target)
    assert '起動できませんでした' in str(exc_info.value)

    # Default mode launch failure keeps the original DesktopActionRejected message.
    default_fail_runner = RecordingRunner(fail_with=OSError('assoc failed'))
    desktop_default_fail = DesktopIntegration(
        allowed_roots=(images_root,),
        launcher=default_fail_runner,
        environment={},
    )
    with pytest.raises(DesktopActionRejected, match='ファイルを開けませんでした。') as exc_info:
        desktop_default_fail.open_saved(png_target)
    assert not isinstance(exc_info.value, ExternalViewerError)


@pytest.mark.asyncio
async def test_uc088_invalid_path_failure_fix_in_settings_and_retry_same_work(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    images_root, _author_dir, png_target = _setup_saved_work(tmp_path, with_zip=False)
    prefs_root = tmp_path / 'prefs'
    invalid_viewer = tmp_path / 'does-not-exist-viewer.exe'
    valid_viewer = tmp_path / 'custom-viewer.exe'
    valid_viewer.write_bytes(b'MZ-stub')

    runner = RecordingRunner()
    desktop = DesktopIntegration(allowed_roots=(images_root,), launcher=runner, environment={})
    services = ApplicationServices(
        1,
        desktop=desktop,
        preferences_root=prefs_root,
    )
    services.library = LibrarySnapshot(
        (LibraryWork(Artwork('101', 'テスト作品', '作者A', author_id='42', page_count=1), '42'),)
    )
    services.library_image_root = images_root
    services.images.publish(ReadonlyLocalMediaCatalog(images_root, services.library), None)

    assert 'external_viewer_path' in services.preference_consumers()

    client = Client(ui.page('/_uc088_acceptance'))
    try:
        with client:
            prefs_view = PreferencesView(
                services.preferences,
                enabled_keys=services.preference_consumers(),
                on_change=services.apply_preferences,
                desktop=services.desktop,
            )
            opened_focus = []

            def open_settings(*, focus_key=None):
                opened_focus.append(focus_key)
                prefs_view.open(focus_key=focus_key)

            view = LibraryView(services, on_open_preferences=open_settings)

            # 1. Configure an invalid external viewer path in settings.
            prefs_view.open()
            control = prefs_view.controls['external_viewer_path']
            assert control.enabled
            assert control.value == ''
            control.set_value(str(invalid_viewer))
            assert prefs_view.save() is True
            prefs_view.close_dialog()
            assert services.preferences.get_setting('external_viewer_path') == str(invalid_viewer)

            # 2. Navigate to the author's works and open the work in the in-app viewer too.
            view.open_author('42', view._author_session)
            assert view.state.selected_author_id == '42'
            view.open_page('101', 0, view.state.generation, view._page_session)
            assert view._viewer_state.viewer_open is True
            assert view._viewer_state.selected_id == '101'
            assert view._viewer_state.selected_page == 0

            # 3. Try opening the work in the external viewer -> fails with reason + settings action.
            await view.open_external('101', 0, view.state.generation, view._page_session)
            assert runner.calls == []
            assert view.external_viewer_banner.visible is True
            assert '見つかりません' in view.external_viewer_message.text
            assert view.external_viewer_settings_button.visible is True
            assert view.external_viewer_settings_button.enabled is True
            assert view.external_viewer_retry_button.visible is True
            # Viewer and library selection state must remain intact.
            assert view.state.selected_author_id == '42'
            assert view._viewer_state.viewer_open is True
            assert view._viewer_state.selected_id == '101'
            assert view._viewer_state.selected_page == 0

            # 4. Follow the link to settings, fix the executable path, save, and close.
            view._open_external_viewer_settings()
            assert opened_focus == ['external_viewer_path']
            assert prefs_view.opened is True
            prefs_view.controls['external_viewer_path'].set_value(str(valid_viewer))
            prefs_view.close_dialog()
            assert prefs_view.opened is False
            assert services.preferences.get_setting('external_viewer_path') == str(valid_viewer)

            # Viewer state is still intact after returning from settings.
            assert view.state.selected_author_id == '42'
            assert view._viewer_state.viewer_open is True
            assert view._viewer_state.selected_id == '101'
            assert view._viewer_state.selected_page == 0

            # 5. Retry from the same work -> launches via mock runner and clears the alert.
            await view.retry_external_open()
            assert runner.calls == [('with', valid_viewer, png_target)]
            assert view.external_viewer_banner.visible is False
            assert view._viewer_state.viewer_open is True
            assert view._viewer_state.selected_id == '101'

            # 6. Clear back to automatic lookup via settings and verify default behavior resumes.
            prefs_view.open()
            prefs_view.clear_external_viewer()
            assert prefs_view.controls['external_viewer_path'].value == ''
            prefs_view.close_dialog()
            assert services.preferences.get_setting('external_viewer_path') == ''

            await view.open_external('101', 0, view.state.generation, view._page_session)
            assert runner.calls[-1] == ('default', png_target)

            view.close()
            prefs_view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_backup_view_shows_reason_and_settings_action_on_external_viewer_error(tmp_path):
    opened = []

    async def fail_open(_manifest):
        raise ExternalViewerError('指定された外部ビューアが見つかりません。実行ファイルのパスを設定し直してください。')

    services = SimpleNamespace(
        desktop=object(),
        recent_viewer_backups=lambda: ([{'author_id': '1', 'author_name': 'A', 'thumbnail': '', 'manifest': 'm1'}], []),
        open_viewer_backup=fail_open,
    )
    client = Client(ui.page('/_uc088_backup'))
    try:
        with client:
            view = ViewerBackupView(services, on_open_preferences=lambda *, focus_key=None: opened.append(focus_key))
            view.active = True
            view.rows = [{'author_id': '1', 'author_name': 'A', 'thumbnail': '', 'manifest': 'm1'}]
            await view.open_saved('m1', view.epoch)
            assert '見つかりません' in view.status.text
            assert view.external_viewer_settings_button.visible is True
            view._open_external_viewer_settings()
            assert opened == ['external_viewer_path']
            view.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_shell_wires_library_external_viewer_error_to_preferences_and_retry(tmp_path, monkeypatch):
    from pixivvault_nicegui.ui.shell import DemoShell

    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    images_root, _author_dir, zip_target = _setup_saved_work(tmp_path, with_zip=True)
    prefs_root = tmp_path / 'prefs'
    invalid_viewer = tmp_path / 'gone-viewer.exe'
    valid_viewer = tmp_path / 'picked-viewer.exe'
    valid_viewer.write_bytes(b'MZ-stub')

    runner = RecordingRunner()
    desktop = DesktopIntegration(allowed_roots=(images_root,), launcher=runner, environment={})
    services = ApplicationServices(1, desktop=desktop, preferences_root=prefs_root)
    services.library = LibrarySnapshot(
        (LibraryWork(Artwork('101', 'ZIP作品', '作者Z', author_id='42', page_count=1), '42'),)
    )
    services.library_image_root = images_root
    services.images.publish(ReadonlyLocalMediaCatalog(images_root, services.library), None)
    services.preferences.set_setting('external_viewer_path', str(invalid_viewer))

    client = Client(ui.page('/_uc088_shell'))
    try:
        with client:
            shell = DemoShell(services, track_client=False)
            shell.show('library')
            library = shell.library
            assert library is not None

            author = library.state.visible_authors[0]
            await library.open_author_saved(author, library._author_session, None)
            assert runner.calls == []
            assert library.external_viewer_banner.visible is True
            assert '見つかりません' in library.external_viewer_message.text

            # Navigate to settings via the banner button wired by DemoShell.
            library._open_external_viewer_settings()
            assert shell.preferences_view is not None and shell.preferences_view.opened is True

            # Verify picker helper updates the field and persists on close.
            shell.preferences_view.pick_external_viewer = lambda: valid_viewer
            await shell.preferences_view.choose_external_viewer()
            assert shell.preferences_view.controls['external_viewer_path'].value == str(valid_viewer)
            shell.preferences_view.close_dialog()
            assert services.preferences.get_setting('external_viewer_path') == str(valid_viewer)

            # Retry the same author's saved ZIP from the library banner.
            await library.retry_external_open()
            assert runner.calls == [('with', valid_viewer, zip_target)]
            assert library.external_viewer_banner.visible is False
            shell.close()
    finally:
        client.delete()
        services.close()

