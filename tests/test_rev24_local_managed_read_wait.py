"""Windows: ordinary same-process read contention, no HTTP request performed."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic
from types import SimpleNamespace

import asyncio
import pytest

from pixivvault_nicegui.acquisition_stop import is_gate_lock_contention
from pixivvault_nicegui.discovery_engine import DiscoveryAcquisitionStopped
from pixivvault_nicegui.discovery_learning import _Reader
from pixivvault_nicegui.following_sync import FollowingSyncError, FollowingSyncStore
from pixivvault_nicegui.managed_network_stop_gate import (
    ManagedNetworkGateBusy, ManagedNetworkStopGate, ManagedNetworkStopped,
)
from pixivvault_nicegui.managed_network_stop_transport import ManagedNetworkStopTransport
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected, ReadDeadlineExceeded
from pixivvault_nicegui.request_policy import _SerialGetNotSent, dispatch_serial_get


class StopAtIdentityBoundary(RuntimeError):
    """Fixture reached the admitted callback; no identity is produced."""


def test_wait_for_local_read_has_unchanged_default_without_scope(tmp_path):
    gate = ManagedNetworkStopGate(tmp_path / 'ordinary.sqlite3')
    with ThreadPoolExecutor(max_workers=1) as pool, gate.request():
        error = pool.submit(pytest.raises, ManagedNetworkGateBusy, gate.require_allowed).result(timeout=3)
        assert is_gate_lock_contention(error.value)
    assert gate.snapshot().revision == 0


@pytest.mark.parametrize('case', ['learning', 'initial_context', 'following_sync'])
@pytest.mark.parametrize('owner_status', [None, 401, 403, 429])
def test_callers_wait_in_process_without_changing_stop_priority(tmp_path, case, owner_status):
    gate = ManagedNetworkStopGate(tmp_path / 'contended.sqlite3')
    holding, attempting, release = Event(), Event(), Event()
    owner_bodies, waiter_bodies = [], []
    request = SimpleNamespace(get_method=lambda: 'GET', data=None)

    def owner_callback(*args):
        owner_bodies.append(1)
        holding.set()
        assert release.wait(4)
        if owner_status:
            raise HTTPStatusRejected(owner_status)
        return b''

    def waiter_callback(*args):
        waiter_bodies.append(1)
        raise StopAtIdentityBoundary()

    owner_transport = ManagedNetworkStopTransport(gate, owner_callback)
    waiter_transport = ManagedNetworkStopTransport(gate, waiter_callback)

    def execute(transport):
        return dispatch_serial_get(
            lambda: transport(request, 1, 1, monotonic() + 4),
            deadline=monotonic() + 4, ensure_open=lambda: None)

    def require_identity():
        attempting.set()
        return execute(waiter_transport)

    wrapped_reader = _Reader(SimpleNamespace(require_identity=require_identity))
    def launch_waiter():
        if case == 'learning':
            return wrapped_reader.require_identity()
        if case == 'initial_context':
            service = SimpleNamespace(
                closing=False, discovery=object(), _discovery_following_source=None,
                live_client=SimpleNamespace(require_identity=require_identity),
                _startup_discovery_stop=Event(),
            )
            from pixivvault_nicegui.services import ApplicationServices
            return asyncio.run(ApplicationServices.refresh_discovery_context(service))
        return FollowingSyncStore.sync(
            SimpleNamespace(_closed=False), SimpleNamespace(require_identity=require_identity),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(execute, owner_transport)
        second = None
        try:
            assert holding.wait(4)
            second = pool.submit(launch_waiter)
            assert attempting.wait(4)
            # At 0.65s the baseline times out; a corrected caller remains queued.
            assert not release.wait(.65)
            assert not second.done()
            assert not waiter_bodies
        finally:
            release.set()
        final = gate.snapshot()
        if owner_status:
            with pytest.raises(ManagedNetworkStopped) as owner:
                first.result(timeout=4)
            assert owner.value.status_code == owner_status
            if case == 'learning':
                with pytest.raises(DiscoveryAcquisitionStopped):
                    second.result(timeout=4)
                assert wrapped_reader.acquisition_stop.status_code == owner_status
            elif case == 'initial_context':
                with pytest.raises(ManagedNetworkStopped) as intercepted:
                    second.result(timeout=4)
                assert intercepted.value.status_code == owner_status
            else:
                with pytest.raises(FollowingSyncError) as intercepted:
                    second.result(timeout=4)
                assert intercepted.value.status_code == owner_status
            assert final.blocked and final.status_code == owner_status and final.revision == 1
            assert not waiter_bodies
        else:
            assert first.result(timeout=4) == b''
            error_type = FollowingSyncError if case == 'following_sync' else StopAtIdentityBoundary
            with pytest.raises(error_type):
                second.result(timeout=4)
            assert not final.blocked and final.revision == 0
            assert waiter_bodies == [1]
        assert owner_bodies == [1]


@pytest.mark.parametrize('exit_case', ['cancel', 'deadline', 'local_bound'])
def test_learning_wait_rechecks_lifetime_and_original_deadline(tmp_path, monkeypatch, exit_case):
    gate = ManagedNetworkStopGate(tmp_path / 'closing.sqlite3')
    entered, start_attempt, allowed = Event(), Event(), Event()
    allowed.set()
    callback = []
    request = SimpleNamespace(get_method=lambda: 'GET', data=None)

    def peer_body(*args):
        entered.set()
        assert start_attempt.wait(3)
        assert not Event().wait(1.05)
        return b''
    holder = ManagedNetworkStopTransport(gate, peer_body)
    waiter = ManagedNetworkStopTransport(gate, lambda *_: callback.append(1))
    def attempt():
        start_attempt.set()
        return dispatch_serial_get(lambda: waiter(request, 1, 1, monotonic() + 3),
            deadline=monotonic() + (.25 if exit_case == 'deadline' else 3),
            ensure_open=lambda: None)
    reader = _Reader(SimpleNamespace(attempt=attempt), allowed.is_set)
    if exit_case == 'local_bound':
        monkeypatch.setattr('pixivvault_nicegui.request_policy.LOCAL_READ_GATE_WAIT_SECONDS', .25)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(holder, request, 1, 1, monotonic() + 3)
        assert entered.wait(3)
        second = pool.submit(reader.attempt)
        assert start_attempt.wait(3)
        if exit_case == 'cancel':
            allowed.clear()
        if exit_case == 'local_bound':
            with pytest.raises(DiscoveryAcquisitionStopped):
                second.result(timeout=.8)
            assert is_gate_lock_contention(reader.acquisition_stop)
        elif exit_case == 'deadline':
            with pytest.raises(_SerialGetNotSent) as wrapped:
                second.result(timeout=.8)
            assert isinstance(wrapped.value.error, ReadDeadlineExceeded)
        else:
            with pytest.raises(DiscoveryAcquisitionStopped):
                second.result(timeout=.8)
        assert not first.done() and not callback
        assert first.result(timeout=3) == b''
    assert gate.snapshot().revision == 0 and not callback
