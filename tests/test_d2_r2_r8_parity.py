import asyncio
from types import SimpleNamespace

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.ui.job_views import QueueView
from pixivvault_nicegui.ui.shell import DemoShell
from test_legacy_failed_retry_parity import isolated_service


def test_queue_filters_have_separate_count_badges_and_keep_selection():
    service = SimpleNamespace(snapshot=lambda: (), faulted=False)
    client = Client(ui.page('/_d2_r2_chips'))
    try:
        with client:
            view = QueueView(SimpleNamespace(jobs=service, artworks=()))
            try:
                button = view.chips['queued']
                assert 'pv-failure-chip' in button.classes
                assert view.chip_counts['queued'].text == '0'
                assert 'pv-failure-chip-count' in view.chip_counts['queued'].classes
                view.set_filter('queued')
                assert button.props['aria-pressed'] == 'true'
            finally:
                view.close()
    finally:
        client.delete()
    assert core.script_mode is False


@pytest.mark.asyncio
async def test_empty_legacy_section_remains_visible_after_refresh_and_tab_return(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services, _, _, _ = isolated_service(tmp_path, [])
    client = Client(ui.page('/d2-r8-empty'))
    shell = None
    try:
        with client:
            shell = DemoShell(services)
            shell.show('failed')
            legacy = shell.failed_records
            async with asyncio.timeout(10):
                while not legacy._loaded:
                    await asyncio.sleep(0.01)
            assert legacy.root.visible
            assert '失敗はありません' in legacy.empty.text
            assert '失敗した取得は0件です' in legacy.empty.text
            assert any(getattr(e, 'text', '') == 'ダウンロード失敗キュー・保存品質異常リスト'
                       for e in legacy.root.descendants())
            shell.show('queue')
            shell.show('failed')
            assert legacy.root.visible
    finally:
        if shell is not None:
            with client:
                shell.close()
        client.delete()
        await asyncio.to_thread(services.close)
