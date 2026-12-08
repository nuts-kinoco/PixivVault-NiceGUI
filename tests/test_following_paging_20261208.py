from urllib.parse import parse_qs, urlsplit

import pytest
from pixivvault_nicegui.pixiv_read_client import LivePixivReadClient, _validate_destination


@pytest.mark.parametrize('cap', [100, 24])
def test_many_following_pages_are_complete_with_server_page_cap(cap):
    reader = object.__new__(LivePixivReadClient)
    reader._assert_identity = lambda uid: uid
    calls = []
    def read(kind, url, *, deadline):
        _validate_destination(url, kind)
        query = parse_qs(urlsplit(url).query)
        offset, limit = int(query['offset'][0]), int(query['limit'][0])
        calls.append((offset, limit))
        end = min(offset + min(limit, cap), 434)
        return {'users': [dict(userId=str(i + 1), userName='Synthetic') for i in range(offset, end)]}
    reader._json = read
    rows = reader.get_following_users('55')
    assert [row['user_id'] for row in rows] == [str(i + 1) for i in range(434)]
    assert all(limit == 100 for _, limit in calls)
    assert len(calls) == (6 if cap == 100 else 20)


def test_rejected_large_page_falls_back_without_skipping():
    from pixivvault_nicegui.pixiv_read_client import ApiRejected
    reader = object.__new__(LivePixivReadClient)
    reader._assert_identity = lambda uid: uid
    calls = []
    def read(kind, url, *, deadline):
        _validate_destination(url, kind)
        q = parse_qs(urlsplit(url).query)
        offset, limit = int(q['offset'][0]), int(q['limit'][0])
        calls.append((offset, limit))
        if limit == 100:
            raise ApiRejected()
        return {'users': [dict(userId=str(i + 1), userName='Synthetic')
                          for i in range(offset, min(offset + limit, 49))]}
    reader._json = read
    assert len(reader.get_following_users('55')) == 49
    assert calls == [(0, 100), (0, 24), (24, 24), (48, 24), (49, 24)]
