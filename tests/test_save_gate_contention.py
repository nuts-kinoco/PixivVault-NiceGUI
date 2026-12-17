from base64 import b64decode
from contextlib import contextmanager
from threading import Event, Thread
from time import monotonic

import pytest

from pixivvault_nicegui import managed_network_stop_gate as gates, request_policy
from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui.job_failure import job_failure_text
from pixivvault_nicegui.job_service import JobRequestPaused, JobService
from pixivvault_nicegui.managed_downloads import ManagedPixivDownloads
from pixivvault_nicegui.managed_network_stop_shared_scope import (
    ManagedUserNetworkStopGate, _PENDING_GET_BYTES,
)
from pixivvault_nicegui.managed_network_stop_transport import ManagedNetworkStopTransport
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected, LivePixivReadClient


PNG = b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=')


class SaveReader(LivePixivReadClient):
    def verify_identity(self):
        self._verified_identity = '55'
        return '55'

    def get_artwork_update_revision(self, work_id, author_id):
        return dict(author_id=author_id, page_count=3, illustration_type=1, update_date='2026-12-18')

    def get_artwork_original_pages(self, work_id):
        return tuple(f'https://i.pximg.net/synthetic/{work_id}_p{index}.png' for index in range(3))


@pytest.fixture
def save_job(tmp_path, monkeypatch):
    @contextmanager
    def start(*, after_pages=(1,), raw_failure=None, gate_type=gates.ManagedNetworkStopGate):
        gate = gate_type(tmp_path / 'stop.sqlite')
        cookie = tmp_path / 'synthetic.txt'
        cookie.write_text('# Netscape HTTP Cookie File\n.pixiv.net\tTRUE\t/\tTRUE\t4102444800\t'
                          'PHPSESSID\t55_fixture\n', encoding='utf-8')
        sent = []
        refused, parked = Event(), Event()
        observed_busy = gates.ManagedNetworkGateBusy.__init__

        def notice_busy(error, *args, **kwargs):
            observed_busy(error, *args, **kwargs)
            if error._lock_contended:
                refused.set()

        monkeypatch.setattr(gates.ManagedNetworkGateBusy, '__init__', notice_busy)

        def wire(request, *_args):
            sent.append(request.full_url.rsplit('/', 1)[-1])
            if raw_failure is not None:
                raw_failure()
            return PNG

        reader = SaveReader(cookie, transport=ManagedNetworkStopTransport(gate, wire))
        record = RemoteBookmark('123', 'illustration', 'show', 'Synthetic', '24', 'Synthetic',
                                (), '', '2026-12-18', 3, 1, 0)
        writer = ManagedPixivDownloads(tmp_path / 'managed', reader, resolve_record=lambda _: record)
        stage = {page: (Event(), Event()) for page in after_pages}

        def run(job, context):
            progress = context.progress
            wait_checkpoint = context.request_wait_checkpoint

            def reached(done, total):
                progress(done, total)
                if done in stage:
                    entered, proceed = stage[done]
                    entered.set()
                    assert proceed.wait(5)

            def check_wait():
                try:
                    wait_checkpoint()
                except JobRequestPaused:
                    parked.set()
                    raise

            context.progress = reached
            context.request_wait_checkpoint = check_wait
            return request_policy.job_request_runner(writer.run)(job, context)

        jobs = JobService(run, tmp_path / 'jobs.sqlite')
        try:
            job = jobs.enqueue('pixiv-illust', '123', 'Synthetic', operation_id='test-save')
            yield jobs, job, writer, gate, sent, stage, refused, parked
        finally:
            for _, proceed in stage.values():
                proceed.set()
            jobs.close()
            writer.close()
            reader.close()

    return start


