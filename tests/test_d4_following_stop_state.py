from types import SimpleNamespace

import pytest

from pixivvault_nicegui.ui.following_sync_view import _sync_failure_message


@pytest.mark.parametrize('snapshot, expected', [
    (None, '状態を確認できません'),
    (SimpleNamespace(following=(), last_synced_at=None), '手元のキャッシュがない'),
    (SimpleNamespace(following=(), last_synced_at='2026-12-01T00:00:00+00:00'), '前回取得した一覧'),
    (SimpleNamespace(following=(object(),), last_synced_at=None), '保存済みの一覧'),
])
def test_following_stop_only_describes_confirmed_local_state(snapshot, expected):
    error = SimpleNamespace(category='stopped', stage='following')
    message = _sync_failure_message(error, 'following', snapshot=snapshot)
    assert '取得停止' in message
    assert expected in message
    assert '再試行' not in message
