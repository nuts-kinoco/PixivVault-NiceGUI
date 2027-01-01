import asyncio
import json
import threading
from types import SimpleNamespace

import pytest
from nicegui import Client, ui

from pixivvault_nicegui import external_vault_autounlock, premium_gate
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.shell import DemoShell
from test_external_vault import FixtureCrypto, FixtureTransport
from test_premium_authorization import CHECK, Protection, create, enable


class PayoutTransport(FixtureTransport):
    def __init__(self):
        super().__init__()
        self.paid = threading.Event()

    def bind_request_budget(self, reserve):
        self.reserve = reserve

    def fetch_account(self, uid, secret, slot, now):
        self.reserve('payout', uid)
        result = super().fetch_account(uid, secret, slot, now)
        self.paid.set()
        return result


async def wait_for_payout_completion(vault):
    while vault.status()['busy']:
        await asyncio.sleep(0.01)


@pytest.fixture
def app_vault(tmp_path, monkeypatch):
    root = tmp_path / 'vault'
    protection = Protection()
    monkeypatch.delenv('PIXIVVAULT_PREMIUM_STARTUP', raising=False)
    salt, verifier, iterations = CHECK
    settings = tmp_path / 'local-constants.json'
    settings.write_text(json.dumps({
        'premium_salt_hex': salt.hex(),
        'premium_verifier_hex': verifier.hex(),
        'premium_iterations': iterations,
    }), encoding='utf-8')
    monkeypatch.setenv('PIXIVVAULT_LOCAL_CONSTANTS', str(settings))
    monkeypatch.setattr(premium_gate, '_dpapi', protection)
    monkeypatch.setattr(external_vault_autounlock, '_dpapi', protection)

    def launch():
        transport = PayoutTransport()
        services = ApplicationServices(external_vault_root=root, external_vault_transport=transport,
                                       external_vault_crypto=FixtureCrypto())
        services.default_uid_path = None
        return services, transport

    return root, protection, launch


def test_off_service_start_keeps_the_saved_key_without_taking_the_vault_owner(app_vault, monkeypatch):
    from pixivvault_nicegui import external_vault

    root, protection, launch = app_vault
    vault, gate, _ = create(root, protection, [1000])
    try:
        enable(gate, True)
        gate.initialize_vault('1', 'synthetic-signing-key')
        gate.disable()
    finally:
        gate.close()
        vault.close()

    def unexpected_owner(*args, **kwargs):
        pytest.fail('OFF application startup attempted to acquire the vault owner')

    monkeypatch.setattr(external_vault, '_owner_lock', unexpected_owner)
    services, transport = launch()
    try:
        assert not services.premium_authorization.status()['enabled']
        assert services.premium_authorization.has_saved_material()
        assert not services.external_vault.status()['open']
        assert services.external_vault._keeper is None and not transport.calls
    finally:
        services.close()


@pytest.mark.asyncio
async def test_shell_toggle_off_stops_real_service_keeper_and_stays_off(app_vault):
    root, protection, launch = app_vault
    vault, gate, _ = create(root, protection, [1000])
    enable(gate, True)
    gate.initialize_vault('1', 'fixture-signing-key')
    gate.close()
    vault.close()

    services, transport = launch()
    vault = services.external_vault
    keeper = vault._keeper
    client = Client(ui.page('/review-premium-off'))
    try:
        assert keeper is not None
        assert await asyncio.to_thread(transport.paid.wait, 5)
        await asyncio.wait_for(wait_for_payout_completion(vault), 5)
        assert vault._request_budget.payout_limit == 10
        assert vault._request_budget.payout_window == 5 * 3600
        with client:
            shell = DemoShell(services)
            try:
                assert shell.borrow_switch.value
                await shell.borrow_changed(SimpleNamespace(value=False))
                assert not shell.borrow_switch.value and not vault.status()['open']
                controls = {element.props.get('data-testid') for element in shell.root.descendants()}
                assert not controls & {'premium-setup-shell', 'premium-recovery-shell', 'premium-off-choices'}
                await asyncio.to_thread(keeper.join, 5)
                assert not keeper.is_alive()
                assert len(transport.calls) == 1
            finally:
                shell.close()
    finally:
        services.close()
        client.delete()
        await asyncio.to_thread(keeper.join, 5)

    services, transport = launch()
    try:
        assert not services.premium_authorization.status()['enabled']
        assert services.external_vault._keeper is None and transport.calls == []
        assert (root / 'premium-material.dpapi').exists()
    finally:
        vault = services.external_vault
        services.close()
        if vault._keeper is not None:
            await asyncio.to_thread(vault._keeper.join, 5)


@pytest.mark.asyncio
async def test_switch_sync_during_verification_does_not_dispatch_off(app_vault, monkeypatch):
    from nicegui import core
    from test_premium_authorization import TEST_PASSWORD

    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    _, _, launch = app_vault
    services, _ = launch()
    gate = services.premium_authorization
    client = Client(ui.page('/review-premium-switch-sync'))
    try:
        with client:
            shell = DemoShell(services)
            try:
                off_dispatched = []

                async def record_off():
                    off_dispatched.append(True)

                monkeypatch.setattr(shell.borrow_dialog, 'request_disable', record_off)
                epoch = gate.begin_prompt()
                gate.authenticate(TEST_PASSWORD, expected_epoch=epoch)
                shell.sync_borrow()
                await asyncio.sleep(0)
                assert shell.borrow_switch.value is True
                with gate.verification_scope(epoch):
                    shell.sync_borrow()
                    await asyncio.sleep(0)
                    assert shell.borrow_switch.value is False
                    assert not shell.borrow_switch.enabled
                    assert off_dispatched == []
            finally:
                gate.end_prompt()
                shell.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.parametrize('mode', ['off', ' OFF ', '0'])
def test_benchmark_override_never_starts_service_keeper(app_vault, monkeypatch, mode):
    root, protection, launch = app_vault
    vault, gate, _ = create(root, protection, [1000])
    enable(gate, True)
    gate.initialize_vault('1', 'fixture-signing-key')
    gate.close()
    vault.close()
    monkeypatch.setenv('PIXIVVAULT_PREMIUM_STARTUP', mode)
    services, transport = launch()
    try:
        assert not services.premium_authorization.status()['enabled']
        assert services.external_vault._keeper is None and transport.calls == []
        assert (root / 'premium-material.dpapi').is_file()
    finally:
        vault = services.external_vault
        services.close()
        if vault._keeper is not None:
            vault._keeper.join(5)


@pytest.mark.parametrize('revoked', [False, True], ids=['missing-proof', 'old-off'])
@pytest.mark.asyncio
async def test_locked_initialized_vault_opens_password_dialog_from_toggle(app_vault, revoked):
    root, protection, launch = app_vault
    vault, gate, _ = create(root, protection, [1000])
    vault.initialize('fixture-vault-password', '1', 'fixture-signing-key')
    if revoked:
        gate.disable()
    gate.close()
    vault.close()
    services, transport = launch()
    client = Client(ui.page('/review-premium-setup'))
    try:
        with client:
            shell = DemoShell(services)
            try:
                assert not shell.borrow_switch.value
                assert not shell.borrow_dialog.password_dialog.value
                task = asyncio.create_task(shell.borrow_changed(SimpleNamespace(value=True)))
                await asyncio.sleep(0)
                assert shell.borrow_dialog.password_dialog.value
                assert not shell.borrow_dialog.setup_note.visible
                shell.borrow_dialog.cancel_password_prompt()
                await task
                assert services.external_vault._keeper is None and transport.calls == []
            finally:
                shell.close()
    finally:
        client.delete()
        services.close()
