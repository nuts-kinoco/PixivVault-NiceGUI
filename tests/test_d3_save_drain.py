"""Durable handoff and old-root ownership with isolated SQLite and OS locks."""

import asyncio
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
from time import sleep
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from pixivvault_nicegui.batch_runs import BatchRunLedger
from pixivvault_nicegui.job_service import JobAdmissionDeferred, JobService, JobStorageError
from pixivvault_nicegui.native_profile import (
    NativeProfileConflict, NativeProfileError, NativeProfileStore, ROOT_NAMES, STORAGE_FOLDER,
)
from pixivvault_nicegui.native_profile_activation import NativeProfileActivation
from pixivvault_nicegui.native_save_drain import (
    DrainAdmission, SaveDrain, SaveDrainError, SaveRootLease, SaveRootLeaseUnavailable, accepted_save_parent,
    confirmed_queued_jobs, recovery_queue_records,
)
from pixivvault_nicegui.services import _APP_KEY
from test_native_saved_artworks_rev18 import scope_for


def _defer(_job):
    raise JobAdmissionDeferred()


@pytest.fixture
def drain_profile(tmp_path):
    profile = tmp_path / 'profile'
    roots = tuple(tmp_path / name for name in ('old', 'current', 'next'))
    for path in roots:
        path.mkdir()
    scope = scope_for(profile, *roots)
    store = NativeProfileStore(profile)
    selected = store.update(save_parent=roots[0], expected_revision=store.snapshot().revision)
    yield store, scope, selected, roots
    store.close()


def _recover_activation(store, scope, selected):
    async def no_io():
        pass

    current = SimpleNamespace(closing=False, jobs=None, refresh_library_snapshot=no_io, _draining_save_queues=())
    binding = SimpleNamespace(store=store, _closed=False, launch_snapshot=selected,
                              shared_network_stop_scope=SimpleNamespace(_check_owner=lambda: None),
                              managed_network_stop_scope=scope, set_profile_notice=lambda *a, **k: None)
    activation = NativeProfileActivation(SimpleNamespace(state=SimpleNamespace(**{_APP_KEY: current})),
                                         binding, None)
    return activation, current


