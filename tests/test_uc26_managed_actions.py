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
            wire.missing.clear()
            assert await view.apply_failure_action('retry', ((job.job_id, failed.control_revision),))
            assert (await terminal(services, job.job_id)).state == 'done'
            wire.missing.add('/img-original/img/2026/10/01/12/00/00/203_p0.png')
            job2 = await services.save_explicit_work('203')
            failed2 = await terminal(services, job2.job_id)
            assert failed2.state == 'error'
            view.refresh()
            task = asyncio.create_task(view.confirm_clear_failures())
            await asyncio.sleep(0)
            assert dialogs and not task.done()
            dialogs[-1].submit(True)
            await task
            assert all(item.job_id != job2.job_id for item in services.jobs.snapshot())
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
