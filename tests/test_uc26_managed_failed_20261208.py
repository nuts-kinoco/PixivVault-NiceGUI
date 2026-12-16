import asyncio

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.ui.shell import DemoShell
from test_legacy_failed_retry_parity import isolated_service


@pytest.mark.asyncio
async def test_managed_only_failed_tab_exposes_failure_tools(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services, _, _, _ = isolated_service(tmp_path, [])
    services.failed_queue_readonly_db = None
    client = Client(ui.page('/uc26-managed-only'))
    shell = None
    try:
        with client:
            shell = DemoShell(services)
            shell.show('failed')
            assert shell.failed_records is None
            assert shell.job_views['failed'].root.visible
            managed = shell.job_views['failed']
            assert managed.failure_categories
            assert managed.failure_retry_all is not None
            assert managed.failure_export is not None
            assert managed.failure_clear is not None
    finally:
        if shell is not None:
            with client:
                shell.close()
        client.delete()
        await asyncio.to_thread(services.close)
