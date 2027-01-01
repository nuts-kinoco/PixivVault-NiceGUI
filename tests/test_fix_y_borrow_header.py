from types import SimpleNamespace

import pytest

from pixivvault_nicegui.ui.shell import DemoShell


class Switch:
    def __init__(self): self.value = False; self.enabled = True
    def set_value(self, value): self.value = value
    def set_enabled(self, enabled): self.enabled = enabled


class Gate:
    def __init__(self, enabled=False, pending=False, error=None):
        self.state = dict(enabled=enabled, pending=pending, error=error)
        self.network_calls = 0
    def status(self): return self.state.copy()
    def close(self): pass
    def require_enabled(self):
        if not self.state['enabled']: raise RuntimeError('disabled')
        self.network_calls += 1


class Dialog:
    def __init__(self, gate): self.gate = gate; self.cancelled = False; self.status_updates = []
    def sync_success_notice(self, status): self.status_updates.append(status)
    def cancel_password_prompt(self): self.cancelled = True
    async def request_disable(self):
        self.gate.state.update(enabled=False, pending=False)
    async def request_enable(self): pass


def make_shell(gate):
    shell = DemoShell.__new__(DemoShell)
    shell.closed = False
    shell.borrow_switch = Switch()
    shell._syncing_borrow = False
    shell.services = SimpleNamespace(premium_authorization=gate, external_vault=object())
    shell.borrow_dialog = Dialog(gate)
    shell.personal_view = None
    shell.library = None
    return shell


@pytest.mark.parametrize('enabled,pending,error,expected', [
    (False, False, None, False),
    (False, True, None, True),
    (True, False, None, True),
    (True, False, 'unavailable', True),
    (False, False, 'rejected', False),
    (False, False, 'expired', False),
    (False, False, 'closed', False),
])
def test_seven_header_states(enabled, pending, error, expected):
    gate = Gate(enabled, pending, error)
    shell = make_shell(gate)
    shell.sync_borrow()
    assert shell.borrow_switch.value is expected
    assert shell.borrow_dialog.status_updates == [gate.status()]
    if pending:
        with pytest.raises(RuntimeError): gate.require_enabled()
        assert gate.network_calls == 0


@pytest.mark.asyncio
async def test_off_during_confirmation_cancels_request():
    gate = Gate(pending=True)
    shell = make_shell(gate)
    shell.sync_borrow()
    await shell.borrow_changed(SimpleNamespace(value=False))
    assert shell.borrow_dialog.cancelled
    assert gate.status()['pending'] is False
    assert shell.borrow_switch.value is False
    with pytest.raises(RuntimeError): gate.require_enabled()
    assert gate.network_calls == 0


def test_pending_cancellation_expiry_navigation_and_restart():
    gate = Gate(pending=True)
    shell = make_shell(gate)
    shell.sync_borrow()
    assert shell.borrow_switch.value is True
    # A change of visible screen does not change the shared gate state.
    for active in (True, False, True):
        shell.personal_view = SimpleNamespace(active=active, availability=lambda **kw: None)
        shell.sync_borrow()
        assert shell.borrow_switch.value is True
    for reason in ('cancel', 'expired', 'closed'):
        gate.state.update(pending=False, error=reason)
        shell.sync_borrow()
        assert shell.borrow_switch.value is False
        gate.state.update(pending=True, error=None)
    restarted = make_shell(Gate())
    restarted.sync_borrow()
    assert restarted.borrow_switch.value is False


def test_pending_real_authorization_blocks_borrow_transport(tmp_path):
    from pixivvault_nicegui.external_vault import VaultError
    from test_premium_authorization import Protection, create

    vault, gate, transport = create(tmp_path / 'vault', Protection(), [1000])
    try:
        # Synthetic confirmation state: no credential is read or submitted.
        gate._pending = True
        shell = make_shell(gate)
        shell.sync_borrow()
        assert shell.borrow_switch.value is True
        assert gate.status()['enabled'] is False
        for operation in (vault.refresh, lambda: vault.search('fixture'), vault.start_keeper):
            with pytest.raises(VaultError): operation()
        assert transport.calls == []
    finally:
        gate.close()
        vault.close()


