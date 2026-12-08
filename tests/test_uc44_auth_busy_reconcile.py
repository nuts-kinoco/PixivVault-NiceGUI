import pytest
from pixivvault_nicegui import auth_status as A
from pixivvault_nicegui.native_auth_result import NativeAuthResult
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateBusy, ManagedNetworkStopped
from test_cookie_auth_status_20261117 import make_binding


@pytest.mark.asyncio
async def test_busy_header_reconciles_only_after_local_admission(tmp_path, monkeypatch):
    binding, _ = make_binding(tmp_path, monkeypatch)
    binding.auth_stop_required = True
    binding.managed_network_stop_scope = object()
    busy = A.status_from_result(NativeAuthResult('busy'))
    binding.auth_status.publish(busy)
    def deny(*args, **kwargs):
        raise ManagedNetworkGateBusy('busy')
    monkeypatch.setattr(binding, '_confirm_request_notice_reader', deny)
    await binding.reconcile_busy_auth_status()
    assert binding.auth_status.status is busy
    monkeypatch.setattr(binding, '_confirm_request_notice_reader', lambda *a, **k: (('local', None), False))
    await binding.reconcile_busy_auth_status()
    assert binding.auth_status.status == A.UNCHECKED
    binding.close()


@pytest.mark.asyncio
async def test_busy_reconciliation_preserves_newer_auth_result(tmp_path, monkeypatch):
    binding, _ = make_binding(tmp_path, monkeypatch)
    binding.auth_stop_required = True
    binding.managed_network_stop_scope = object()
    binding.auth_status.publish(A.status_from_result(NativeAuthResult('busy')))
    newer = A.status_from_result(NativeAuthResult('stopped', 401))
    def confirm(*args, **kwargs):
        binding.auth_status.publish(newer)
        return (('local', None), False)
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
