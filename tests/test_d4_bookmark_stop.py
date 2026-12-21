import pytest
from nicegui import Client, ui

from pixivvault_nicegui.bookmark_state import BookmarkState
from pixivvault_nicegui.ui.bookmark_view import BookmarkView
from pixivvault_nicegui.ui.network_stop_message import stop_message


@pytest.mark.parametrize('cache,expected', [
    (None, '手元のキャッシュがないため一覧を表示できません'),
    ((), 'ブックマークはありません'),
])
def test_bookmark_refusal_distinguishes_missing_and_empty_cache(cache, expected):
    state = BookmarkState(cached_remote=cache)
    epoch = state.begin_fetch()
    state.complete_fetch(epoch, (), ok=False, refusal_notice=stop_message('network_stopped', 401))
    client = Client(ui.page('/_d4_bookmark_stop'))
    try:
        with client:
            view = BookmarkView(state)
            view.render()
            assert expected in view.message.text
            assert '再読込できます' not in view.message.text
    finally:
        client.delete()
