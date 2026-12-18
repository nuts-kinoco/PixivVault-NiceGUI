"""BR-5 behavior tests: product UI, process-local doubles, no network or profiles."""
import asyncio
import secrets
import threading
import time
from types import SimpleNamespace

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.external_vault import VaultError
from pixivvault_nicegui.premium_gate import ATTEMPT_STATE_UNAVAILABLE
from pixivvault_nicegui.ui.premium_gate_view import PremiumGateDialog


def text(dialog, include_progress=True):
    parts = [dialog.notice.text, dialog.dialog_error.text]
    status = getattr(dialog, 'dialog_progress', None)
    if include_progress and status is not None:
        parts.append(status.text)
    return ' '.join(parts)


async def until(pred, timeout=2):
    async with asyncio.timeout(timeout):
        while not pred():
            await asyncio.sleep(.01)


class Double:
    def __init__(self, scenario):
        self.scenario = scenario
        self.password = ' ' + secrets.token_hex(12) + ' '
        self.secret = secrets.token_hex(15)
        self.uids = [10**8 + secrets.randbelow(10**7), 2*10**8 + secrets.randbelow(10**7)]
        self.calls = []
        self.enabled = self.pending = False
        self.initialized = scenario not in ('initialize', 'initialize-error')
        self.slow_entered = threading.Event()
        self.resume = threading.Event()
        self.deadline = time.monotonic()+3 if scenario == 'initial-wait' else 0
        self.status_error = False
        self.vault = SimpleNamespace(status=self.vault_status, registered_uids=self.registered_uids,
                                     start_keeper=self.start_keeper, update_config=self.update_config)

    def begin_prompt(self):
        self.calls.append('begin')
        if self.scenario == 'busy':
            return None
        if self.scenario == 'begin-error':
            raise OSError(secrets.token_hex(15))
        return 67

    def end_prompt(self):
        self.calls.append('end')
        self.pending = False

    def status(self):
        if self.status_error:
            raise OSError(secrets.token_hex(12))
        return {'retry_after': max(0, self.deadline-time.monotonic()), 'enabled': self.enabled,
                'pending': self.pending,
                'error': ATTEMPT_STATE_UNAVAILABLE if self.scenario=='attempt-record' else None}

    def vault_status(self):
        return {'initialized': self.initialized, 'open': self.enabled and self.initialized,
                'inspection_error': None}

    def authenticate(self, pwd, *, expected_epoch):
        self.calls.append('authenticate')
        if pwd != self.password or expected_epoch != 67:
            raise AssertionError('the exact transient test input was changed')
        if self.scenario == 'slow':
            self.slow_entered.set()
            if not self.resume.wait(4):
                raise AssertionError('unreleased test barrier')
        if self.scenario in ('reject','wait','wait-expired'):
            self.deadline = (time.monotonic()+2 if self.scenario!='wait-expired' else 0)
            raise VaultError('premium-password-rejected' if self.scenario == 'reject' else 'premium-password-wait')
        if self.scenario in ('exception','double-exception'):
            self.status_error = self.scenario == 'double-exception'
            raise OSError(self.secret)
        self.pending = True

    def confirm(self, remember, *, expected_epoch):
        self.calls.append('confirm')
        assert remember is True and expected_epoch == 67 and self.pending
        self.enabled = True
        self.pending = False

    def initialize_vault(self, uids, secret):
        self.calls.append('initialize')
        if uids != '\n'.join(map(str,self.uids)) or secret != self.secret:
            raise AssertionError('synthetic initialization values changed')
        if self.scenario=='initialize-error':
            raise OSError(self.secret)
        self.initialized = True

    def restore_vault(self):
        self.calls.append('restore')
        return self.initialized and self.enabled

    def registered_uids(self):
        self.calls.append('registered')
        return []

    def update_config(self, **kwargs):
        self.calls.append('update')
        if kwargs != dict(secret_key=self.secret, uid_text='\n'.join(map(str,self.uids))):
            raise AssertionError('synthetic update values changed')
        if self.scenario == 'update-error':
            raise OSError(self.secret)

    def start_keeper(self):
        self.calls.append('keeper')
        if self.scenario == 'keeper-error':
            raise OSError(self.secret)

    def disable(self):
        self.calls.append('disable')
        self.enabled = False