@pytest.mark.asyncio
@pytest.mark.parametrize('batch_interrupted', [False, True])
async def test_normal_shutdown_isolates_only_interrupted_job_and_allows_next_switch(drain_profile, batch_interrupted):
    store, scope, first, (old, current, next_root) = drain_profile
    lease = SaveRootLease(old, scope)
    root = old / STORAGE_FOLDER / ROOT_NAMES['pixiv_download_root']
    root.mkdir()
    entered = Event()

    def hold(_job, context):
        entered.set()
        while True:
            context.checkpoint()
            sleep(.01)

    initial = JobService(hold, root / 'jobs.sqlite3', dispatch_admission=_defer if batch_interrupted else None)
    batch = BatchRunLedger(root / 'batch') if batch_interrupted else None
    unknown = None
    try:
        if batch is None:
            unknown = initial.enqueue('pixiv-illust', '101', operation_id='interrupted')
            assert await asyncio.to_thread(entered.wait, 3)
            run_id = None
        else:
            handle = batch.begin_run('authors', 'manual', 'illust', ['201'], account_id='101')
            run_id = handle.run_id
            batch.update_author(run_id, '201', state='downloading', account_id='101')
        safe = initial.enqueue('pixiv-illust', '102', operation_id='untouched')
        jobs = tuple(('image', job.job_id, job.attempt) for job in (unknown, safe) if job is not None)
        witness = SaveDrain(old, first.revision + 1, lease.identity, jobs, run_id, '101', first.save_generation)
        selected = store.update(save_parent=current, previous_save_parents=(old,),
                                save_drain=witness.encode(), expected_revision=first.revision)
        initial._native_drain = (DrainAdmission(SimpleNamespace(_native_save_lease=lease), store,
                                                witness, {'image': initial}), 'image')
    finally:
        await asyncio.to_thread(initial.close)
        if batch is not None:
            batch.close()
        lease.close()

    activation, active = _recover_activation(store, scope, selected)
    calls = []

    async def no_io():
        pass

    def reopen(_source, _values, _reader, *, lease, recovery, **_options):
        token = confirmed_queued_jobs.set(recovery)
        try:
            def run(job, _context):
                calls.append(job.target_id)
                return 'metadata-only-result'

            queue = JobService(run, root / 'jobs.sqlite3')
        finally:
            confirmed_queued_jobs.reset(token)
        previous = SimpleNamespace(static_jobs=queue, novel_jobs=None, ugoira=None, extension_commands=None,
            _native_save_lease=lease, batch_runs=None, closed=False,
            live_client=SimpleNamespace(verify_identity=lambda: '101'),
            drain_startup_discovery=no_io, retire_save_admissions=lambda: None)
        if batch_interrupted:
            def enable_batch():
                ledger = BatchRunLedger(root / 'batch')
                assert ledger._recover_interrupted() == (run_id,)
                assert ledger.authors(run_id)[0].state == 'stopped'
                previous.batch_runs = SimpleNamespace(active=False,
                    ledger=ledger, restore_save_drain=lambda run: ledger.reopen_save_drain(run.handle))
                return previous.batch_runs

            previous.enable_batch_runs = enable_batch

        def close():
            queue.close()
            if previous.batch_runs is not None:
                previous.batch_runs.ledger.close()
            previous.closed = True

        previous.close = close
        return previous, ()

    activation._settings_for = lambda *_a, **_k: {}
    activation._shared_save_sidecars = lambda *_: {}
    activation._replace = reopen
    await asyncio.wait_for(activation._recover_save_generation(), 7)
    assert calls == ['102']
    assert active._draining_save_queues == ()
    after = store.snapshot()
    assert after.save_parent == current and after.save_generation == selected.save_generation
    assert after.save_drain is None
    parked, = store.isolated_save_drains()
    assert parked.jobs == (() if unknown is None else (('image', unknown.job_id, unknown.attempt),))
    assert parked.batch == witness.batch
    async def apply_selection(snapshot, previous, *, original, folder_selected):
        assert previous is active and original == after and folder_selected
        assert snapshot.save_parent == next_root
        return 'applied'

    activation._apply = apply_selection
    result = await activation.save_folder(
        lambda **changes: store.update(save_parent=next_root, previous_save_parents=(current, old),
                                        expected_revision=after.revision, **changes),
        destination=next_root,
    )
    assert result == 'applied'
    updated = store.snapshot()
    assert updated.save_parent == next_root
    with pytest.raises(ValueError):
        store.update(save_parent=old, expected_revision=updated.revision)
    assert store.snapshot().save_parent == next_root
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.native_profile_view import NativeProfileView

    client = Client(ui.page('/_isolated_drain_jobs'))
    try:
        with client:
            view = NativeProfileView(store)
            view.decide_isolated_save_drain = activation.decide_isolated_save_drain
            view.save_profile_settings = activation.save
            view.change_save_folder = activation.save_folder
            view.open()
            identifier = run_id if unknown is None else unknown.job_id
            assert any(identifier in getattr(item, 'text', '') for item in client.elements.values())
            assert {'native-drain-prepare-retry', 'native-drain-discard'} <= {
                item.props.get('data-testid') for item in client.elements.values()}
            view.draft_parent = old
            assert not await view._save_folder()
            assert '結果不明' in view.status.text and '書き込み権限' not in view.status.text
            assert '旧保存先の保留ジョブ' in view.status.text
            assert '確認して手動再試行を準備' in view.status.text
            assert store.snapshot() == updated and store.isolated_save_drains() == (parked,)
            view.close()
    finally:
        client.delete()

    assert '手動で再試行' in await activation.decide_isolated_save_drain(parked.generation, updated.revision, retry=True)
    assert store.isolated_save_drains() == () and store.snapshot().save_parent == next_root
    activation._preflight_save_folder(updated, old)
    assert calls == ['102']
    reopened = JobService(lambda job, _context: calls.append(job.target_id), root / 'jobs.sqlite3')
    try:
        reopened.start_forwarded_jobs()
        if unknown is not None:
            assert reopened.retained_job(unknown.job_id).state == 'stopped'
        assert calls == ['102']
    finally:
        reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('case, busy, reason, action', [
    ('overlap', False, '重なっています', '別のフォルダ'),
    ('drive', False, 'ドライブの直下', 'フォルダ'),
    ('drive', True, 'ドライブの直下', 'フォルダ'),
    ('lease', True, '同じ保存先を使う PixivVault', '終了'),
    ('lease', False, '同じ保存先を使う PixivVault', '終了'),
    ('reparse', False, '特殊なファイルやフォルダー', '別のフォルダ'),
])
async def test_folder_refusal_reaches_settings_and_preserves_selection(
        drain_profile, tmp_path, case, busy, reason, action):
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.native_profile_view import NativeProfileView

    store, scope, first, (old, destination, _) = drain_profile
    if case == 'overlap':
        destination = tmp_path / 'downloads'
        destination.mkdir()
        cookie = destination / 'cookies.txt'
        cookie.touch()
        first = store.update(expected_revision=first.revision, cookie_file=cookie)
    elif case == 'drive':
        destination = Path(tmp_path.anchor)
    activation, current = _recover_activation(store, scope, first)
    current.closed = False
    if busy:
        current._native_save_lease = current.managed_downloads = object()
        current._download_busy = lambda: True
    notices = []
    activation.binding.set_profile_notice = lambda text, **kw: notices.append(text)
    lease = None
    if case == 'lease' and busy:
        activation._settings_for = Mock(return_value={})
        lease = SaveRootLease(destination, scope)
    reopen = case in ('lease', 'reparse') and not busy
    if reopen:
        # Fail only the new generation. Restore the original via the real profile CAS.
        activation._settings_for = Mock(return_value={})
        current.drain_startup_discovery = AsyncMock()
        current.close = lambda: setattr(current, 'closed', True)
        activation.binding.drain_profile_checks = AsyncMock()
        activation.binding.reset_profile_reader = Mock()
        activation._restart_auth_after_reopen = Mock()
        activation._reload_shells = Mock()
        error = (SaveRootLeaseUnavailable('private detail') if case == 'lease' else
                 NativeProfileError('リンクやreparse pointは使用できません。'))
        activation._reopen_services = AsyncMock(side_effect=[error, None])

    client = Client(ui.page('/_save_folder_refusal'))
    try:
        with client:
            view = NativeProfileView(store)
            view.save_profile_settings = activation.save
            view.change_save_folder = activation.save_folder
            view.open()
            view.draft_parent = destination
            assert not await view._save_folder()
            after = store.snapshot()
            assert after.save_parent == view.draft_parent == old
            assert after.save_generation == first.save_generation
            if reopen:
                assert [call.args[0].save_parent for call in activation._reopen_services.await_args_list] == [
                    destination, old]
                assert notices == [view.status.text]
            else:
                assert after == first
            assert reason in view.status.text and action in view.status.text
            if case == 'overlap':
                assert 'Cookieファイルのあるフォルダ' in view.status.text
            assert '書き込み権限' not in view.status.text and 'private detail' not in view.status.text
            view.close()
    finally:
        client.delete()
        if lease is not None:
            lease.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('restore_error, expected', [
    (NativeProfileConflict(), 'conflict'),
    (OSError(), 'folder_restore_failed'),
])
async def test_folder_rejection_does_not_mask_rollback_failure(drain_profile, monkeypatch, restore_error, expected):
    store, scope, first, (_, destination, _) = drain_profile
    activation, current = _recover_activation(store, scope, first)
    current.closed = False
    saved = store.update(save_parent=destination, expected_revision=first.revision)
    activation._settings_for = Mock(side_effect=NativeProfileError('選択先を確認できません。'))
    monkeypatch.setattr(store, 'update', Mock(side_effect=restore_error))
    assert await activation._apply(saved, current, original=first, folder_selected=True) == expected
    assert store.snapshot() == saved