@contextmanager
def hold_gate(gate, *, stop=None, file_only=False):
    entered, release = Event(), Event()
    failures = []

    def hold():
        try:
            if file_only:
                with gates._open_existing_stop_lock(gate.lock_path) as stream:
                    gates._set_stop_byte_lock(stream, lock=True)
                    entered.set()
                    assert release.wait(6)
                    gates._set_stop_byte_lock(stream, lock=False)
            else:
                with gate.request():
                    entered.set()
                    assert release.wait(6)
                    if stop is not None:
                        raise HTTPStatusRejected(stop)
        except HTTPStatusRejected as error:
            if error.status_code != stop:
                failures.append(error)
        except BaseException as error:
            failures.append(error)

    thread = Thread(target=hold)
    thread.start()
    try:
        assert entered.wait(3)
        yield
    finally:
        release.set()
        thread.join(7)
        assert not thread.is_alive()
        assert failures == []


def terminal(jobs, job):
    with jobs._condition:
        assert jobs._condition.wait_for(
            lambda: jobs.snapshot()[0].state in ('done', 'stopped', 'error'), timeout=4)
    result, = jobs.snapshot()
    assert result.job_id == job.job_id
    return result


def test_multipage_save_resumes_after_repeated_real_contention(save_job):
    with save_job(after_pages=(1, 2)) as (jobs, job, writer, gate, sent, stage, refused, _):
        for page in (1, 2):
            ready, proceed = stage[page]
            assert ready.wait(3)
            with hold_gate(gate):
                refused.clear()
                start = monotonic()
                proceed.set()
                assert refused.wait(3)
                assert monotonic() - start >= 0.5
                assert jobs.snapshot()[0].state == 'running'
                assert jobs.snapshot()[0].done == page
                assert len(sent) == page
        result = terminal(jobs, job)
        assert (result.state, result.done, result.attempt) == ('done', 3, job.attempt)
        assert sent == ['123_p0.png', '123_p1.png', '123_p2.png']
        ((relative, receipt, digest),) = writer.saved_receipts()
        assert receipt['page_count'] == 3
        assert all(writer.read_saved_page(relative, page, digest) == PNG for page in range(3))


def test_original_save_waits_for_real_file_byte_lock(save_job):
    with save_job(gate_type=ManagedUserNetworkStopGate) as (jobs, job, _, gate, sent, stage, refused, _):
        ready, proceed = stage[1]
        assert ready.wait(3)
        with hold_gate(gate, file_only=True):
            proceed.set()
            assert refused.wait(3)
            assert sent == ['123_p0.png']
        assert terminal(jobs, job).state == 'done'
        assert sent == ['123_p0.png', '123_p1.png', '123_p2.png']
        assert not gate.inflight_path.exists()


def test_uncertain_previous_get_discovered_during_save_wait_fails_closed(save_job):
    with save_job(gate_type=ManagedUserNetworkStopGate) as (jobs, job, _, gate, sent, stage, refused, _):
        ready, proceed = stage[1]
        assert ready.wait(3)
        with hold_gate(gate, file_only=True):
            proceed.set()
            assert refused.wait(3)
            gate.inflight_path.write_bytes(_PENDING_GET_BYTES)
        assert terminal(jobs, job).error_code == 'network_gate_unavailable'
        assert sent == ['123_p0.png']
        assert gate.inflight_path.read_bytes() == _PENDING_GET_BYTES


@pytest.mark.parametrize('status', [401, 403, 429])
def test_durable_stop_recorded_while_save_waits(save_job, status):
    with save_job() as (jobs, job, writer, gate, sent, stage, refused, _):
        ready, proceed = stage[1]
        assert ready.wait(3)
        with hold_gate(gate, stop=status):
            proceed.set()
            assert refused.wait(3)
        result = terminal(jobs, job)
        assert (result.state, result.error_code, result.done) == ('error', 'network_stopped', 1)
        assert gate.snapshot().status_code == status
        assert sent == ['123_p0.png']
        assert writer.saved_receipts() == ()


