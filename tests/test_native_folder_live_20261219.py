"""Drive the real native settings shell, replacing the window and HTTP wire only."""
import asyncio
import json
from hashlib import sha256
from urllib.parse import urlsplit, urlunsplit
from threading import Event

import pytest
from nicegui import app, core, ui
from nicegui.app.app import State

from pixivvault_nicegui import bootstrap, owned_https
from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui.job_service import JobAdmissionDeferred, JobServiceError
from pixivvault_nicegui.native_profile import ROOT_NAMES, STORAGE_FOLDER
from pixivvault_nicegui.native_startup import native_entry_arguments
from pixivvault_nicegui.services import _APP_KEY
from pixivvault_nicegui.test_owner_runtime import isolated_test_workspace
from test_bookmark_native_startup_20261130 import AUTHOR, THUMBNAIL, WORK
from test_firstrun_20261219 import DownloadWire
from test_first_local_start_20261114 import workspace
from test_managed_download_services import terminal
from test_p10_first_profile_20261130 import page_client
from test_stage5_r1_native_first_draft_shared import _stub_native
from test_stage5_r1_native_storage_binding import _cookie, _profile, bind_new_native_storage


NEXT_WORK = str(int(WORK) + 1)
AFTER_WORK = str(int(WORK) + 2)


class TwoWorkWire(DownloadWire):
    """Extend the existing offline HTTP fixture with an independent next work."""
    batch_author = False
    unexpected = ()

    def __init__(self):
        super().__init__()
        self.paths = []

    def response(self, method, url, headers, data):
        parts = urlsplit(url)
        path = parts.path
        self.paths.append(path)
        if self.batch_author and path == f'/ajax/user/{AUTHOR}/profile/all':
            return 200, 'application/json', json.dumps(dict(error=False, body={'illusts': {WORK: None}, 'manga': {}})).encode()
        if self.batch_author and path == f'/ajax/user/{AUTHOR}/profile/illusts':
            work = dict(id=WORK, userId=AUTHOR, illustType=0, pageCount=1, title='Synthetic',
                        userName='Test', updateDate='2026-01-01T00:00:00+00:00')
            return 200, 'application/json', json.dumps(dict(error=False, body=dict(works={WORK: work}))).encode()
        for wid in (NEXT_WORK, AFTER_WORK):
            if path.startswith(f'/ajax/illust/{wid}') or path.endswith(f'/{wid}_p0.png'):
                status, mime, body = super().response(method, urlunsplit(parts._replace(
                    path=path.replace(wid, WORK))), headers, data)
                if mime == 'application/json':
                    body = body.replace(WORK.encode(), wid.encode())
                return status, mime, body
        try:
            return super().response(method, url, headers, data)
        except pytest.fail.Exception:
            self.unexpected += ((method, path),)
            return 400, 'application/json', b'{"error":true,"body":null}'


async def enqueue(services, work_id=WORK):
    record = RemoteBookmark(work_id, 'illustration', 'show', 'Synthetic', AUTHOR, 'Test',
                            (), THUMBNAIL, '', 1, 0, 0)
    owner = 'a' * 32
    services.remember_managed_work_id(owner, record)
    return await asyncio.to_thread(services.enqueue_managed_download, record, f'test-download-{work_id}', owner=owner)


async def download(services):
    job = await enqueue(services)
    result = await asyncio.to_thread(terminal, services.static_jobs, job.job_id)
    assert result.state == 'done', result.error_code
    receipt = services.managed_downloads.root / result.result
    assert receipt.is_file()
    assert not tuple(receipt.parent.glob('page-*'))
    archive = services.managed_downloads.root.parent.parent / f'Test({AUTHOR}).zip'
    from zipfile import ZipFile
    with ZipFile(archive) as saved:
        assert saved.testzip() is None
        assert len(saved.namelist()) == 1 and saved.namelist()[0].startswith(f'Synthetic({WORK}).')
    assert [w.work_id for w in (await services.refresh_library_snapshot()).works] == [WORK]


