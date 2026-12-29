"""Optional shared GPU coordination without CUDA or external processes."""
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from types import SimpleNamespace
import json

import pytest

from pixivvault_nicegui import gpu_arbiter as gpu


class FakeModel:
    def __init__(self, arbiter):
        self.arbiter = arbiter
        self.released = False

    def release_session(self):
        self.released = True
        self.arbiter.forget_session(self)


def test_unconfigured_native_path_cannot_spawn(monkeypatch, tmp_path):
    def forbidden(*_a, **_kw):
        pytest.fail('unconfigured app tried to launch a subprocess')
    monkeypatch.setattr(gpu.subprocess, 'Popen', forbidden)
    monkeypatch.setattr(gpu.subprocess, 'run', forbidden)
    monkeypatch.setattr(gpu.sys, 'frozen', True, raising=False)
    arbiter = gpu.GpuInferenceArbiter(shared_lease=gpu.load_profile_gpu_lease(tmp_path))
    model = FakeModel(arbiter)
    with arbiter.acquire(model):
        arbiter.retain_session(model)
    assert arbiter.release_idle() and model.released


def test_configured_helper_path_is_not_frozen_base_and_bad_exit_2_is_not_busy(monkeypatch, tmp_path):
    python, script = tmp_path / 'python.exe', tmp_path / 'lease.py'
    python.write_bytes(b'fixture')
    script.write_text('# fixture', encoding='ascii')
    config = tmp_path / 'gpu-lease.json'
    config.write_text(json.dumps({'python': str(python), 'script': str(script)}), encoding='utf-8')
    monkeypatch.setattr(gpu.sys, 'frozen', True, raising=False)
    monkeypatch.setattr(gpu.sys, '_base_executable', str(tmp_path / 'wrong.exe'), raising=False)
    helper = gpu.load_profile_gpu_lease(tmp_path)
    assert helper is not None
    invokes = []

    class Child:
        pid = 5
        stdin = SimpleNamespace(close=lambda: None)
        def wait(self, timeout):
            return 0

    def launch(args, **_kw):
        invokes.append(args)
        return Child()

    def run(args, **_kw):
        invokes.append(args)
        return SimpleNamespace(returncode=2, stdout='wrong arguments')

    monkeypatch.setattr(gpu.subprocess, 'Popen', launch)
    monkeypatch.setattr(gpu.subprocess, 'run', run)
    arbiter = gpu.GpuInferenceArbiter(shared_lease=helper)
    with pytest.raises(gpu.SharedGpuLeaseError):
        with arbiter.acquire(FakeModel(arbiter)):
            pytest.fail('invalid helper somehow acquired a slot')
    assert len(invokes) == 2 and all(args[0] == str(python) for args in invokes)


def test_shared_lease_persists_across_engines_and_returns_after_session_eviction():
    events = []
    class SyntheticLease:
        @contextmanager
        def acquire(self, *_a, **_kw):
            events.append('obtained')
            try:
                yield SimpleNamespace(expires=gpu.time() + 600,
                                      renew=lambda: pytest.fail('no renewal due'))
            finally:
                assert one.released and two.released
                events.append('returned')
    arbiter = gpu.GpuInferenceArbiter(shared_lease=SyntheticLease())
    one, two = FakeModel(arbiter), FakeModel(arbiter)
    with arbiter.acquire(one):
        arbiter.retain_session(one)
    with arbiter.acquire(two, priority=10):
        arbiter.retain_session(two)
        assert not arbiter.release_idle()
    assert events == ['obtained']
    assert arbiter.release_idle()
    assert events == ['obtained', 'returned']



def test_central_renewal_holds_model_then_returns_same_lease(monkeypatch):
    monkeypatch.setattr(gpu, '_LEASE_MAINTENANCE_INTERVAL', .01)
    events, renewed = [], Event()

    def renew():
        events.append('renew')
        renewed.set()
        return gpu.time() + 600

    class SyntheticLease:
        @contextmanager
        def acquire(self, *_a):
            events.append('acquire')
            try:
                yield SimpleNamespace(expires=gpu.time() + 20, renew=renew)
            finally:
                assert model.released
                events.append('release')

    arbiter = gpu.GpuInferenceArbiter(shared_lease=SyntheticLease())
    model = FakeModel(arbiter)
    with arbiter.acquire(model):
        arbiter.retain_session(model)
    assert renewed.wait(2)
    assert events == ['acquire', 'renew'] and not model.released
    assert arbiter.release_idle()
    assert events == ['acquire', 'renew', 'release']


