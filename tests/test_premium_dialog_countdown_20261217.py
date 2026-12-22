import asyncio
import secrets
import time
from types import SimpleNamespace

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.ui.premium_gate_view import PremiumGateDialog, WAIT_READY
from pixivvault_nicegui.external_vault import VaultError


class MemoryGate:
    def __init__(self):
        self.calls = []
        self.failures = 0
        self.deadline = 0
        self.enabled = False
        self.vault = SimpleNamespace(status=lambda: {'initialized': True, 'open': True},
                                     registered_uids=lambda: [], start_keeper=lambda: None)

    def status(self):
        return {'retry_after': max(0, self.deadline - time.monotonic()), 'error': None,
                'enabled': self.enabled}

    def begin_prompt(self): return 1
    def end_prompt(self): pass
    def has_saved_material(self): return False
    def cancel_prompt(self, expected_epoch): assert expected_epoch == 1

    def authenticate(self, password, *, expected_epoch):
        self.calls.append(password)
        if self.status()['retry_after']:
            raise VaultError('premium-password-wait')
        if not self.failures:
            self.failures += 1
            self.deadline = time.monotonic() + .5
            raise VaultError('premium-password-rejected')

    def verify_activation(self, expected_epoch, remember, uid_text, secret):
        assert expected_epoch == 1 and remember is True and not uid_text and not secret
        self.enabled = True


async def until(predicate, timeout=2):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(.005)


def fire(client, element, event_type):
    listener = next(listener for listener in element._event_listeners.values()
                    if listener.type == event_type and listener.handler is not None)
    client.handle_event({'id': element.id, 'listener_id': listener.id, 'args': []})


@pytest.mark.asyncio
@pytest.mark.parametrize('event_type', ['keydown.enter', 'click'])
async def test_request_enable_exact_input_reset_wait_and_retry(monkeypatch, event_type):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    gate = MemoryGate()
    client = Client(ui.page('/_premium_request_' + event_type))
    with client:
        dialog = PremiumGateDialog(gate, default_uid_path=None)
    task = asyncio.create_task(dialog.request_enable())
    try:
        await until(lambda: dialog.password_dialog.value)
        password = ' \t' + secrets.token_hex(16) + '\u5168\u89d2\n '
        old_input = dialog.password
        old_input.set_value(password)
        fire(client, old_input if event_type == 'keydown.enter' else dialog.confirm_button, event_type)
        await until(lambda: dialog.password.id != old_input.id and dialog._wait_task is not None)
        assert gate.calls == [password]
        assert dialog.password.value == ''
        assert old_input.value == ''
        assert gate.failures == 1

        dialog.password.set_value(password)
        fire(client, dialog.password if event_type == 'keydown.enter' else dialog.confirm_button, event_type)
        await until(lambda: len(gate.calls) == 2 and dialog._wait_task is not None)
        assert gate.calls == [password, password]
        assert gate.failures == 1
        assert dialog.password.value == password
        # A subsecond remaining wait must not be rounded up to a full sleep.
        await until(lambda: dialog.dialog_error.text == WAIT_READY and dialog._wait_task is None, timeout=.9)
        assert gate.status()['retry_after'] == 0
        fire(client, dialog.password if event_type == 'keydown.enter' else dialog.confirm_button, event_type)
        await asyncio.wait_for(task, 2)
        assert gate.calls == [password, password, password]
        assert gate.failures == 1
    finally:
        dialog.close()
        if not task.done(): await asyncio.wait_for(task, 2)
        client.delete()


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['cancel', 'hide'])
async def test_request_enable_stops_wait_timer_on_cancel_or_hide(monkeypatch, action):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    gate = MemoryGate()
    client = Client(ui.page('/_premium_timer_' + action))
    with client:
        dialog = PremiumGateDialog(gate, default_uid_path=None)
    task = asyncio.create_task(dialog.request_enable())
    try:
        await until(lambda: dialog.password_dialog.value)
        dialog.password.set_value(secrets.token_hex(16))
        fire(client, dialog.confirm_button, 'click')
        await until(lambda: dialog._wait_task is not None)
        timer = dialog._wait_task
        if action == 'cancel':
            dialog.cancel_password_prompt()
        else:
            fire(client, dialog.password_dialog, 'hide')
        await asyncio.sleep(0)
        assert timer.cancelled() and dialog._wait_task is None
    finally:
        dialog.close()
        await asyncio.wait_for(task, 2)
        client.delete()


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


@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['initial', 'exception'])
async def test_notice_countdown_survives_dialog_cleanup_and_stops(monkeypatch, path):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    gate = MemoryGate()
    gate.deadline = time.monotonic() + 2.4
    if path == 'exception':
        gate.deadline = 0
        def fail():
            gate.deadline = time.monotonic() + 2.4
            raise VaultError('premium-password-rejected')
        gate.vault.status = fail
    client = Client(ui.page('/_premium_notice_' + path))
    with client:
        dialog = PremiumGateDialog(gate, default_uid_path=None)
    try:
        await dialog.request_enable()
        await until(lambda: 'あと3秒' in dialog.notice.text)
        await until(lambda: 'あと2秒' in dialog.notice.text, timeout=1.5)
        await until(lambda: dialog._notice_wait_task is None, timeout=2.5)
        assert 'あと' not in dialog.notice.text
        gate.deadline = time.monotonic() + 5
        dialog._start_notice_wait_timer('wait')
        timer = dialog._notice_wait_task
        await asyncio.sleep(0)
        dialog.close()
        await asyncio.sleep(0)
        assert timer.cancelled() and dialog._notice_wait_task is None
    finally:
        dialog.close()
        client.delete()
