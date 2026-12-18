import asyncio

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.ui.shell import DemoShell
from pixivvault_nicegui.ui import job_views
from test_legacy_failed_retry_parity import isolated_service
from test_r9_novel_preferences_retry import terminal


@pytest.mark.asyncio
async def test_managed_filtered_export_retry_and_confirmed_clear(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services, wire, _, _ = isolated_service(tmp_path, [])
    client = Client(ui.page('/uc26-managed-actions'))
    dialogs = []
    original_dialog = job_views.managed_dialog
    def capture_dialog(**kwargs):
        dialog = original_dialog(**kwargs)
        dialogs.append(dialog)
        return dialog
    monkeypatch.setattr(job_views, 'managed_dialog', capture_dialog)
    shell = None
    try:
        with client:
            shell = DemoShell(services)
            shell.show('failed')
            wire.missing.add('/img-original/img/2026/10/01/12/00/00/202_p0.png')
            job = await services.save_explicit_work('202')
            failed = await terminal(services, job.job_id)
            view = shell.job_views['failed']
            view.refresh()
            assert '404' in view.failure_csv().decode('utf-8-sig')
            view.select_failure_category('communication')
            assert '202' not in view.failure_csv().decode('utf-8-sig')
            view.select_failure_category('not_found')
            wire.missing.add('/img-original/img/2026/10/01/12/00/00/203_p0.png')
            job2 = await services.save_explicit_work('203')
            failed2 = await terminal(services, job2.job_id)
            assert failed2.state == 'error'
            view.search('202')
            wire.missing.clear()
            downloads = []
            monkeypatch.setattr(ui.download, 'content', lambda data, name, mime: downloads.append((data, name, mime)))
            view.export_failures()
            assert len(downloads) == 1 and b'202' in downloads[0][0]
            await view.retry_failures()
            assert (await terminal(services, job.job_id)).state == 'done'
            assert next(item for item in services.jobs.snapshot() if item.job_id == job2.job_id).state == 'error'
            view.search('')
            view.refresh()
            task = asyncio.create_task(view.confirm_clear_failures())
            await asyncio.sleep(0)
            assert dialogs and not task.done()
            dialogs[-1].submit(True)
            await task
            assert all(item.job_id != job2.job_id for item in services.jobs.snapshot())
            assert any(item.job_id == job.job_id and item.state == 'done' for item in services.jobs.snapshot())
    finally:
        if shell is not None:
            with client:
                shell.close()
        client.delete()
        await asyncio.to_thread(services.close)


@pytest.mark.asyncio
async def test_clear_confirmation_and_stopped_gate(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services, wire, _, gate = isolated_service(tmp_path, [])
    client = Client(ui.page('/uc26-confirm-gate'))
    dialogs = []
    original_dialog = job_views.managed_dialog
    def capture_dialog(**kwargs):
        dialog = original_dialog(**kwargs)
        dialogs.append(dialog)
        return dialog
    monkeypatch.setattr(job_views, 'managed_dialog', capture_dialog)
    shell = None
    try:
        with client:
            shell = DemoShell(services)
            shell.show('failed')
            wire.missing.add('/img-original/img/2026/10/01/12/00/00/202_p0.png')
            job = await services.save_explicit_work('202')
            await terminal(services, job.job_id)
            view = shell.job_views['failed']
            view.refresh()
            task = asyncio.create_task(view.confirm_clear_failures())
            await asyncio.sleep(0)
            assert dialogs and not task.done()
            dialogs[-1].submit(False)
            await task
            assert any(item.job_id == job.job_id for item in services.jobs.snapshot())
            gate.trip(429)
            count = len(wire.calls)
            await view.retry_failures()
            async with asyncio.timeout(10):
                while next(item for item in services.jobs.snapshot() if item.job_id == job.job_id).state != 'paused':
                    await asyncio.sleep(0.01)
            assert len(wire.calls) == count
    finally:
        if shell is not None:
            with client:
                shell.close()
        client.delete()
        await asyncio.to_thread(services.close)

@pytest.mark.asyncio
async def test_failed_tab_without_legacy_database_shows_only_managed_view(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services, _, _, _ = isolated_service(tmp_path, [])
    monkeypatch.setattr(type(services), 'failed_records_available', property(lambda self: False))
    client = Client(ui.page('/uc26-managed-only'))
    shell = None
    try:
        with client:
            shell = DemoShell(services)
            shell.show('failed')
            assert shell.failed_records is None
            assert shell.job_views['failed'].alongside_legacy is False
    finally:
        if shell is not None:
            with client:
                shell.close()
        client.delete()
        await asyncio.to_thread(services.close)

@pytest.mark.asyncio
async def test_failure_bulk_reports_storage_error(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services, _, _, _ = isolated_service(tmp_path, [])
    client = Client(ui.page('/uc26-bulk-storage'))
    shell = None
    try:
        with client:
            shell = DemoShell(services)
            shell.show('failed')
            view = shell.job_views['failed']
            def fail(*args, **kwargs):
                raise RuntimeError('storage')
            monkeypatch.setattr(services.jobs, 'control', fail)
            assert not await view.apply_failure_action('retry', (('id', 1),))
            assert '\u5931\u65571\u4ef6' in view.notice.text
            assert any('\u5931\u6557' in str(entry) for entry in services.shared_log.snapshot())
    finally:
        if shell is not None:
            with client: shell.close()
        client.delete()
        await asyncio.to_thread(services.close)

@pytest.mark.asyncio
async def test_failure_bulk_cancel_stops_before_next_job(tmp_path, monkeypatch):
    import threading
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services, _, _, _ = isolated_service(tmp_path, [])
    client = Client(ui.page('/uc26-bulk-cancel'))
    entered, release = threading.Event(), threading.Event()
    calls = []
    shell = None
    try:
        with client:
            shell = DemoShell(services)
            shell.show('failed')
            view = shell.job_views['failed']
            def control(job_id, *args, **kwargs):
                calls.append(job_id)
                entered.set()
                release.wait(5)
                return True
            monkeypatch.setattr(services.jobs, 'control', control)
            task = asyncio.create_task(view.apply_failure_action('delete', (('first', 1), ('second', 1))))
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            await asyncio.sleep(0)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert calls == ['first']
    finally:
        release.set()
        if shell is not None:
            with client: shell.close()
        client.delete()
        await asyncio.to_thread(services.close)

@pytest.mark.asyncio
async def test_stale_failure_event_is_ignored(tmp_path, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services, _, _, _ = isolated_service(tmp_path, [])
    client = Client(ui.page('/uc26-stale'))
    shell = None
    try:
        with client:
            shell = DemoShell(services)
            shell.show('failed')
            view = shell.job_views['failed']
            event = SimpleNamespace(args={'epoch': str(view.epoch), 'viewGeneration': str(view.view_generation)})
            view.search('new')
            calls = []
            await view._failure_event(event, lambda: calls.append(True))
            assert calls == []
    finally:
        if shell is not None:
            with client: shell.close()
        client.delete()
        await asyncio.to_thread(services.close)

@pytest.mark.asyncio
async def test_empty_connected_legacy_db_does_not_duplicate_managed_tools(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services, _, _, _ = isolated_service(tmp_path, [])
    client = Client(ui.page('/uc26-empty-legacy'))
    shell = None
    try:
        with client:
            shell = DemoShell(services)
            shell.show('failed')
            legacy = shell.failed_records
            assert legacy is not None
            async with asyncio.timeout(10):
                while not legacy._loaded:
                    await asyncio.sleep(0.01)
            assert not legacy.state.records
            assert legacy.root.visible
            assert legacy.empty.visible and legacy.empty.text == '失敗した取得はありません'
            managed = shell.job_views['failed']
            assert not managed.root.visible and not managed.pager.visible and not legacy.pages.row.visible
    finally:
        if shell is not None:
            with client: shell.close()
        client.delete()
        await asyncio.to_thread(services.close)


@pytest.mark.asyncio
async def test_nonempty_connected_legacy_db_remains_visible(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services, _, _, _ = isolated_service(tmp_path, [('202', '91', 'illust', 'work')])
    client = Client(ui.page('/uc26-nonempty-legacy'))
    shell = None
    try:
        with client:
            shell = DemoShell(services)
            shell.show('failed')
            legacy = shell.failed_records
            async with asyncio.timeout(10):
                while not legacy._loaded:
                    await asyncio.sleep(0.01)
            assert len(legacy.state.records) == 1
            assert legacy.root.visible
            assert shell.job_views['failed'].alongside_legacy
    finally:
        if shell is not None:
            with client: shell.close()
        client.delete()
        await asyncio.to_thread(services.close)


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['retry', 'delete'])
async def test_partial_storage_failure_is_counted_and_logged(tmp_path, monkeypatch, action):
    from pixivvault_nicegui.job_service import JobStorageError
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services, _, _, _ = isolated_service(tmp_path, [])
    client = Client(ui.page('/uc26-partial-' + action))
    shell = None
    try:
        with client:
            shell = DemoShell(services)
            shell.show('failed')
            view = shell.job_views['failed']
            def control(job_id, *args, **kwargs):
                if job_id == 'broken':
                    raise JobStorageError('storage')
                return True
            monkeypatch.setattr(services.jobs, 'control', control)
            assert not await view.apply_failure_action(action, (('ok', 1), ('broken', 1)))
            assert '\u53d7\u74061\u4ef6' in view.notice.text
            assert '\u5931\u65571\u4ef6' in view.notice.text
            assert any('\u5931\u6557' in str(entry) for entry in services.shared_log.snapshot())
    finally:
        if shell is not None:
            with client: shell.close()
        client.delete()
        await asyncio.to_thread(services.close)
