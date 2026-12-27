"""C15 rev31: real offline STOP admission around one synthetic bookmark send."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from inspect import signature
from threading import Event
from types import SimpleNamespace
from time import monotonic, sleep

import pytest

from pixivvault_nicegui import pixiv_write_client as write, request_policy
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateStorageError
from pixivvault_nicegui.managed_network_stop_write import write_admission
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected
from stage5_generated_shared_owner import generated_shared_scope
from test_rev5_p1_write_and_vault_send_fences import SterileReader, deny_physical_calls, policy


class Selection:
    def __init__(self, reader):
        self.lock = nullcontext()
        self.selected = 0
        reader._verified_identity = '11'
        reader._expiry_cancel_lock = None

    def ensure_current(self, reader):
        pass

    def generation_token(self, reader):
        return self.selected

    def post_fence(self, reader, generation):
        assert generation == self.selected
        return nullcontext()

    def ensure_post_owner(self, reader):
        pass


@pytest.mark.parametrize('during', ['release', 'stop', 'account', 'cancel', 'deadline', 'gate_timeout', 'unknown_gate', 'wire_timeout'])
def test_c15_queue_before_send_without_retry(tmp_path, monkeypatch, deny_physical_calls, during):
    scope = generated_shared_scope(tmp_path)
    ready, cancelled, unknown = Event(), Event(), Event()
    sent, marked = [], []
    reader = SterileReader(policy())
    reader._transport = None
    selection = reader._expiry_coordinator = Selection(reader)
    monkeypatch.setattr(request_policy, 'SAVE_GATE_WAIT_SECONDS', .55 if during == 'gate_timeout' else 3.0)
    deadline = float('inf')

    def checkpoint():
        if cancelled.is_set() or monotonic() >= deadline:
            raise TimeoutError('synthetic action ended')

    def leaf(*args):
        sent.append(True)
        if during == 'wire_timeout':
            raise TimeoutError('synthetic wire timeout')
        return write.WriteHTTPResponse(200, b'{"error":false,"body":{"last_bookmark_id":"42"}}')

    with closing(write.PixivWriteClient(reader, transport=leaf)) as writer:
        def check_owner():
            if unknown.is_set():
                raise ManagedNetworkGateStorageError()
            scope._check_owner()

        target = SimpleNamespace(gate=scope.gate, _check_owner=check_owner) if during == 'unknown_gate' else scope

        def admission():
            ready.set()
            return write_admission(reader, None, target)

        writer._post_admission = admission
        monkeypatch.setattr(writer, '_csrf_token', lambda *_: None)
        monkeypatch.setattr(writer, '_request', lambda *_: object())
        opts = {'mark_dispatch': lambda: marked.append(True)}
        if 'post_wait_checkpoint' in signature(writer.execute).parameters:
            opts['post_wait_checkpoint'] = checkpoint
        intent = write.WriteIntent('offline-bookmark-queue', '11', '22', 'bookmark_add', author_id='33')
        with ThreadPoolExecutor(max_workers=1) as pool:
            owner_boundary = pytest.raises(HTTPStatusRejected) if during == 'stop' else nullcontext()
            with owner_boundary, scope.gate.request():
                if during == 'deadline':
                    deadline = monotonic() + .58
                future = pool.submit(writer.execute, intent, **opts)
                assert ready.wait(2)
                sleep(.65)
                if during == 'stop':
                    raise HTTPStatusRejected(403)
                elif during == 'account':
                    selection.selected += 1
                elif during == 'cancel':
                    cancelled.set()
                elif during == 'unknown_gate':
                    unknown.set()
                elif during == 'gate_timeout':
                    assert future.result(1).reason == 'network_gate_busy'
            result = future.result(4)
        assert sent == marked == ([True] if during in ('release', 'wire_timeout') else [])
        if during == 'wire_timeout':
            assert (result.status, result.reason) == ('indeterminate', 'transport_unknown')
        elif during != 'release':
            assert result.status == 'rejected'
        if during == 'stop':
            assert result.reason == 'network_stopped'
        elif during == 'gate_timeout':
            assert result.reason == 'network_gate_busy'
        elif during == 'unknown_gate':
            assert result.reason == 'stop_state_unavailable'
