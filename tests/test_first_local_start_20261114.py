from pathlib import Path
import os

import pytest

from pixivvault_nicegui import bootstrap, managed_network_stop_shared_scope as shared
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateStorageError
from pixivvault_nicegui.native_profile import NativeProfileStore
from pixivvault_nicegui.test_owner_runtime import isolated_test_workspace
from test_stage5_r1_native_first_draft_shared import _stub_native


def workspace(tmp_path):
    (tmp_path / '.pixivvault-isolated-test-workspace').write_bytes(
        b'PixivVault isolated source test workspace v1\n')
    return tmp_path


def test_exact_empty_test_workspace_opens_normal_page_on_both_launches(tmp_path, monkeypatch):
    calls, recovered, registered = _stub_native(monkeypatch)
    with isolated_test_workspace(workspace(tmp_path)):
        for _ in range(2):
            assert bootstrap.main(['--native', '--profile-root', str(tmp_path/'profile')]) == 0
            assert shared.open_existing_windows_user_stop().root == tmp_path/'shared-stop-owner'
        assert len(calls) == len(registered) == 2 and not recovered
        for kwargs in registered:
            assert kwargs['pixiv_actions_mode'] == 'preferences'
            binding = kwargs['native_profile']
            assert binding.auth_stop_required and binding.auth_shared_stop_required
            assert binding.shared_network_stop_scope is not None
            assert not binding.shared_network_stop_scope.gate.snapshot().blocked
        snap = NativeProfileStore.peek(tmp_path/'profile')
        assert snap.revision == 0 and snap.cookie_file is None and snap.save_parent is None


@pytest.mark.skipif(os.name != 'nt', reason='Windows protocol command')
def test_protocol_registration_points_to_source_entry_usable_without_pythonpath(tmp_path, monkeypatch):
    import subprocess

    _, recovered, registered = _stub_native(monkeypatch)
    with isolated_test_workspace(workspace(tmp_path)):
        assert bootstrap.main(['--native', '--no-extension-bridge',
                               '--profile-root', str(tmp_path / 'profile')]) == 0
    assert not recovered
    command = registered[0]['protocol_command']
    assert '--no-extension-bridge' in command
    assert command.endswith(' -- "%1"')
    assert str(tmp_path / 'profile') in command
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1')
    env.pop('PYTHONPATH', None)
    from json import loads

    completed = subprocess.run(command.removesuffix(' -- "%1"') + ' --check -- "pixivvault://start"',
                               cwd=tmp_path, env=env, capture_output=True, timeout=30)
    assert completed.returncode == 0
    info = loads(completed.stdout)
    assert info['native_requested'] and info['pixiv_actions_policy'] == 'preferences'
    assert (tmp_path / 'profile' / 'logs' / 'crash_log.txt').is_file()


@pytest.mark.parametrize('existing_shared_owner', [False, True])
def test_uri_cold_start_prepares_the_owned_s_drive_runtime(tmp_path, monkeypatch, existing_shared_owner):
    import tempfile
    from pathlib import PureWindowsPath
    from pixivvault_nicegui import native_startup

    profile = tmp_path / 'standalone profile'
    store = NativeProfileStore(profile)
    store.close()
    probes = []
    monkeypatch.setattr(shared, 'shared_owner_root',
                        lambda: PureWindowsPath('C:/synthetic/shared-owner'))

    def open_existing():
        probes.append(True)
        if not existing_shared_owner:
            raise shared.SharedStopOwnerAbsent('synthetic missing owner')

    monkeypatch.setattr(shared, 'open_existing_windows_user_stop', open_existing)
    for key in ('TEMP', 'TMP', 'TMPDIR', 'NICEGUI_STORAGE_PATH', 'WEBVIEW2_USER_DATA_FOLDER'):
        monkeypatch.setenv(key, str(tmp_path / 'previous-environment'))
    monkeypatch.setattr(tempfile, 'tempdir', tempfile.tempdir)
    if not existing_shared_owner:
        with pytest.raises(shared.SharedStopOwnerAbsent):
            native_startup.prepare_uri_runtime(profile)
        assert not (profile / 'runtime').exists()
    else:
        native_startup.prepare_uri_runtime(profile)
        runtime = profile / 'runtime'
        assert runtime.is_dir()
        assert Path(tempfile.gettempdir()) == runtime
        assert Path(os.environ['NICEGUI_STORAGE_PATH']) == runtime / 'nicegui'
        assert Path(os.environ['WEBVIEW2_USER_DATA_FOLDER']) == runtime / 'webview2'
    assert probes == [True]


@pytest.mark.parametrize('failure', ['empty-owner', 'permission', 'io'])
def test_existing_or_unreadable_owner_is_not_absent(tmp_path, monkeypatch, failure):
    calls, recovered, registered = _stub_native(monkeypatch)
    root = tmp_path/'shared-stop-owner'
    root.mkdir()
    if failure != 'empty-owner':
        actual = Path.lstat
        def lstat(path, *a, **kw):
            if path == root:
                raise PermissionError('synthetic') if failure == 'permission' else OSError('synthetic')
            return actual(path, *a, **kw)
        monkeypatch.setattr(Path, 'lstat', lstat)
    with isolated_test_workspace(workspace(tmp_path)):
        assert bootstrap.main(['--native', '--profile-root', str(tmp_path/'profile')]) == 0
    assert len(calls) == len(recovered) == 1 and not registered
    assert recovered[0][1] == {'stop_migration_required': True}


