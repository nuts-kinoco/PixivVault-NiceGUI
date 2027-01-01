"""Offline activation-path checks, runnable against the pre-diagnostic tree."""
import json
import os

import pytest

from pixivvault_nicegui.external_vault import VaultError
from pixivvault_nicegui.external_vault_transport import VaultResponse
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateBusy
from test_d5_borrow_probe_wire import activation


@pytest.mark.parametrize('case,code,stage,communication,status,sends,wait', [
    ('payout429', 'rate-limited', 'payout', 'http-response', 429, 1, 3000),
    ('payout-wait', 'rate-limited', 'refresh', 'not-sent', None, 0, 3000),
    ('backoff', 'backoff', 'refresh', 'not-sent', None, 0, 3000),
    ('payout-budget', 'payout-limit', 'budget', 'not-sent', None, 0, 0),
    ('borrow-budget', 'account-cooldown', 'budget', 'not-sent', None, 0, 0),
    ('vault-busy', 'busy', 'probe', 'not-sent', None, 0, 0),
    ('gate-busy', 'pixiv-network-busy', 'payout', 'not-sent', None, 0, 0),
])
def test_activation_reason_path(activation, tmp_path, monkeypatch, case, code,
                                stage, communication, status, sends, wait):
    replies = [VaultResponse(429, {'quotas': [{'remaining': 0, 'resetsAt': 4000000}]})] if case == 'payout429' else []
    vault, gate, wire, scope, policy, epoch = activation(
        replies, payout_limit=0 if case == 'payout-budget' else 10,
        borrow_limit=0 if case == 'borrow-budget' else 200)
    gate.diagnostic_root = tmp_path
    if case in ('payout-wait', 'backoff'):
        revision, data = vault._snapshot()
        data['slots']['1']['payout_not_before' if case == 'payout-wait' else 'backoff_until'] = 4000
        vault._publish(revision, data)
    if case == 'vault-busy':
        assert vault._busy.acquire(False)
    if case == 'gate-busy':
        def busy():
            raise ManagedNetworkGateBusy('synthetic contention')
        monkeypatch.setattr(scope.gate, 'request', busy)
    try:
        with pytest.raises(VaultError) as caught:
            gate.verify_activation(epoch, True, '', '')
    finally:
        if case == 'vault-busy':
            vault._busy.release()
    assert caught.value.code == code
    assert len(wire.calls) == sends
    assert not scope.gate.snapshot().blocked and not policy._rate_stopped
    vault.unlock('generated-password')
    assert vault.status()['slots'][0]['retry_after'] == wait
    assert not gate.status()['enabled']
    if not os.environ.get('UC0518_BASELINE'):
        entry = json.loads((tmp_path / 'premium-verification-diagnostic.json').read_text(encoding='utf8'))[-1]
        assert (entry['reason'], entry['stage'], entry['communication'], entry['http_status']) == (code, stage, communication, status)


def test_every_limit_message_keeps_the_retry_guidance():
    from pixivvault_nicegui.premium_diagnostic import REASONS
    from pixivvault_nicegui.ui.premium_gate_view import verification_error_message

    for reason in REASONS:
        for diagnostic in (None, 'not-sent', 'sent-no-response', 'http-429', 'not-sent-after-429'):
            message = verification_error_message(reason, diagnostic)
            assert message.endswith('しばらく待ってからもう一度試してください。')


def test_integrity_revocation_does_not_wait_for_the_diagnostic_write(activation, tmp_path, monkeypatch):
    from pixivvault_nicegui import premium_diagnostic

    vault, gate, wire, scope, policy, epoch = activation([])
    gate.diagnostic_root = tmp_path
    order = []

    def broken():
        raise VaultError('invalid-vault')

    def slow_record(*_args):
        order.append('record')
        gate.cancel_prompt(epoch)  # The dialog closes while the file is written.

    monkeypatch.setattr(vault, 'probe_premium_search', broken)
    monkeypatch.setattr(premium_diagnostic, 'record', slow_record)
    monkeypatch.setattr(gate, 'revoke_for_integrity_failure', lambda code: order.append(code))
    with pytest.raises(VaultError):
        gate.verify_activation(epoch, False, '', '')
    assert order == ['invalid-vault', 'record']