@pytest.mark.asyncio
async def test_seven_states_with_real_ranking_view(monkeypatch):
    from nicegui import ui
    from pixivvault_nicegui.ui.personal_ranking_view import PersonalRankingView
    from test_y_ranking_personal_20261118 import build

    services, vault, client = await build(monkeypatch, 'fix_y_states')
    calls = []
    def unexpected(*args, **kwargs):
        calls.append('network')
        raise AssertionError('unexpected borrow request')
    monkeypatch.setattr(vault, 'search', unexpected)
    monkeypatch.setattr(services, 'acquire_ranking_images', unexpected)
    gate = Gate()
    monkeypatch.setattr(services, 'premium_authorization', gate, raising=False)
    status = {}
    monkeypatch.setattr(vault, 'status', lambda: dict(status))
    view = None
    try:
        with client:
            switch = ui.switch('API切り替え', value=False)
            view = PersonalRankingView(services)
        view.active = True
        shell = SimpleNamespace(closed=False, borrow_switch=switch, services=services,
                                borrow_dialog=None, personal_view=view, library=None)
        cases = [
            (False, False, False, True, False, False, False, False, 'OFF'),
            (False, True, False, True, False, True, False, False, '資格を確認中'),
            (True, False, False, True, False, True, False, False, '接続状態を確認'),
            (True, False, True, False, False, True, False, False, ''),
            (True, False, True, True, False, True, True, False, ''),
            (True, False, True, True, True, True, True, False, ''),
            (False, False, False, True, False, False, False, False, 'OFF'),
        ]
        for enabled, pending, ready, tag, page, header, fetch, r18, guidance in cases:
            gate.state.update(enabled=enabled, pending=pending, error=None)
            status.clear()
            status.update(open=ready, mode='nana7mi' if ready else 'fallback',
                          transport_available=ready, crypto_available=True, busy=False,
                          auto_unlock_epoch=1)
            view._selected_tags = ('fixture',) if tag else ()
            monkeypatch.setattr(view, '_current_page', lambda: page)
            DemoShell.sync_borrow(shell)
            assert switch.value is header
            assert view.fetch_button.enabled is fetch
            assert view.r18.enabled is r18
            assert view.gallery.more_button.enabled is bool(fetch and page)
            assert guidance in view.access_notice.text
            if pending:
                assert not enabled and not calls
        assert not calls
    finally:
        if view is not None: view.close()
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_pending_off_fences_real_confirmation(tmp_path):
    from pixivvault_nicegui.premium_gate import PremiumGateError
    from pixivvault_nicegui.ui.premium_gate_view import PremiumGateDialog
    from test_premium_authorization import Protection, create

    vault, gate, transport = create(tmp_path / 'vault', Protection(), [1000])
    try:
        epoch = gate.begin_prompt()
        gate._pending = True
        shell = make_shell(gate)
        dialog = shell.borrow_dialog
        async def disable():
            await PremiumGateDialog.request_disable(dialog)
        dialog.closed = False
        dialog._stop_notice_wait_timer = lambda: None
        dialog.notice = SimpleNamespace(set_text=lambda text: None)
        dialog.on_change = None
        dialog.request_disable = disable
        shell.sync_borrow()
        await shell.borrow_changed(SimpleNamespace(value=False))
        assert dialog.cancelled and not gate.status()['enabled'] and not gate.status()['pending']
        assert shell.borrow_switch.value is False
        with pytest.raises(PremiumGateError): gate.confirm(True, expected_epoch=epoch)
        assert transport.calls == []
    finally:
        gate.end_prompt()
        gate.close()
        vault.close()
