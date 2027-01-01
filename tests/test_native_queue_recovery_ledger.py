"""Queue-recovery proofs with opaque ledger rows only, and no media/network/UI."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from pixivvault_nicegui import native_queue_handoff as journal
from pixivvault_nicegui.job_service import FOLDER_FORWARDED, FOLDER_RESTORED, JobService
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopGate
from pixivvault_nicegui.managed_network_stop_profile_scope import ManagedProfileNetworkStopScope
from pixivvault_nicegui.managed_network_stop_storage_binding import (
    bind_new_native_storage, prepare_native_storage_binding)
from pixivvault_nicegui.native_lifecycle import NativeTrayBridge
from pixivvault_nicegui.native_profile import (ROOT_NAMES, STORAGE_FOLDER, STORAGE_IDENTITY, STORAGE_MARKER,
                                              NativeProfileStore, _create_marker)
from pixivvault_nicegui.native_profile_activation import NativeProfileActivation
from pixivvault_nicegui.services import ApplicationServices, _APP_KEY


def _owner_binding(profile, root):
    scope = ManagedProfileNetworkStopScope(profile)
    prepare_native_storage_binding(scope, root)
    _create_marker(root / STORAGE_FOLDER, STORAGE_MARKER, STORAGE_IDENTITY)
    bind_new_native_storage(scope, root)
    return scope


def _proof(store, old, new, rows):
    token = 'c'*32
    path = journal._file(store.root, token, 'plan')
    path.parent.mkdir()
    journal._write_new(path, {'version': 1, 'source': str(old), 'destination': str(new),
                              'account': '7', 'jobs': rows})
    journal.mark(store.root, token, 'sealed')
    return token


def test_exclusive_publication_never_replaces_known_partial_final_or_exposes_stage(tmp_path, monkeypatch):
    accepted = tmp_path/'plan.json'
    accepted.write_bytes(b'{"partial":')
    before = accepted.read_bytes()
    with pytest.raises(FileExistsError):
        journal._write_new(accepted, {'version': 1})
    assert accepted.read_bytes() == before
    assert {p.name for p in tmp_path.iterdir()} == {'plan.json'}
    absent = tmp_path/'before-rename.json'
    def fail_before_publish(*_):
        assert not absent.exists()
        raise OSError('local fsync failure')
    monkeypatch.setattr(journal.os, 'fsync', fail_before_publish)
    with pytest.raises(OSError):
        journal._write_new(absent, {'version': 1})
    assert not absent.exists() and {p.name for p in tmp_path.iterdir()} == {'plan.json'}


def test_concurrent_publication_reveals_exactly_one_complete_receipt(tmp_path):
    path = tmp_path/'sealed.json'
    def publish(number):
        try:
            journal._write_new(path, {'proof': number, 'full': True})
            return number
        except FileExistsError:
            return None
    with ThreadPoolExecutor(max_workers=8) as workers:
        won = [value for value in workers.map(publish, range(8)) if value is not None]
    assert len(won) == 1 and journal._read(path) == {'proof': won[0], 'full': True}
    assert tuple(tmp_path.iterdir()) == (path,)


def test_damaged_partial_receipt_blocks_static_acquisition_without_rebuilding_it(tmp_path):
    store = NativeProfileStore(tmp_path/'profile')
    try:
        old, new = tmp_path/'old', tmp_path/'new'
        old.mkdir(); new.mkdir()
        token = _proof(store, old, new, [{'target': '1'}])
        partial = journal._file(store.root, token, 'installed')
        partial.write_bytes(b'{"plan_sha256":')
        assert journal.gate_state(store.root, token, new) == (frozenset(), True)
        proof_hash = sha256(partial.read_bytes()).hexdigest()
        helper = SimpleNamespace(_native_handoff_targets=frozenset(), _native_handoff_hold_all=True,
            _check_managed_admission_gate=lambda *_: pytest.fail('ambiguous proof reached admission'))
        assert not ApplicationServices._admit_managed_job(helper, SimpleNamespace(target_id='2'))
        with pytest.raises(ValueError):
            journal.recovery_plan(store.root, token, old, '7')
        assert sha256(partial.read_bytes()).hexdigest() == proof_hash
    finally:
        store.close()


@pytest.mark.parametrize('case', ['old-only', 'both', 'stop', 'invalid', 'open-new-db', 'restored-before-cas'])
@pytest.mark.asyncio
async def test_explicit_old_queue_recovery_is_conservative(tmp_path, monkeypatch, case):
    old, new = tmp_path/'old', tmp_path/'new'
    old.mkdir(); new.mkdir()
    store = NativeProfileStore(tmp_path/'profile')
    scope = _owner_binding(store.root, new)
    invoked = Event()
    source = JobService(lambda *_: (invoked.set(), 'ledger-only')[1], tmp_path/'old-queue.sqlite3')
    dest_path = new/STORAGE_FOLDER/ROOT_NAMES['pixiv_download_root']/'jobs.sqlite3'
    target = JobService(lambda *_: pytest.fail('no destination execution'), dest_path)
    try:
        with source._condition:
            item = source.enqueue('pixiv-illust', '1', operation_id='opaque-token')
            source._native_exit_freeze = True
            exported = source.folder_handoff_snapshot((item,))
            source.seal_forwarded_jobs((item,))
            source._native_exit_freeze = False
        row = {'job': item.job_id, 'target': '1', 'revision': item.revision,
               'state': 'queued', 'paused_from': None, 'request': 'opaque proof',
               'operations': ['opaque-token']}
        token = _proof(store, old, new, [row])
        snapshot = store.update(expected_revision=0, save_parent=old, queued_save_handoff=token)
        if case == 'both':
            target.install_forwarded_jobs(exported, start=False)
        if case != 'open-new-db':
            target.close()
        if case == 'invalid':
            journal._file(store.root, token, 'installed').write_bytes(b'{"broken":')
        if case == 'restored-before-cas':
            with source._condition:
                source._native_exit_freeze = True
                source.restore_verified_forwarded_as_paused((row,))
                source._native_exit_freeze = False
            journal.mark(store.root, token, 'restored')
            source.close()
            source = JobService(lambda *_: pytest.fail('uncommitted recovery ran'), tmp_path/'old-queue.sqlite3')
            assert store.snapshot() == snapshot
            assert source.retained_job(item.job_id).error_code == FOLDER_RESTORED
        gate = ManagedNetworkStopGate(tmp_path/'shared-opaque-stop.sqlite3')
        if case == 'stop':
            gate.trip(429)

        now = SimpleNamespace(jobs=source, static_jobs=source, batch_runs=None)
        # Same production lease, replacing only OS-tray lookup with the owned
        # scratch JobService. The explicit recovery itself is production code.
        tray = object.__new__(NativeTrayBridge)
        from threading import RLock
        tray._exit_lock, tray.closed, tray._native_closed = RLock(), False, False
        tray._job_owners = lambda: (source,)
        now.tray = tray
        old_restorations = []
        def restore(manifest, *, account, on_restored):
            old_restorations.append(tuple(value['job'] for value in manifest))
            source.restore_verified_forwarded_as_paused(manifest, account=account)
            on_restored()
        now.restore_native_folder_queue = restore
        binding = SimpleNamespace(store=store, auth_status=SimpleNamespace(
            status=SimpleNamespace(ok=True,user_id='7')), launch_snapshot=snapshot,
            _closed=False, shared_network_stop_scope=gate, managed_network_stop_scope=scope,
            set_profile_notice=lambda *_args, **_kw: None)
        activation = NativeProfileActivation(SimpleNamespace(state=SimpleNamespace(**{_APP_KEY:now})), binding, {})
        monkeypatch.setattr(activation, '_reload_shells', lambda *_:None)
        ok, message = await activation.recover_folder_queue(snapshot.revision)
        assert ok is (case in ('old-only', 'restored-before-cas')), message
        assert not invoked.is_set()
        if ok:
            assert old_restorations == [(item.job_id,)]
            assert store.snapshot().queued_save_handoff is None
            assert source.retained_job(item.job_id).state == 'paused'
            assert source.retained_job(item.job_id).error_code == FOLDER_RESTORED
            assert journal._file(store.root, token, 'restored').is_file()
            source.close()
            # Startup preserves the restored paused row, never runs it itself.
            allow = Event()
            source = JobService(lambda *_: (invoked.set(), 'ledger-only')[1], tmp_path/'old-queue.sqlite3',
                                dispatch_admission=lambda _: allow.is_set())
            assert source.retained_job(item.job_id).state == 'paused' and not invoked.is_set()
            assert not source.control(item.job_id, 'resume')
            assert source.retained_job(item.job_id).error_code == FOLDER_RESTORED
            allow.set()
            assert source.control(item.job_id, 'resume')
            assert invoked.wait(5)
        else:
            assert not old_restorations and source.retained_job(item.job_id).error_code == FOLDER_FORWARDED
            assert store.snapshot() == snapshot
            if case == 'stop':
                assert gate.snapshot().blocked and gate.snapshot().status_code == 429
    finally:
        source.close()
        target.close()
        store.close()



@pytest.mark.parametrize('case', ['before-seal', 'after-seal', 'sealed', 'new-claim', 'stop', 'partial',
                                  'old-locked', 'cas-lost', 'old-reopen-fails', 'deep-old'])
@pytest.mark.asyncio
async def test_new_path_crash_boundary_recovers_only_exact_unclaimed_ledger(tmp_path, monkeypatch, case):
    from threading import RLock
    old, new = tmp_path/'former', tmp_path/'selected'
    if case == 'deep-old':
        # A folder saved before the length limit: recovery must still return to it.
        old = tmp_path/('d' * (175 - len(str(tmp_path)) - 1))
    old.mkdir(); new.mkdir()
    store = NativeProfileStore(tmp_path/'profile')
    scope = _owner_binding(store.root, old)
    _owner_binding(store.root, new)
    old_db, new_db = journal.queue_path(old), journal.queue_path(new)
    invoked = Event()
    def never_run(*_):
        invoked.set()
        pytest.fail('a recovery started a job')
    source, target = JobService(never_run, old_db), JobService(never_run, new_db)
    reopened = None
    try:
        with source._condition:
            item = source.enqueue('pixiv-illust', '11', operation_id='opaque-a')
            unrelated = source.enqueue('pixiv-illust', '12', operation_id='opaque-b')
            unrelated = source._replace(unrelated, state='stopped')
            source._native_exit_freeze = True
            exported = source.folder_handoff_snapshot((item,))
            token = _proof(store, old, new, [{'job': item.job_id, 'target': '11',
                'revision': item.revision, 'state': 'queued', 'paused_from': None,
                'request': 'opaque proof', 'operations': ['opaque-a']}])
            # Isolated crash checkpoints. Never call the normal stop path
            # before checking the unfinished SQLite row.
            if case in ('before-seal', 'after-seal'):
                journal._file(store.root, token, 'sealed').unlink()
            if case != 'before-seal':
                source.seal_forwarded_jobs((item,))
            source._closing = True
            source._condition.notify_all()
        if case != 'old-locked':
            source._thread.join(5)
            source._store.close()
        snapshot = store.update(expected_revision=0, save_parent=new,
                                previous_save_parents=(old,), queued_save_handoff=token)
        if case == 'new-claim':
            target.install_forwarded_jobs(exported, start=False)
            assert target.control(item.job_id, 'delete')  # the durable historical claim still blocks
        if case == 'partial':
            journal._file(store.root, token, 'installed').write_bytes(b'{"partial":')
        gate = ManagedNetworkStopGate(tmp_path/'shared-stop.sqlite3')
        if case == 'stop':
            gate.trip(429)
        before_old, before_new = old_db.read_bytes(), new_db.read_bytes()
        guard_hits = []
        def old_request_proof(root, rows):
            # No bookmark, file, media or account content is created/opened.
            assert root == old_db.parent and tuple(row['operations'] for row in rows) == (['opaque-a'],)
            guard_hits.append(root)
        monkeypatch.setattr(journal, 'verify_old_intents', old_request_proof)
        def get_services(queue):
            tray = object.__new__(NativeTrayBridge)
            tray._exit_lock, tray.closed, tray._native_closed = RLock(), False, False
            tray._job_owners = lambda: (queue,)
            return SimpleNamespace(jobs=queue, static_jobs=queue, batch_runs=None, tray=tray,
                close=queue.close, drain_startup_discovery=lambda: asyncio.sleep(0))
        old_queue_activations = []
        now = get_services(target)
        binding = SimpleNamespace(store=store, auth_status=SimpleNamespace(status=SimpleNamespace(ok=True,user_id='7')),
            launch_snapshot=snapshot, _closed=False, shared_network_stop_scope=gate, managed_network_stop_scope=scope,
            drain_profile_checks=lambda: asyncio.sleep(0), reset_profile_reader=lambda: None,
            set_profile_notice=lambda *_args, **_kw: None)
        activation = NativeProfileActivation(SimpleNamespace(state=SimpleNamespace(**{_APP_KEY:now})), binding, {})
        monkeypatch.setattr(activation, '_reload_shells', lambda *_:None)
        async def reopen(snap, previous):
            nonlocal reopened
            assert snap.save_parent == old and snap.queued_save_handoff == token
            if case == 'old-reopen-fails':
                raise OSError('old owner activation unavailable')
            reopened = JobService(never_run, old_db,
                dispatch_admission=lambda job: ApplicationServices._admit_managed_job(helper, job))
            rebound = get_services(reopened)
            setattr(activation.app.state, _APP_KEY, rebound)
            old_queue_activations.append(rebound)
            return rebound
        helper = SimpleNamespace(native_profile=binding, live_client=SimpleNamespace(_verified_identity='8'),
                                 _check_managed_admission_gate=lambda *_: True)
        monkeypatch.setattr(activation, '_reopen_services', reopen)
        original_update = store.update
        if case == 'cas-lost':
            def lose_cas(**changes):
                assert changes['save_parent'] == old and changes['queued_save_handoff'] == token
                raise OSError('simulated process abort before CAS')
            monkeypatch.setattr(store, 'update', lose_cas)

        ok, message = await activation.recover_folder_queue(snapshot.revision)
        if case in ('new-claim', 'stop', 'partial', 'old-locked'):
            assert not ok and store.snapshot() == snapshot and guard_hits == []
            assert (old_db.read_bytes(), new_db.read_bytes()) == (before_old, before_new)
            assert (not invoked.is_set()) and not old_queue_activations
            return
        if case == 'cas-lost':
            assert not ok and store.snapshot() == snapshot and old_db.read_bytes() != before_old
            assert journal._file(store.root, token, 'restored').is_file()
            monkeypatch.setattr(store, 'update', original_update)
            ok, message = await activation.recover_folder_queue(snapshot.revision)
        if case == 'old-reopen-fails':
            assert not ok and store.snapshot().save_parent == old and store.snapshot().queued_save_handoff == token
            # After the old-profile restart the same command can settle the
            # restored, still-paused row without touching the destination.
            reopened = JobService(never_run, old_db)
            old_services = get_services(reopened)
            def restore(manifest, *, account, on_restored):
                reopened.restore_verified_forwarded_as_paused(manifest, account=account)
                on_restored()
            old_services.restore_native_folder_queue = restore
            setattr(activation.app.state, _APP_KEY, old_services)
            ok, message = await activation.recover_folder_queue(store.snapshot().revision)
        assert ok, message
        assert not invoked.is_set()
        assert store.snapshot().save_parent == old and store.snapshot().queued_save_handoff is None
        assert store.snapshot().previous_save_parents == (new,)
        assert reopened.retained_job(item.job_id).state == 'paused'
        assert reopened.retained_job(item.job_id).recovery_account == '7'
        assert reopened.retained_job(unrelated.job_id) == unrelated
        assert not ApplicationServices._admit_managed_job(helper, reopened.retained_job(item.job_id))
        helper.live_client._verified_identity = '7'
        assert ApplicationServices._admit_managed_job(helper, reopened.retained_job(item.job_id))
        binding.auth_status.status = SimpleNamespace(ok=True,user_id='8')
        assert not ApplicationServices._admit_managed_job(helper, reopened.retained_job(item.job_id))
    finally:
        if reopened is not None:
            reopened.close()
        if source._store.connection is not None:
            source.close()
        target.close()
        store.close()
