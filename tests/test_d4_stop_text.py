import asyncio

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.recommendation_state import EmptyRecommendationSource, RecommendationController
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.network_stop_message import stop_message
from pixivvault_nicegui.ui.shell import DemoShell
from stage5_generated_shared_owner import generated_shared_scope
from test_author_storage_20261219 import open_writer
from test_managed_downloads import png
from test_native_saved_artworks_rev18 import save, scope_for


@pytest.mark.parametrize('status,reason', [
    (401, '認証を確認できないため'),
    (429, 'アクセス制限のため'),
])
def test_durable_stop_explains_reason_and_conditional_recovery(status, reason):
    message = stop_message('network_stopped', status)
    assert reason in message
    assert '取得停止の確認・回復' in message
    assert '使える場合' in message
    assert '再起動が必要' not in message


def assert_viewing_scope(text):
    assert '保存済み' in text and '閲覧できます' in text
    assert '前回の一覧も端末に残っていれば閲覧できます' not in text
    assert '再読込できます' not in text and '通信状態を確認して再試行' not in text


@pytest.mark.parametrize('status', [None, 401, 403, 429])
def test_stop_explains_what_is_still_available(status):
    assert_viewing_scope(stop_message('network_stopped', status))


@pytest.mark.asyncio
@pytest.mark.parametrize('status,reason', [(401, '認証エラー'), (403, 'アクセス拒否'), (429, 'アクセス制限')])
async def test_stopped_shell_keeps_viewing_guidance_across_tabs_and_automation(tmp_path, monkeypatch, status, reason):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    profile, saved = tmp_path / 'profile', tmp_path / 'saved'
    saved.mkdir()
    local = scope_for(profile, saved)
    writer = open_writer(saved)
    try:
        save(writer, '126')
    finally:
        writer.close()
    scope = generated_shared_scope(tmp_path)
    local.shared_owner = scope
    services = ApplicationServices(profile_root=profile, native_save_parent=saved,
                                   managed_network_stop_scope=local, shared_network_stop_scope=scope)
    services.recommendations = RecommendationController(EmptyRecommendationSource())
    client = Client(ui.page('/_d4_stop_tabs'))
    try:
        with client:
            shell = DemoShell(services)
            try:
                recovery = shell.get_recovery_view
                await recovery.inspect_summary()
                assert not recovery.summary_reason.visible
                shell.automation.open()
                assert not any(label.visible for label in shell.automation.recovery_reasons.values())
                shell.automation.dialog.close()
                scope.gate.trip(status)
                await recovery.inspect_summary()
                for tab in ('download', 'queue', 'ranking', 'personal', 'bookmarks', 'recommend'):
                    shell.show(tab)
                    assert shell.active_tab == tab
                    assert recovery.summary_reason.visible and recovery.entry.enabled
                    assert reason in recovery.summary_reason.text
                    assert_viewing_scope(recovery.summary_reason.text)
                assert_viewing_scope(recovery.summary.text)
                assert '前回の一覧' in recovery.summary.text
                assert '解除できません' in recovery.summary.text
                shell.automation.open()
                assert shell.automation.dialog.value
                text = ''.join(getattr(node, 'text', '') or '' for node in
                               shell.automation.dialog.descendants() if node.visible)
                assert reason in text
                assert_viewing_scope(text)
                shell.automation.dialog.close()
                shell.show('library')
                assert shell.active_tab == 'library'
                images = services.acquire_library_images()
                try:
                    assert images.get('126', 0, 'original').data == png()
                finally:
                    images.close()
                assert scope.gate.snapshot().status_code == status
            finally:
                shell.close()
    finally:
        client.delete()
        services.close()
