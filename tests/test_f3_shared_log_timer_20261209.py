from nicegui import Client, ui

from pixivvault_nicegui.queue_log import QueueLog
from pixivvault_nicegui.ui.shared_log_view import SharedLogView


def test_show_after_timer_was_cancelled_recreates_timer():
    client = Client(ui.page('/f3-log-timer'))
    try:
        with client:
            view = SharedLogView(QueueLog())
            old = view.timer
            old.cancel()
            view.show_tab('scheduler')
            assert view.timer is not old and view.timer.active and view.root.visible
            view.show_tab('download')
            assert not view.timer.active
            view.close()
            assert view.timer._is_canceled
    finally:
        client.delete()
