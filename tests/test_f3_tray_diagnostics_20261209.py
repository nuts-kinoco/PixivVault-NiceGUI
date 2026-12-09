import sys
from types import SimpleNamespace
import pytest

from pixivvault_nicegui.native_lifecycle import NativeTrayBridge
from pixivvault_nicegui.desktop_integration import DesktopUnavailable, PystrayFactory


def test_tray_factory_failure_reports_only_exception_type(capsys):
    native = SimpleNamespace(start_args={}, main_window=object(), on=lambda *_: None)
    def fail(*_):
        raise RuntimeError('private failure content')
    bridge = NativeTrayBridge(SimpleNamespace(native=native), SimpleNamespace(), fail)
    try:
        bridge.shown()
        output = capsys.readouterr().err
        assert 'stage=bound' in output and 'stage=shown' in output
        assert 'RuntimeError' in output and 'private failure content' not in output
    finally:
        bridge._on_closed()


def test_tray_worker_failure_reports_only_exception_type(monkeypatch, capsys):
    class Icon:
        def __init__(self, *args):
            self._running = False
        def _run(self):
            raise OSError('private failure content')
        def run_detached(self, setup=None):
            self._run()
        def stop(self):
            pass
    module = SimpleNamespace(Icon=Icon, Menu=lambda *args: None, MenuItem=lambda *args, **kw: None)
    monkeypatch.setitem(sys.modules, 'pystray', module)
    with pytest.raises(DesktopUnavailable):
        PystrayFactory()(lambda: None, lambda: None)
    output = capsys.readouterr().err
    assert 'OSError' in output and 'private failure content' not in output


def test_tray_setup_failure_reports_only_exception_type(monkeypatch, capsys):
    class Icon:
        def __init__(self, *args):
            self._running = True
        @property
        def visible(self):
            return False
        @visible.setter
        def visible(self, value):
            raise ValueError('private failure content')
        def run_detached(self, setup=None):
            setup(self)
    module = SimpleNamespace(Icon=Icon, Menu=lambda *args: None, MenuItem=lambda *args, **kw: None)
    monkeypatch.setitem(sys.modules, 'pystray', module)
    with pytest.raises(DesktopUnavailable):
        PystrayFactory()(lambda: None, lambda: None)
    output = capsys.readouterr().err
    assert 'ValueError' in output and 'private failure content' not in output
