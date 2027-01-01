"""Real gate/reader admission with a fake wire and an isolated queue."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic
from types import SimpleNamespace

import pytest

from pixivvault_nicegui import pixiv_read_client, request_policy
from pixivvault_nicegui.batch_runs import RunHandle
from pixivvault_nicegui.job_service import JobRequestPaused, JobService
from pixivvault_nicegui.managed_network_stop_gate import (
    ManagedNetworkGateBusy, ManagedNetworkStopGate, ManagedNetworkStopped,
)
from pixivvault_nicegui.managed_network_stop_shared_scope import SharedGetOutcomeUncertain, _PENDING_GET_BYTES
from pixivvault_nicegui.managed_network_stop_shared_transport import (
    SharedProfileStopTransport, create_shared_profile_reader,
)
from pixivvault_nicegui.services import ApplicationServices
from test_fix_notice_round7_20261122 import linked_owners
from test_save_gate_contention import hold_gate
from test_t_dl_engine_20261117 import cand, engine_for, env, wait_for
from test_v_dl_control_20261117 import JobPort
from test_w_dl_bookmarks_20261118 import candidate, remote


URL = 'https://www.pixiv.net/'


def observe_busy(monkeypatch):
    refused = Event()
    init = ManagedNetworkGateBusy.__init__

    def record(error, *args, **kwargs):
        init(error, *args, **kwargs)
        if error._lock_contended:
            refused.set()

    monkeypatch.setattr(ManagedNetworkGateBusy, '__init__', record)
    return refused


def shared_reader(tmp_path, wire):
    owner, shared, credential = linked_owners(tmp_path)
    reader = create_shared_profile_reader(
        owner, credential, shared.gate, shared_owner_check=shared._check_owner, transport=wire)
    assert isinstance(reader._transport, SharedProfileStopTransport)
    return reader, owner.gate, shared.gate


@pytest.mark.parametrize('side', ['profile', 'shared'])
@pytest.mark.parametrize('stop', [None, 401, 403, 429])
def test_two_stage_save_get_waits_without_replaying(tmp_path, monkeypatch, side, stop):
    sent = []

    def wire(request, *_):
        sent.append(request.full_url)
        return b'headless'

    reader, profile, shared = shared_reader(tmp_path, wire)
    refused = observe_busy(monkeypatch)

    def save_request():
        with request_policy.request_scope(wait_for_save_gate=True):
            return reader._get('home', URL, deadline=monotonic() + 30)

    with reader, ThreadPoolExecutor(1) as pool:
        with hold_gate(profile if side == 'profile' else shared, stop=stop):
            result = pool.submit(save_request)
            assert refused.wait(3)
            assert not result.done()
            assert sent == []
        if stop is None:
            assert result.result(4) == b'headless'
            assert sent == [URL]
        else:
            with pytest.raises(ManagedNetworkStopped) as stopped:
                result.result(4)
            assert stopped.value.status_code == stop
            assert sent == []


def test_shared_uncertain_outcome_during_wait_is_never_replayed(tmp_path, monkeypatch):
    sent = []
    reader, _, shared = shared_reader(tmp_path, lambda request, *_: sent.append(request.full_url))
    refused = observe_busy(monkeypatch)

    def read():
        with request_policy.request_scope(wait_for_save_gate=True):
            return reader._get('home', URL, deadline=monotonic() + 30)

    with reader, ThreadPoolExecutor(1) as pool:
        with hold_gate(shared, file_only=True):
            result = pool.submit(read)
            assert refused.wait(3)
            shared.inflight_path.write_bytes(_PENDING_GET_BYTES)
        with pytest.raises(SharedGetOutcomeUncertain):
            result.result(3)
        assert not sent
        assert shared.inflight_path.read_bytes() == _PENDING_GET_BYTES


def test_pause_raised_by_the_wire_does_not_prove_an_unsent_get(tmp_path):
    sent = []

    def wire(request, *_):
        sent.append(request.full_url)
        if len(sent) == 1:
            raise JobRequestPaused()
        return b'unexpected retry'

    reader, _, _ = shared_reader(tmp_path, wire)
    with reader, request_policy.request_scope(wait_for_save_gate=True):
        with pytest.raises(JobRequestPaused):
            reader._get('home', URL, deadline=monotonic() + 30)
    assert sent == [URL]


def test_two_stage_save_gate_wait_expires_at_fifteen_seconds(tmp_path, monkeypatch):
    sent = []
    reader, _, shared = shared_reader(tmp_path, lambda request, *_: sent.append(request.full_url))
    refused = observe_busy(monkeypatch)
    elapsed = 0

    def read():
        with request_policy.request_scope(wait_for_save_gate=True):
            return reader._get('home', URL, deadline=monotonic() + 30)

    def sleep(seconds):
        nonlocal elapsed
        elapsed += min(15 - elapsed, max(1, seconds))

    monkeypatch.setattr(request_policy, 'time', SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep))
    with reader, ThreadPoolExecutor(1) as pool, hold_gate(shared, file_only=True):
        result = pool.submit(read)
        assert refused.wait(3)
        with pytest.raises(ManagedNetworkGateBusy):
            result.result(4)
        assert elapsed == pytest.approx(15)
        assert not sent


def test_held_queue_job_restarts_only_its_unsent_get_after_long_pause(tmp_path, monkeypatch):
    sent = []
    reader, _, shared = shared_reader(tmp_path, lambda request, *_: sent.append(request.full_url) or b'headless')
    refused = observe_busy(monkeypatch)
    parked = Event()
    offset = 0

    monkeypatch.setattr(pixiv_read_client, 'time', SimpleNamespace(monotonic=lambda: monotonic() + offset))

    def read(_job, _context):
        assert reader._get('home', URL, deadline=monotonic() + 120) == b'headless'
        return 'saved'

    with reader:
        def run(job, context):
            checkpoint = context.checkpoint

            def observe_pause():
                if context._state() == 'paused':
                    parked.set()
                checkpoint()

            context.checkpoint = observe_pause
            return request_policy.job_request_runner(read)(job, context)

        jobs = JobService(run, tmp_path / 'jobs.sqlite')
        try:
            with hold_gate(shared):
                job = jobs.enqueue('pixiv-illust', '123', 'Headless', operation_id='queued-get')
                assert refused.wait(3)
                jobs.control(job.job_id, 'pause')
                assert parked.wait(3)
                assert not sent
                offset += 150
            jobs.control(job.job_id, 'resume')
            assert wait_for(lambda: jobs.snapshot()[0].state == 'done')
            assert sent == [URL]
        finally:
            jobs.close()


@pytest.mark.parametrize('kind', ['authors', 'bookmarks'])
@pytest.mark.parametrize('action', ['resume', 'stop'])
def test_batch_pause_during_get_holds_jobs_and_restarts_unsent_wait(
        env, tmp_path, monkeypatch, kind, action):
    sent = []
    reader, profile, _ = shared_reader(tmp_path, lambda request, *_: sent.append(request.full_url) or b'ok')
    entered, proceed, parked = Event(), Event(), Event()
    offset = 0

    def clock():
        return monotonic() + offset

    # Both deadline arithmetic and the checkpoint get the same test clock.
    monkeypatch.setattr(pixiv_read_client, 'time', SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(request_policy, 'time', SimpleNamespace(monotonic=clock, sleep=lambda _: None))
    rows = ((cand('41', 1), cand('41', 2)) if kind == 'authors' else
            (candidate(remote(1)), candidate(remote(2))))

    class Port(JobPort):
        def list_bookmarks(self, *_):
            return rows

        def enqueue(self, row, operation_id):
            if self.enqueued:
                entered.set()
                assert proceed.wait(5)
                assert reader._get('home', URL, deadline=clock() + 120) == b'ok'
                self.hold_jobs = False
            return super().enqueue(row, operation_id)

    port = Port({'41': rows})
    engine = engine_for(port, env)
    checkpoint = engine._request_checkpoint

    def resumed_checkpoint():
        if engine.state == 'paused':
            parked.set()
        return checkpoint()

    monkeypatch.setattr(engine, '_request_checkpoint', resumed_checkpoint)
    refused = observe_busy(monkeypatch)
    with reader:
        handle = engine.start(('41',) if kind == 'authors' else ('show',), kind=kind)
        try:
            assert entered.wait(5)
            with hold_gate(profile):
                proceed.set()
                assert refused.wait(3)
                assert engine.pause(handle)
                assert parked.wait(3)
                assert wait_for(lambda: any(control == 'pause' for control, _ in port.job_calls), timeout=1)
                assert sent == []
                offset += 150
            if action == 'resume':
                assert engine.resume(handle)
                assert engine.join(5)
                assert env[0].run(handle.run_id).state == 'done'
                assert sent == [URL]
                assert len(port.enqueued) == 2
                assert port.job_calls[:2] == [('pause', [port.enqueued[0][2]]),
                                              ('resume', [port.enqueued[0][2]])]
            else:
                assert engine.stop(handle)
                assert engine.join(3)
                assert env[0].run(handle.run_id).state == 'stopped'
                assert sent == []
                assert port.stopped_jobs == [port.enqueued[0][2]]
        finally:
            proceed.set()
            assert engine._shutdown(5)


@pytest.mark.parametrize('pause', [False, True])
@pytest.mark.parametrize('stage', ['preflight', 'dispatch'])
def test_batch_gate_budget(env, monkeypatch, pause, stage):
    waiting = Event()
    offset = 0
    activated = False
    refused_at = []

    class Port(JobPort):
        def require_allowed(self):
            if activated or stage == 'dispatch' and self.enqueued:
                refused_at.append(offset)
                raise ManagedNetworkGateBusy('fixture contention', lock_contended=True)

    port = Port({'41': (cand('41', 1), cand('41', 2))})
    engine = engine_for(port, env, monotonic=lambda: offset)
    real_wait = engine._sleep

    def step(seconds, **kwargs):
        nonlocal offset
        if not refused_at:
            return real_wait(seconds, **kwargs)
        if pause and not waiting.is_set():
            assert engine.pause(engine.active_run('55'))
            offset += 150
            waiting.set()
            return
        offset += min(seconds, 1)

    monkeypatch.setattr(engine, '_sleep', step)
    if stage == 'preflight':
        monkeypatch.setattr(request_policy, 'time', SimpleNamespace(monotonic=lambda: offset, sleep=step))
    # First refuse at the initial check or when offering the second job.
    activated = stage == 'preflight'
    engine.poll_seconds = 1
    handle = engine.start(('41',))
    try:
        if pause:
            assert waiting.wait(5)
            assert engine.resume(handle)
        assert wait_for(lambda: engine.pause_reason == 'network_gate_busy')
        assert offset == pytest.approx(165 if pause else 15)
        assert len(port.enqueued) == (0 if stage == 'preflight' else 1)
    finally:
        assert engine._shutdown(5)


class BookmarkReader:
    _verified_identity = None

    def __init__(self):
        self.reads = []

    def verify_identity(self):
        self.reads.append('identity')
        self._verified_identity = '55'
        return '55'

    def get_bookmarked_works(self, *args, **kwargs):
        return ()

    def get_bookmarked_novels(self, *args, **kwargs):
        return ()

    def close(self):
        pass


@pytest.mark.parametrize('stop', [None, 429])
async def test_bookmark_start_contends_before_identity(tmp_path, monkeypatch, stop):
    reader = BookmarkReader()
    services = ApplicationServices(live_client=reader, pixiv_download_root=tmp_path / 'managed')
    gate = ManagedNetworkStopGate(tmp_path / 'gate.sqlite')
    services.managed_network_stop = gate
    starts = []
    services.batch_runs = SimpleNamespace(
        active=False, start=lambda *args, **kwargs: starts.append(kwargs),
        _shutdown=lambda _: True)
    refused = observe_busy(monkeypatch)
    task = None
    try:
        with hold_gate(gate, stop=stop):
            task = asyncio.create_task(services.start_bookmark_run(('show',)))
            assert await asyncio.to_thread(refused.wait, 3)
            await asyncio.sleep(0.1)
            assert not task.done()
            assert reader.reads == []
        if stop is None:
            await asyncio.wait_for(task, 4)
            assert len(starts) == 1 and starts[0]['account_id'] == '55'
        else:
            with pytest.raises(ManagedNetworkStopped) as stopped:
                await asyncio.wait_for(task, 4)
            assert stopped.value.status_code == stop
            assert reader.reads == starts == []
    finally:
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        services.batch_runs = None
        services.close()


@pytest.mark.parametrize('entry', ['id', 'author', 'explicit'])
async def test_download_selection_waits_for_gate(tmp_path, monkeypatch, entry):
    sent = []

    def wire(request, *_):
        sent.append(request.full_url)
        return b'headless'

    reader, profile, _ = shared_reader(tmp_path, wire)
    source = BookmarkReader()
    services = ApplicationServices(live_client=source, pixiv_download_root=tmp_path / 'managed')
    refused = observe_busy(monkeypatch)
    finished = Event()

    def lookup(*_):
        try:
            reader._get('home', URL, deadline=monotonic() + 30)
            return remote(123)
        finally:
            finished.set()

    source.get_artwork_download_record = lookup
    source.get_author_artworks = lambda *_: lookup() and ()
    task = None
    try:
        with hold_gate(profile):
            if entry == 'id':
                operation = services.lookup_managed_work_id('123', owner='1' * 32, publish=False)
            elif entry == 'author':
                operation = services.lookup_managed_author('123', owner='1' * 32)
            else:
                operation = services.save_explicit_work('123')
            task = asyncio.create_task(operation)
            assert await asyncio.to_thread(refused.wait, 3)
            await asyncio.sleep(0.1)
            assert not task.done()
            assert sent == []
            if entry == 'explicit':
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        if entry != 'explicit':
            await asyncio.wait_for(task, 4)
            assert sent == [URL]
        else:
            assert await asyncio.to_thread(finished.wait, 3)
            assert not sent
    finally:
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await asyncio.to_thread(services.close)
        reader.close()


@pytest.mark.parametrize('entry', ['author-id', 'bookmark-resume'])
async def test_batch_account_check_contends_before_identity(tmp_path, monkeypatch, entry):
    reader = BookmarkReader()
    services = ApplicationServices(live_client=reader, pixiv_download_root=tmp_path / 'managed')
    gate = ManagedNetworkStopGate(tmp_path / 'gate.sqlite')
    bound = RunHandle('3' * 32, '55')
    starts = []
    services.batch_runs = SimpleNamespace(
        port=gate, active=False, ledger=SimpleNamespace(
            run=lambda _: SimpleNamespace(kind='bookmarks', account_id='55'),
            has_verified_bookmark_account=lambda _: True),
        start=lambda *_, **__: starts.append(entry),
        start_unfinished=lambda *_args, **_kwargs: starts.append(entry),
        _shutdown=lambda _: True)
    refused = observe_busy(monkeypatch)
    task = None
    try:
        with hold_gate(gate):
            operation = (asyncio.to_thread(services.start_batch_run, ('41',), account_id=None, origin='id')
                         if entry == 'author-id' else services.resume_batch_run(bound))
            task = asyncio.create_task(operation)
            assert await asyncio.to_thread(refused.wait, 3)
            await asyncio.sleep(0.1)
            assert not task.done()
            assert reader.reads == []
        await asyncio.wait_for(task, 4)
        assert reader.reads == ['identity'] and starts == [entry]
    finally:
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        services.batch_runs = None
        services.close()


def test_scheduled_save_preflight_waits_for_contention(tmp_path, monkeypatch):
    gate = ManagedNetworkStopGate(tmp_path / 'scheduler.sqlite')
    refused = observe_busy(monkeypatch)
    ledger = SimpleNamespace(_sync_favourites=lambda _: None, _bound_account=lambda: '55',
                             begin_dispatch=lambda *_, **__: None, finish_dispatch=lambda *_, **__: None)
    services = SimpleNamespace(
        closing=False, batch_runs=None, managed_network_stop=gate,
        managed_downloads=object(), jobs=object(), live_client=object())
    services._require_save_admission = lambda: ApplicationServices._require_save_admission(services)
    with ThreadPoolExecutor(1) as pool:
        with hold_gate(gate):
            result = pool.submit(ApplicationServices.dispatch_author_check, services, ledger, 'fixture', Event(),
                                 authors=())
            assert refused.wait(3)
            assert not result.done()
        assert result.result(4) == {'accepted': 0, 'deferred': 0, 'authors': 0}