@pytest.mark.asyncio
async def test_save_preflight_logs_only_type_and_location(drain_profile, monkeypatch, caplog):
    store, scope, first, (_, current, _) = drain_profile
    activation, _ = _recover_activation(store, scope, first)

    def rejected(*_):
        raise PermissionError('sensitive-example', str(current))

    monkeypatch.setattr(activation, '_preflight_save_folder', rejected)
    assert await activation.save_folder(pytest.fail, destination=current) == 'folder_failed'
    record, = [r for r in caplog.records if r.name == NativeProfileActivation.__module__]
    assert 'PermissionError' in record.message and 'rejected' in record.message
    assert 'sensitive-example' not in caplog.text and str(current) not in caplog.text
    assert record.exc_info is None and store.snapshot() == first


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['old-unavailable', 'old-revision-conflict'])
async def test_old_root_recovery_fault_preserves_current_destination(drain_profile, fault):
    store, scope, first, (old, current, next_root) = drain_profile
    witness = SaveDrain(old, first.revision + 1, (1, 2), (('image', 'a' * 32, 1),),
                        None, '101', first.save_generation)
    selected = store.update(save_parent=current, previous_save_parents=(old,),
                            save_drain=witness.encode(), expected_revision=first.revision)
    activation, active = _recover_activation(store, scope, selected)
    if fault == 'old-revision-conflict':
        def conflict(snapshot, *_):
            store.update(similarity_provider='cpu', expected_revision=snapshot.revision)
            raise NativeProfileConflict('old snapshot expired')

        activation._prepare_save_recovery = conflict
    await activation._recover_save_generation()
    after = store.snapshot()
    assert activation.current_services() is active
    assert after.save_parent == current and after.save_generation == selected.save_generation
    assert after.revision == selected.revision + (fault == 'old-revision-conflict')
    assert activation.binding.launch_snapshot.revision == selected.revision
    if fault == 'old-revision-conflict':
        assert after.similarity_provider == 'cpu'
    assert after.save_drain is None
    assert store.isolated_save_drains() == (witness,)
    following = store.update(save_parent=next_root, previous_save_parents=(current, old),
                             expected_revision=after.revision)
    assert following.save_parent == next_root
    assert '破棄しました' in await activation.decide_isolated_save_drain(witness.generation, following.revision, retry=False)
    assert store.isolated_save_drains() == () and store.snapshot().save_parent == next_root


