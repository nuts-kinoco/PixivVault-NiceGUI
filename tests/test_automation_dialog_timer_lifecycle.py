"""Product automation-dialog lifecycle using an in-process NiceGUI client.

No web listener, browser, profile, accounts, workers, network, or saved works.
"""
from types import SimpleNamespace

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.queue_log import QueueLog
from pixivvault_nicegui.ui.automation_dialog import AutomationDialog


def _build(client):
    # Both local panes are available but no automation workers are attached.
    services = SimpleNamespace(managed_downloads=None, managed_scheduler=None,
                               managed_schedule_runner=None, preferences=None,
                               following_sync=None, shared_log=QueueLog())
    shell = SimpleNamespace(services=services, client=client, closed=False,
                            _tab_available=lambda _name: True,
                            get_recovery_view=None, request_status_view=None)
    entrance = ui.button('自動処理').props('data-testid=automation-open')
    settings = ui.button('設定').props('data-testid=preferences-open')
    view = AutomationDialog(shell, entrance, settings)
    view.build_status()
    return view


@pytest.mark.parametrize('key', ['scheduler', 'metadata'])
@pytest.mark.parametrize('retirement', ['cancelled', 'cleaned'])
def test_automation_reopens_retained_pane_after_its_ui_timer_is_retired(key, retirement):
    client = Client(ui.page(f'/offline-automation-{key}-{retirement}'))
    try:
        with client:
            automation = _build(client)
            try:
                automation.open(key, from_settings=True)
                dialog = automation.dialog
                detail = automation.views[key]
                retired = detail._timer
                assert dialog.value and retired.active
                dialog.close()
                # An in-process client has no browser to deliver the QDialog hide event.
                automation.hide()
                assert not dialog.value and not retired.active
                if retirement == 'cancelled':
                    retired.cancel()
                else:
                    retired._cleanup()  # output of NiceGUI's timer coroutine cleanup
                    assert retired.callback is None and retired.is_deleted
                automation.open(key)
                assert automation.dialog is dialog and dialog.value
                assert automation.views[key] is detail
                assert detail._timer is not retired and detail._timer.active
                assert detail._timer.parent_slot.parent is detail.root
                assert retired.is_deleted
                dialog.close()
                automation.hide()
                assert not detail._timer.active
                automation.open(key)
                assert detail._timer.active
            finally:
                automation.close()
    finally:
        client.delete()


def test_healthy_automation_timers_remain_unique_across_switch_and_reopen():
    client = Client(ui.page('/offline-automation-healthy'))
    try:
        with client:
            automation = _build(client)
            try:
                automation.open('scheduler')
                first = automation.views['scheduler']._timer
                automation.select('metadata')
                second = automation.views['metadata']._timer
                assert not first.active and second.active
                automation.dialog.close()
                automation.hide()
                assert not second.active
                automation.open('scheduler')
                assert automation.views['scheduler']._timer is first and first.active
                assert automation.views['metadata']._timer is second and not second.active
            finally:
                automation.close()
            assert first._is_canceled and second._is_canceled
    finally:
        client.delete()

@pytest.mark.parametrize('key', ['scheduler', 'metadata'])
def test_deleted_detail_root_does_not_get_a_replacement_timer(key):
    client = Client(ui.page(f'/offline-automation-deleted-{key}'))
    try:
        with client:
            automation = _build(client)
            try:
                automation.open(key)
                detail = automation.views[key]
                timer = detail._timer
                automation.dialog.close()
                automation.hide()
                detail.root.delete()
                timer.cancel()
                detail.set_detail_active(True)
                assert detail._timer is timer and not detail._detail_active
            finally:
                automation.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_scheduler_reopens_after_settings_rebuild(tmp_path):
    from pixivvault_nicegui.preferences import PreferencesStore
    from pixivvault_nicegui.ui.preferences_view import PreferencesView
    from pixivvault_nicegui.ui.shell import DemoShell

    client = Client(ui.page('/_settings_scheduler_reopen'))
    store = PreferencesStore(tmp_path / 'prefs.sqlite')
    preferences = None
    automation = None
    try:
        with client:
            automation = _build(client)
            shell = automation.shell
            shell.automation = automation
            client.pixivvault_shell = shell
            shell._open_settings_view = DemoShell._open_settings_view.__get__(shell)
            shell._build_automation_settings = DemoShell._build_automation_settings.__get__(shell)
            preferences = shell.preferences_view = PreferencesView(
                store, build_automation=shell._build_automation_settings,
            )
            for _ in range(2):
                preferences.open()
                button = next(e for e in preferences.dialog.descendants()
                              if e.props.get('data-testid') == 'preferences-automation-scheduler')
                # NiceGUI runs the awaited click callback in the sender's parent slot.
                with button.parent_slot:
                    await DemoShell._open_automation_from_settings(shell, 'scheduler')
                assert not preferences.opened
                assert automation.dialog.value and not automation.dialog.is_deleted
                assert not automation.views['scheduler'].root.is_deleted
                assert automation.selected == 'scheduler'
                assert automation.return_button is automation.settings_button
                automation.dialog.close()
                automation.hide()
    finally:
        if preferences is not None:
            preferences.close()
        if automation is not None:
            automation.close()
        client.delete()
        store.close()
