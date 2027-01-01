"""Windows launch boundary. Synthetic profiles only, never create a window."""

import os
from pathlib import Path, PureWindowsPath
import subprocess
import sys
import tempfile

import pytest

from pixivvault_nicegui import bootstrap, native_startup, managed_network_stop_shared_scope as shared
from pixivvault_nicegui.native_profile import NativeProfileStore, PROFILE_MARKER
from test_stage5_r1_native_first_draft_shared import _stub_native


pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Windows native runtime')


def _s_profile(tmp_path):
    if tmp_path.drive.upper() != 'S:':
        pytest.skip('requires temporary storage on S:')
    return tmp_path / 'profile'


def test_fresh_double_click_binds_storage_before_first_nicegui_import(tmp_path):
    profile = _s_profile(tmp_path)
    # pytest imports NiceGUI in its autouse fixture. Use a clean interpreter to
    # exercise the real implicit entry and frozen-child environment boundary.
    script = r"""
import os, sys, tempfile, subprocess
from pathlib import Path
from pixivvault_nicegui import bootstrap, native_startup_progress, native_layout
from pixivvault_nicegui.test_owner_runtime import isolated_test_workspace
root = Path(os.environ['PIXIVVAULT_PROFILE_ROOT'])
base = root.parent
(base / '.pixivvault-isolated-test-workspace').write_bytes(b'PixivVault isolated source test workspace v1\n')
sys.argv = ['PixivVault.exe']
native_startup_progress._launch = lambda layout: None
native_layout.current_startup_layout = lambda: native_layout.fit_startup_window((0,0,1920,1080), 96)
seen = []
def register(**kwargs):
    from nicegui import app, ui
    def run(**options):
        temp = Path(tempfile.gettempdir())
        assert temp.parent == root / 'runtime'
        assert app.storage.path == temp.parent / 'nicegui'
        assert app.native.start_args['private_mode'] is True
        assert app.native.start_args['storage_path'] == os.environ['WEBVIEW2_USER_DATA_FOLDER'] == str(temp / 'webview2')
        for key in ('TEMP','TMP','TMPDIR'):
            assert os.environ[key] == str(temp)
        for key in ('CUDA_CACHE_PATH','OPENCV_OPENCL_CACHE_DIR'):
            assert Path(os.environ[key]).parent == temp
        child = subprocess.check_output([sys.executable, '-B', '-c',
            "import tempfile, os; print(tempfile.gettempdir()); print(os.environ['CUDA_CACHE_PATH'])"],
            text=True, creationflags=subprocess.CREATE_NO_WINDOW)
        assert child.splitlines() == [str(temp), str(temp / 'cuda')]
        seen.append(True)
    ui.run = run
bootstrap.register_pages = register
def recovery(*args, **kwargs):
    raise AssertionError('unexpected recovery')
from pixivvault_nicegui import native_startup
native_startup.register_profile_recovery = recovery
assert 'nicegui' not in sys.modules
with isolated_test_workspace(base):
    assert bootstrap.main() == 0
assert seen == [True]
"""
    env = dict(os.environ, PIXIVVAULT_PROFILE_ROOT=str(profile),
               PYTHONPATH=str(Path(bootstrap.__file__).parents[1]),
               NICEGUI_STORAGE_PATH=str(tmp_path / 'wrong'))
    env.pop('PIXIVVAULT_CRASH_LOG_PATH', None)
    subprocess.run([sys.executable, '-B', '-c', script], env=env, check=True, timeout=45,
                   cwd=tmp_path, creationflags=subprocess.CREATE_NO_WINDOW)
    assert (profile / PROFILE_MARKER).is_file()
    assert not (tmp_path / 'wrong').exists()


def test_existing_plain_and_uri_sessions_are_private_and_restore_environment(tmp_path, monkeypatch):
    from nicegui import app, ui

    profile = _s_profile(tmp_path)
    _stub_native(monkeypatch)
    args = ['--native', '--profile-root', str(profile)]
    assert bootstrap.main([*args, '--check']) == 0
    assert not profile.exists()
    original = app.native.start_args
    previous = os.environ.get('TEMP'), tempfile.tempdir
    sessions = []

    def run(**kwargs):
        assert app.native.start_args['private_mode'] is True
        path = Path(app.native.start_args['storage_path'])
        assert path.parent == Path(tempfile.gettempdir())
        assert path.parent.parent == profile / 'runtime'
        sessions.append(path)

    monkeypatch.setattr(ui, 'run', run)
    for suffix in ([], [], ['pixivvault://start']):
        assert bootstrap.main(args + suffix) == 0
        assert previous == (os.environ.get('TEMP'), tempfile.tempdir)
        assert app.native.start_args is original
    assert len(set(sessions)) == 3


