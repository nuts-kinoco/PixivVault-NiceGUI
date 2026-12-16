import asyncio
from types import SimpleNamespace

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.bookmark_remote_adapter import fetch_all_bookmarks
from pixivvault_nicegui.pixiv_read_client import LivePixivReadClient, ReadDeadlineExceeded
from pixivvault_nicegui.queue_log import QueueLog
from pixivvault_nicegui.request_policy import request_scope
from pixivvault_nicegui.ui.shared_log_view import SharedLogView


def test_cleaned_timer_is_recreated():
    client = Client(ui.page('/f4-log-timer'))
    try:
        with client:
            view = SharedLogView(QueueLog())
            old = view.timer
            old.callback = None
            view.show_tab('scheduler')
            assert view.timer is not old and view.timer.active
            view.close()
    finally:
        client.delete()
