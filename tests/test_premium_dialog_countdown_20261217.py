import asyncio
from types import SimpleNamespace

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.ui.premium_gate_view import PremiumGateDialog


@pytest.mark.asyncio
async def test_countdown_updates_and_clears_with_dialog_lifecycle(monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    remaining = [2.8]
    gate = SimpleNamespace(status=lambda: {'retry_after': remaining[0], 'error': None})
    client = Client(ui.page('/_premium_wait_countdown'))
    with client:
        dialog = PremiumGateDialog(gate, default_uid_path=None)
    try:
        dialog._start_wait_timer('rejected')
        await asyncio.sleep(.05)
        assert dialog.dialog_error.text.endswith('3\u79d2\u5f85\u3063\u3066\u304f\u3060\u3055\u3044\u3002')
        remaining[0] = 1.5
        await asyncio.sleep(1.05)
        assert dialog.dialog_error.text.endswith('2\u79d2\u5f85\u3063\u3066\u304f\u3060\u3055\u3044\u3002')
        remaining[0] = 0
        await asyncio.sleep(1.05)
        assert dialog.dialog_error.text == 'rejected'
        assert dialog._wait_task is None
        remaining[0] = 3
        dialog._start_wait_timer('')
        timer = dialog._wait_task
        await asyncio.sleep(0)
        dialog._close_password_dialog()
        await asyncio.sleep(0)
        assert timer.cancelled() and dialog._wait_task is None
        dialog._start_wait_timer('')
        timer = dialog._wait_task
        await asyncio.sleep(0)
        dialog.close()
        await asyncio.sleep(0)
        assert timer.cancelled() and dialog._wait_task is None
    finally:
        dialog.close()
        client.delete()
