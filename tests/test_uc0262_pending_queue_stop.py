"""Anonymous local queue regression: no media, transport, app or remote workflow."""
from threading import Event

import pytest

from pixivvault_nicegui.job_service import JobService


def _current(service, job_id):
    return next(j for j in service.snapshot() if j.job_id == job_id)


def _until(service, condition):
    with service._condition:
        assert service._condition.wait_for(condition, timeout=4), 'queue state timed out'


@pytest.mark.parametrize('paused_waiting', [False, True])
def test_never_started_job_stops_before_unrelated_worker_is_released(tmp_path, paused_waiting):
    entered = Event()
    release = Event()
    executed = []
    def runner(job, context):
        executed.append(job.target_id)
        if job.target_id == 'anonymous-active':
            entered.set()
            assert release.wait(6), 'own test latch was not released'
        context.checkpoint()
        return 'receipt:' + job.target_id
    service = JobService(runner, storage=tmp_path / 'anonymous-queue.sqlite')
    try:
        active = service.enqueue('anonymous-local', 'anonymous-active')
        assert entered.wait(4)
        pending = service.enqueue('anonymous-local', 'anonymous-selected')
        second = service.enqueue('anonymous-local', 'anonymous-second-selected')
        other = service.enqueue('anonymous-local', 'anonymous-unselected')
        if paused_waiting:
            assert service.control(pending.job_id, 'pause')
            assert _current(service, pending.job_id).paused_from == 'queued'
        before = _current(service, pending.job_id)
        before_second = _current(service, second.job_id)
        assert service.control(pending.job_id, 'stop', expected_control_revision=before.control_revision)
        assert service.control(second.job_id, 'stop', expected_control_revision=before_second.control_revision)
        first_after, second_after = (_current(service, pending.job_id), _current(service, second.job_id))
        assert (first_after.state, second_after.state) == ('stopped','stopped')
        assert first_after.control_revision == before.control_revision + 1
        assert second_after.control_revision == before_second.control_revision + 1
        assert first_after.result is None and second_after.result is None
        assert first_after.paused_from is None
        assert _current(service, active.job_id).state == 'running'
        assert _current(service, other.job_id).state == 'queued'
        assert executed == ['anonymous-active']
        # Inspect the actual durable test store while the unrelated worker is still held.
        with service._condition:
            jobs, _ = service._store.load()
        assert jobs[pending.job_id].state == 'stopped' and jobs[second.job_id].state == 'stopped'
        assert jobs[other.job_id].state == 'queued'
        release.set()
        _until(service, lambda: _current(service, other.job_id).state == 'done')
        assert _current(service, active.job_id).result == 'receipt:anonymous-active'
        assert _current(service, other.job_id).result == 'receipt:anonymous-unselected'
        assert executed == ['anonymous-active', 'anonymous-unselected']
    finally:
        release.set()
        service.close()


def test_dispatch_wins_race_and_keeps_active_stop_nonterminal_until_checkpoint():
    head_started, head_release = Event(), Event()
    next_started, next_release = Event(), Event()
    executed = []
    def runner(job, context):
        executed.append(job.target_id)
        if job.target_id == 'anonymous-first':
            head_started.set()
            assert head_release.wait(6)
        if job.target_id == 'anonymous-racing':
            next_started.set()
            assert next_release.wait(6)
        context.checkpoint()
        return 'receipt:' + job.target_id
    service = JobService(runner)
    try:
        first = service.enqueue('anonymous-local', 'anonymous-first')
        assert head_started.wait(4)
        racing = service.enqueue('anonymous-local', 'anonymous-racing')
        other = service.enqueue('anonymous-local', 'anonymous-unselected')
        queued_revision = _current(service, racing.job_id).control_revision
        head_release.set()
        assert next_started.wait(4)
        running = _current(service, racing.job_id)
        assert running.state == 'running'
        assert not service.control(racing.job_id, 'stop', expected_control_revision=queued_revision)
        assert _current(service, racing.job_id) == running
        assert service.control(racing.job_id, 'stop', expected_control_revision=running.control_revision)
        assert _current(service, racing.job_id).state == 'stopping'
        assert not next_release.is_set()
        assert _current(service, other.job_id).state == 'queued'
        next_release.set()
        _until(service, lambda: _current(service, other.job_id).state == 'done')
        assert _current(service, first.job_id).state == 'done'
        assert _current(service, racing.job_id).state == 'stopped'
        assert _current(service, racing.job_id).result is None
        assert executed == ['anonymous-first','anonymous-racing','anonymous-unselected']
    finally:
        head_release.set()
        next_release.set()
        service.close()