@pytest.mark.asyncio
async def test_unwired_shared_owner_never_authorizes_draft_auth(tmp_path, monkeypatch):
    calls, recovered, registered = _stub_native(monkeypatch)
    with isolated_test_workspace(workspace(tmp_path)):
        assert bootstrap.main(['--native', '--profile-root', str(tmp_path/'profile')]) == 0
        binding = registered[0]['native_profile']
        # main closes the binding at exit; reopen only the synthetic profile.
        from pixivvault_nicegui.native_startup import NativeProfileBinding
        from pixivvault_nicegui.managed_network_stop_profile_scope import ManagedProfileNetworkStopScope
        fresh = NativeProfileBinding(NativeProfileStore(tmp_path/'profile'))
        fresh.auth_stop_required = fresh.auth_shared_stop_required = True
        fresh.managed_network_stop_scope = ManagedProfileNetworkStopScope(tmp_path/'profile')
        try:
            assert not await fresh.verify_auth(tmp_path/'missing-synthetic-cookie.txt')
            assert not shared.open_existing_windows_user_stop().gate.snapshot().blocked
        finally:
            fresh.close()


def test_first_local_start_connects_real_services_and_settings(tmp_path, monkeypatch):
    from nicegui import app, ui, Client
    from nicegui.page import page as Page
    from pixivvault_nicegui.services import _APP_KEY
    original_register = bootstrap.register_pages
    calls, recovered, registered = _stub_native(monkeypatch)
    monkeypatch.setattr(bootstrap, 'register_pages', original_register)
    # Restore the singleton after this real registration. Its service closes
    # when the mocked window returns and must not leak into the next launch.
    monkeypatch.setattr(bootstrap, '_registered', False)
    monkeypatch.setattr(app.state, _APP_KEY, None, raising=False)
    inspected = []
    def run(**kwargs):
        service = getattr(app.state, _APP_KEY)
        assert service.native_profile is not None
        assert service.live_client is None
        client = Client(Page('/first-local-settings'))
        view = None
        try:
            with client:
                view = service.native_profile.create_view()
                view.build()
            inspected.append(True)
        finally:
            if view is not None:
                view.close()
            client.delete()
    monkeypatch.setattr(ui, 'run', run)
    with isolated_test_workspace(workspace(tmp_path)):
        assert bootstrap.main(['--native', '--profile-root', str(tmp_path/'profile')]) == 0
        assert not shared.open_existing_windows_user_stop().gate.snapshot().blocked
    assert inspected == [True] and recovered == []


@pytest.mark.parametrize('status', [401, 403, 429])
def test_local_screen_does_not_clear_existing_profile_stop(tmp_path, monkeypatch, status):
    from pixivvault_nicegui.managed_network_stop_profile_scope import ManagedProfileNetworkStopScope
    calls, recovered, registered = _stub_native(monkeypatch)
    with isolated_test_workspace(workspace(tmp_path)):
        root = tmp_path/'profile'
        NativeProfileStore(root).close()
        scope = ManagedProfileNetworkStopScope(root)
        scope.gate.trip(status)
        before = {p.name:p.read_bytes() for p in root.iterdir() if p.is_file()}
        assert bootstrap.main(['--native', '--profile-root', str(root)]) == 0
        state = ManagedProfileNetworkStopScope(root).gate.snapshot()
        assert state.blocked and state.status_code == status
        after = {p.name:p.read_bytes() for p in root.iterdir() if p.is_file()}
        assert before == {name:after[name] for name in before}
        assert set(after) - set(before) <= {'.pixivvault-native-instance-v1.json'}
        assert shared.open_existing_windows_user_stop().gate.snapshot().status_code == status
    assert len(registered) == 1 and recovered == []


def test_damaged_profile_history_still_requires_recovery(tmp_path, monkeypatch):
    from pixivvault_nicegui.managed_network_stop_profile_scope import ManagedProfileNetworkStopScope
    calls, recovered, registered = _stub_native(monkeypatch)
    with isolated_test_workspace(workspace(tmp_path)):
        root = tmp_path/'profile'
        NativeProfileStore(root).close()
        scope = ManagedProfileNetworkStopScope(root)
        scope.gate.path.write_bytes(b'generated damaged history')
        before = {p.name:p.read_bytes() for p in root.iterdir() if p.is_file()}
        assert bootstrap.main(['--native', '--profile-root', str(root)]) == 0
        after = {p.name:p.read_bytes() for p in root.iterdir() if p.is_file()}
        assert before == {name:after[name] for name in before}
        assert set(after) - set(before) <= {'.pixivvault-native-instance-v1.json'}
    assert not registered and recovered[0][1] == {'stop_migration_required': True}
