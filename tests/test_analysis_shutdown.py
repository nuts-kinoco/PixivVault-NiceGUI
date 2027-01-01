"""Offline close during analysis. Only the lease replies and inference are synthetic."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import multiprocessing as mp
import socket
import struct
import sys
from threading import Event
from time import monotonic, time
from types import SimpleNamespace

import pytest

from pixivvault_nicegui import gpu_arbiter as gpu
from pixivvault_nicegui.derived_tags import DerivedTagWorker
from pixivvault_nicegui.local_tag_view import LocalTagView
from pixivvault_nicegui.managed_similarity import ManagedSimilarityIndex, STYLE, COMPOSITION
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.similarity_worker import SimilarityWorker


def _analysis_host(root, ready, closed, cleanup, busy):
    from pixivvault_nicegui.native_profile_activation import NativeProfileActivation, _APP_KEY
    from test_author_storage_20261219 import Job, open_writer
    from test_gpuarb_inference import fake_ort, make_egara
    from test_managed_downloads import Context

    service = ApplicationServices(1)
    service.managed_downloads = open_writer(root)
    service.managed_downloads.run(Job(), Context())
    service.similarity_index = ManagedSimilarityIndex(root / 'index')
    helper = gpu.SharedGpuLease(sys.executable, root / 'unused.py')
    started, released = Event(), Event()
    owners = set()
    deadline = monotonic() + 20

    def reply(command, *args, timeout, owner_pid):
        owners.add(owner_pid)
        if command == 'release':
            released.set()
            return SimpleNamespace(returncode=0, stdout='released')
        assert command == 'acquire'
        if busy:
            started.set()
            if cleanup.is_set() or monotonic() > deadline:
                raise gpu.GpuInferenceStopped()
            return SimpleNamespace(returncode=2, stdout='busy fixture')
        record = json.dumps(dict(token='fixture', expires=time() + 600))
        return SimpleNamespace(returncode=0, stdout='acquired ' + record)

    def run(*_):
        started.set()
        assert service._similarity_stop.wait(12)

    async def drained():
        pass

    binding = SimpleNamespace(drain_profile_checks=drained, close=lambda: None)
    app = SimpleNamespace(state=SimpleNamespace(**{_APP_KEY: service}))
    activation = NativeProfileActivation(app, binding, {})
    helper._call = reply
    gpu.DEFAULT_GPU_ARBITER.configure_shared_lease(helper)
    with socket.socket() as listener, pytest.MonkeyPatch.context() as patch:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        fake_ort(patch, run=run)
        service._egara_inference = make_egara(root, provider='cuda')
        service._egara_model_path = service._egara_inference.model_path
        try:
            service.start_similarity_analysis()
            assert started.wait(8)
            ready.send((owners.pop(), listener.getsockname()))
            assert closed.wait(10)
            asyncio.run(activation.shutdown())
            assert service.closed and service._similarity_worker.status()['phase'] == 'stopped'
            assert released.is_set() == (not busy), 'granted lease must be returned before host exit'
        finally:
            cleanup.set()
            service.close()
            gpu.DEFAULT_GPU_ARBITER.return_unused_shared_lease()


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows PID and exclusive bind checks')
@pytest.mark.parametrize('busy', [True, False], ids=['busy', 'granted'])
def test_native_shutdown_reaps_analysis_host_lease_owner_and_listener(tmp_path, busy):
    from pixivvault_nicegui.native_instance import _Windows

    backend = _Windows()
    ctx = mp.get_context('spawn')
    receive, send = ctx.Pipe(duplex=False)
    closed, cleanup = ctx.Event(), ctx.Event()
    host = ctx.Process(target=_analysis_host, args=(tmp_path, send, closed, cleanup, busy))
    host.start()
    send.close()
    try:
        assert receive.poll(18)
        owner, address = receive.recv()
        assert backend.process(owner) is not None
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            with pytest.raises(OSError):
                probe.bind(address)
        start = monotonic()
        closed.set()
        host.join(3)
        alive = (host.is_alive(), backend.process(owner) is not None)
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                probe.bind(address)
                bound = False
            except OSError:
                bound = True
        print('analysis close', 'busy' if busy else 'granted', round(monotonic() - start, 3),
              'host/owner alive', alive, 'port held', bound)
        assert not bound
        assert alive == (False, False)
        assert host.exitcode == 0
    finally:
        cleanup.set()
        closed.set()
        receive.close()
        host.join(12)
        assert not host.is_alive()


@pytest.mark.parametrize('kind', ['similarity', 'local-tags', 'saved-tags'])
def test_shutdown_removes_only_own_queued_inference(kind):
    arbiter = gpu.DEFAULT_GPU_ARBITER
    ran = Event()

    def predict(*_, **kwargs):
        with arbiter.acquire(predict):
            ran.set()

    if kind == 'similarity':
        worker = SimilarityWorker(lambda: [('123', 1)], predict)
        start, close = worker.start, worker.stop
    elif kind == 'local-tags':
        tagger = SimpleNamespace(current_fingerprint=lambda: 'fixture', predict_with_fingerprint=predict)
        work = SimpleNamespace(work_id='123', tags=[])
        worker = LocalTagView(tagger, lambda _: b'fixture', lambda: [work], lambda: ['123'])
        start, close = worker.refresh_async, worker.close
    else:
        worker = DerivedTagWorker(SimpleNamespace(read=lambda _: None), predict, lambda _: True)
        start, close = lambda: worker.submit('fixture'), worker.close

    with ThreadPoolExecutor(1) as pool:
        with arbiter.acquire(object()) as unrelated:
            start()
            with arbiter._condition:
                queued = arbiter._condition.wait_for(lambda: bool(arbiter._waiting), 3)
            closing = pool.submit(close)
            assert queued
            closing.result(timeout=2)
            assert not unrelated.is_set()
    assert not ran.is_set()


def test_close_drains_saved_tag_callback_without_holding_its_lock(monkeypatch):
    service = ApplicationServices(1)
    entered, draining, blocked = Event(), Event(), Event()

    def predict(_):
        entered.set()
        assert draining.wait(5)

    worker = DerivedTagWorker(None, predict, lambda _: True)
    service._saved_tag_backfill = worker
    close = worker.close

    def drain():
        draining.set()
        close()

    def finished(future):
        # Bound the lock inversion on the old version so the test can clean up.
        if not service._saved_tag_lock.acquire(timeout=1):
            blocked.set()
            return
        try:
            service._saved_tag_finished(future)
        finally:
            service._saved_tag_lock.release()

    monkeypatch.setattr(worker, 'close', drain)
    worker.store = SimpleNamespace(read=lambda _: None)
    try:
        future = worker.submit('fixture')
        assert entered.wait(3)
        future.add_done_callback(finished)
    finally:
        service.close()
    assert not blocked.is_set()
    assert future.result() is False and service.closed


def test_close_finishes_started_embedding_transaction_before_closing_database(tmp_path):
    service = ApplicationServices(1)
    index = service.similarity_index = ManagedSimilarityIndex(tmp_path / 'index')
    writing, resume = Event(), Event()
    vector = struct.pack('<f', 1.) + bytes(4092)

    def trace(sql):
        if sql.startswith('INSERT OR REPLACE INTO work_embeddings'):
            writing.set()
            resume.wait(5)

    def analyze(wid, page, **_):
        return index.commit(wid, page, 'a' * 64, 'b' * 64, {STYLE: vector, COMPOSITION: vector})

    index._conn.set_trace_callback(trace)
    worker = service._similarity_worker = SimilarityWorker(lambda: [('123', 1)], analyze)
    worker.start()
    with ThreadPoolExecutor(1) as pool:
        try:
            assert writing.wait(3)
            closing = pool.submit(service.close)
            assert service._similarity_stop.wait(3)
            assert not closing.done() and not index._closed
        finally:
            resume.set()
            service.close()
        closing.result()
    reopened = ManagedSimilarityIndex(tmp_path / 'index')
    try:
        assert reopened.source_status('123', 1, 'a' * 64, 'b' * 64)
        assert reopened._conn.execute('PRAGMA integrity_check').fetchone() == ('ok',)
    finally:
        reopened.close()
