import asyncio

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.ui.shell import DemoShell
from test_legacy_failed_retry_parity import isolated_service


@pytest.mark.asyncio
async def test_both_empty_failure_sources_have_one_message_and_no_pager(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services, _, _, _ = isolated_service(tmp_path, [])
    client = Client(ui.page('/formal3-f06-empty'))
    shell = None
    try:
        with client:
            shell = DemoShell(services)
            shell.show('failed')
            legacy = shell.failed_records
            for _ in range(200):
                if not legacy.state.loading:
                    break
                await asyncio.sleep(0.01)
            managed = shell.job_views['failed']
            assert legacy.empty.visible
            assert legacy.empty.text == '失敗した取得はありません'
            assert not legacy.pages.row.visible
            assert not managed.root.visible
            assert not managed.pager.visible
    finally:
        if shell:
            with client:
                shell.close()
        client.delete()
        await asyncio.to_thread(services.close)
