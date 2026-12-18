from concurrent.futures import ThreadPoolExecutor

import pytest

from pixivvault_nicegui import managed_network_stop_gate as gate_io
from pixivvault_nicegui import managed_network_stop_shared_transport as dual_transport
from pixivvault_nicegui.managed_network_stop_gate import (
    ManagedNetworkGateBusy,
    ManagedNetworkGateStorageError,
    ManagedNetworkStopped,
)
from pixivvault_nicegui.managed_network_stop_shared_scope import (
    SharedGetOutcomeUncertain,
    _PENDING_GET_BYTES,
)
from test_uc050_single_work_403 import DENIED, get, session


@pytest.mark.parametrize('authority,commit_fails', [
    pytest.param('local', False, id='local-unlock'),
    pytest.param('shared', False, id='shared-unlock'),
    pytest.param('local', True, id='local-unlock-shared-commit'),
])
def test_late_unlock_does_not_admit_another_shared_get(tmp_path, monkeypatch, authority, commit_fails):
    lock_byte = gate_io._set_stop_byte_lock
    dispatch = dual_transport._dispatch_dual_stop
    injected = []
    entered = []

    with session(tmp_path, monkeypatch, lambda _: (403, 'application/json', DENIED, {})) as (
            reader, local, shared, paths, _):
        def unlock(stream, *, lock):
            lock_byte(stream, lock=lock)
            if not lock and paths and not injected and gate_io._RESOURCE_AUTHORITY.get() == authority:
                injected.append(True)
                raise OSError('synthetic unlock verification failure')

        def attempt_shared_admission():
            try:
                with shared.request():
                    return True
            except (ManagedNetworkGateBusy, ManagedNetworkStopped, SharedGetOutcomeUncertain):
                return False

        def probe_after_gate_unwind(*args, **kwargs):
            try:
                return dispatch(*args, **kwargs)
            finally:
                with ThreadPoolExecutor(max_workers=1) as executor:
                    entered.append(executor.submit(attempt_shared_admission).result(timeout=10))

        def fail_shared_commit(status):
            assert status == 403
            raise ManagedNetworkGateStorageError('synthetic shared commit failure')

        if commit_fails:
            monkeypatch.setattr(shared, '_trip_locked', fail_shared_commit)
        monkeypatch.setattr(gate_io, '_set_stop_byte_lock', unlock)
        monkeypatch.setattr(dual_transport, '_dispatch_dual_stop', probe_after_gate_unwind)
        expected = ManagedNetworkGateStorageError if commit_fails else ManagedNetworkStopped
        with pytest.raises(expected) as caught:
            get(reader)

        assert injected == [True]
        assert any(error.authority == authority and error.cleanup_unrecheckable
                   for error in caught.value.gate_cleanup_errors)
        assert local.snapshot().status_code == 403
        if commit_fails:
            with pytest.raises(SharedGetOutcomeUncertain):
                shared.snapshot()
        else:
            assert shared.snapshot().status_code == 403
        assert shared.inflight_path.read_bytes() == _PENDING_GET_BYTES + b'3'
        assert entered == [False]
        with pytest.raises(ManagedNetworkStopped) as blocked:
            get(reader, path='/ajax/illust/125/pages')
        assert blocked.value.status_code == 403
        assert len(paths) == 1
