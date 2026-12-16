"""Managed HTTP 404 display alongside the legacy failure list."""

import asyncio

from nicegui import Client, core, ui
import pytest

from pixivvault_nicegui.ui.shell import DemoShell
from test_legacy_failed_retry_parity import isolated_service
from test_r9_novel_preferences_retry import terminal


@pytest.mark.asyncio
async def test_managed_404_reported_without_a_global_empty_message(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "loop", asyncio.get_running_loop())
    services, wire, db, _ = isolated_service(tmp_path, [])
    original = db.read_bytes()
    client = Client(ui.page("/managed-404-and-legacy-count"))
    shell = None
    try:
        with client:
            shell = DemoShell(services)
            shell.show("failed")
            legacy = shell.failed_records
            async with asyncio.timeout(10):
                while legacy.state.loading:
                    await asyncio.sleep(0.01)
            wire.missing.add("/img-original/img/2026/10/01/12/00/00/202_p0.png")
            job = await services.save_explicit_work("202")
            failed = await terminal(services, job.job_id)
            managed = shell.job_views["failed"]
            managed.refresh()
            assert failed.error_code == "http_not_found"
            assert "404" in managed.rows[job.job_id]["result"].text
            assert "管理取得の失敗 1 件" in legacy.counter.text
            assert "旧" in legacy.empty.text and "失敗はありません" != legacy.empty.text
            assert not legacy.retry_all.enabled

            wire.missing.clear()
            assert await managed.command(job.job_id, "retry", control_revision=failed.control_revision)
            assert (await terminal(services, job.job_id)).state == "done"
            managed.refresh()
            assert "管理取得の失敗 0 件" in legacy.counter.text
            assert not managed.root.visible and not managed.pager.visible
            assert legacy.root.visible and legacy.empty.visible and not legacy.pages.row.visible
            assert legacy.empty.text == '失敗した取得はありません'
            assert db.read_bytes() == original
    finally:
        if shell is not None:
            with client:
                shell.close()
        client.delete()
        await asyncio.to_thread(services.close)
