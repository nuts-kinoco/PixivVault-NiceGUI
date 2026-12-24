import asyncio
import subprocess
import sys
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from pixivvault_nicegui.lightweight_backup import collect_service_backup_targets
from pixivvault_nicegui.premium_read import borrow_enabled, borrowed_ready
from pixivvault_nicegui.ui.premium_gate_view import ON_CONFIRMED, VERIFYING
from test_premium_authorization import Protection, TEST_PASSWORD, create, enable
from test_premium_popup_recovery import Harness


@pytest.mark.asyncio
@pytest.mark.parametrize('evidence,expected', [
    ('http-429', 'HTTP 429'), ('not-sent', '送信前'), ('sent-no-response', '応答なし'),
])
async def test_activation_notice_uses_attempt_evidence(tmp_path, monkeypatch, evidence, expected):
    import json
    from pixivvault_nicegui.external_vault import VaultError
    from pixivvault_nicegui.premium_diagnostic import local_refusal, status_observed, send_started
    harness = Harness(tmp_path, monkeypatch)
    harness.gate.diagnostic_root = tmp_path
    def fail_probe():
        if evidence == 'http-429':
            status_observed(429)
        elif evidence == 'not-sent':
            local_refusal('rate-limited')
        elif evidence == 'sent-no-response':
            send_started()
        raise VaultError('rate-limited')
    monkeypatch.setattr(harness.vault, 'probe_premium_search', fail_probe)
    try:
        dialog = harness.open_dialog()
        await harness.submit(TEST_PASSWORD, 'synthetic-signing-key')
        assert expected in dialog.notice.text
        assert not harness.gate.status()['enabled']
    finally:
        harness.close()
    path = tmp_path / 'premium-verification-diagnostic.json'
    assert json.loads(path.read_text(encoding='utf-8'))[-1]['communication'] == ('http-response' if evidence == 'http-429' else evidence)


@pytest.mark.asyncio
async def test_popular_ordinary_results_without_premium_evidence_leave_borrow_off(tmp_path, monkeypatch):
    harness = Harness(tmp_path, monkeypatch)
    harness.transport.probe_premium = None
    harness.transport.response = {'illusts': [{'id': 1, 'total_bookmarks': 1500}]}
    try:
        dialog = harness.open_dialog()
        await harness.submit(TEST_PASSWORD, 'synthetic-signing-key')
        assert harness.gate.status()['enabled'] is False
        assert harness.vault.status()['open'] is False
        assert not harness.keeper
        assert [call[0] for call in harness.transport.calls] == ['refresh']
        assert 'プレミアムを確認できませんでした' in dialog.notice.text
    finally:
        harness.close()


def test_process_exit_during_search_does_not_restore_unconfirmed_on(tmp_path):
    root = tmp_path/'generated-vault'
    protection = Protection()
    protection._cipher = AESGCM(bytes(32))  # Shared synthetic protector for this subprocess fixture.
    vault, gate, _ = create(root, protection, [1000])
    try:
        enable(gate, True)
        gate.initialize_vault('1', 'synthetic-signing-key')
        gate.disable()
    finally:
        gate.close()
        vault.close()

    script = """
import os
import sys
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
sys.path.insert(0, sys.argv[2])
from test_premium_authorization import Protection, create
protection = Protection()
protection._cipher = AESGCM(bytes(32))
vault, gate, transport = create(Path(sys.argv[1]), protection, [1000])
epoch = gate.begin_prompt()
assert gate.prepare_saved_material(expected_epoch=epoch)
def simulate_exit_during_search(*args):
    assert gate.status()['verifying'] and not gate.status()['enabled']
    os._exit(71)
transport.search = simulate_exit_during_search
gate.verify_activation(epoch, True, '', '')
"""
    result = subprocess.run(
        [sys.executable, '-B', '-c', script, str(root), str(Path(__file__).parent)],
        cwd=tmp_path, capture_output=True, timeout=20,
    )
    assert result.returncode == 71
    reopened, restored, wire = create(root, protection, [1000])
    try:
        assert restored.has_saved_material()
        assert not restored.status()['enabled'] and not reopened.status()['open']
        assert not wire.calls
    finally:
        restored.close()
        reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('interruption', ['off','close','cancel'])
async def test_verification_cannot_reenable_after_interruption(tmp_path, monkeypatch, interruption):
    harness = Harness(tmp_path, monkeypatch)
    release = Event()
    entered = Event()
    search = harness.transport.search

    def delayed_search(*args):
        entered.set()
        assert release.wait(5)
        return search(*args)

    task = None
    try:
        harness.gate.disable()
        dialog = harness.open_dialog()
        with harness.client:
            dialog.add_clear_saved_control()
        monkeypatch.setattr(harness.transport, 'search', delayed_search)
        task = asyncio.create_task(harness.submit(TEST_PASSWORD, 'synthetic-signing-key', remember=True))
        assert await asyncio.to_thread(entered.wait, 5)
        fence = harness.gate._path('activation-state')
        protected = harness.gate._path('activation.dpapi')
        before = protected.read_bytes()
        assert fence.read_bytes() == b'off\n'
        assert harness.gate.status()['verifying']
        assert not borrow_enabled(harness.vault) and not borrowed_ready(harness.vault)
        assert not harness.keeper
        assert harness.gate.begin_prompt() is None
        await dialog.request_enable()
        assert dialog.notice.text == VERIFYING
        dialog.sync_success_notice(harness.gate.status())
        assert dialog.notice.text == VERIFYING and not dialog.clear_button.enabled

        assert protected.read_bytes() == before

        if interruption == 'off':
            await dialog.request_disable()
        elif interruption == 'close':
            dialog.close()
            assert protected.read_bytes() == before
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert protected.read_bytes() == before
        release.set()
        if not task.cancelled():
            await task
        for _ in range(400):
            if not harness.gate.status()['verifying']:
                break
            await asyncio.sleep(.01)
        assert not harness.gate.status()['verifying'] and not harness.gate.status()['enabled']
        assert not harness.vault.status()['open'] and not harness.keeper
        assert not harness.gate.has_saved_material()
        assert fence.read_bytes() == b'off\n'
    finally:
        release.set()
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        harness.close()


@pytest.mark.asyncio
async def test_success_notice_and_backup_exclude_sensitive_material(tmp_path, monkeypatch, caplog):
    harness = Harness(tmp_path, monkeypatch)
    sign = 'synthetic-d5-no-echo-signing-key'
    uid = '61719'
    try:
        dialog = harness.open_dialog(None)
        await harness.submit(TEST_PASSWORD, sign, uid.encode(), remember=True)
        assert dialog.notice.text == ON_CONFIRMED
        assert ('positive', True) in harness.client._pv_action_notices.values()
        material = harness.gate._read_protected('material.dpapi')
        visible = repr([(element.props, getattr(element, 'text', ''), getattr(element, 'value', ''))
                        for element in dialog.password_dialog.descendants()])
        for sensitive in (TEST_PASSWORD, sign, uid, 'synthetic-access-'+uid, material['key']):
            assert sensitive not in visible and sensitive not in caplog.text
        assert harness.gate._path('material.dpapi').is_file()
        targets, protected = collect_service_backup_targets(SimpleNamespace(external_vault_root=harness.vault.root))
        assert not targets and harness.vault.root in protected
        harness.gate.disable()
        dialog.sync_success_notice(harness.gate.status())
        assert dialog.notice.text != ON_CONFIRMED
    finally:
        harness.close()