@pytest.fixture
def widget(monkeypatch):
    clients=[]
    def make(scenario):
        monkeypatch.setattr(core,'loop',asyncio.get_running_loop())
        client=Client(ui.page('/_br5_'+scenario))
        gate=Double(scenario)
        with client:
            dialog=PremiumGateDialog(gate,default_uid_path=None)
        clients.append((client,gate,dialog))
        return client,gate,dialog
    yield make
    for client,g,d in clients:
        g.resume.set()
        d.close()
        client.delete()


def fill_and_submit(client,gate,dialog,by):
    dialog.password.set_value(gate.password)
    dialog.secret.set_value(gate.secret)
    if not dialog._load_uid_bytes(('\n'.join(map(str,gate.uids))+'\n').encode()):
        raise AssertionError('synthetic UID upload was rejected')
    control,event_type=((dialog.confirm_button,'click') if by == 'click' else (dialog.password,'keydown.enter'))
    listener=next(l for l in control._event_listeners.values() if l.type==event_type and l.handler is not None)
    client.handle_event({'id':control.id,'listener_id':listener.id,'args':[]})


def assert_no_secrets(gate,dialog):
    all_text=text(dialog)+' '+dialog.uid_notice.text
    if any(s in all_text for s in (gate.password,gate.secret,*map(str,gate.uids))):
        raise AssertionError('test-only secret appeared in visible status')


@pytest.mark.asyncio
@pytest.mark.parametrize('by',['click','enter'])
async def test_visible_progress_during_blocked_local_authentication(widget,by):
    client,g,d=widget('slow')
    task=asyncio.create_task(d.request_enable())
    try:
        await until(lambda:d.password_dialog.value)
        fill_and_submit(client,g,d,by)
        await until(g.slow_entered.is_set)
        assert not d.confirm_button.enabled
        assert g.calls==['begin','authenticate']
        assert '確認' in text(d) and ('中' in text(d) or 'しています' in text(d))
        assert_no_secrets(g,d)
    finally:
        g.resume.set()
        await asyncio.wait_for(task,2)


@pytest.mark.asyncio
@pytest.mark.parametrize('scenario,expected',[('initialize',['begin','authenticate','confirm','initialize','keeper','end']),
                                            ('update',['begin','authenticate','confirm','restore','registered','update','keeper','end'])])
async def test_verified_success_notified_after_existing_calls(widget,scenario,expected):
    client,g,d=widget(scenario)
    task=asyncio.create_task(d.request_enable())
    await until(lambda:d.password_dialog.value)
    fill_and_submit(client,g,d,'click')
    await asyncio.wait_for(task,2)
    assert g.calls==expected
    assert g.enabled and not d.password_dialog.value
    assert 'ON にしました' in d.notice.text
    assert_no_secrets(g,d)


@pytest.mark.asyncio
@pytest.mark.parametrize('scenario',['busy','begin-error','double-exception'])
async def test_failure_is_explained_even_if_start_or_error_status_fails(widget,scenario):
    client,g,d=widget(scenario)
    try:
        if scenario=='double-exception':
            task=asyncio.create_task(d.request_enable())
            await until(lambda:d.password_dialog.value)
            fill_and_submit(client,g,d,'click')
            await asyncio.wait_for(task,2)
        else:
            await d.request_enable()
    except Exception:
        # Baseline can let an exception escape. Test only its presence;
        # never let a synthetic private value reach the pytest recorder.
        raise AssertionError('the UI action leaked an exception instead of presenting a reason') from None
    assert not g.enabled and 'keeper' not in g.calls
    assert text(d).strip()
    if scenario in ('busy','begin-error'):
        assert 'end' not in g.calls  # did not acquire another operation's prompt
    assert_no_secrets(g,d)


@pytest.mark.asyncio
@pytest.mark.parametrize('scenario,phrase',[('reject','パスワードが違います'),('wait','秒待ってください'),
                                       ('initial-wait','待って'),('attempt-record','試行記録')])
