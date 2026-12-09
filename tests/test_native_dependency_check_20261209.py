import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest


def test_native_dependency_check_reports_each_missing_import(capsys):
    path = Path(__file__).parents[1] / 'tools' / 'check_native_dependencies.py'
    spec = importlib.util.spec_from_file_location('native_dependency_check', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def load(name):
        if name == 'win11toast':
            raise ImportError('sensitive details must not be printed')
        return SimpleNamespace(toast=lambda: None)

    assert module.check(load) == 1
    output = capsys.readouterr().out
    assert 'pystray: OK' in output
    assert 'win11toast: ImportError' in output
    assert 'sensitive details' not in output


def test_native_dependency_check_also_loads_application_entry(capsys):
    path = Path(__file__).parents[1] / 'tools' / 'check_native_dependencies.py'
    spec = importlib.util.spec_from_file_location('native_dependency_check_entry', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    names = []
    def load(name):
        names.append(name)
        return SimpleNamespace(toast=lambda: None)
    assert module.check(load) == 0
    assert 'pixivvault_nicegui.bootstrap' in names


@pytest.mark.parametrize('missing', ['webview', 'PIL.Image', 'PIL.ImageDraw'])
def test_native_check_fails_for_missing_runtime_import(missing, capsys):
    path = Path(__file__).parents[1] / 'tools' / 'check_native_dependencies.py'
    spec = importlib.util.spec_from_file_location('native_check_missing', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    def load(name):
        if name == missing:
            raise ImportError('private details')
        return SimpleNamespace(toast=lambda: None)
    assert module.check(load) == 1
    assert 'private details' not in capsys.readouterr().out


def test_native_check_rejects_missing_toast_callable(capsys):
    path = Path(__file__).parents[1] / 'tools' / 'check_native_dependencies.py'
    spec = importlib.util.spec_from_file_location('native_check_toast', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.check(lambda _: SimpleNamespace(toast=None)) == 1


def test_tray_warning_detects_broken_runtime_import(monkeypatch):
    from pixivvault_nicegui.ui import preferences_view
    monkeypatch.setattr(preferences_view, 'find_spec', lambda name: object())
    def fail(name):
        raise ImportError('private details')
    monkeypatch.setattr(preferences_view, 'import_module', fail)
    assert '実行依存' in preferences_view.tray_unavailable_reason()


def test_notification_warning_distinguishes_unbound_backend(monkeypatch):
    from pixivvault_nicegui.ui import preferences_view
    monkeypatch.setattr(preferences_view, 'windows_notifications_available', lambda: True)
    assert '依存' not in preferences_view.notification_unavailable_reason()


def test_missing_tray_dependency_is_explained_in_settings(monkeypatch):
    from pixivvault_nicegui.ui import preferences_view
    monkeypatch.setattr(preferences_view, 'find_spec', lambda name: None)
    assert 'pystray' in preferences_view.tray_unavailable_reason()


@pytest.mark.asyncio
async def test_missing_tray_dependency_warning_is_rendered(tmp_path, monkeypatch):
    from nicegui import Client, ui
    from pixivvault_nicegui.preferences import PreferencesStore
    from pixivvault_nicegui.ui import preferences_view
    monkeypatch.setattr(preferences_view, 'find_spec', lambda name: None)
    client = Client(ui.page('/native-dependency-warning'))
    try:
        with client:
            view = preferences_view.PreferencesView(PreferencesStore(tmp_path / 'prefs.sqlite3'))
            view.open()
            notes = [element for element in client.elements.values()
                     if element.props.get('data-testid') == 'preference-unavailable-minimize_to_tray']
            assert len(notes) == 1 and 'pystray' in notes[0].text
    finally:
        client.delete()
