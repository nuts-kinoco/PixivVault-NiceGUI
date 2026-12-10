import asyncio

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.ui.shell import DemoShell
from test_legacy_failed_retry_parity import isolated_service
from test_r9_novel_preferences_retry import terminal


@pytest.mark.asyncio
async def test_managed_failure_category_and_reason(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services, wire, _, _ = isolated_service(tmp_path, [])
    client = Client(ui.page('/uc26-managed-category'))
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
            assert '404' in view.rows[job.job_id]['result'].text
            assert view.failure_category_counts['not_found'].text == '1'
            view.select_failure_category('communication')
            assert not view.rows
            view.select_failure_category('not_found')
            assert job.job_id in view.rows
    finally:
        if shell is not None:
            with client:
                shell.close()
        client.delete()
        await asyncio.to_thread(services.close)
