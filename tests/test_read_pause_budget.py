"""Read deadlines through the real job checkpoint, with a fake wire and clock."""

from contextlib import contextmanager
from threading import Condition
from time import time
from types import SimpleNamespace

import pytest

from pixivvault_nicegui import pixiv_read_client, request_policy
from pixivvault_nicegui.job_service import JobCancelled, JobContext, JobService
from pixivvault_nicegui.managed_network_stop_gate import (
    ManagedNetworkGateBusy, ManagedNetworkStopGate, ManagedNetworkStopped,
)
from pixivvault_nicegui.managed_network_stop_reader import create_exact_managed_read_client
from pixivvault_nicegui.pixiv_read_client import (
    ClientClosed, HTTPStatusRejected, ReadDeadlineExceeded, TransportFailed, _ReadBudget,
    read_deadline_scope,
)
from pixivvault_nicegui.request_policy import RequestAdmission, RequestRetryPolicy, job_request_runner


HOME = 'https://www.pixiv.net/'
IMAGE = 'https://i.pximg.net/headless/unused.jpg'


class Clock:
    now = 0.0
    on_sleep = None
    time = staticmethod(time)

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        if self.on_sleep is not None:
            callback, self.on_sleep = self.on_sleep, None
            callback()


class Job(Condition):
    attempt = 1
    state = 'running'
    waits = 0

    def __init__(self, clock):
        super().__init__()
        self.clock = clock
        self.service = SimpleNamespace(_jobs={'job': self}, _closing=False, _fatal=False,
                                       _condition=self, _native_drain=None)
        self.service._check_save_generation = lambda job: JobService._check_save_generation(self.service, job)
        self.context = JobContext(self.service, 'job', self.attempt)
        self.on_wait = self.resume

    def pause(self):
        self.state = 'paused'

    def resume(self):
        self.state = 'running'

    def wait(self, timeout=None):
        self.waits += 1
        assert self.waits == 1, 'the control exit must be observed while still paused'
        self.clock.now += 151
        self.on_wait()

    def read(self, reader, *, kind='home', budget=None):
        url = IMAGE if kind == 'image' else HOME
        if budget is None:
            budget = self.clock.now + pixiv_read_client.MAX_OPERATION_SECONDS
        return job_request_runner(lambda _job, _context: reader._get(kind, url, deadline=budget))(
            self, self.context)


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(pixiv_read_client, 'time', clock)
    monkeypatch.setattr(request_policy, 'time', clock)
    return clock


def new_reader(tmp_path, wire):
    cookies = tmp_path / 'cookies.txt'
    cookies.write_text('# Netscape HTTP Cookie File\n'
                       'www.pixiv.net\tFALSE\t/\tTRUE\t\tfixture\theadless\n', encoding='ascii')
    gate = ManagedNetworkStopGate(tmp_path / 'stop.sqlite')
    return create_exact_managed_read_client(cookies, gate, transport=wire), gate


def admission_for(clock):
    return RequestAdmission(lambda: 1.0, clock=clock.monotonic, sleep=clock.sleep,
                            jitter=lambda low, high: 1.0)


def retries_for(clock):
    return RequestRetryPolicy(lambda: SimpleNamespace(retry_limit=3, rate_limit_wait_seconds=3.0),
                              clock=clock.monotonic, sleep=clock.sleep, jitter=lambda *_: 0)


@pytest.mark.parametrize('stage', ['api-interval', 'saved-image-interval', 'pre-send', 'retry-wait', 'gate'])
def test_long_pause_resumes_with_one_wire_send(tmp_path, monkeypatch, clock, stage):
    job = Job(clock)
    sent = []
    budget = _ReadBudget(120)
    reader, gate = new_reader(tmp_path, lambda request, *_: sent.append(request.full_url) or b'payload')

    def pause_before_next_call(original):
        def invoke(*args, **kwargs):
            job.pause()
            return original(*args, **kwargs)
        return invoke

    with reader:
        if stage in ('api-interval', 'saved-image-interval'):
            admission = admission_for(clock)
            reader.set_request_admission(admission)
            if stage == 'api-interval':
                admission(120)
            clock.on_sleep = job.pause
        elif stage == 'pre-send':
            monkeypatch.setattr(reader, '_get_once', pause_before_next_call(reader._get_once))
        elif stage == 'retry-wait':
            reader.set_retry_policy(retries_for(clock))
            original = reader._get_once
            attempts = []

            def transient_before_wire(*args, **kwargs):
                attempts.append(clock.now)
                if len(attempts) == 1:
                    clock.on_sleep = job.pause
                    raise TransportFailed()
                return original(*args, **kwargs)

            monkeypatch.setattr(reader, '_get_once', transient_before_wire)
        elif stage == 'gate':
            original = gate.request
            refusals = []

            @contextmanager
            def busy_once():
                if not refusals:
                    refusals.append(True)
                    clock.on_sleep = job.pause
                    raise ManagedNetworkGateBusy('fixture contention', lock_contended=True)
                with original():
                    yield

            monkeypatch.setattr(gate, 'request', busy_once)

        kind = 'image' if stage == 'saved-image-interval' else 'home'
        assert job.read(reader, kind=kind, budget=budget) == b'payload'
    assert sent == [IMAGE if stage == 'saved-image-interval' else HOME]
    assert job.waits == 1
    assert clock.now >= 151
    assert budget.until == pytest.approx(271)
    if stage == 'retry-wait':
        assert len(attempts) == 2


