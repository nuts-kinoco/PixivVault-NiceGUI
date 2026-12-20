"""Folder changes fence admissions, not the job already writing to the old root."""
from threading import Condition, RLock
from types import SimpleNamespace

import pytest

from pixivvault_nicegui.native_lifecycle import NativeTrayBridge


def _job(job_id, state, attempt=1):
    return SimpleNamespace(job_id=job_id, state=state, attempt=attempt)


def _owner(*jobs, active=None):
    return SimpleNamespace(_condition=Condition(), _closing=False, _closed=False,
                           _fatal=False, _native_exit_freeze=False, _active=active,
                           _jobs={job.job_id: job for job in jobs})


def _bridge(*owners):
    bridge = object.__new__(NativeTrayBridge)
    bridge._exit_lock = RLock()
    bridge.closed = bridge._native_closed = False
    bridge._job_owners = lambda: owners
    return bridge


def test_solo_running_job_is_not_cancelled_and_next_admission_remains_fenced():
    running = _job('running', 'running')
    first, second = _owner(running, active=('running', 1)), _owner(_job('done', 'done'))
    tray = _bridge(first, second)
    owners, active, queued = tray.hold_jobs_for_folder_switch()
    assert owners == (first, second) and active == (first, running) and queued == ()
    try:
        assert all(owner._native_exit_freeze for owner in owners)
        assert first._active == ('running', 1) and running.state == 'running'
        assert tray.folder_switch_ready(owners) is False
        assert tray.hold_idle_jobs() == ()
        with first._condition:
            first._active = None
            running.state = 'done'
        assert tray.folder_switch_ready(owners) is True
        assert all(owner._native_exit_freeze for owner in owners)
    finally:
        tray.release_idle_jobs(owners)
    assert not any(owner._native_exit_freeze for owner in owners)


@pytest.mark.parametrize('state', ['queued', 'paused', 'stopping', 'running', 'unknown'])
def test_unsafe_or_multiple_old_jobs_never_lose_original_state(state):
    running, other = _job('running', 'running'), _job('other', state)
    first = _owner(running, active=('running', 1))
    second = _owner(other, active=('other', 1) if state == 'running' else None)
    tray = _bridge(first, second)
    assert tray.hold_jobs_for_folder_switch() == ((), None, ())
    assert not first._native_exit_freeze and not second._native_exit_freeze
    assert running.state == 'running' and other.state == state


def test_storage_failure_is_never_mistaken_for_durable_job_completion():
    running = _job('running', 'running')
    owner = _owner(running, active=('running', 1))
    tray = _bridge(owner)
    owners, _, _ = tray.hold_jobs_for_folder_switch()
    try:
        with owner._condition:
            owner._active = None
            owner._fatal = True
        assert tray.folder_switch_ready(owners) is None
    finally:
        tray.release_idle_jobs(owners)



def test_manual_pause_does_not_leave_resume_locked_by_pending_folder_change():
    running = _job('running', 'running')
    owner = _owner(running, active=('running', 1))
    tray = _bridge(owner)
    owners, active, queued = tray.hold_jobs_for_folder_switch()
    assert active == (owner, running)
    try:
        with owner._condition:
            running.state = 'paused'
        assert tray.folder_switch_ready(owners) is None
    finally:
        tray.release_idle_jobs(owners)
    assert running.state == 'paused' and not owner._native_exit_freeze
