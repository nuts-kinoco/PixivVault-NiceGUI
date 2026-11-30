from types import SimpleNamespace

import pytest
from nicegui import Client, ui
from pixivvault_nicegui.ui.premium_gate_view import vault_unlock_error_message
from pixivvault_nicegui.premium_read import unavailable_message
from test_premium_authorization import Protection, create, enable


def test_benchmark_startup_override_preserves_saved_borrow_configuration(tmp_path, monkeypatch):
    root = tmp_path / 'vault'
    protection = Protection()
    vault, gate, _ = create(root, protection, [1000])
    enable(gate, True)
    gate.initialize_vault('1', 'generated-signing-key')
    gate.close()
    vault.close()
    monkeypatch.setenv('PIXIVVAULT_PREMIUM_STARTUP', 'off')
    vault, gate, transport = create(root, protection, [1000])
    try:
        assert not gate.status()['enabled']
        assert not vault.status()['open']
        assert transport.calls == []
    finally:
        gate.close()
        vault.close()
    monkeypatch.delenv('PIXIVVAULT_PREMIUM_STARTUP')
    vault, gate, transport = create(root, protection, [1000])
    try:
        assert gate.status()['enabled'] and vault.status()['open']
        assert transport.calls == []
    finally:
        gate.close()
        vault.close()


@pytest.mark.asyncio
async def test_missing_configuration_opens_setup_only_from_toggle(tmp_path):
    import asyncio
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ui.shell import DemoShell

    vault, gate, transport = create(tmp_path / 'vault', Protection(), [1000])
    services = ApplicationServices()
    services.external_vault = vault
    services.premium_authorization = gate
    services.default_uid_path = None
    client = Client(ui.page('/smalldec-header-setup'))
    try:
        with client:
            shell = DemoShell(services)
            try:
                dialog = shell.borrow_dialog
                assert not shell.borrow_switch.value
                assert not dialog.password_dialog.value
                task = asyncio.create_task(shell.borrow_changed(SimpleNamespace(value=True)))
                await asyncio.sleep(0)
                assert dialog.password_dialog.value and dialog.setup_note.visible
                assert not shell.borrow_switch.value
                dialog.cancel_password_prompt()
                await task
                assert transport.calls == []
            finally:
                shell.close()
    finally:
        client.delete()
        gate.close()
        services.close()


@pytest.mark.parametrize('code', ['busy', 'payout-limit', 'account-cooldown', 'borrow-accounts-cooling-down'])
def test_busy_and_budget_guidance_asks_user_to_retry_later(code):
    assert 'しばらくしてから再試行' in unavailable_message(code)
    assert 'しばらくしてから再試行' in vault_unlock_error_message(code)


def test_pool_quota_guidance_survives_when_only_the_pool_error_is_available():
    assert 'しばらくしてから再試行' in unavailable_message('borrow-accounts-unavailable')
