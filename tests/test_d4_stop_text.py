import pytest

from pixivvault_nicegui.ui.network_stop_message import stop_message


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