def _run_child(code, *args):
    tests = Path(__file__).resolve().parent
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1',
               PYTHONPATH=os.pathsep.join((str(tests.parent / 'src'), str(tests))))
    return subprocess.run([sys.executable, '-B', '-c', code, *map(str, args)], env=env,
                          capture_output=True, timeout=15, check=False)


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
    return _run_child(probe, path).returncode


def _crash_at_boundary(profile, old, new, phase):
    from pixivvault_nicegui.managed_network_stop_profile_scope import ManagedProfileNetworkStopScope

    store = NativeProfileStore(profile)
    selected = store.update(save_parent=old, expected_revision=store.snapshot().revision)
    lease = SaveRootLease(old, ManagedProfileNetworkStopScope(profile))
    root = old / STORAGE_FOLDER / ROOT_NAMES['pixiv_download_root']
    root.mkdir()
    finished = phase in ('completed', 'retained')
    queue = JobService(lambda _job, _context: 'synthetic/receipt.json', root / 'jobs.sqlite3',
                       dispatch_admission=None if finished else _defer)
    job = queue.enqueue('pixiv-illust', '123', operation_id='abrupt-boundary')
    if finished:
        with queue._condition:
            assert queue._condition.wait_for(lambda: queue.retained_job(job.job_id).state == 'done', timeout=5)
    if phase != 'before-select':
        witness = SaveDrain(old, selected.revision + 1, lease.identity, (('image', job.job_id, job.attempt),),
                            None, '101', selected.save_generation)
        store.update(save_parent=new, previous_save_parents=(old,), save_drain=witness.encode(),
                     expected_revision=selected.revision)
        if phase == 'retained':
            queue.close()
            store.finish_save_drain(witness.generation)
    os._exit(19)


@pytest.mark.parametrize('phase', ['before-select', 'queued', 'completed', 'retained'])
def test_abrupt_process_exit_leaves_one_selected_generation(tmp_path, phase):
    profile, old, new = tmp_path / 'profile', tmp_path / 'old', tmp_path / 'new'
    old.mkdir()
    new.mkdir()
    scope = scope_for(profile, old, new)
    result = _run_child('from pathlib import Path\nimport sys\n'
                        'from test_d3_save_drain import _crash_at_boundary\n'
                        '_crash_at_boundary(*map(Path,sys.argv[1:4]), sys.argv[4])', profile, old, new, phase)
    assert result.returncode == 19, result.stderr.decode(errors='replace')

    store = NativeProfileStore(profile)
    lease = SaveRootLease(old, scope, existing=True)
    try:
        selected = store.snapshot()
        assert selected.save_parent == (old if phase == 'before-select' else new)
        if phase in ('before-select', 'retained'):
            assert selected.save_drain is None
        else:
            _, witness = store.read_save_drain()
            queued, uncertain = recovery_queue_records(lease, witness)
            assert not uncertain
            assert sum(map(len, queued.values())) == (1 if phase == 'queued' else 0)
    finally:
        lease.close()
        store.close()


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
    probe_path = lease.path
    if os.name == 'nt':
        probe_path = probe_path.with_name(probe_path.name.upper())
        assert str(probe_path) != str(lease.path) and probe_path.samefile(lease.path)
    assert _outside_lock(probe_path) == 17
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
    assert _outside_lock(probe_path) == 0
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