def test_renewal_failure_marks_stop_and_evicts_only_after_running_call_drains(monkeypatch):
    from threading import Thread

    monkeypatch.setattr(gpu, '_LEASE_MAINTENANCE_INTERVAL', .01)
    entered, allow_failure, let_call_finish, cancelled, returned = (Event() for _ in range(5))

    def renew():
        assert allow_failure.wait(2)
        raise gpu.SharedGpuLeaseError('fixture')

    class SyntheticLease:
        @contextmanager
        def acquire(self, *_a):
            try:
                yield SimpleNamespace(expires=gpu.time() + 20, renew=renew)
            finally:
                assert model.released
                returned.set()

    arbiter = gpu.GpuInferenceArbiter(shared_lease=SyntheticLease())
    model = FakeModel(arbiter)

    def work():
        with pytest.raises(gpu.GpuInferenceStopped):
            with arbiter.acquire(model) as stop:
                arbiter.retain_session(model)
                entered.set()
                assert stop.wait(2)
                cancelled.set()
                assert let_call_finish.wait(2)

    worker = Thread(target=work)
    worker.start()
    try:
        assert entered.wait(2)
        allow_failure.set()
        assert cancelled.wait(2)
        assert not returned.is_set() and not model.released
    finally:
        let_call_finish.set()
        allow_failure.set()
        worker.join(3)
    assert not worker.is_alive()
    assert returned.wait(2) and model.released


def test_absent_or_self_referential_runtime_is_optional(monkeypatch, tmp_path):
    py, script = tmp_path / 'python.exe', tmp_path / 'lease.py'
    py.write_bytes(b'not a real executable')
    lease = tmp_path / 'gpu-lease.json'
    lease.write_text(json.dumps({'python': str(py), 'script': str(script)}), encoding='ascii')
    assert gpu.load_profile_gpu_lease(tmp_path) is None
    script.write_text('# fixture', encoding='ascii')
    monkeypatch.setattr(gpu.sys, 'frozen', True, raising=False)
    monkeypatch.setattr(gpu.sys, 'executable', str(py))
    assert gpu.load_profile_gpu_lease(tmp_path) is None


def test_similarity_tagger_and_visual_use_same_optional_lease(monkeypatch, tmp_path):
    from pixivvault_nicegui.visual_preference_worker import VisualPreferenceWorker
    from test_gpuarb_inference import fake_ort, make_egara, make_tagger

    events, saved = [], Event()
    def run(provider, tagging):
        assert provider == 'CUDAExecutionProvider'
        events.append('tag' if tagging else 'embed')

    class InProcessHelper:
        @contextmanager
        def acquire(self, *_args):
            events.append('acquire')
            try:
                yield SimpleNamespace(expires=gpu.time() + 600, renew=lambda: gpu.time() + 600)
            finally:
                assert egara.provider_active is None and tagger.session is None
                events.append('release')

    def commit(*_args, **_kwargs):
        saved.set()
        return True

    store = SimpleNamespace(capture_event_epoch=lambda: 0, capture_embedding_epoch=lambda: 0,
                            has_candidate_embedding=lambda _: False,
                            put_candidate_embedding=commit, invalidate=lambda _: None)
    arbiter = gpu.GpuInferenceArbiter(shared_lease=InProcessHelper())
    fake_ort(monkeypatch, run=run)
    egara = make_egara(tmp_path, provider='cuda', gpu_arbiter=arbiter)
    tagger = make_tagger(monkeypatch, tmp_path, gpu_arbiter=arbiter)
    worker = VisualPreferenceWorker(store, egara.model_path, model_sha=egara.model_sha256,
                                   gpu_arbiter=arbiter, provider='cuda')
    try:
        assert egara.infer_with_meta(b'neutral')[1] == 'cuda'
        assert tagger.predict(b'neutral') == [('synthetic', .97)]
        worker.start()
        assert worker.submit_image('1', 0, SimpleNamespace(data=b'neutral', variant='regular_view'))
        assert saved.wait(3)
        worker.stop()
        assert events == ['acquire', 'embed', 'tag', 'embed']
        egara.close()
        assert arbiter.return_unused_shared_lease() is False
        assert events == ['acquire', 'embed', 'tag', 'embed']
        tagger.close()
        assert arbiter.return_unused_shared_lease()
        assert events == ['acquire', 'embed', 'tag', 'embed', 'release']
    finally:
        worker.stop()
        egara.close()
        tagger.close()
        arbiter.return_unused_shared_lease()


def test_documented_busy_reply_retries_only_acquire_then_releases(monkeypatch, tmp_path):
    helper = gpu.SharedGpuLease(tmp_path / 'python.exe', tmp_path / 'lease.py')
    cancel, calls, delays = Event(), [], []

    @contextmanager
    def fixture_pid():
        yield 31

    def call(command, *args, timeout, owner_pid):
        calls.append((command, args, owner_pid))
        if len(calls) == 1:
            return SimpleNamespace(returncode=2, stdout='busy null free_gib 0')
        if command == 'acquire':
            return SimpleNamespace(returncode=0, stdout='acquired ' + json.dumps(
                {'token': 'fixture_grant', 'expires': gpu.time() + 600}))
        return SimpleNamespace(returncode=0, stdout='released')

    monkeypatch.setattr(helper, '_owner_pid', fixture_pid)
    monkeypatch.setattr(helper, '_call', call)
    monkeypatch.setattr(cancel, 'wait', lambda delay: delays.append(delay) or False)
    with helper.acquire(cancel):
        assert delays == [gpu._LEASE_RETRY_SECONDS]
        assert all(row[1][-2:] == ('--wait', '0') for row in calls)
    assert [row[0] for row in calls] == ['acquire', 'acquire', 'release']
    assert calls[-1][1] == ('--token', 'fixture_grant') and all(row[2] == 31 for row in calls)
