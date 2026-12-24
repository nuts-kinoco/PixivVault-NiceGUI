import asyncio

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.bookmark_state import BookmarkState
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.bookmark_view import BookmarkView
from pixivvault_nicegui.ui.library_view import LibraryView
from pixivvault_nicegui.ui.network_stop_message import stop_message
from stage5_generated_shared_owner import generated_shared_scope
from test_managed_download_services import FakeSource


@pytest.mark.asyncio
@pytest.mark.parametrize('status,reason', [(401, '認証エラー'), (403, 'アクセス拒否'), (429, 'アクセス制限')])
async def test_startup_stop_blocks_bookmark_list_despite_saved_snapshot(tmp_path, monkeypatch, status, reason):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    root = tmp_path / 'preferences'
    first = ApplicationServices(live_client=FakeSource(), preferences_root=root)
    try:
        await first.refresh_bookmark_cache()
        assert first.bookmark_remote_snapshot()
    finally:
        first.close()

    gate = generated_shared_scope(tmp_path).gate
    gate.trip(status)
    source = FakeSource()
    services = ApplicationServices(live_client=source, preferences_root=root)
    services.managed_network_stop = gate
    client = Client(ui.page('/_d4_bookmark_startup_stop'))
    try:
        with client:
            view = LibraryView(services, navigation_view='bookmarks', opening_bookmarks=True)
            try:
                view.set_active(True)
                async with asyncio.timeout(5):
                    while view._bookmark_refreshing:
                        await asyncio.sleep(.005)
                assert services._bookmark_cache_store.has_snapshot()
                assert source.calls == [] and gate.snapshot().status_code == status
                assert not view.bookmarks.cards and services.bookmark_remote_snapshot() is None
                message = view.bookmarks.message.text
                assert reason in message and '取得停止の確認・回復' in message
                assert '閲覧できます' not in message and 'キャッシュがない' not in message
                assert '一覧を表示できません' in message and '再読込できます' not in message
            finally:
                view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.parametrize('cache,expected', [
    (None, '現在、ブックマーク一覧を表示できません'),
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
            assert 'キャッシュがない' not in view.message.text
            assert '閲覧できます' not in view.message.text
            assert ('ブックマークはありません' in view.message.text) == (cache is not None)
            assert '再読込できます' not in view.message.text
    finally:
        client.delete()
