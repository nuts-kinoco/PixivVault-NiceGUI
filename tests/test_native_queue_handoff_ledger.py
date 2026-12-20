"""Only opaque queue rows/receipts; no works, media, browser, or API traffic."""
import asyncio
import os
from pathlib import Path
from subprocess import run
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from pixivvault_nicegui import native_queue_handoff as journal
from pixivvault_nicegui.job_service import FOLDER_FORWARDED, JobService, JobServiceError
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopGate
from pixivvault_nicegui.managed_network_stop_integration import ManagedNetworkStopIntegration
from pixivvault_nicegui.native_profile import NativeProfileStore, NativeProfileSnapshot
from pixivvault_nicegui.native_profile_activation import NativeProfileActivation
from pixivvault_nicegui.services import ApplicationServices, _APP_KEY


def freeze_and_seed(source):
    # Same owner condition prevents a worker winning before the test fence.
    with source._condition:
        queued = source.enqueue('ledger', '01', operation_id='one')
        paused = source.enqueue('ledger', '02', operation_id='two')
        assert source.control(paused.job_id, 'pause')
        paused = source.retained_job(paused.job_id)
        source._native_exit_freeze = True
    return queued, paused


def test_exclusive_owner_and_paused_state_transfer(tmp_path):
    invoked, original_claims = [], []
    last, started, release = Event(), Event(), Event()
    def old_runner(job, _):
        assert job.target_id == '00'
        original_claims.append(job.job_id)
        started.set()
        assert release.wait(5)
        return 'original-ledger-only'
    def destination(job, _):
        invoked.append(job.job_id)
        if len(invoked) == 2:
            last.set()
        return 'ledger-only'
    source = JobService(old_runner, tmp_path/'source.db')
    dest = JobService(destination, tmp_path/'dest.db')
    try:
        old_running = source.enqueue('ledger', '00', operation_id='existing')
        assert started.wait(5)
        queued, paused = freeze_and_seed(source)
        rows = source.folder_handoff_snapshot((queued, paused))
        source.seal_forwarded_jobs((queued, paused))
        assert all(source.retained_job(x.job_id).error_code == FOLDER_FORWARDED for x in (queued, paused))
        assert source.retire_jobs((queued.job_id, paused.job_id)) == ()
        assert not source.control(queued.job_id, 'retry')
        assert source.retained_job(old_running.job_id).state == 'running'
        release.set()
        with source._condition:
            assert source._condition.wait_for(lambda: source._jobs[old_running.job_id].state == 'done', 5)
        assert original_claims == [old_running.job_id]
        def claimant():
            try:
                dest.install_forwarded_jobs(rows, start=False)
                return True
            except JobServiceError:
                return False
        with ThreadPoolExecutor(max_workers=8) as executors:
            assert list(executors.map(lambda _: claimant(), range(8))).count(True) == 1
        assert dest.operation_ids(queued.job_id) == ('one',)
        assert dest.operation_ids(paused.job_id) == ('two',)
        assert dest.retained_job(paused.job_id).state == 'paused'
        dest.start_forwarded_jobs()
        assert dest.control(paused.job_id, 'resume')
        assert last.wait(5) and invoked == [queued.job_id, paused.job_id]
    finally:
        release.set()
        source.close()
        dest.close()


