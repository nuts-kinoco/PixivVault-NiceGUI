"""403 is a persistent refusal, not a proven single-work failure."""
import pytest
from nicegui import Client, ui
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped
from pixivvault_nicegui.ui.network_stop_message import network_stop_message
from pixivvault_nicegui.ui.request_status_view import retry_status_text
from pixivvault_nicegui.ui.scheduler_view import check_failure_message
from pixivvault_nicegui.ui.shared_get_recovery_view import SharedGetRecoveryView
from stage5_generated_shared_owner import generated_shared_scope
from test_display_recovery_batch import Clock
from test_uc050_single_work_403 import get, session


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b'{"error":true}', b'{"error":true,"reason":"auth"}'])
async def test_403_is_explained_without_another_request(tmp_path, monkeypatch, body, request):
    def deny(_):
        return 403, 'application/json', body, {}

    with session(tmp_path, monkeypatch, deny) as (reader, local, shared, paths, _):
        policy = Clock().policy()
        reader.set_retry_policy(policy)
        with pytest.raises(ManagedNetworkStopped) as stop:
            get(reader)
        notices = dict(immediate=network_stop_message(stop.value),
                       scheduler=check_failure_message(stop.value),
                       retry=retry_status_text(policy.progress_snapshot()))
        with pytest.raises(ManagedNetworkStopped):
            get(reader, 'novel', '/ajax/novel/222')
        assert local.snapshot().status_code == shared.snapshot().status_code == 403
    scope = generated_shared_scope(tmp_path)
    before = scope.gate.snapshot()
    client = Client(ui.page('/_offline_403_notice'))
    view = None
    try:
        with client:
            view = SharedGetRecoveryView(scope)
            await view.inspect_summary()
            await view.open()
            assert view.summary.visible and view.summary.text == view.notice.text
            assert view.plan is None and not view.confirm_button.enabled
            notices['reopened'] = view.notice.text
    finally:
        if view:
            view.close()
        client.delete()
    assert before == scope.gate.snapshot() and before.status_code == 403
    assert paths == ['/ajax/illust/124/pages']
    for name, text in notices.items():
        request.node.user_properties.append((name, text))
    for text in notices.values():
        assert '403' in text and 'アクセス拒否' in text
        assert '作品だけ' in text and '取得全体' in text and '未処理' in text
        assert '取得停止の確認・回復' in text and 'アプリから解除できません' not in text
        assert '停止履歴を消さず' in text
        assert 'ログイン情報とアクセス権の確認を依頼' in text
        assert not any(word in text for word in ('続けます', '非公開', '解除できます', '再起動後', '手動で再開', '復旧後', '再開してください'))
    for name in ('immediate', 'scheduler', 'retry'):
        assert '選択したCookieの認証を確認' in notices[name] and '認証と保存に成功' in notices[name]
    # This standalone inspection dialog has no authentication action.
    assert '履歴' in notices['reopened'] and 'この回復では解除できません' in notices['reopened']
    assert '選択したCookieの認証を確認' not in notices['reopened']


@pytest.mark.parametrize('status', [401, 429])
def test_other_stops_do_not_claim_a_work_denial(status):
    stop = ManagedNetworkStopped(status)
    assert '作品だけ' not in network_stop_message(stop)
    assert '作品だけ' not in check_failure_message(stop)
