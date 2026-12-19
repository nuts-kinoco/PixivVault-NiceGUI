import json
import os
import sys

import pytest

from pixivvault_nicegui import native_startup


@pytest.fixture
def launch_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    monkeypatch.setattr(native_startup, '_application_folder', lambda: tmp_path)
    monkeypatch.delenv('PIXIVVAULT_PROFILE_ROOT', raising=False)
    monkeypatch.delenv('PIXIVVAULT_LOCAL_CONSTANTS', raising=False)
    return tmp_path


def write_settings(folder, value):
    (folder / 'PixivVault.launch.json').write_text(json.dumps(value), encoding='utf-8')


def test_launch_file_selects_profile_constants_and_port(launch_folder):
    profile = launch_folder / 'profile'
    profile.mkdir()
    constants = launch_folder / 'constants.json'
    constants.write_text('{}', encoding='utf-8')
    write_settings(launch_folder, {'profile_root': str(profile), 'local_constants': str(constants), 'port': 22386})
    assert native_startup.native_entry_arguments([]) == ['--native', '--profile-root', str(profile), '--port', '22386']
    assert os.environ['PIXIVVAULT_LOCAL_CONSTANTS'] == str(constants)


def test_absent_file_keeps_default(launch_folder, monkeypatch):
    monkeypatch.setenv('LOCALAPPDATA', str(launch_folder))
    assert native_startup.native_entry_arguments([]) == ['--native', '--profile-root', str(launch_folder / 'PixivVault-NiceGUI-Profile')]


@pytest.mark.parametrize('payload', ['{', '{}', '{"profile_root": "relative"}',
                                   '{"profile_root": "missing"}', '[]'])
def test_bad_launch_file_fails_closed(launch_folder, payload):
    (launch_folder / 'PixivVault.launch.json').write_text(payload, encoding='utf-8')
    with pytest.raises(native_startup.NativeProfileLocationError, match='PixivVault.launch.json'):
        native_startup.native_entry_arguments([])


@pytest.mark.parametrize('key', ['profile_root', 'local_constants'])
def test_missing_absolute_target_fails_closed(launch_folder, key):
    settings = {'profile_root': str(launch_folder)}
    settings[key] = str(launch_folder / 'missing')
    write_settings(launch_folder, settings)
    with pytest.raises(native_startup.NativeProfileLocationError, match=key):
        native_startup.native_entry_arguments([])


@pytest.mark.parametrize('port', [True, 0, 65536, '22386'])
def test_invalid_port_fails_closed(launch_folder, port):
    write_settings(launch_folder, {'profile_root': str(launch_folder), 'port': port})
    with pytest.raises(native_startup.NativeProfileLocationError, match='port'):
        native_startup.native_entry_arguments([])


def test_environment_and_explicit_arguments_take_precedence(launch_folder, monkeypatch):
    constants = launch_folder / 'constants.json'
    constants.write_text('{}', encoding='utf-8')
    write_settings(launch_folder, {'profile_root': str(launch_folder), 'local_constants': str(constants), 'port': 22386})
    monkeypatch.setenv('PIXIVVAULT_PROFILE_ROOT', str(launch_folder / 'env'))
    monkeypatch.setenv('PIXIVVAULT_LOCAL_CONSTANTS', 'explicit')
    assert native_startup.native_entry_arguments([])[2] == str(launch_folder / 'env')
    assert os.environ['PIXIVVAULT_LOCAL_CONSTANTS'] == 'explicit'
    assert native_startup.native_entry_arguments(['--profile-root', 'cli']) == ['--profile-root', 'cli']


def test_second_owner_restores_and_never_acquires(monkeypatch):
    from pixivvault_nicegui import native_instance

    calls = []
    class Existing:
        def __init__(self, root):
            calls.append(('root', root))
        def acquire(self):
            calls.append('acquire')
            return False
        def restore_existing(self, timeout):
            calls.append('restore')
        def close(self):
            calls.append('close')

    monkeypatch.setattr(native_instance, 'NativeInstance', Existing)
    assert native_instance.claim_or_restore('same-profile') is None
    assert calls == [('root', 'same-profile'), 'acquire', 'restore']


def test_restore_failure_reports_existing_instance(monkeypatch):
    from pixivvault_nicegui import native_instance

    class Existing:
        def __init__(self, root): pass
        def acquire(self): return False
        def restore_existing(self, timeout): raise native_instance.NativeInstanceError()
        def close(self): pass

    monkeypatch.setattr(native_instance, 'NativeInstance', Existing)
    with pytest.raises(native_instance.NativeInstanceAlreadyRunning, match='すでに起動しています'):
        native_instance.claim_or_restore('same-profile')


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows file sharing semantics')
def test_same_profile_real_owner_handle_excludes_second(tmp_path):
    from pixivvault_nicegui.native_instance import NativeInstance
    from pixivvault_nicegui.native_profile import NativeProfileStore
    from pixivvault_nicegui.test_owner_runtime import isolated_test_workspace
    from test_first_local_start_20261114 import workspace

    with isolated_test_workspace(workspace(tmp_path)):
        root = tmp_path / 'profile'
        NativeProfileStore(root).close()
        first, second = NativeInstance(root), NativeInstance(root)
        try:
            assert first.acquire()
            assert not second.acquire()
        finally:
            second.close()
            first.close()