async def test_regular_denial_wait_does_not_authorize(widget,scenario,phrase):
    client,g,d=widget(scenario)
    task=asyncio.create_task(d.request_enable())
    try:
        if scenario in ('reject','wait'):
            await until(lambda:d.password_dialog.value)
            fill_and_submit(client,g,d,'enter')
        await until(lambda:phrase in text(d))
        assert not g.enabled and 'confirm' not in g.calls
        assert_no_secrets(g,d)
    finally:
        d.close()
        await asyncio.wait_for(task,2)


@pytest.mark.asyncio
@pytest.mark.parametrize('scenario,operation',[('initialize-error','initialize'),('update-error','update'),('keeper-error','keeper')])
async def test_failure_never_presented_as_verified_on(widget,scenario,operation):
    client,g,d=widget(scenario)
    task=asyncio.create_task(d.request_enable())
    await until(lambda:d.password_dialog.value)
    fill_and_submit(client,g,d,'click')
    await asyncio.wait_for(task,2)
    assert operation in g.calls and text(d).strip() and 'ON にしました' not in text(d)
    if operation!='keeper':
        assert 'disable' in g.calls and not g.enabled
    else:
        assert g.enabled and '設定は ON' in text(d) and '接続の準備を確認できません' in text(d)
        assert 'disable' not in g.calls
    assert_no_secrets(g,d)


@pytest.mark.asyncio
async def test_expired_retry_before_first_poll_still_reports_manual_retry(widget):
    client,g,d=widget('wait-expired')
    task=asyncio.create_task(d.request_enable())
    try:
        await until(lambda:d.password_dialog.value)
        fill_and_submit(client,g,d,'click')
        await until(lambda:d._wait_task is None and g.calls==['begin','authenticate'] and d.confirm_button.enabled)
        assert '待機時間が終わりました' in d.dialog_error.text
        assert '有効にする' in d.dialog_error.text
        if d.password.value!=g.password:
            raise AssertionError('untried test input was changed')
        assert not g.enabled and d.password_dialog.value
        assert_no_secrets(g,d)
    finally:
        d.close()
        await asyncio.wait_for(task,2)


@pytest.mark.asyncio
@pytest.mark.parametrize('observed,expected',[
    (True, '借用プレミアムを ON にしました。'),
    (False, '借用プレミアムの現在の設定は OFF です。'),
    (None, '借用プレミアムの現在の設定を確認できませんでした。'),
    ('unreadable', '借用プレミアムの現在の設定を確認できませんでした。'),
])
async def test_completion_requires_confirmed_current_setting(widget, observed, expected):
    client,g,d=widget('final-state')
    read_status = g.status
    keeper = g.vault.start_keeper

    def start_keeper():
        keeper()
        def read_after_keeper():
            if observed == 'unreadable':
                raise OSError('synthetic unreadable final state')
            return {**read_status(), 'enabled': observed}
        g.status = read_after_keeper

    g.vault.start_keeper = start_keeper
    task=asyncio.create_task(d.request_enable())
    await until(lambda:d.password_dialog.value)
    fill_and_submit(client,g,d,'click')
    await asyncio.wait_for(task,2)
    assert d.notice.text == expected
    assert g.calls == ['begin','authenticate','confirm','restore','registered','update','keeper','end']
    assert g.enabled and not d.password_dialog.value
    assert_no_secrets(g,d)


@pytest.mark.asyncio
async def test_view_refresh_retires_stale_success_only(widget):
    from pixivvault_nicegui.ui.premium_gate_view import (
        CURRENTLY_OFF, CURRENT_SETTING_UNCONFIRMED, ON_CONFIRMED,
        ON_CONNECTION_UNCONFIRMED, NOTICE_WAIT_READY,
    )
    _,g,d=widget('refresh-final-state')
    for state,message in ((True, ON_CONFIRMED), (False, CURRENTLY_OFF), (None, CURRENT_SETTING_UNCONFIRMED)):
        d.notice.set_text(ON_CONFIRMED)
        d.sync_success_notice({'enabled':state})
        assert d.notice.text == message
    for original in (NOTICE_WAIT_READY, ON_CONNECTION_UNCONFIRMED):
        d.notice.set_text(original)
        d.sync_success_notice({'enabled':False})
        assert d.notice.text == original
    assert g.calls == [] and not g.enabled
