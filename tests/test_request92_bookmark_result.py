from types import SimpleNamespace

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.ui import pixiv_action_buttons as module


@pytest.mark.asyncio
@pytest.mark.parametrize('result', ['success', 'failure'])
async def test_bookmark_result_updates_button_and_releases_busy(monkeypatch, result):
    class Actions:
        cached_verified_account_id = '999'
        observed = False

        def state(self, *args):
            return SimpleNamespace(pending=False, unknown=False, observed=self.observed)

    actions = Actions()
    services = SimpleNamespace(closing=False, pixiv_actions=actions)

    class Request:
        def __init__(self, services, current):
            self.actions = actions
            self.account = '999'
            self.cancelled = lambda: not current()

        async def verify_account(self):
            return '999'

        async def submit(self, intent, **kwargs):
            if result == 'success':
                actions.observed = True
            return SimpleNamespace(status='confirmed' if result == 'success' else 'rejected',
                                   remote_state=actions.observed, local_warning=False, reason='failed')

    monkeypatch.setattr(module, 'PixivActionRequest', Request)
    client = Client(ui.page('/_request92_bookmark'))
    try:
        with client:
            controls = module.PixivActionButtons(services)
            controls.bind('123', '456')
            token = controls.bookmark.props['data-action-token']
            assert await controls.click('bookmark', token) is (result == 'success')
            assert controls.bookmark.enabled
            assert controls.bookmark.text == ('ブクマ解除' if result == 'success' else 'ブクマ')
            assert controls.bookmark.props['icon'] == ('favorite' if result == 'success' else 'favorite_border')
            if result != 'success':
                assert controls.notice.text
            controls.close()
    finally:
        client.delete()


def test_hub_refresh_isolates_broken_binding():
    called = []
    def broken():
        raise RuntimeError('closed')
    hub = object.__new__(module._ClientActions)
    hub.closed = False
    hub._sync_timer = lambda: None
    hub.bindings = [SimpleNamespace(refresh=broken), SimpleNamespace(refresh=lambda: called.append(True))]
    hub.refresh()
    assert called == [True]


@pytest.mark.asyncio
async def test_message_exception_releases_busy(monkeypatch):
    actions = SimpleNamespace(cached_verified_account_id='999', state=lambda *args: SimpleNamespace(pending=False, unknown=False, observed=False))
    services = SimpleNamespace(closing=False, pixiv_actions=actions)
    client = Client(ui.page('/_request92_message'))
    try:
        with client:
            controls = module.PixivActionButtons(services)
            controls.bind('123', '456')
            token = controls.bookmark.props['data-action-token']
            monkeypatch.setattr(controls, '_message', lambda *_: (_ for _ in ()).throw(RuntimeError('closed')))
            try:
                await controls.click('bookmark', token)
            except RuntimeError:
                pass
            assert controls._busy is None
            controls.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_indeterminate_bookmark_reconciles_without_resending(monkeypatch):
    from pixivvault_nicegui.pixiv_actions import ActionOutcome, ActionState
    class Actions:
        cached_verified_account_id = '999'
        outcome = None
        def state(self, *args):
            return ActionState(unknown=self.outcome is not None, observed=None,
                               operation_id=self.outcome.intent.operation_id if self.outcome else None)
        def result(self, operation_id):
            return self.outcome
    actions = Actions()
    calls = []
    class Request:
        def __init__(self, services, current):
            self.actions, self.account = actions, '999'
            self.cancelled = lambda: not current()
        async def verify_account(self): return '999'
        async def submit(self, intent, **kwargs):
            calls.append((intent, kwargs.get('reconcile', False)))
            if len(calls) == 1:
                actions.outcome = ActionOutcome(intent, 'indeterminate', None, 'timeout')
                return actions.outcome
            actions.outcome = None
            return ActionOutcome(intent, 'observed', True, 'reconciled')
    monkeypatch.setattr(module, 'PixivActionRequest', Request)
    client = Client(ui.page('/_request92_reconcile'))
    try:
        with client:
            controls = module.PixivActionButtons(SimpleNamespace(closing=False, pixiv_actions=actions))
            controls.bind('123', '456')
            assert not await controls.click('bookmark', controls.bookmark.props['data-action-token'])
            assert controls._selections['bookmark'].action == 'reconcile'
            assert await controls.click('bookmark', controls.bookmark.props['data-action-token'])
            assert len(calls) == 2 and calls[0][1] is False and calls[1][1] is True
            assert calls[0][0] == calls[1][0]
            controls.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_hub_refresh_exception_releases_busy(monkeypatch):
    actions = SimpleNamespace(cached_verified_account_id='999', state=lambda *args: SimpleNamespace(pending=False, unknown=False, observed=False))
    client = Client(ui.page('/_request92_hub_error'))
    try:
        with client:
            controls = module.PixivActionButtons(SimpleNamespace(closing=False, pixiv_actions=actions))
            controls.bind('123', '456')
            token = controls.bookmark.props['data-action-token']
            original = controls.hub.refresh
            calls = []
            def fail_once():
                calls.append(True)
                if len(calls) == 1: raise RuntimeError('refresh failed')
                original()
            monkeypatch.setattr(controls.hub, 'refresh', fail_once)
            assert not await controls.click('bookmark', token)
            assert controls._busy is None and controls.bookmark.enabled
            assert len(calls) == 2
            controls.close()
    finally:
        client.delete()
