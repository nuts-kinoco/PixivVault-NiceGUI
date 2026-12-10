from types import SimpleNamespace

import pytest

from pixivvault_nicegui import bootstrap
from test_stage5_r1_native_first_draft_shared import _stub_native


@pytest.mark.parametrize('native,implicit,isolated,expected', [
    (True, True, False, True),
    (True, True, True, False),
    (True, False, False, False),
    (False, False, False, False),
])
def test_startup_window_options_follow_launch_mode(monkeypatch, native, implicit, isolated, expected):
    from nicegui import app
    from pixivvault_nicegui import test_owner_runtime

    calls, _, _ = _stub_native(monkeypatch)
    config = bootstrap.RunConfig(native=native, implicit_profile=implicit)
    monkeypatch.setattr(bootstrap, '_launch_config', lambda argv: config)
    monkeypatch.setattr(test_owner_runtime, 'owner_root', lambda: 'isolated' if isolated else None)
    assert bootstrap.main([]) == 0
    assert calls[0]['native'] is native
    assert app.native.window_args.get('maximized', False) is expected
    if not native:
        assert calls[0]['window_size'] is None


def test_explicit_profile_startup_passes_maximized_to_native(monkeypatch, tmp_path):
    from nicegui import app
    from pixivvault_nicegui import managed_network_stop_shared_scope, native_instance
    from test_stage5_r1_native_first_draft_shared import _generated_shared_owner

    scope = _generated_shared_owner(tmp_path)
    monkeypatch.setattr(managed_network_stop_shared_scope, 'open_existing_windows_user_stop', lambda: scope)
    monkeypatch.setattr(native_instance, 'claim_or_restore', lambda root: SimpleNamespace(close=lambda: None))
    calls, _, _ = _stub_native(monkeypatch)
    assert bootstrap.main(['--native', '--profile-root', str(tmp_path / 'profile')]) == 0
    assert calls[0]['native'] is True
    assert app.native.window_args['maximized'] is True


def test_nicegui_passes_startup_option_to_pywebview(monkeypatch):
    from nicegui import app
    from nicegui.native import native_mode

    calls, _, _ = _stub_native(monkeypatch)
    monkeypatch.setattr(bootstrap, '_launch_config', lambda argv: bootstrap.RunConfig(native=True, implicit_profile=True))
    assert bootstrap.main([]) == 0
    assert calls
    monkeypatch.setattr(native_mode.helpers, 'is_port_open', lambda *_: True)
    captured = {}
    class StopBeforeWindow(Exception):
        pass
    def capture(**kwargs):
        captured.update(kwargs)
        raise StopBeforeWindow
    monkeypatch.setattr(native_mode.webview, 'create_window', capture)
    with pytest.raises(StopBeforeWindow):
        native_mode._open_window('http', '127.0.0.1', 8089, 'test', 960, 720, False, False,
                                 None, None, None, window_args=dict(app.native.window_args))
    assert captured['maximized'] is True


def test_isolated_profile_launch_stays_unmaximized(monkeypatch, tmp_path):
    from nicegui import app
    from pixivvault_nicegui.test_owner_runtime import isolated_test_workspace

    (tmp_path / '.pixivvault-isolated-test-workspace').write_bytes(
        b'PixivVault isolated source test workspace v1\n')
    calls, _, _ = _stub_native(monkeypatch)
    with isolated_test_workspace(tmp_path):
        assert bootstrap.main(['--native', '--profile-root', str(tmp_path / 'profile')]) == 0
    assert calls[0]['native'] is True
    assert app.native.window_args['maximized'] is False
