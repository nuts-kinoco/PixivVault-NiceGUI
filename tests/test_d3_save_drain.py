"""Durable handoff and old-root ownership with isolated SQLite and OS locks."""

import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from pixivvault_nicegui.job_service import JobAdmissionDeferred, JobService, JobStorageError
from pixivvault_nicegui.native_profile import NativeProfileStore, ROOT_NAMES, STORAGE_FOLDER
from pixivvault_nicegui.native_save_drain import (
    DrainAdmission, SaveDrain, SaveDrainError, SaveRootLease, accepted_save_parent, recovery_queue_records,
)
from test_native_saved_artworks_rev18 import scope_for


def _defer(_job):
    raise JobAdmissionDeferred()


def _outside_lock(path):
    probe = """
import os
import sys
from pixivvault_nicegui.ugoira_storage import _acquire_owner_lock
with open(sys.argv[1], 'r+b') as file:
    try:
        _acquire_owner_lock(file.fileno())
    except OSError:
        sys.exit(17)
"""
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1',
               PYTHONPATH=str(Path(__file__).resolve().parents[1] / 'src'))
    return subprocess.run([sys.executable, '-B', '-c', probe, str(path)], env=env,
                          capture_output=True, timeout=10, check=False).returncode


@pytest.mark.parametrize('crash_phase', ['before-select', 'queued', 'completed', 'retained', 'mismatch', 'append-fails'])
def test_restart_ownership_and_receipt_boundary(tmp_path, monkeypatch, crash_phase):
    profile, old, new = tmp_path / 'profile', tmp_path / 'old', tmp_path / 'new'
    old.mkdir()
    new.mkdir()
    scope = scope_for(profile, old, new)
    store = NativeProfileStore(profile)
    with_old = store.update(save_parent=old, expected_revision=store.snapshot().revision)
    root = old / STORAGE_FOLDER / ROOT_NAMES['pixiv_download_root']
    root.mkdir()
    lease = SaveRootLease(old, scope)
    assert _outside_lock(lease.path) == 17
    completed = crash_phase in ('completed', 'retained')
    batch = 'b' * 32 if crash_phase in ('queued', 'append-fails') else None
    queue = JobService(lambda job, context: 'synthetic/receipt.json', root / 'jobs.sqlite3',
                       dispatch_admission=None if completed else _defer)
    try:
        job = queue.enqueue('pixiv-illust', '123', operation_id='fixture-operation')
        if completed:
            with queue._condition:
                assert queue._condition.wait_for(lambda: queue.retained_job(job.job_id).state == 'done', timeout=5)
        witness = SaveDrain(old, with_old.revision + 1, lease.identity,
                            (('image', job.job_id, 2 if crash_phase == 'mismatch' else job.attempt),),
                            batch, '101', with_old.save_generation)
        active = SaveDrain(old, witness.generation, witness.identity,
                           (('image', job.job_id, job.attempt),), batch)
        services = SimpleNamespace(_native_save_lease=lease)
        queue._native_drain = (DrainAdmission(services, store, active, {'image': queue}), 'image')
        if crash_phase != 'before-select':
            accepted = store.update(save_parent=new, previous_save_parents=(old,),
                                    save_drain=witness.encode(), expected_revision=with_old.revision)
            assert accepted.save_generation == witness.generation
        if completed:
            assert queue.retire_jobs([job.job_id]) == ()
        if crash_phase == 'queued':
            with accepted_save_parent(services, batch):
                child = queue.enqueue('pixiv-illust', '456', operation_id='fixture-child-operation')
        if crash_phase == 'append-fails':
            def storage_unavailable(*_args):
                raise OSError('synthetic profile storage refusal')

            monkeypatch.setattr(store, 'append_save_drain_job', storage_unavailable)
            with accepted_save_parent(services, batch), pytest.raises(JobStorageError):
                queue.enqueue('pixiv-illust', '456', operation_id='fixture-child-operation')
            assert queue.faulted
        queue.close()
        if crash_phase == 'retained':
            store.finish_save_drain(witness.generation)
    finally:
        lease.close()
        store.close()
    assert _outside_lock(lease.path) == 0
    reopened = NativeProfileStore(profile)
    try:
        selected = reopened.snapshot()
        if crash_phase == 'before-select':
            assert selected.save_parent == old and selected.save_drain is None
        else:
            assert selected.save_parent == new
        if crash_phase == 'retained':
            assert selected.previous_save_parents == (old,) and selected.save_drain is None
        if selected.save_drain is None:
            return
        snapshot, decoded = reopened.read_save_drain()
        assert snapshot == selected
        with pytest.raises(SaveDrainError):
            SaveRootLease(new, scope, existing=True)
        recovered = SaveRootLease(old, scope, existing=True)
        try:
            assert _outside_lock(recovered.path) == 17
            if crash_phase == 'mismatch':
                with pytest.raises(SaveDrainError):
                    recovery_queue_records(recovered, decoded)
            else:
                queued, uncertain = recovery_queue_records(recovered, decoded)
                assert not uncertain
                expected = set()
                if crash_phase in ('queued', 'append-fails'):
                    expected.add(job.job_id)
                if crash_phase == 'queued':
                    expected.add(child.job_id)
                assert {key for jobs in queued.values() for key in jobs} == expected
        finally:
            recovered.close()
    finally:
        reopened.close()
