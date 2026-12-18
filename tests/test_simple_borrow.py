from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from pixivvault_nicegui.ui.premium_gate_view import ON_CONFIRMED

from pixivvault_nicegui import external_vault_autounlock
from pixivvault_nicegui.external_vault import ExternalVaultService, VaultError
from pixivvault_nicegui.external_vault_transport import ACCOUNT, OAUTH
from pixivvault_nicegui.premium_read import require_borrow_ready
from test_oauth_send_boundary import make_vault, payout
from pixivvault_nicegui.premium_gate import PremiumAuthorization
from test_premium_authorization import CHECK, Protection, TEST_PASSWORD, enable
from test_premium_popup_recovery import Harness
from test_vault_discard_shutdown import FRESH, ROTATED


REJECTED_REFRESH = 'fixture-rejected'


@pytest.mark.asyncio
async def test_on_prompt_resolves_pending_without_replaying(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch)
    try:
        dialog = h.open_dialog(None)
        await h.submit(TEST_PASSWORD, 'fixture-key', b'12345')
        epoch, data = h.vault._snapshot()
        data['slots']['12345'].update(oauth_send_pending=True, refresh_token=REJECTED_REFRESH)
        h.vault._publish(epoch, data)
        old_generation = h.vault.root / 'generations' / h.vault._revision / 'vault.enc'
        old_bytes = old_generation.read_bytes()
        h.gate.disable()

        await h.submit(TEST_PASSWORD)

        assert h.gate.status()['enabled'] and h.gate.status()['remembered']
        assert not h.vault.status()['oauth_review_required']
        require_borrow_ready(h.vault)
        assert 'refresh_token' not in h.vault._snapshot()[1]['slots']['12345']
        assert h.transport.calls == [] and old_generation.read_bytes() == old_bytes
        assert dialog.notice.text == ON_CONFIRMED
        assert not hasattr(dialog, 'recovery_dialog') and not hasattr(dialog, 'off_choices')
    finally:
        h.close()


@pytest.mark.usefixtures("synthetic_vault_device_settings")
def test_automatic_open_recovers_a_verified_result_without_communication(tmp_path, monkeypatch):
    from test_vault_known_result_recovery import interrupted_result

    protect = Protection()
    monkeypatch.setattr(external_vault_autounlock, '_dpapi', protect)

    def save_on(vault):
        vault.premium_authorization = PremiumAuthorization(vault, verifier=CHECK, protect=protect)
        enable(vault.premium_authorization, True)

    reopened = None
    vault, wire, scope = interrupted_result(tmp_path, monkeypatch, before_refresh=save_on)
    try:
        scope.gate.trip(429)
        stopped = scope.gate.snapshot()
        vault.premium_authorization.close()
        vault.close()
        reopened = ExternalVaultService(vault.root, crypto=vault.crypto, transport=vault.transport, clock=lambda: 5000)
        gate = PremiumAuthorization(reopened, verifier=CHECK, protect=protect)

        assert gate.status()['enabled'] and reopened.status()['open']
        assert not reopened.status()['oauth_review_required']
        assert reopened._snapshot()[1]['slots']['1'].get('access_token') == 'generated-recovered-access'
        assert wire.calls == [ACCOUNT, OAUTH] and scope.gate.snapshot() == stopped
    finally:
        if reopened is not None:
            gate.close()
            reopened.close()
        vault.close()


def test_next_borrow_waits_for_oauth_and_does_not_discard_its_result(tmp_path, monkeypatch):
    vault, wire, _ = make_vault(tmp_path, [payout(), ROTATED])
    gate = PremiumAuthorization(vault, verifier=CHECK, protect=Protection())
    enable(gate)
    vault.premium_authorization = gate
    entered, release = Event(), Event()
    original = vault._save_known_result

    def before_send(url):
        if url == OAUTH:
            entered.set()
            assert release.wait(5)

    def before_save(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    try:
        for stage in ('send', 'save'):
            wire.before_send = before_send if stage == 'send' else None
            monkeypatch.setattr(vault, '_save_known_result', before_save if stage == 'save' else original)
            uid = 1 if stage == 'send' else 2
            if stage == 'save':
                wire.responses.extend((payout(), ROTATED))
            entered.clear()
            release.clear()
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(vault.refresh, uid)
                try:
                    assert entered.wait(5) and vault.status()['oauth_review_required']
                    revision = vault._revision
                    with pytest.raises(VaultError, match='busy'):
                        require_borrow_ready(vault)
                    assert vault._revision == revision and vault.status()['oauth_review_required']
                finally:
                    release.set()
                pending.result(timeout=5)
        assert not vault.status()['oauth_review_required']
    finally:
        gate.close()
        vault.close()


def test_next_borrow_recovers_locally_before_normal_payout(tmp_path):
    vault, wire, _ = make_vault(tmp_path, [payout(), VaultError('transport-failed'), FRESH])
    gate = PremiumAuthorization(vault, verifier=CHECK, protect=Protection())
    enable(gate)
    vault.premium_authorization = gate
    try:
        with pytest.raises(VaultError, match='pixiv-outcome-uncertain'):
            vault.refresh(1)
        require_borrow_ready(vault)
        assert wire.calls == [ACCOUNT, OAUTH]
        vault.refresh(1)
        assert wire.calls == [ACCOUNT, OAUTH, ACCOUNT]
        assert not vault.status()['oauth_review_required']
    finally:
        gate.close()
        vault.close()


def test_reopen_and_resolution_save_failure_leave_borrow_off_and_history_intact(tmp_path, monkeypatch):
    protect = Protection()
    monkeypatch.setattr(external_vault_autounlock, '_dpapi', protect)
    vault, wire, _ = make_vault(tmp_path, [payout(), VaultError('transport-failed')])
    gate = PremiumAuthorization(vault, verifier=CHECK, protect=protect)
    enable(gate, True)
    vault.premium_authorization = gate
    try:
        with pytest.raises(VaultError, match='pixiv-outcome-uncertain'):
            vault.refresh(1)
        current = (vault.root / 'CURRENT').read_bytes()
        generation = vault.root / 'generations' / vault._revision / 'vault.enc'
        original = generation.read_bytes()
        vault.lock()

        def fail_save(*args, **kwargs):
            raise OSError('synthetic save failure')

        monkeypatch.setattr(vault, '_commit', fail_save)
        with pytest.raises(VaultError, match='premium-recovery-failed'):
            gate.restore_vault()
        assert not gate.status()['enabled'] and not vault.status()['open']
        assert gate.status()['error'] == 'premium-recovery-failed'
        assert (vault.root / 'premium-activation-state').read_bytes() == b'off\n'
        assert (vault.root / 'CURRENT').read_bytes() == current and generation.read_bytes() == original
        assert wire.calls == [ACCOUNT, OAUTH]
    finally:
        gate.close()
        vault.close()
