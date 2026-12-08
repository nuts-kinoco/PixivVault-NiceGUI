import os
import pytest

from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateBusy, ManagedNetworkStopped
from pixivvault_nicegui.request_notice_gates import check_request_notice_gates
from test_fix_notice_round4_20261122 import hold_windows_lock
from test_fix_notice_sweep_20261122 import retry_policy
from test_stage5_r1_shared_stop_transport import IMAGE, generated_owners


@pytest.mark.skipif(os.name != 'nt', reason='Windows gate locking')
def test_busy_notice_retires_only_after_real_local_admission_and_stop_still_blocks(tmp_path):
    local, _, _, credential = generated_owners(tmp_path)
    sent = []
    policy = retry_policy([0.0], check_gate=lambda: check_request_notice_gates(local))
    with local.create_reader(credential, transport=lambda *_: sent.append(True) or b'image') as reader:
        reader.set_retry_policy(policy)
        with hold_windows_lock(local.gate.lock_path, exclusive_open=False):
            with pytest.raises(ManagedNetworkGateBusy):
                reader.get_image_bytes(IMAGE)
            policy.recheck_gate_notices()
            assert policy.has_gate_notices() and not sent
        policy.recheck_gate_notices()
        assert not policy.has_gate_notices()
        assert reader.get_image_bytes(IMAGE) == b'image'
        assert sent == [True]
        local.gate.trip(401)
        with pytest.raises(ManagedNetworkStopped):
            reader.get_image_bytes(IMAGE)
        assert sent == [True]
        policy.recheck_gate_notices()
        assert any(r['status'] == 401 for r in policy.progress_snapshot())

@pytest.mark.skipif(os.name != 'nt', reason='Windows gate locking')
def test_busy_then_real_stop_is_never_retired_as_open(tmp_path):
    local, _, _, credential = generated_owners(tmp_path)
    sent = []
    policy = retry_policy([0.0], check_gate=lambda: check_request_notice_gates(local))
    with local.create_reader(credential, transport=lambda *_: sent.append(True) or b'image') as reader:
        reader.set_retry_policy(policy)
        with hold_windows_lock(local.gate.lock_path, exclusive_open=False):
            with pytest.raises(ManagedNetworkGateBusy):
                reader.get_image_bytes(IMAGE)
        local.gate.trip(401)
        policy.recheck_gate_notices()
        records = policy.progress_snapshot()
        assert {r['stop_cause'] for r in records} == {'gate_busy', 'durable_gate'}
        assert not policy.confirm_gate_notices()
        with pytest.raises(ManagedNetworkStopped):
            reader.get_image_bytes(IMAGE)
        assert not sent
