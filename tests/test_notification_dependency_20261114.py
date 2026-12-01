import builtins
import ctypes
import sys
from types import SimpleNamespace

import pytest

from pixivvault_nicegui import notifications


def test_toast_dependency_must_import_with_its_runtime(monkeypatch):
    def missing_runtime(name):
        assert name == 'win11toast'
        raise ModuleNotFoundError('winrt')
    monkeypatch.setattr(notifications, 'import_module', missing_runtime)
    assert notifications.windows_notifications_available() is False
    monkeypatch.setattr(notifications, 'import_module', lambda name: SimpleNamespace(toast=lambda *a: None))
    assert notifications.windows_notifications_available() is True
    monkeypatch.setattr(notifications, 'import_module', lambda name: SimpleNamespace())
    assert notifications.windows_notifications_available() is False


@pytest.mark.parametrize('entry', ('availability', 'delivery'))
def test_windows_toast_pins_base_runtime_before_import(entry, tmp_path, monkeypatch):
    runtime = tmp_path / 'base' / 'MSVCP140.dll'
    runtime.parent.mkdir()
    runtime.touch()
    monkeypatch.setattr(sys, 'base_prefix', str(runtime.parent))
    monkeypatch.setattr(sys, 'prefix', str(tmp_path / 'venv'))
    monkeypatch.setattr(sys, 'platform', 'win32')
    loaded = []
    sent = []
    monkeypatch.setattr(ctypes, 'WinDLL', loaded.append, raising=False)

    def checked_toast(*args, **kwargs):
        assert loaded == [str(runtime)]
        sent.append(args)

    if entry == 'availability':
        def import_toast(name):
            assert name == 'win11toast'
            assert loaded == [str(runtime)]
            return SimpleNamespace(toast=checked_toast)

        monkeypatch.setattr(notifications, 'import_module', import_toast)
        assert notifications.windows_notifications_available()
    else:
        monkeypatch.setitem(sys.modules, 'win11toast', SimpleNamespace(toast=checked_toast))
        original_import = builtins.__import__

        def check_import(name, *args, **kwargs):
            if name == 'win11toast':
                assert loaded == [str(runtime)]
            return original_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, '__import__', check_import)
        notifications.WindowsToastBackend().send('synthetic title', 'synthetic body')
        assert sent == [('synthetic title', 'synthetic body')]