@pytest.mark.parametrize('phase', ['selected', 'source-sealed', 'destination-installed'])
def test_abrupt_exit_never_reclaims_opaque_queue(tmp_path, phase):
    child = """
from pathlib import Path
import os,sys
from pixivvault_nicegui.job_service import JobService
from pixivvault_nicegui import native_queue_handoff as journal
from pixivvault_nicegui.native_profile import NativeProfileStore
base=Path(sys.argv[1]); phase=sys.argv[2]
origin,destination=base/'old',base/'new';origin.mkdir();destination.mkdir()
store=NativeProfileStore(base/'profile')
initial=store.update(expected_revision=0,save_parent=origin)
source=JobService(lambda *_: os._exit(99),base/'source.db')
with source._condition:
    queued=source.enqueue('ledger','1',operation_id='reserved')
    source._native_exit_freeze=True
rows=source.folder_handoff_snapshot((queued,))
token='a'*32
path=journal._file(store.root,token,'plan')
path.parent.mkdir()
journal._write_new(path,{'version':1,'source':str(origin),'destination':str(destination),\n                         'jobs':[{'target':'1'}]})
store.update(expected_revision=initial.revision,save_parent=destination,
             previous_save_parents=(origin,),queued_save_handoff=token)
if phase in ('source-sealed','destination-installed'):
    source.seal_forwarded_jobs((queued,))
    journal.mark(store.root,token,'sealed')
if phase == 'destination-installed':
    dest=JobService(lambda *_: os._exit(99),base/'dest.db')
    dest.install_forwarded_jobs(rows,start=False)
os._exit(73)
"""
    src = str(Path(__file__).resolve().parents[1] / 'src')
    result = run([sys.executable, '-B', '-c', child, str(tmp_path), phase],
                 env={**os.environ, 'PYTHONPATH': src}, check=False, timeout=15)
    assert result.returncode == 73
    state = NativeProfileStore.peek(tmp_path/'profile')
    assert state.save_parent == tmp_path/'new'
    assert journal.unresolved_targets(tmp_path/'profile', state.queued_save_handoff, state.save_parent) == {'1'}
    source = JobService(lambda *_: pytest.fail('interrupted source ran'), tmp_path/'source.db')
    try:
        assert len(source.snapshot()) == 1 and source.snapshot()[0].state == 'stopped'
        assert source.snapshot()[0].error_code == ('interrupted' if phase == 'selected' else FOLDER_FORWARDED)
    finally:
        source.close()
    path = tmp_path/'dest.db'
    if phase == 'destination-installed':
        # Retry of the already-accepted row must pass the same product
        # receipt check. An otherwise open gate cannot authorize it.
        view = SimpleNamespace(_native_handoff_targets=journal.unresolved_targets(
                                   tmp_path/'profile', state.queued_save_handoff, state.save_parent),
                               _check_managed_admission_gate=lambda *_: pytest.fail(
                                   'unresolved handoff reached the live admission gate'))
        dest = JobService(lambda *_: pytest.fail('unconfirmed destination ran'), path,
                          dispatch_admission=lambda entry: ApplicationServices._admit_managed_job(view, entry))
        try:
            job, = dest.snapshot()
            assert job.state == 'stopped' and job.error_code == 'interrupted'
            assert len(dest.accepted_operations()) == 1
            dest.reconcile_interrupted(job.job_id)
            assert dest.control(job.job_id, 'retry')
            with dest._condition:
                assert dest._condition.wait_for(lambda: dest._jobs[job.job_id].state == 'paused', 5)
            assert dest.retained_job(job.job_id).error_code == 'admission_blocked'
        finally:
            dest.close()
    else:
        assert not path.exists()


def test_persisted_stop_blocks_destination_dispatch_with_opaque_ledger(tmp_path):
    gate = ManagedNetworkStopGate(tmp_path/'fixture-stop.sqlite3')
    gate.trip(429)
    owned = SimpleNamespace(gate=gate)
    callback = lambda job: ManagedNetworkStopIntegration.admit_job(owned, job)
    source = JobService(lambda *_: pytest.fail('source claim not fenced'), tmp_path/'source.db')
    dest = JobService(lambda *_: pytest.fail('persisted STOP bypassed'), tmp_path/'dest.db',
                      dispatch_admission=callback)
    try:
        job, _ = freeze_and_seed(source)
        rows = source.folder_handoff_snapshot((job,))
        source.seal_forwarded_jobs((job,))
        dest.install_forwarded_jobs(rows)
        # Terminal or refusal writes notify the condition; do not use a remote request.
        with dest._condition:
            assert dest._condition.wait_for(lambda: dest._jobs[job.job_id].state == 'paused', 5)
        assert dest.retained_job(job.job_id).error_code == 'admission_blocked'
        assert gate.snapshot().blocked and gate.snapshot().status_code == 429
    finally:
        source.close()
        dest.close()