@pytest.mark.parametrize('case', [
    'busy', 'busy-coordinator', 'keep', 'move', 'foreign', 'open-failure', 'move-failure', 'startup-failure', 'convert',
    'd3-batch', 'd3-stopped', 'd3-restart', 'd3-restart-batch', 'd3-restart-locked', 'd3-restart-unknown',
    'd3-restart-unknown-coordinator',
])
def test_live_folder(tmp_path, monkeypatch, case):
    register = bootstrap.register_pages
    _, recovered, _ = _stub_native(monkeypatch)
    monkeypatch.setattr(bootstrap, 'register_pages', register)
    monkeypatch.setattr(bootstrap, '_registered', False)
    monkeypatch.setattr(app.state, _APP_KEY, None, raising=False)
    monkeypatch.setattr(app, '_state', State.STOPPED)
    monkeypatch.setattr(core, 'loop', None)
    monkeypatch.setattr(ui.navigate, 'reload', lambda: pytest.fail('settings should stay open'))
    wire = TwoWorkWire()
    monkeypatch.setattr(owned_https.OwnedHTTPSConnection, 'connect', lambda conn: wire.connect(conn))
    cookie = _cookie(tmp_path)
    first, second = tmp_path / 'first', tmp_path / 'second'
    first.mkdir()
    second.mkdir()
    restart_job = {}
    coordinated = case.endswith('-coordinator')
    if coordinated:
        # Isolated launches normally omit the coordinator. Use only the
        # synthetic selection below, without installing a browser source.
        from pixivvault_nicegui.extension_cookie_store import ExtensionCookieStore

        def wire_store(binding, store):
            binding.cookie_store_factory = lambda: ExtensionCookieStore(
                tmp_path / 'generated-store', profile=store)

        monkeypatch.setattr(bootstrap, '_wire_cookie_store', wire_store)
        case = case.removesuffix('-coordinator')

    async def exercise():
        monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
        monkeypatch.setattr(app, '_state', State.STARTED)
        initial = getattr(app.state, _APP_KEY)
        binding = initial.native_profile
        activation = binding.save_profile_settings.__self__
        initial.preferences.set_setting('extension_bridge_enabled', '0')
        initial.preferences.set_setting('embed_auto_on_download', '0')
        client = page_client()

        def panel():
            return client.pixivvault_shell.profile_view

        async def check(parent):
            services = activation.current_services()
            assert not services.closing and services.tray.services is services
            assert client.pixivvault_shell.services is services
            assert binding.store.snapshot() == binding.launch_snapshot == panel().snapshot
            assert binding.launch_snapshot.save_parent == panel().draft_parent == parent
            assert not panel().pending_folder.visible
            if parent is None:
                assert services.managed_downloads is None and panel().active_folder.text == '未設定'
            else:
                root = parent / STORAGE_FOLDER / ROOT_NAMES['pixiv_download_root']
                assert panel().folder_value.text == str(parent)
                assert panel().active_folder.text == str(parent)
                assert services.managed_downloads.root == root
                assert binding.saved_folder_context()[0] == parent / STORAGE_FOLDER
            await binding.startup_auth_task
            assert binding.auth_status.status.ok
            return services

        async def change(parent, move=False):
            view = panel()
            view.pick_folder = lambda: parent
            if not move:
                await view.choose_folder()
                assert view.move_dialog is None or not view.move_dialog.value
                return binding.store.snapshot().save_parent == parent
            original = binding.store.snapshot()
            await view.choose_storage_move()
            assert view.move_dialog.value, view.status.text
            assert binding.store.snapshot() == original
            assert not (parent / STORAGE_FOLDER).exists(), 'opening preview must not copy or provision'
            assert not any(e.props.get('data-testid') == 'native-storage-move-mode'
                           for e in view.move_dialog.descendants())
            return await view.confirm_storage_move()

        try:
            with client:
                await activation.build_page()
                if restart_job:
                    assert initial.managed_downloads.root.is_relative_to(second)
                    if coordinated:
                        assert initial.live_client._expiry_coordinator is not None
                    if initial.media_startup is not None:
                        initial.media_startup.start(initial)
                        await initial.media_startup.drain(include_background=True)
                    await asyncio.wait_for(activation._folder_switch_task, timeout=40)
                    assert binding.store.snapshot().save_parent == second
                    if case == 'd3-restart-locked':
                        assert binding.store.snapshot().save_drain is None
                        assert binding.store.isolated_save_drains()[0].parent == first
                        assert not initial.library_snapshot().works
                        new_job = await enqueue(initial, AFTER_WORK)
                        assert (await asyncio.to_thread(terminal, initial.static_jobs, new_job.job_id)).state == 'done'
                    elif case == 'd3-restart-unknown':
                        assert binding.store.snapshot().save_drain is None
                        assert binding.store.isolated_save_drains()[0].parent == first
                        assert binding._pending_profile_notice[1] == 'warning'
                        assert {row.work_id for row in initial.library_snapshot().works} == {WORK}
                        new_job = await enqueue(initial, AFTER_WORK)
                        assert (await asyncio.to_thread(terminal, initial.static_jobs, new_job.job_id)).state == 'done'
                        assert f'/ajax/illust/{NEXT_WORK}' not in wire.paths
                    else:
                        assert binding.store.snapshot().save_drain is None
                        expected = {WORK, NEXT_WORK} if case == 'd3-restart-batch' else {WORK}
                        assert {row.work_id for row in initial.library_snapshot().works} == expected
                    assert initial.static_jobs.retained_job(restart_job['id']) is None
                    return
                client.pixivvault_shell.open_preferences()
                panel().pick_folder = lambda: first
                await panel().choose_folder()
                if case == 'convert':
                    from test_author_storage_20261219 import open_writer, Job, Context
                    prior = open_writer(first, native=False)
                    image = (prior.root / prior.run(Job(), Context())).parent / 'page-1.png'
                    original_bytes = image.read_bytes()
                    prior.close()
                panel().pick_file = lambda: cookie
                await panel().choose_cookie()
                old = await check(first)
                if coordinated:
                    coordinator = old.live_client._expiry_coordinator
                    assert coordinator is not None
                    generation = coordinator.published_generation()
                if case.startswith('d3-restart'):
                    if case == 'd3-restart-unknown':
                        entered, release = Event(), Event()

                        def held_runner(job, context):
                            if job.target_id == NEXT_WORK:
                                entered.set()
                                assert release.wait(25)
                                context.checkpoint()
                            return original_runner(job, context)

                        original_runner = old.static_jobs._runner
                        monkeypatch.setattr(old.static_jobs, '_runner', held_runner)
                        interrupted = await enqueue(old, NEXT_WORK)
                        assert await asyncio.to_thread(entered.wait, 5)

                    def blocked_before_dispatch(_job):
                        raise JobAdmissionDeferred()
                    monkeypatch.setattr(old.static_jobs, '_dispatch_admission', blocked_before_dispatch)
                    accepted = await enqueue(old, NEXT_WORK if case == 'd3-restart-batch' else WORK)
                    assert old.static_jobs.retained_job(accepted.job_id).state == 'queued'
                    if case == 'd3-restart-batch':
                        wire.batch_author = True
                        entered, release = Event(), Event()
                        engine = old.enable_batch_runs()

                        def held_preflight():
                            entered.set()
                            assert release.wait(20)

                        account = await asyncio.to_thread(old.live_client.verify_identity)
                        engine.start((AUTHOR,), target_type='illust', preflight=held_preflight,
                                     account_id=account)
                        assert await asyncio.to_thread(entered.wait, 5)
                    assert await change(second), panel().status.text
                    assert old.static_jobs.retained_job(accepted.job_id).state == 'queued'
                    restart_job['id'] = accepted.job_id
                    shutdown = asyncio.create_task(activation.shutdown())
                    if case == 'd3-restart-batch':
                        try:
                            async with asyncio.timeout(10):
                                while not engine._stop:
                                    await asyncio.sleep(.02)
                        finally:
                            release.set()
                    if case == 'd3-restart-unknown':
                        try:
                            async with asyncio.timeout(10):
                                while not old.static_jobs._closing:
                                    await asyncio.sleep(.02)
                        finally:
                            release.set()
                    await shutdown
                    if case == 'd3-restart-unknown':
                        assert old.static_jobs.retained_job(interrupted.job_id).error_code == 'interrupted'
                    return
                if case == 'd3-stopped':
                    from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped

                    before = binding.store.snapshot()

                    def stopped():
                        raise ManagedNetworkStopped(429)

                    with monkeypatch.context() as override:
                        override.setattr(binding.managed_network_stop_scope, 'require_allowed', stopped)
                        assert not await change(second)
                    assert '取得停止中' in panel().status.text
                    assert binding.store.snapshot() == before and activation.current_services() is old
                    assert not (second / STORAGE_FOLDER).exists()
                    return
                if case == 'd3-batch':
                    from pixivvault_nicegui.native_save_drain import SaveDrain, SaveDrainError, SaveRootLease
                    entered, release, job_entered = Event(), Event(), Event()
                    wire.batch_author = True
                    engine = old.enable_batch_runs()
                    author_errors = []
                    failed = engine._author_failed

                    def report_error(handle, index, total, author, error):
                        import traceback
                        author_errors.append((type(error).__name__,
                                              tuple(frame.name for frame in traceback.extract_tb(error.__traceback__)[-4:])))
                        return failed(handle, index, total, author, error)

                    monkeypatch.setattr(engine, '_author_failed', report_error)
                    original_runner = old.static_jobs._runner

                    def held_job(job, context):
                        if job.target_id == NEXT_WORK:
                            job_entered.set()
                            assert release.wait(25)
                        return original_runner(job, context)

                    monkeypatch.setattr(old.static_jobs, '_runner', held_job)
                    accepted = await enqueue(old, NEXT_WORK)
                    assert await asyncio.to_thread(job_entered.wait, 5)

                    def hold_batch():
                        entered.set()
                        assert release.wait(25)
                        return False

                    handle = engine.start((AUTHOR,), target_type='illust', preflight=hold_batch)
                    try:
                        assert await asyncio.to_thread(entered.wait, 5)
                        assert engine.active

                        def destination_unavailable(*_args):
                            raise OSError('synthetic destination unavailable')

                        unchanged = binding.store.snapshot()
                        with monkeypatch.context() as override:
                            override.setattr(activation, '_prepare_save_generation', destination_unavailable)
                            assert not await change(second)
                        assert binding.store.snapshot() == unchanged and activation.current_services() is old
                        assert old.static_jobs.retained_job(accepted.job_id).state == 'running' and engine.active

                        switched = await change(second)
                        if not switched:
                            assert binding.store.snapshot().save_parent == first
                            assert activation.current_services() is old
                        assert switched, panel().status.text
                        new = activation.current_services()
                        assert new.managed_downloads.root.is_relative_to(second)
                        witness = SaveDrain.decode(binding.store.snapshot().save_drain, binding.store.snapshot())
                        assert witness.batch == handle.run_id
                        assert ('image', accepted.job_id, accepted.attempt) in witness.jobs
                        assert panel().active_folder.text == str(second)
                        new_job = await enqueue(new, AFTER_WORK)
                        await binding.startup_auth_task
                        assert binding.auth_status.status.ok
                        assert new.enable_batch_runs().ledger.root != engine.ledger.root
                        assert not await change(first)
                        assert binding.store.snapshot().save_parent == second
                        assert old.static_jobs.retained_job(accepted.job_id).state == 'running'
                        with pytest.raises(SaveDrainError):
                            SaveRootLease(first / '.', binding.managed_network_stop_scope)
                        with pytest.raises(JobServiceError):
                            await enqueue(old, AFTER_WORK)
                        saved_new = await asyncio.to_thread(terminal, new.static_jobs, new_job.job_id)
                        assert saved_new.state == 'done', saved_new.error_code
                        assert (new.managed_downloads.root / saved_new.result).is_file()
                        assert old.static_jobs.retained_job(accepted.job_id).state == 'running'
                    finally:
                        release.set()
                        await asyncio.to_thread(engine.join, 25)
                    await asyncio.wait_for(activation._folder_switch_task, timeout=25)
                    assert not wire.unexpected and not author_errors, (wire.unexpected, author_errors)
                    assert old.closed and binding.store.snapshot().save_drain is None
                    assert old.static_jobs.retained_job(accepted.job_id).state == 'done'
                    assert {work.work_id for work in new.library_snapshot().works} == {WORK, NEXT_WORK, AFTER_WORK}
                    a_files = tuple((first / STORAGE_FOLDER / ROOT_NAMES['pixiv_download_root']).glob('generations/work-*'))
                    b_files = tuple(new.managed_downloads.root.glob('generations/work-*'))
                    assert {path.name.split('-')[1] for path in a_files} == {WORK, NEXT_WORK}
                    assert {path.name.split('-')[1] for path in b_files} == {AFTER_WORK}
                    return
                if case == 'convert':
                    assert [row.work_id for row in old.library_snapshot().works] == ['123']
                    assert not list(first.glob('*.zip'))
                    client.pixivvault_shell.open_preferences()
                    button = next(e for e in client.elements.values()
                                  if e.props.get('data-testid') == 'native-convert-zip')
                    callback = next(e.handler for e in button._event_listeners.values() if e.type == 'click')
                    status = next(e for e in client.elements.values()
                                  if e.props.get('data-testid') == 'native-convert-zip-status')

                    async def convert(expected):
                        callback(None)
                        async with asyncio.timeout(20):
                            await asyncio.sleep(.05)
                            while not button.enabled:
                                await asyncio.sleep(.05)
                        assert f'ZIP変換済み {expected} 作者' in status.text, status.text
                    await convert(1)
                    archive = first / 'tester(456).zip'
                    assert archive.is_file()
                    before = archive.read_bytes()
                    await convert(0)
                    assert archive.read_bytes() == before and image.read_bytes() == original_bytes
                    assert [row.work_id for row in old.library_snapshot().works] == ['123']
                    assert any(choice.path == first for choice in old.saved_folder_choices())
                    return
                if case == 'busy':
                    admit, entered, release = Event(), Event(), Event()
                    jobs = old.static_jobs
                    dispatch, run = jobs._dispatch_admission, jobs._runner

                    def defer(job):
                        if not admit.is_set():
                            raise JobAdmissionDeferred()
                        return dispatch(job)

                    def wait(job, context):
                        entered.set()
                        assert release.wait(15)
                        return run(job, context)

                    monkeypatch.setattr(jobs, '_dispatch_admission', defer)
                    monkeypatch.setattr(jobs, '_runner', wait)
                    before = binding.store.snapshot()
                    try:
                        job = await enqueue(old)
                        assert jobs.snapshot()[0].state == 'queued'
                        assert await asyncio.wait_for(change(second), timeout=10)
                        await check(second)
                        if coordinated:
                            assert not coordinator.matches_generation(generation)
                            assert coordinator.published_generation()[0] == binding.store.snapshot()
                        assert binding.store.snapshot().previous_save_parents == (first,)
                        assert jobs.snapshot()[0].state == 'queued'
                        assert binding.store.snapshot().revision == before.revision + 1
                        with pytest.raises(JobServiceError):
                            await enqueue(old, work_id=NEXT_WORK)
                        admit.set()
                        assert await asyncio.to_thread(entered.wait, 5)
                        assert jobs.snapshot()[0].state == 'running'
                    finally:
                        admit.set()
                        release.set()
                    await asyncio.wait_for(activation._folder_switch_task, timeout=15)
                    result = next(row for row in jobs.snapshot() if row.job_id == job.job_id)
                    archive = first / f'Test({AUTHOR}).zip'
                    assert result.state == 'done' and archive.is_file()
                    new = await check(second)
                    if coordinated:
                        assert new.live_client._expiry_coordinator is coordinator
                        assert coordinator.published_generation()[0] == binding.store.snapshot()
                    assert new.managed_downloads.root.is_relative_to(second)
                    assert not (second / archive.name).exists()
                    assert binding.launch_snapshot.previous_save_parents == (first,)
                    assert binding.launch_snapshot.previous_save_writer is None
                    assert [row.work_id for row in (await new.refresh_library_snapshot()).works] == [WORK]
                    prior = sha256(archive.read_bytes()).hexdigest()
                    next_job = await enqueue(new, work_id=NEXT_WORK)
                    next_result = await asyncio.to_thread(terminal, new.static_jobs, next_job.job_id)
                    assert next_result.state == 'done', next_result.error_code
                    assert (new.managed_downloads.root / next_result.result).is_file()
                    new_archive = second / archive.name
                    from zipfile import ZipFile
                    with ZipFile(new_archive) as copied:
                        assert copied.testzip() is None
                        assert any(NEXT_WORK in name for name in copied.namelist())
                        assert not any(WORK in name for name in copied.namelist())
                    assert sha256(archive.read_bytes()).hexdigest() == prior
                    return

                if case == 'foreign':
                    scope, _ = _profile(tmp_path, 'other', cookie, second, prepare=True)
                    bind_new_native_storage(scope, second)
                    assert not await change(second)
                    assert '所有' in panel().status.text
                    assert await check(first) is old
                    await download(old)
                    return

                if case.endswith('failure'):
                    replace = activation._replace

                    partial = []

                    def fail():
                        raise OSError('synthetic failure after close')

                    def refuse(snapshot, *args):
                        if snapshot.save_parent != second:
                            return replace(snapshot, *args)
                        if case != 'startup-failure':
                            fail()
                        candidate, starts = replace(snapshot, *args)
                        partial.append(candidate)
                        return candidate, [*starts, fail]

                    monkeypatch.setattr(activation, '_replace', refuse)
                    assert not await change(second, move=case == 'move-failure')
                    assert old.closed and '元の設定' in panel().status.text
                    if case == 'startup-failure':
                        assert len(partial) == 1 and partial[0].closed
                    await download(await check(first))
                    return

                await download(old)
                assert await change(second, move=case == 'move'), panel().status.text
                new = await check(second)
                assert old.closed and new._request_retry is old._request_retry
                assert [w.work_id for w in (await new.refresh_library_snapshot()).works] == [WORK]
                assert (first / f'Test({AUTHOR}).zip').is_file()
                if case == 'keep':
                    assert not (second / f'Test({AUTHOR}).zip').exists()
                    assert binding.launch_snapshot.previous_save_parents == (first,)
                else:
                    assert (second / f'Test({AUTHOR}).zip').is_file()
                    assert binding.launch_snapshot.previous_save_parents == (first,)
                assert await change(first)
                restored = await check(first)
                assert [w.work_id for w in restored.library_snapshot().works] == [WORK]
                await panel().clear_folder()
                await check(None)
        finally:
            client.delete()

    monkeypatch.setattr(ui, 'run', lambda **_: asyncio.run(exercise()))
    with isolated_test_workspace(workspace(tmp_path)):
        assert bootstrap.main(native_entry_arguments(['--native', '--profile-root', str(tmp_path / 'profile')])) == 0
        if restart_job:
            monkeypatch.setattr(bootstrap, '_registered', False)
            setattr(app.state, _APP_KEY, None)
            monkeypatch.setattr(app, '_state', State.STOPPED)
            monkeypatch.setattr(core, 'loop', None)
            lease = None
            try:
                if case == 'd3-restart-locked':
                    from pixivvault_nicegui.managed_network_stop_profile_scope import ManagedProfileNetworkStopScope
                    from pixivvault_nicegui.native_save_drain import SaveRootLease
                    lease = SaveRootLease(first, ManagedProfileNetworkStopScope(tmp_path / 'profile'), existing=True)
                assert bootstrap.main(native_entry_arguments(['--native', '--profile-root', str(tmp_path / 'profile')])) == 0
            finally:
                if lease is not None:
                    lease.close()
    assert not recovered and getattr(app.state, _APP_KEY).closed
