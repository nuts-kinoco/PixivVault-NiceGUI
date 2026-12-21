"""The label belongs to the rows in each view, not the newest shared publication."""
import asyncio
import socket

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui import services as sv
from pixivvault_nicegui.bookmark_cache_store import BookmarkCacheStore
from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui.ui.library_view import LibraryView

ACCOUNT = '17'
STAMP = '2026-12-21T09:00:00'


def row(id_):
    return RemoteBookmark(id_, 'illustration', 'show', 'metadata only', '55', '', (),
                          f'https://i.pximg.net/local-reference/{id_}.png', '', 1, 0, 0)


class LocalReader:
    _verified_identity = ACCOUNT
    _auth_epoch = 1
    _closed = False

    def __init__(self):
        self.routes = []

    def verify_identity(self):
        return ACCOUNT

    def get_bookmarked_works(self, account, rest_type):
        assert account == ACCOUNT
        self.routes.append(('illust', rest_type))
        record = row('70')
        return (dict(id=record.remote_id, title=record.title, user_id=record.author_id,
                     user_name=record.author_name, tags=record.tags, thumb_url=record.thumbnail,
                     create_date=record.created_at, type=record.illustration_type,
                     x_restrict=record.x_restrict, page_count=record.page_count),) if rest_type == 'show' else ()

    def get_bookmarked_novels(self, account, rest_type):
        assert account == ACCOUNT
        self.routes.append(('novel', rest_type))
        return ()

    def close(self):
        self._closed = True


@pytest.mark.asyncio
async def test_two_views_do_not_relabel_old_partial_until_they_adopt_complete_snapshot(tmp_path, monkeypatch):
    def no_socket(*args, **kwargs):
        pytest.fail('unexpected actual network operation')
    monkeypatch.setattr(socket.socket, 'connect', no_socket)
    monkeypatch.setattr(socket, 'getaddrinfo', no_socket)
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    monkeypatch.setattr(sv, 'generate_demo_artworks', lambda count: ())
    store = BookmarkCacheStore(tmp_path)
    try:
        assert store.write_displayed(ACCOUNT, STAMP, [(1, row('60')), (4, row('62'))], current=lambda: True)
    finally:
        store.close()
    reader = LocalReader()
    service = sv.ApplicationServices(0, live_client=reader, preferences_root=tmp_path)
    clients = [Client(ui.page(f'/_rev3_token_label_{i}')) for i in range(2)]
    views = []
    try:
        assert await service.restore_bookmark_cache(verified_only=True)
        for client in clients:
            with client:
                view = LibraryView(service, navigation_view='bookmarks')
                views.append(view)
                view.set_active(True)
                assert tuple(view.bookmarks.cards) == ('60', '62')
                assert view.bookmarks.counter.text == '保存済みの表示分: 2 件中 2 件を表示'
        assert reader.routes == []
        stale, refreshing = views
        old_token = stale._bookmark_snapshot_token
        with clients[1]:
            refreshing.bookmarks.request_refresh()
        async with asyncio.timeout(4):
            while refreshing._bookmark_refreshing:
                await asyncio.sleep(.01)
        assert reader.routes == [('illust', 'show'), ('novel', 'show'), ('illust', 'hide'), ('novel', 'hide')]
        assert not service.bookmark_snapshot_is_partial
        assert refreshing._bookmark_snapshot_token is service.bookmark_snapshot_token()
        assert refreshing._bookmark_snapshot_token is not old_token
        assert tuple(refreshing.bookmarks.cards) == ('70',)
        assert refreshing.bookmarks.counter.text == '1 件 / 全 1 件'

        with clients[0]:
            stale.bookmarks.search('metadata')
            assert stale._bookmark_snapshot_token is old_token and tuple(stale.bookmarks.cards) == ('60', '62')
            assert stale.bookmarks.counter.text == '保存済みの表示分: 2 件中 2 件を表示'
            stale.set_active(False)
            stale.set_active(True)
            assert stale._bookmark_snapshot_token is refreshing._bookmark_snapshot_token
            assert tuple(stale.bookmarks.cards) == ('70',)
            assert stale.bookmarks.counter.text == '1 件 / 全 1 件'
        assert len(reader.routes) == 4
    finally:
        for view in views:
            view.close()
        for client in clients:
            client.delete()
        service.close()
