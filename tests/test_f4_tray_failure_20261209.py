import sys
import ctypes
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from pixivvault_nicegui.desktop_integration import DesktopUnavailable, PystrayFactory
from pixivvault_nicegui.native_lifecycle import NativeTrayBridge


def test_worker_failure_revokes_tray_and_prevents_hide(monkeypatch):
    ready, fail, finished = Event(), Event(), Event()
    class Icon:
        def __init__(self, *args):
            self._running = True
            self.visible = False
        def _run(self):
            ready.set()
            fail.wait(3)
            raise OSError('private')
        def run_detached(self, setup=None):
            setup(self)
            def run():
                try:
                    self._run()
                finally:
                    finished.set()
            Thread(target=run, daemon=True).start()
        def stop(self):
            self._running = False
    monkeypatch.setitem(sys.modules, 'pystray', SimpleNamespace(
        Icon=Icon, Menu=lambda *a: None, MenuItem=lambda *a, **k: None))
    hidden = []
    native = SimpleNamespace(start_args={}, main_window=SimpleNamespace(hide=lambda: hidden.append(True)), on=lambda *_: None)
    prefs = SimpleNamespace(get_setting=lambda *_: '1')
    bridge = NativeTrayBridge(SimpleNamespace(native=native), prefs, PystrayFactory())
    try:
        bridge.shown()
        assert ready.wait(2) and bridge.available
        fail.set()
        assert finished.wait(2)
        bridge.minimized()
        assert bridge.failed and not bridge.available and not hidden
    finally:
        fail.set()
        bridge._on_closed()


def test_shell_rejecting_add_rejects_tray_startup(monkeypatch):
    class Icon:
        def __init__(self, *args):
            self._running = True
            self._hwnd = 1
        def _message(self, code, flags, **kwargs):
            shell.Shell_NotifyIcon(code, None)
        @property
        def visible(self):
            return False
        @visible.setter
        def visible(self, value):
            self._message(0, 0)
        def run_detached(self, setup=None):
            setup(self)
        def stop(self):
            self._running = False
    class NotifyData(ctypes.Structure):
        _fields_ = [('cbSize', ctypes.c_int), ('hWnd', ctypes.c_void_p),
                    ('hID', ctypes.c_size_t), ('uFlags', ctypes.c_int)]
    shell = SimpleNamespace(NIM_ADD=0, NOTIFYICONDATAW=NotifyData, Shell_NotifyIcon=lambda *_: False)
    module = SimpleNamespace(Icon=Icon, Menu=lambda *a: None, MenuItem=lambda *a, **k: None,
                             _win32=SimpleNamespace(win32=shell))
    monkeypatch.setitem(sys.modules, 'pystray', module)
    with pytest.raises(DesktopUnavailable):
        PystrayFactory()(lambda: None, lambda: None)


def test_failure_after_minimize_restores_owned_window(monkeypatch):
    from pixivvault_nicegui import native_lifecycle
    restored, hidden = [], []
    monkeypatch.setattr(native_lifecycle, 'send_owned_tray_restore', lambda *_: restored.append(True) or True)
    class Icon:
        def set_failure_handler(self, handler):
            self.handler = handler
        def stop(self):
            pass
    icon = Icon()
    native = SimpleNamespace(start_args={}, main_window=SimpleNamespace(hide=lambda: hidden.append(True)), on=lambda *_: None)
    bridge = NativeTrayBridge(SimpleNamespace(native=native), SimpleNamespace(get_setting=lambda *_: '1'), lambda *_: icon)
    try:
        bridge.shown()
        bridge.minimized()
        icon.handler(icon)
        assert hidden and restored and bridge.failed and not bridge.available
    finally:
        bridge._on_closed()


def test_delayed_setup_after_startup_timeout_cannot_show_icon(monkeypatch):
    from pixivvault_nicegui import desktop_integration
    monkeypatch.setattr(desktop_integration, 'TRAY_START_TIMEOUT', .05, raising=False)
    ready, release, finished = Event(), Event(), Event()
    instances = []
    class Icon:
        def __init__(self, *args):
            self._running = False
            self.visible = False
            instances.append(self)
        def run_detached(self, setup=None):
            def run():
                ready.set()
                release.wait(2)
                self._running = True
                setup(self)
                finished.set()
            Thread(target=run, daemon=True).start()
        def stop(self):
            self._running = False
    monkeypatch.setitem(sys.modules, 'pystray', SimpleNamespace(
        Icon=Icon, Menu=lambda *a: None, MenuItem=lambda *a, **k: None))
    try:
        with pytest.raises(DesktopUnavailable):
            PystrayFactory()(lambda: None, lambda: None)
        assert ready.is_set()
        release.set()
        assert finished.wait(2)
        assert not instances[0].visible and not instances[0]._running
    finally:
        release.set()


def test_unexpected_worker_return_after_start_is_failure(monkeypatch):
    release, finished = Event(), Event()
    class Icon:
        def __init__(self, *args):
            self._running = True
            self.visible = False
        def _run(self):
            release.wait(2)
        def run_detached(self, setup=None):
            setup(self)
            def run():
                try:
                    self._run()
                finally:
                    finished.set()
            Thread(target=run, daemon=True).start()
        def stop(self):
            self._running = False
    monkeypatch.setitem(sys.modules, 'pystray', SimpleNamespace(
        Icon=Icon, Menu=lambda *a: None, MenuItem=lambda *a, **k: None))
    native = SimpleNamespace(start_args={}, main_window=object(), on=lambda *_: None)
    bridge = NativeTrayBridge(SimpleNamespace(native=native), SimpleNamespace(), PystrayFactory())
    try:
        bridge.shown()
        assert bridge.available
        release.set()
        assert finished.wait(2)
        assert bridge.failed and not bridge.available
    finally:
        release.set()
        bridge._on_closed()
