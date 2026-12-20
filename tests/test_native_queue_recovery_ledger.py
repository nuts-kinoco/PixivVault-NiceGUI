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
        def restore(manifest, *, on_restored):
            old_restorations.append(tuple(value['job'] for value in manifest))
            source.restore_verified_forwarded_as_paused(manifest)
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