def test_uri_missing_owner_and_invalid_marker_never_write_runtime(tmp_path, monkeypatch):
    profile = _s_profile(tmp_path)
    args = ['--native', '--profile-root', str(profile), 'pixivvault://start']
    assert bootstrap.main(args) == 2
    assert not profile.exists()
    NativeProfileStore(profile).close()
    monkeypatch.setattr(shared, 'shared_owner_root', lambda: PureWindowsPath('C:/synthetic'))
    def absent():
        raise shared.SharedStopOwnerAbsent()
    monkeypatch.setattr(shared, 'open_existing_windows_user_stop', absent)
    assert bootstrap.main(args) == 2
    assert not (profile / 'runtime').exists()
    (profile / PROFILE_MARKER).write_bytes(b'invalid')
    with pytest.raises(SystemExit):
        bootstrap.main(args[:-1])
    assert not (profile / 'runtime').exists()


def test_codec_inherits_native_temp_but_keeps_owned_stage(tmp_path, monkeypatch):
    from pixivvault_nicegui import ugoira_mp4
    from test_q01_render_permission import plan_input

    profile = _s_profile(tmp_path)
    NativeProfileStore(profile).close()
    stage = tmp_path / 'stage'
    stage.mkdir()
    seen = []

    def launch(command, *, env, cwd, **kwargs):
        seen.append((cwd, env['TEMP'], env['TMP'], env['TMPDIR'], env['CUDA_CACHE_PATH']))
        raise OSError('synthetic launch failure')

    monkeypatch.setattr(subprocess, 'Popen', launch)
    with native_startup.native_runtime(profile, uri=False) as webview:
        with pytest.raises(ugoira_mp4.UgoiraMp4Error):
            ugoira_mp4.render_mp4(b'synthetic', plan_input(), stage, sys.executable, lambda: None)
        temp = str(webview.parent)
        assert seen == [(stage, temp, temp, temp, str(webview.parent / 'cuda'))]
    assert native_startup.native_temp is None


def test_cleanup_skips_active_unknown_locked_and_linked_sessions(tmp_path):
    profile = tmp_path / 'profile'
    NativeProfileStore(profile).close()
    with native_startup.native_runtime(profile, uri=False) as webview:
        runtime = webview.parent.parent
        def stale(index):
            folder = runtime / f'pv-4294967295-{index:032x}'
            folder.mkdir()
            (folder / native_startup._SESSION_MARKER).write_bytes(folder.name.encode('ascii'))
            (folder / 'data').write_bytes(b'test')
            return folder
        expired, unknown, locked, linked = map(stale, range(4))
        (unknown / native_startup._SESSION_MARKER).write_bytes(b'wrong')
        (expired / 'nested').mkdir()
        (expired / 'nested' / 'test').write_bytes(b'test')
        other = tmp_path / 'outside'
        other.write_bytes(b'keep')
        os.link(other, linked / 'hardlink')
        with (locked / 'data').open('rb'):
            native_startup.cleanup_native_runtime(profile)
            assert not expired.exists()
            for folder in (unknown, locked, linked):
                assert (folder / 'data').is_file()
            assert webview.parent.is_dir()
        native_startup.cleanup_native_runtime(profile)
        assert not locked.exists()
        assert other.read_bytes() == b'keep'
        assert (linked / 'hardlink').is_file()


def test_runtime_rejects_junctions_and_never_descends_into_them(tmp_path):
    import _winapi

    profile = tmp_path / 'profile'
    NativeProfileStore(profile).close()
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'keep').write_bytes(b'keep')
    runtime = profile / 'runtime'
    runtime.mkdir()
    stale = runtime / ('pv-4294967295-' + 'a' * 32)
    stale.mkdir()
    (stale / native_startup._SESSION_MARKER).write_bytes(stale.name.encode('ascii'))
    _winapi.CreateJunction(str(outside), str(stale / 'link'))
    native_startup.cleanup_native_runtime(profile)
    assert stale.is_dir() and (outside / 'keep').read_bytes() == b'keep'
    _winapi.CreateJunction(str(outside), str(runtime / 'nicegui'))
    with pytest.raises(ValueError), native_startup.native_runtime(profile, uri=False):
        pytest.fail('linked storage accepted')
