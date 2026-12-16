import builtins
import ctypes
import sys

import pytest

from tools.original_run import p6_original


def test_flet_comparison_preloads_runtime_before_application_imports(tmp_path, monkeypatch):
    runtime = tmp_path / 'MSVCP140.dll'
    runtime.touch()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('PV_NO_BROWSER_COOKIES', '1')
    monkeypatch.setattr(sys, 'prefix', str(tmp_path))
    monkeypatch.setattr(sys, 'platform', 'win32')
    monkeypatch.setattr(sys, 'path', sys.path.copy())
    loaded = []
    monkeypatch.setattr(ctypes, 'WinDLL', loaded.append, raising=False)

    class BeforeApplicationStartup(Exception):
        pass

    original_import = builtins.__import__

    def check_import(name, *args, **kwargs):
        if name == 'flet':
            assert loaded == [str(runtime)]
            raise BeforeApplicationStartup
        return original_import(name, *args, **kwargs)

    from tools import check_library_calendar_slider_owned

    monkeypatch.setattr(check_library_calendar_slider_owned, 'deny_external_connections', lambda: {})
    monkeypatch.setattr(builtins, '__import__', check_import)
    with pytest.raises(BeforeApplicationStartup):
        p6_original.main()
