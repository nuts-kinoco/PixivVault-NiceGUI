"""A finite similarity scan releases simulated CUDA only at quiescence."""
from threading import Event, Thread
from time import monotonic, sleep

from pixivvault_nicegui import similarity_worker
from pixivvault_nicegui.gpu_arbiter import GpuInferenceArbiter


def wait(predicate, timeout=3):
    until = monotonic() + timeout
    while monotonic() < until:
        if predicate():
            return True
        sleep(.01)
    return predicate()


class Model:
    def __init__(self):
        self.resident = False
        self.release_count = 0
        self.released = Event()

    def load(self, arbiter):
        with arbiter.acquire(self):
            self.resident = True
            arbiter.retain_session(self)

    def release_session(self):
        assert self.resident
        self.resident = False
        self.release_count += 1
        self.released.set()


def test_quiet_scan_releases_retained_model_but_not_between_pages(monkeypatch):
    arbiter = GpuInferenceArbiter()
    monkeypatch.setattr(similarity_worker, 'DEFAULT_GPU_ARBITER', arbiter)
    model, between, resume = Model(), Event(), Event()

    def pages():
        yield 'neutral', 1
        between.set()
        assert resume.wait(3)
        yield 'neutral', 2

    def analyze(_, page, *, is_current):
        assert is_current()
        if page == 1:
            model.load(arbiter)
        assert model.resident
        return True

    w = similarity_worker.SimilarityWorker(pages, analyze, auto=lambda: False)
    w.start()
    try:
        assert between.wait(2)
        assert model.resident and model.release_count == 0
        resume.set()
        assert wait(lambda: w.status()['phase'] == 'idle')
        assert model.released.wait(1), 'completed idle scan retained its simulated CUDA model'
        assert w.status()['indexed'] == 2
        assert not model.resident and model.release_count == 1
    finally:
        resume.set()
        w.stop(timeout=3)


def test_idle_release_retries_after_unrelated_gpu_job_without_triggering_rescan(monkeypatch):
    arbiter = GpuInferenceArbiter()
    monkeypatch.setattr(similarity_worker, 'DEFAULT_GPU_ARBITER', arbiter)
    model, scanned, competing, finish = Model(), Event(), Event(), Event()

    def contender():
        assert scanned.wait(3)
        with arbiter.acquire(object(), priority=10):
            competing.set()
            assert finish.wait(3)

    def pages():
        yield 'neutral', 1
        scanned.set()
        assert competing.wait(3)

    def analyze(*_args, **_kwargs):
        model.load(arbiter)
        return True

    t = Thread(target=contender, daemon=True)
    t.start()
    w = similarity_worker.SimilarityWorker(pages, analyze, auto=lambda: False)
    w.start()
    try:
        assert competing.wait(2)
        assert wait(lambda: w.status()['phase'] == 'idle')
        assert model.resident and model.release_count == 0
        finish.set()
        assert model.released.wait(2.5)
        assert w.status()['examined'] == 1 and model.release_count == 1
    finally:
        scanned.set()
        finish.set()
        t.join(3)
        w.stop(timeout=3)

def test_new_service_reuses_unchanged_owned_index_without_loading_gpu(tmp_path, monkeypatch):
    """Exercise the real startup/service, retained index and source checks."""
    import json
    import os
    from pathlib import Path
    import socket
    import struct
    from pixivvault_nicegui import egara_inference
    from pixivvault_nicegui.managed_similarity import ManagedSimilarityIndex
    from pixivvault_nicegui.services import ApplicationServices
    from test_author_storage_20261219 import Job, open_writer
    from test_managed_downloads import Context

    def deny(*_args, **_kwargs):
        raise AssertionError('fixture startup cannot use the network')
    monkeypatch.setattr(socket.socket, 'connect', deny)
    monkeypatch.setattr(socket, 'getaddrinfo', deny)

    saved = tmp_path / 'fixture-save'
    saved.mkdir()
    writer = open_writer(saved)
    try:
        writer.run(Job('123'), Context())
        writer.run(Job('124'), Context())
        total = sum(len(pages) for pages in writer.catalog_snapshot_tolerant(verify_pages=False).source_pages.values())
        assert total > 1
    finally:
        writer.close()

    arbiter = GpuInferenceArbiter()
    monkeypatch.setattr(similarity_worker, 'DEFAULT_GPU_ARBITER', arbiter)
    calls = []
    vector = struct.pack('<f', 1.) + bytes(4092)

    class FakeInference(Model):
        model_sha256 = egara_inference.EGARA_BB_SHA256
        fallback_reason = None

        def __init__(self, _model, *, provider):
            super().__init__()
            assert provider == 'cuda'
            self.provider_active = None
            calls.append('model_loaded')

        def infer(self, data):
            assert type(data) is bytes and data
            if not self.resident:
                self.load(arbiter)
            self.provider_active = 'cuda'
            calls.append('infer')
            return {egara_inference.STYLE: vector, egara_inference.COMPOSITION: vector}

        def close(self):
            if self.resident:
                self.release_session()

    monkeypatch.setattr(egara_inference, 'EgaraInference', FakeInference)
    output = []
    for ordinal in (1, 2):
        begin_calls = len(calls)
        service = ApplicationServices(1)
        service.managed_downloads = open_writer(saved)
        service.similarity_index = ManagedSimilarityIndex(tmp_path / 'fixture-index')
        service._egara_model_path = tmp_path / 'synthetic-replaced-model'
        service._egara_provider = 'cuda'
        service._similarity_idle_seconds = 300
        service.similarity_auto_flag = True
        start = monotonic()
        try:
            assert service.start_similarity_auto()
            assert wait(lambda: (service.similarity_analysis_status()['examined'] == total and
                                 service.similarity_analysis_status()['phase'] == 'idle'))
            elapsed = round((monotonic() - start) * 1000, 3)
            status = service.similarity_analysis_status()
            steps = calls[begin_calls:]
            counts = {k: status[k] for k in ('examined', 'indexed', 'resumed', 'errors')}
            output.append(dict(run=ordinal, total_pages=total, elapsed_ms=elapsed, **counts,
                               mocked_model_loads=steps.count('model_loaded'), mocked_inferences=steps.count('infer')))
        finally:
            service.close()

    assert (output[0]['indexed'], output[0]['resumed'], output[0]['mocked_inferences']) == (total, 0, total)
    assert (output[1]['indexed'], output[1]['resumed'], output[1]['mocked_inferences']) == (0, total, 0)
    assert output[0]['mocked_model_loads'] == 1 and output[1]['mocked_model_loads'] == 0
    assert all(entry['errors'] == 0 for entry in output)
    if (evidence := os.environ.get('PV_REV136_EVIDENCE')) is not None:
        (Path(evidence) / 'similarity-restart-counts.json').write_text(json.dumps(output, indent=2) + '\n',
                                                                       encoding='ascii')