def test_pause_after_dispatch_keeps_the_frozen_deadline(tmp_path, clock):
    job = Job(clock)
    budget = _ReadBudget(120)
    wire_deadlines = []

    def wire(_request, _timeout, _limit, deadline):
        wire_deadlines.append(deadline)
        job.pause()
        return b'already received'

    reader, _ = new_reader(tmp_path, wire)
    with reader:
        assert job.read(reader, budget=budget) == b'already received'
    assert job.waits == 1
    assert wire_deadlines == [120]
    assert budget.until == 120


def test_absolute_deadline_expires_during_pause(tmp_path, clock):
    job = Job(clock)
    job.pause()
    job.on_wait = lambda: None
    sent = []
    reader, _ = new_reader(tmp_path, lambda *_: sent.append(True))
    with reader, read_deadline_scope(10), pytest.raises(ReadDeadlineExceeded):
        job.read(reader)
    assert not sent


def test_waiting_for_an_api_slot_consumes_the_budget_without_pause(tmp_path, clock):
    job = Job(clock)
    sent = []
    budget = _ReadBudget(120)
    reader, _ = new_reader(tmp_path, lambda *_: sent.append(True))
    admission = admission_for(clock)
    admission(120)
    reader.set_request_admission(admission)
    clock.on_sleep = lambda: clock.sleep(120)
    with reader, pytest.raises(ReadDeadlineExceeded):
        job.read(reader, budget=budget)
    assert not sent
    assert job.waits == 0
    assert budget.until == 120


def test_pause_at_managed_dispatch_unwinds_admission_before_waiting(tmp_path, monkeypatch, clock):
    job = Job(clock)
    sent = []
    reader, gate = new_reader(tmp_path, lambda *_: sent.append(True) or b'payload')
    gate_request = gate.request
    inside = False
    entered = 0

    @contextmanager
    def pause_once():
        nonlocal inside, entered
        with gate_request():
            entered += 1
            if entered == 1:
                job.pause()
            inside = True
            try:
                yield
            finally:
                inside = False

    def resume():
        assert not inside
        assert not sent
        job.resume()

    monkeypatch.setattr(gate, 'request', pause_once)
    job.on_wait = resume
    with reader:
        assert job.read(reader) == b'payload'
    assert entered == 2
    assert sent == [True]


@pytest.mark.parametrize('control', ['cancel', 'close', 401, 403, 429])
def test_control_exits_during_pause_without_extending(tmp_path, clock, control):
    job = Job(clock)
    job.pause()
    sent = []
    budget = _ReadBudget(120)
    reader, gate = new_reader(tmp_path, lambda *_: sent.append(True))
    if control == 'cancel':
        job.on_wait = lambda: setattr(job, 'state', 'stopping')
        error = JobCancelled
    elif control == 'close':
        job.on_wait = reader.close
        error = ClientClosed
    else:
        job.on_wait = lambda: gate.trip(control)
        error = ManagedNetworkStopped
    with reader, pytest.raises(error) as failure:
        job.read(reader, budget=budget)
    if isinstance(control, int):
        assert failure.value.status_code == control
    assert not sent
    assert budget.until == 120


@pytest.mark.parametrize('side', ['local', 'shared'])
@pytest.mark.parametrize('status', [401, 429])
def test_stop_observed_in_pause_still_reaches_both_gates(tmp_path, clock, side, status):
    from test_review_u_gate import shared_reader

    job = Job(clock)
    job.pause()
    sent = []
    reader, local, shared = shared_reader(tmp_path, lambda *_: sent.append(True))
    gate = local if side == 'local' else shared
    job.on_wait = lambda: gate.trip(status)
    with reader, pytest.raises(ManagedNetworkStopped) as failure:
        job.read(reader)
    assert failure.value.status_code == status
    assert local.snapshot().status_code == shared.snapshot().status_code == status
    assert not sent


def test_retry_of_known_response_keeps_attempt_limit(tmp_path, clock):
    job = Job(clock)
    deadlines = []

    def wire(_request, _timeout, _limit, deadline):
        deadlines.append(deadline)
        if len(deadlines) == 1:
            clock.on_sleep = job.pause
        raise HTTPStatusRejected(503)

    reader, _ = new_reader(tmp_path, wire)
    reader.set_retry_policy(retries_for(clock))
    with reader, pytest.raises(HTTPStatusRejected) as failure:
        job.read(reader)
    assert failure.value.status_code == 503
    assert deadlines == [120, 271, 271]
