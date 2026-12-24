"""Moved vaults, real CurrentUser DPAPI, synthetic accounts and no network."""
import shutil

import pytest
from required_network_guard import no_network
from test_external_vault import FixtureCrypto, FixtureTransport
from test_premium_authorization import Protection, TEST_PASSWORD, create, enable

from pixivvault_nicegui import external_vault_autounlock as auto
from pixivvault_nicegui.external_vault import ExternalVaultService, LegacyVaultCrypto, VaultError
from pixivvault_nicegui.native_profile import STORAGE_FOLDER, STORAGE_IDENTITY, STORAGE_MARKER
from pixivvault_nicegui.native_storage_move import copy_and_verify_storage
from pixivvault_nicegui.premium_read import PremiumSearch, require_borrow_ready, unavailable_message


@pytest.mark.parametrize('previously_on', [True, False])
def test_storage_copy_password_activation_restores_borrowed_search(tmp_path, previously_on):
    src, dst = tmp_path / 'src', tmp_path / 'dst'
    base = src / STORAGE_FOLDER
    base.mkdir(parents=True)
    (base / STORAGE_MARKER).write_bytes(STORAGE_IDENTITY)
    dst.mkdir()
    protection = Protection()
    original, gate, _ = create(base / 'external-vault', protection, [1000])
    try:
        enable(gate, remember=True)
        gate.initialize_vault('17', 'generated-secret')
        original.configure_auto_unlock(previously_on)
        source_record = auto.AutoUnlockRecord(original.root).path
        before = source_record.read_bytes()
    finally:
        gate.close()
        original.close()

    copy_and_verify_storage(src, dst)
    root = dst / STORAGE_FOLDER / 'external-vault'
    vault, gate, wire = create(root, protection, [1000])
    try:
        record = auto.AutoUnlockRecord(root)
        assert record.path.read_bytes() == before
        assert vault.status()['auto_unlock_state'] == 'unknown'
        assert not gate.status()['enabled'] and not vault.try_auto_unlock()
        with pytest.raises(VaultError, match='vault-state-unavailable'):
            require_borrow_ready(vault)
        epoch = gate.begin_prompt()
        assert not gate.prepare_saved_material(expected_epoch=epoch)
        with pytest.raises(VaultError, match='unlock-failed'):
            vault.unlock('incorrect')
        assert record.path.read_bytes() == before and wire.calls == []
        revision = vault._pointer()
        gate.authenticate(TEST_PASSWORD, expected_epoch=epoch)
        assert vault._pointer() == revision and wire.calls == []
        gate.verify_activation(epoch, False, '', '')
        gate.end_prompt()
        assert gate.status()['enabled']
        result = PremiumSearch(vault).search('example', borrow_only=True)
        assert result['_read_route'] == 'borrowed' and result['illusts'][0]['id'] == 1
        assert not vault.status()['auto_unlock_save_failed']
        assert vault.status()['auto_unlock_state'] == 'off'
        assert record.read(vault._meta['salt'])['key'] == ''
        assert source_record.read_bytes() == before
        vault.lock()
        assert not vault.try_auto_unlock()
    finally:
        gate.close()
        vault.close()


@pytest.fixture
def moved(tmp_path):
    vault, gate, _ = create(tmp_path / 'old', Protection(), [1000])
    try:
        enable(gate)
        gate.initialize_vault('17', 'generated-secret')
        vault.configure_auto_unlock(True)
        material = gate._material.copy()
    finally:
        gate.close()
        vault.close()
    return shutil.copytree(vault.root, tmp_path / 'new'), material


def test_derived_key_and_stale_prompt_cannot_repair(moved):
    root, material = moved
    vault = ExternalVaultService(root, crypto=FixtureCrypto(), transport=FixtureTransport())
    try:
        path = auto.AutoUnlockRecord(root).path
        before = path.read_bytes()
        epoch = vault.unlock_request_epoch()
        vault.unlock_derived(material)
        with pytest.raises(VaultError, match='vault-state-unavailable'):
            require_borrow_ready(vault)
        vault.lock()
        with pytest.raises(VaultError, match='stale-session'):
            vault.unlock(TEST_PASSWORD, expected_epoch=epoch)
        assert path.read_bytes() == before and vault.transport.calls == []
    finally:
        vault.close()


@pytest.mark.parametrize('failure', ['malformed', 'wrong-vault', 'write-denied'])
def test_unknown_state_blocks_activation_before_probe(moved, monkeypatch, failure):
    root, _ = moved
    vault, gate, wire = create(root, Protection(), [1000])
    try:
        path = auto.AutoUnlockRecord(root).path
        if failure == 'malformed':
            path.write_bytes(b'{')
        elif failure == 'wrong-vault':
            auto.AutoUnlockRecord(root).write('other-vault', enabled=False)
        else:
            def deny(*args, **kwargs):
                raise PermissionError()
            monkeypatch.setattr(auto, '_write', deny)
        before = path.read_bytes()
        epoch = gate.begin_prompt()
        gate.authenticate(TEST_PASSWORD, expected_epoch=epoch)
        assert vault.status()['auto_unlock_save_failed']
        with pytest.raises(VaultError, match='vault-state-unavailable'):
            require_borrow_ready(vault)
        with pytest.raises(VaultError, match='vault-state-unavailable'):
            gate.verify_activation(epoch, False, '', '')
        assert not gate.status()['enabled'] and wire.calls == []
        assert path.read_bytes() == before
    finally:
        gate.close()
        vault.close()


@pytest.mark.usefixtures('synthetic_vault_device_settings')
@pytest.mark.parametrize('corrupt', [True, False])
def test_moved_vault_checks_ciphertext_and_preserves_stop(tmp_path, corrupt):
    from test_oauth_send_boundary import make_vault

    original, wire, scope = make_vault(tmp_path, [], crypto=LegacyVaultCrypto())
    try:
        original.configure_auto_unlock(True)
    finally:
        original.close()
    root = original.root.rename(tmp_path / 'renamed')
    scope.gate.trip(429)
    stop = scope.gate.snapshot()
    vault = ExternalVaultService(root, crypto=original.crypto, transport=original.transport)
    try:
        record = auto.AutoUnlockRecord(root).path
        before = record.read_bytes()
        ciphertext = root / 'generations' / vault._pointer() / 'vault.enc'
        if corrupt:
            raw = bytearray(ciphertext.read_bytes())
            raw[-1] ^= 1
            ciphertext.write_bytes(raw)
            with pytest.raises(VaultError, match='invalid-ciphertext'):
                vault.unlock('generated-password')
            assert not vault.status()['open'] and record.read_bytes() == before
        else:
            vault.unlock('generated-password')
            assert vault.status()['auto_unlock_state'] == 'off'
            with pytest.raises(VaultError, match='pixiv-network-stopped'):
                PremiumSearch(vault).search('example', borrow_only=True)
        assert scope.gate.snapshot() == stop and wire.calls == []
    finally:
        vault.close()


def test_unknown_state_explains_password_recovery():
    from pixivvault_nicegui.ui.premium_gate_view import verification_error_message

    message = unavailable_message('vault-state-unavailable')
    assert 'パスワード' in message and 'ON' in message
    assert verification_error_message('vault-state-unavailable') == message
    assert verification_error_message('premium-restore-unconfirmed') == message
