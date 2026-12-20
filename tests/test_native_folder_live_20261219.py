"""Drive the real native settings shell, replacing the window and HTTP wire only."""
import asyncio
from dataclasses import replace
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


class TwoWorkWire(DownloadWire):
    """Extend the existing offline HTTP fixture with an independent next work."""
    def response(self, method, url, headers, data):
        parts = urlsplit(url)
        path = parts.path
        if path.startswith(f'/ajax/illust/{NEXT_WORK}') or path.endswith(f'/{NEXT_WORK}_p0.png'):
            status, mime, body = super().response(method, urlunsplit(parts._replace(
                path=path.replace(NEXT_WORK, WORK))), headers, data)
            if mime == 'application/json':
                body = body.replace(WORK.encode(), NEXT_WORK.encode())
            return status, mime, body
        return super().response(method, url, headers, data)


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
    'busy', 'keep', 'move', 'foreign', 'open-failure', 'move-failure', 'startup-failure', 'convert',
    'forward', 'forward-stop', 'forward-auth',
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
                        with monkeypatch.context() as override:
                            def unsupported(_):
                                raise ValueError('incompatible old request')
                            override.setattr(old, 'capture_native_folder_queue', unsupported)
                            assert not await change(second)
                        assert '待機中' in panel().status.text and '完了' in panel().status.text
                        assert binding.store.snapshot() == before and await check(first) is old
                        admit.set()
                        assert await asyncio.to_thread(entered.wait, 5)
                        assert jobs.snapshot()[0].state == 'running'
                        view = panel()
                        assert await asyncio.wait_for(change(second), timeout=5)
                        assert '保存中の作品は元の場所' in view.status.text
                        assert view.active_folder.text == str(second) and view.pending_folder.visible
                        assert binding.launch_snapshot == before
                        assert binding.store.snapshot().save_parent == second
                        assert binding.store.snapshot().previous_save_parents == (first,)
                        pending = binding.store.snapshot().previous_save_writer
                        assert (pending.parent, pending.job_id, pending.attempt, pending.state) == (
                            first, job.job_id, job.attempt, 'draining')
                        assert not (second / STORAGE_FOLDER).exists()
                        assert jobs.snapshot()[0].state == 'running' and jobs._native_exit_freeze
                        with pytest.raises(JobServiceError):
                            await enqueue(old, work_id=NEXT_WORK)
                    finally:
                        admit.set()
                        release.set()
                    await asyncio.wait_for(activation._folder_switch_task, timeout=15)
                    result = next(row for row in jobs.snapshot() if row.job_id == job.job_id)
                    archive = first / f'Test({AUTHOR}).zip'
                    assert result.state == 'done' and archive.is_file()
                    new = await check(second)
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

                if case.startswith('forward'):
                    entered, release = Event(), Event()
                    jobs = old.static_jobs
                    run = jobs._runner
                    def do_old(job, context):
                        entered.set()
                        assert release.wait(15)
                        return run(job, context)
                    monkeypatch.setattr(jobs, '_runner', do_old)
                    if case == 'forward-stop':
                        transfer = activation._publish_folder_queue
                        async def stop_then_transfer(*args):
                            # This is the isolated product STOP scope from
                            # this test's S: Known Folder, not a mock bool.
                            await asyncio.to_thread(binding.shared_network_stop_scope.gate.trip, 429)
                            return await transfer(*args)
                        monkeypatch.setattr(activation, '_publish_folder_queue', stop_then_transfer)
                    if case == 'forward-auth':
                        restart = activation._restart_auth_after_reopen
                        def changed_login(**kwargs):
                            restart(**kwargs)
                            check_task = binding.startup_auth_task
                            async def mismatch():
                                await asyncio.shield(check_task)
                                binding.auth_status.publish(replace(binding.auth_status.status, user_id='999'))
                            binding.startup_auth_task = asyncio.create_task(mismatch())
                        monkeypatch.setattr(activation, '_restart_auth_after_reopen', changed_login)
                    try:
                        first_job = await enqueue(old)
                        assert await asyncio.to_thread(entered.wait, 5)
                        ready_job = await enqueue(old, work_id=NEXT_WORK)
                        assert ready_job.state == 'queued'
                        assert await asyncio.wait_for(change(second), timeout=5)
                        frozen = next(row for row in jobs.snapshot() if row.job_id == ready_job.job_id)
                        assert frozen.state == 'stopped' and frozen.error_code == 'folder_forwarded'
                        assert binding.launch_snapshot.save_parent == first
                        assert binding.store.snapshot().save_parent == second
                        assert binding.store.snapshot().queued_save_handoff is not None
                    finally:
                        release.set()
                    await asyncio.wait_for(activation._folder_switch_task, timeout=35)
                    final_old = next(row for row in jobs.snapshot() if row.job_id == first_job.job_id)
                    assert final_old.state == 'done'
                    assert binding.launch_snapshot.save_parent == second
                    new = activation.current_services()
                    if case != 'forward':
                        assert not any(row.target_id == NEXT_WORK for row in new.static_jobs.snapshot())
                        assert NEXT_WORK in new._native_handoff_targets
                        assert binding.store.snapshot().queued_save_handoff is not None
                        assert not (second / f'Test({AUTHOR}).zip').exists()
                        if case == 'forward-stop':
                            assert binding.shared_network_stop_scope.gate.snapshot().status_code == 429
                        else:
                            assert binding.auth_status.status.user_id == '999'
                        return
                    copied = await asyncio.to_thread(terminal, new.static_jobs, ready_job.job_id)
                    assert (copied.job_id, copied.state) == (ready_job.job_id, 'done'), copied
                    assert new.static_jobs.operation_ids(copied.job_id) == (f'test-download-{NEXT_WORK}',)
                    assert binding.store.snapshot().queued_save_handoff is None
                    from zipfile import ZipFile
                    for parent, expected in ((first, WORK), (second, NEXT_WORK)):
                        with ZipFile(parent / f'Test({AUTHOR}).zip') as data:
                            assert data.testzip() is None
                            assert len(data.namelist()) == 1 and f'({expected}).' in data.namelist()[0]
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
    assert not recovered and getattr(app.state, _APP_KEY).closed
