"""Offline metadata storage controls. No credentials, payload media or external calls."""
import sqlite3

import pytest

from pixivvault_nicegui.bookmark_cache_store import BookmarkCacheStore
from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui import services as svc

FIRST = '2000-01-01T00:00:00'
SECOND = '2000-01-01T00:00:01'
OWN = '55'
FOREIGN = '77'


def listing(number):
    identity = str(number)
    return RemoteBookmark(identity, 'illustration', 'show', f'row {identity}', '8', 'owner',
                          (), f'https://i.pximg.net/metadata-only-{identity}.png', '', 1, 0, 0)


def test_displayed_store_retains_only_supplied_rows_without_changing_full_revision(tmp_path):
    store = BookmarkCacheStore(tmp_path)
    try:
        complete = (listing(90), listing(12), listing(3), listing(18))
        assert store.write(OWN, FIRST, complete, expected_revision=0)
        assert store.read_displayed(OWN) is None
        assert store.write_displayed(OWN, FIRST, [(2, complete[2])], current=lambda: True)
        assert store.write_displayed(OWN, FIRST, [(0, complete[0]), (2, complete[2])], current=lambda: True)
        assert store.revision() == 1
        assert store.read(OWN) == (complete, FIRST)
        assert store.read_displayed(OWN) == (((0, complete[0]), (2, complete[2])), FIRST)
        assert store.read_displayed(FOREIGN) is None and not store.has_displayed(FOREIGN)
    finally:
        store.close()
    reopened = BookmarkCacheStore(tmp_path)
    try:
        entries, stamp = reopened.read_displayed(OWN)
        assert [position for position, _ in entries] == [0, 2] and stamp == FIRST
        assert [record.title for _, record in entries] == ['row 90', 'row 3']
        assert reopened.read(OWN) == (complete, FIRST)
    finally:
        reopened.close()


def test_displayed_write_conflict_and_reader_retirement_are_atomic(tmp_path):
    store = BookmarkCacheStore(tmp_path)
    try:
        row = listing(12)
        assert store.write_displayed(OWN, FIRST, [(3, row)], current=lambda: True)
        with pytest.raises(ValueError, match='already belongs'):
            store.write_displayed(OWN, FIRST, [(2, listing(13)), (3, listing(99))], current=lambda: True)
        assert store.read_displayed(OWN) == (((3, row),), FIRST)
        checks = iter((True, True, False))
        assert not store.write_displayed(OWN, SECOND, [(0, listing(45))], current=lambda: next(checks))
        assert store.read_displayed(OWN) == (((3, row),), FIRST)
        assert not store.has_snapshot() and store.revision() == 0
    finally:
        store.close()


def test_read_only_miss_never_creates_partial_schema(tmp_path):
    store = BookmarkCacheStore(tmp_path)
    try:
        assert not store.has_displayed(OWN)
        assert store.read_displayed(OWN) is None
        assert not store._has_display_table()
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ('valid-full', 'bad-full', 'missing-full'))
async def test_valid_full_is_primary_and_verified_partial_is_only_a_fallback(tmp_path, monkeypatch, mode):
    monkeypatch.setattr(svc, 'generate_demo_artworks', lambda count: ())
    store = BookmarkCacheStore(tmp_path)
    full = (listing(90), listing(17))
    partial = listing(17)
    try:
        if mode != 'missing-full':
            assert store.write(OWN, FIRST, full, expected_revision=0)
        assert store.write_displayed(OWN, SECOND, [(1, partial)], current=lambda: True)
    finally:
        store.close()
    if mode == 'bad-full':
        # Corrupt only the test-owned full payload; the separate page is intact.
        db = sqlite3.connect(tmp_path/'bookmark-cache.sqlite3')
        db.execute('UPDATE snapshot SET payload=?', ('invalid-test-intent',))
        db.commit()
        db.close()

    class Scoped:
        def __init__(self, account):
            self._verified_identity = account
            self._auth_epoch = 7
            self._closed = False

        def close(self):
            self._closed = True

        def verify_identity(self):
            pytest.fail('verified-only path must not start I/O')

    app = svc.ApplicationServices(0, live_client=Scoped(OWN), preferences_root=tmp_path)
    try:
        assert await app.restore_bookmark_cache(verified_only=True)
        assert app.bookmark_snapshot_is_partial == (mode != 'valid-full')
        expected = full if mode=='valid-full' else (partial,)
        assert [row.work_id for row in app.bookmark_remote_snapshot()] == [row.work_id for row in expected]
        if mode == 'valid-full':
            assert app.bookmark_persistence_confirmed(app.bookmark_snapshot_token())
        else:
            assert not app.bookmark_persistence_confirmed(app.bookmark_snapshot_token())
    finally:
        app.close()

    for account in (None, FOREIGN):
        wrong = svc.ApplicationServices(0, live_client=Scoped(account), preferences_root=tmp_path)
        try:
            assert not await wrong.restore_bookmark_cache(verified_only=True)
            assert wrong.bookmark_remote_snapshot() is None and not wrong.bookmark_snapshot_is_partial
        finally:
            wrong.close()

@pytest.mark.asyncio
async def test_ready_path_verifies_ordinary_reader_before_restoring_only_display_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(svc, 'generate_demo_artworks', lambda count: ())
    store = BookmarkCacheStore(tmp_path)
    try:
        assert store.write_displayed(OWN, FIRST, [(2, listing(19))], current=lambda: True)
    finally:
        store.close()

    class Active:
        _verified_identity = None
        _auth_epoch = 1
        _closed = False
        identity_checks = 0

        def verify_identity(self):
            self.identity_checks += 1
            self._verified_identity = OWN
            return OWN

        def get_bookmarked_works(self, *args, **kwargs):
            pytest.fail('automatic restore may not list remote bookmarks')

        get_bookmarked_novels = get_bookmarked_works

        def close(self):
            self._closed = True

    reader = Active()
    app = svc.ApplicationServices(0, live_client=reader, preferences_root=tmp_path)
    try:
        assert not await app.restore_bookmark_cache(verified_only=True)
        assert reader.identity_checks == 0 and app.bookmark_remote_snapshot() is None
        assert await app.restore_bookmark_cache()
        assert app.bookmark_snapshot_is_partial and reader.identity_checks == 1
        assert [row.work_id for row in app.bookmark_remote_snapshot()] == ['19']
    finally:
        app.close()