@pytest.mark.asyncio
async def test_destination_account_mismatch_withholds_before_any_install(tmp_path, monkeypatch):
    old = NativeProfileSnapshot(1, cookie_file=tmp_path/'opaque-profile-selection', save_parent=tmp_path/'old')
    new = NativeProfileSnapshot(2, cookie_file=old.cookie_file, save_parent=tmp_path/'new',
                                queued_save_handoff='a'*32)
    done = asyncio.get_running_loop().create_future()
    done.set_result(None)
    repeated = []
    binding = SimpleNamespace(_closed=False, startup_auth_task=done,
        auth_status=SimpleNamespace(status=SimpleNamespace(ok=True, user_id='2')),
        store=SimpleNamespace(snapshot=lambda:new,root=tmp_path),
        set_profile_notice=lambda *args, **kwargs: repeated.append((args,kwargs)))
    services = SimpleNamespace(media_startup=None, install_native_folder_queue=lambda *_:
                              pytest.fail('different account cannot receive queued operations'))
    activation = NativeProfileActivation(SimpleNamespace(state=SimpleNamespace(**{_APP_KEY:services})), binding, {})
    monkeypatch.setattr(activation, '_reload_shells', lambda *_:None)
    assert not await activation._publish_folder_queue(old, new, ('a'*32, (), (), '1'))
    assert len(repeated) == 1 and repeated[0][1]['tone'] == 'warning'



def test_exact_paused_roundtrip_is_distinct_from_an_existing_destination_job(tmp_path):
    claimed = Event()
    first = JobService(lambda *_: (claimed.set(), 'ledger-only')[1], tmp_path/'A.db')
    second = JobService(lambda *_: pytest.fail('paused destination acquired log'), tmp_path/'B.db')
    try:
        queued, paused = freeze_and_seed(first)
        rows = first.folder_handoff_snapshot((paused,))
        first.seal_forwarded_jobs((paused,))
        second.install_forwarded_jobs(rows, start=False)
        with second._condition:
            second._native_exit_freeze = True
        migrated = second.retained_job(paused.job_id)
        assert migrated.state == 'paused'
        back = second.folder_handoff_snapshot((migrated,))
        second.seal_forwarded_jobs((migrated,))
        first.install_forwarded_jobs(back, start=False)
        with pytest.raises(JobServiceError):
            first.install_forwarded_jobs(back, start=False)
        assert first.retained_job(paused.job_id).state == 'paused'
        assert first.operation_ids(paused.job_id) == ('two',)
        assert second.retained_job(paused.job_id).error_code == FOLDER_FORWARDED
        # The originally queued opaque row is intentionally still fenced.
        assert first.retained_job(queued.job_id).state == 'queued' and not claimed.is_set()
    finally:
        first.close()
        second.close()


@pytest.mark.asyncio
async def test_reopen_failure_retains_unresolved_handoff_even_when_path_rolls_back(tmp_path, monkeypatch):
    old, new = tmp_path/'old', tmp_path/'new'
    old.mkdir()
    new.mkdir()
    store = NativeProfileStore(tmp_path/'profile')
    try:
        original = store.update(expected_revision=0, save_parent=old)
        token = 'b'*32
        plan = journal._file(store.root, token, 'plan')
        plan.parent.mkdir()
        journal._write_new(plan, {'version':1, 'source':str(old), 'destination':str(new),
                                  'jobs':[{'target':'1'}]})
        journal.mark(store.root, token, 'sealed')
        selected = store.update(expected_revision=original.revision,save_parent=new,
                                previous_save_parents=(old,),queued_save_handoff=token)
        binding = SimpleNamespace(store=store, reset_profile_reader=lambda:None)
        old_closed = SimpleNamespace(closed=True)
        activation = NativeProfileActivation(SimpleNamespace(), binding, {})
        observed = []
        async def reopened(restored, owner):
            observed.append((restored, owner))
        monkeypatch.setattr(activation, '_reopen_services', reopened)
        assert await activation._restore_folder(original, selected, old_closed, 'failed') == 'folder_failed'
        restored, owner = observed[0]
        assert owner is old_closed and restored.save_parent == old
        assert restored.queued_save_handoff == token
        assert store.snapshot() == restored
        assert journal.unresolved_targets(store.root, token, old) == {'1'}
    finally:
        store.close()
