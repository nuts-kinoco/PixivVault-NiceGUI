from types import SimpleNamespace

from pixivvault_nicegui.ui.automation_dialog import AutomationDialog


def test_open_focuses_tab_after_dialog_opens():
    events = []
    dialog = SimpleNamespace(props={}, open=lambda: events.append('open'), html_id='dialog')
    button = SimpleNamespace(props={}, html_id='origin')
    view = SimpleNamespace(shell=SimpleNamespace(closed=False), refresh_summary=lambda: None,
                           available=lambda key: True, dialog=dialog, button=button,
                           settings_button=button, select=lambda key: events.append('select'),
                           focus_tab=lambda: events.append('focus'))
    AutomationDialog.open(view, 'scheduler')
    assert events == ['select', 'open', 'focus']