@pytest.mark.parametrize('action', ['pause', 'stop', 'close'])
def test_controls_are_honored_while_save_waits(save_job, action):
    with save_job() as (jobs, job, _, gate, sent, stage, refused, parked):
        ready, proceed = stage[1]
        assert ready.wait(3)
        with hold_gate(gate):
            proceed.set()
            assert refused.wait(3)
            if action == 'close':
                jobs.close(timeout=1.5)
                assert jobs.closed
            else:
                assert jobs.control(job.job_id, action)
                if action == 'pause':
                    assert parked.wait(1.5)
                    assert (jobs.snapshot()[0].state, jobs.snapshot()[0].done) == ('paused', 1)
                else:
                    assert terminal(jobs, job).state == 'stopped'
            assert sent == ['123_p0.png']
        if action == 'pause':
            assert jobs.control(job.job_id, 'resume')
            result = terminal(jobs, job)
            assert (result.state, result.attempt) == ('done', job.attempt)
            assert sent == ['123_p0.png', '123_p1.png', '123_p2.png']


def test_save_gate_wait_expires_with_existing_busy_message(save_job, monkeypatch):
    monkeypatch.setattr(request_policy, 'SAVE_GATE_WAIT_SECONDS', 0.8)
    with save_job() as (jobs, job, _, gate, sent, stage, refused, _):
        ready, proceed = stage[1]
        assert ready.wait(3)
        with hold_gate(gate):
            start = monotonic()
            proceed.set()
            assert refused.wait(3)
            result = terminal(jobs, job)
            assert 0.8 <= monotonic() - start < 2
        assert (result.state, result.error_code, result.done) == ('error', 'network_gate_busy', 1)
        assert job_failure_text(result.error_code) == '別の処理が通信記録を使用中です。少し待ってからやり直してください。'
        assert sent == ['123_p0.png']


def test_even_lock_contention_reported_after_dispatch_cannot_resend(save_job, monkeypatch):
    monkeypatch.setattr(request_policy, 'SAVE_GATE_WAIT_SECONDS', 0.8)

    def fail_after_dispatch():
        raise gates.ManagedNetworkGateBusy('synthetic post-dispatch busy', lock_contended=True)

    with save_job(after_pages=(), raw_failure=fail_after_dispatch) as (jobs, job, _, gate, sent, *_):
        assert terminal(jobs, job).error_code == 'network_gate_busy'
        assert sent == ['123_p0.png']
        assert not gate.snapshot().blocked


def test_busy_during_gate_cleanup_after_response_cannot_resend(save_job, monkeypatch):
    with save_job() as (jobs, job, _, _, sent, stage, _, _):
        ready, proceed = stage[1]
        assert ready.wait(3)
        original = gates._set_stop_byte_lock

        def lock_byte(stream, *, lock):
            original(stream, lock=lock)
            if not lock:
                raise gates.ManagedNetworkGateBusy('synthetic cleanup busy', lock_contended=True)

        monkeypatch.setattr(gates, '_set_stop_byte_lock', lock_byte)
        proceed.set()
        assert terminal(jobs, job).error_code == 'network_gate_busy'
        assert sent == ['123_p0.png', '123_p1.png']


def test_cleanup_busy_even_before_dispatch_is_not_retried(save_job, monkeypatch):
    monkeypatch.setattr(request_policy, 'SAVE_GATE_WAIT_SECONDS', 0.8)
    with save_job() as (jobs, job, _, gate, sent, stage, _, _):
        ready, proceed = stage[1]
        assert ready.wait(3)
        cleanup_attempts = []
        require_open = gate._require_open_locked

        def cleanup():
            cleanup_attempts.append(1)
            raise gates.ManagedNetworkGateBusy('synthetic cleanup busy', lock_contended=True)

        def refuse():
            require_open()
            gates._run_gate_cleanup(cleanup, 'test admission cleanup')

        monkeypatch.setattr(gate, '_require_open_locked', refuse)
        proceed.set()
        assert terminal(jobs, job).error_code == 'network_gate_busy'
        assert cleanup_attempts == [1]
        assert sent == ['123_p0.png']
