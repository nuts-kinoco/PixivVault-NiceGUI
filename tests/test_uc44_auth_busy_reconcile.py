import pytest
from pixivvault_nicegui import auth_status as A
from pixivvault_nicegui.native_auth_result import NativeAuthResult
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateBusy, ManagedNetworkStopped
from test_fix_notice_round7_20261122 import linked_owners
from test_fix_notice_round14_20261122 import native_binding


@pytest.mark.asyncio
async def test_busy_header_reconciles_only_after_local_admission(tmp_path, monkeypatch):
    local, shared, _ = linked_owners(tmp_path)
    binding = native_binding(local, shared)
    busy = A.status_from_result(NativeAuthResult('busy'))
    binding.auth_status.publish(busy)
    def deny(*args, **kwargs):
        raise ManagedNetworkGateBusy('busy')
    monkeypatch.setattr(binding, '_confirm_request_notice_reader', deny)
    await binding.reconcile_busy_auth_status()
    assert binding.auth_status.status is busy
    monkeypatch.setattr(binding, '_confirm_request_notice_reader', lambda *a, **k: ((local.gate, shared.gate), False))
    await binding.reconcile_busy_auth_status()
    assert binding.auth_status.status == A.UNCHECKED
    binding.close()


@pytest.mark.asyncio
async def test_busy_reconciliation_preserves_newer_auth_result(tmp_path, monkeypatch):
    local, shared, _ = linked_owners(tmp_path)
    binding = native_binding(local, shared)
    binding.auth_status.publish(A.status_from_result(NativeAuthResult('busy')))
    newer = A.status_from_result(NativeAuthResult('stopped', 401))
    def confirm(*args, **kwargs):
        binding.auth_status.publish(newer)
        return ((local.gate, shared.gate), False)
    monkeypatch.setattr(binding, '_confirm_request_notice_reader', confirm)
    await binding.reconcile_busy_auth_status()
    assert binding.auth_status.status is newer
    binding.close()

@pytest.mark.asyncio
async def test_real_gate_busy_releases_then_stop_remains_fenced(tmp_path):
    from contextlib import closing
    from test_fix_notice_round7_20261122 import linked_owners
    from test_fix_notice_round14_20261122 import native_binding
    from test_fix_notice_round4_20261122 import hold_windows_lock
    from test_fix_notice_round9_20261122 import guarded_reader
    from test_stage5_r1_shared_stop_transport import IMAGE

    local, shared, credential = linked_owners(tmp_path)
    sent = []
    with closing(native_binding(local, shared)) as binding, \
         guarded_reader(local, shared, credential, lambda *_: sent.append(1) or b'image') as reader:
        busy = A.status_from_result(NativeAuthResult('busy'))
        binding.auth_status.publish(busy)
        with hold_windows_lock(shared.gate.lock_path, exclusive_open=False):
            await binding.reconcile_busy_auth_status()
            assert binding.auth_status.status is busy
            with pytest.raises(ManagedNetworkGateBusy):
                reader.get_image_bytes(IMAGE)
            assert sent == []
        await binding.reconcile_busy_auth_status()
        assert binding.auth_status.status == A.UNCHECKED
        assert reader.get_image_bytes(IMAGE) == b'image'
        assert sent == [1]
        shared.gate.trip(401)
        binding.auth_status.publish(busy)
        await binding.reconcile_busy_auth_status()
        assert binding.auth_status.status.stop_reason == 'stopped'
        with pytest.raises(ManagedNetworkStopped):
            reader.get_image_bytes(IMAGE)
        assert sent == [1]

@pytest.mark.asyncio
@pytest.mark.parametrize(('error', 'reason'), [
    ('uncertain', 'uncertain'), ('storage', 'local_unavailable'),
    ('owner', 'local_unavailable'), ('rate', 'rate_limited'),
])
async def test_busy_reconcile_keeps_nontransient_stop(tmp_path, monkeypatch, error, reason):
    from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateStorageError
    from pixivvault_nicegui.managed_network_stop_shared_scope import SharedGetOutcomeUncertain, SharedStopOwnerAbsent
    from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected
    local, shared, _ = linked_owners(tmp_path)
    binding = native_binding(local, shared)
    binding.auth_status.publish(A.status_from_result(NativeAuthResult('busy')))
    def fail(*args, **kwargs):
        if error == 'uncertain': raise SharedGetOutcomeUncertain()
        if error == 'storage': raise ManagedNetworkGateStorageError()
        if error == 'owner': raise SharedStopOwnerAbsent()
        raise HTTPStatusRejected(429)
    monkeypatch.setattr(binding, '_confirm_request_notice_reader', fail)
    if error == 'rate':
        monkeypatch.setattr(binding.auth_retry_policy, 'require_rate_open', fail)
    await binding.reconcile_busy_auth_status()
    assert binding.auth_status.status.stop_reason == reason
    binding.close()


@pytest.mark.asyncio
async def test_busy_reconcile_honors_real_process_rate_stop(tmp_path):
    local, shared, _ = linked_owners(tmp_path)
    binding = native_binding(local, shared)
    try:
        binding.auth_status.publish(A.status_from_result(NativeAuthResult('busy')))
        binding.auth_retry_policy._latch_rate_stop(by_cleanup=False)
        await binding.reconcile_busy_auth_status()
        assert binding.auth_status.status.stop_reason == 'rate_limited'
    finally:
        binding.close()
