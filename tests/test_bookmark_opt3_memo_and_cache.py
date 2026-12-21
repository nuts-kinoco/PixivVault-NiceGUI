"""Offline tests for Optimization #3: bookmark_state memoization and bookmark_cache_store N+1 elimination.

Covers:
- Deterministic tests that FAIL on the pre-optimization code and PASS after optimization
  (memoization reuse, skipping redundant tag normalization/set rebuilds, eliminating N+1 SELECTs
  in write_displayed, avoiding redundant JSON/dataclass work in read/decode).
- Exhaustive behavioral equivalence against a reference uncached oracle across query/filter matrices.
- Cache, generation/epoch, owner-binding, corruption detection, and read-only DB byte contracts.
"""
from __future__ import annotations

import json
import socket
import sqlite3
from dataclasses import asdict

import pytest

from pixivvault_nicegui import bookmark_cache_store as bcs
from pixivvault_nicegui import bookmark_state as bs
from pixivvault_nicegui import library_filters as lf
from pixivvault_nicegui.bookmark_cache_store import BookmarkCacheStore
from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark, parse_bookmark
from pixivvault_nicegui.bookmark_state import BookmarkCard, BookmarkState
from pixivvault_nicegui.library_filters import LibraryFilters
from pixivvault_nicegui.models import Artwork


@pytest.fixture(autouse=True)
def _block_network(monkeypatch):
    def deny(*_args, **_kwargs):
        raise AssertionError('unexpected network call in offline bookmark test')

    monkeypatch.setattr(socket, 'getaddrinfo', deny)
    monkeypatch.setattr(socket, 'socket', type('NoSocket', (), {'connect': deny}))


def _make_records(n: int) -> tuple[RemoteBookmark, ...]:
    tag_pool = (
        'Original', '風景', 'ILLUSTRATION', '夜景', 'ＡＢＣ',
        'Sci-Fi', '幻想', '青空', '水彩', 'PixelArt',
    )
    rows = []
    for i in range(1, n + 1):
        wid = str(200_000_000 + i)
        tags = (
            tag_pool[i % len(tag_pool)],
            tag_pool[(i + 3) % len(tag_pool)],
            f'Series{i % 25}',
        )
        rows.append(RemoteBookmark(
            remote_id=wid,
            kind='novel' if i % 11 == 0 else 'illustration',
            visibility='hide' if i % 4 == 0 else 'show',
            title=f'Synthetic Title {i} 作品',
            author_id=str(500 + (i % 30)),
            author_name=f'Creator_{i % 30}',
            tags=tags,
            thumbnail=f'https://i.pximg.net/c/250x250/img-master/{wid}_p0.jpg',
            created_at='' if i % 17 == 0 else f'2026-{(i % 12) + 1:02d}-{(i % 28) + 1:02d}T10:00:00+09:00',
            page_count=1 if i % 11 == 0 else ((i % 9) + 1),
            illustration_type=None if i % 11 == 0 else (i % 3),
            x_restrict=i % 3,
            page_count_known=(i % 7 != 0),
            viewed=None if i % 5 == 0 else (i % 2 == 0),
            bookmark_count=None if i % 13 == 0 else ((i * 37) % 10000),
        ))
    return tuple(rows)


def _oracle_matched(state: BookmarkState) -> tuple[BookmarkCard, ...]:
    needle = state.query.lower()
    return tuple(
        card for card in state.items
        if state.filters.matches_artwork(card.artwork, downloaded=card.downloaded)
        and (
            not needle
            or needle in ' '.join((
                card.work_id, card.artwork.title, card.artwork.author, *card.artwork.tags
            )).lower()
        )
    )


# ---------------------------------------------------------------------------
# 1. Tests designed to FAIL on old version and PASS on optimized version
# ---------------------------------------------------------------------------

def test_matched_items_is_memoized_across_repeated_reads_and_load_more():
    """Old code rebuilt matched_items on every property access; new code reuses cached tuple."""
    artworks = tuple(r.as_artwork() for r in _make_records(256))
    state = BookmarkState(local=artworks[:64], cached_remote=artworks)

    first = state.matched_items
    second = state.matched_items
    assert first is second

    assert state.set_query('creator_1')
    q1 = state.matched_items
    _ = state.visible_items
    _ = state.has_more
    _ = state.status
    q2 = state.matched_items
    assert q1 is q2

    assert state.set_query('作品')
    m_before = state.matched_items
    assert state.load_more()
    assert state.matched_items is m_before


def test_default_and_non_tag_filters_skip_tag_normalization_and_tag_filters_cache(monkeypatch):
    """Old code called _normalize_tags on every item even for default empty LibraryFilters()."""
    artworks = tuple(r.as_artwork() for r in _make_records(200))
    state = BookmarkState(local=artworks[:50], cached_remote=artworks)

    flt_non_tag = LibraryFilters(include_r18=False, unfetched_only=True)
    flt_tag_1 = LibraryFilters(include=frozenset({'original'}))
    flt_tag_2 = LibraryFilters(include=frozenset({'original', '夜景'}), mode='or')

    calls = 0
    orig_normalize_tag = lf.normalize_tag

    def counted_normalize_tag(tag):
        nonlocal calls
        calls += 1
        return orig_normalize_tag(tag)

    monkeypatch.setattr(lf, 'normalize_tag', counted_normalize_tag)
    if hasattr(bs, 'normalize_tag'):
        monkeypatch.setattr(bs, 'normalize_tag', counted_normalize_tag)

    # Default filters + repeated reads + query changes must not normalize tags at all.
    assert len(state.matched_items) == 200
    assert state.set_query('creator_3')
    _ = state.matched_items
    assert state.set_filters(flt_non_tag)
    _ = state.matched_items
    assert calls == 0

    # Activating a tag filter normalizes tags once for this items snapshot,
    # and subsequent query/filter changes reuse the cached normalized tags.
    assert state.set_filters(flt_tag_1)
    _ = state.matched_items
    first_tag_calls = calls
    assert first_tag_calls > 0

    assert state.set_query('creator_2')
    _ = state.matched_items
    assert state.set_filters(flt_tag_2)
    _ = state.matched_items
    assert calls == first_tag_calls


def test_select_uses_cached_id_index_without_scanning_all_items(monkeypatch):
    """Old select() rebuilt {x.work_id for x in self.items} on every click (O(N) per click)."""
    artworks = tuple(r.as_artwork() for r in _make_records(300))
    state = BookmarkState(cached_remote=artworks)
    _ = state.items  # warm items cache

    work_id_reads = 0
    orig_prop = BookmarkCard.work_id

    def counted_work_id(self):
        nonlocal work_id_reads
        work_id_reads += 1
        return self.artwork.work_id

    monkeypatch.setattr(BookmarkCard, 'work_id', property(counted_work_id))
    try:
        for art in artworks[:30]:
            assert state.select(art.work_id)
        assert not state.select(artworks[0].work_id)
        assert not state.select('non-existent-id')
    finally:
        monkeypatch.setattr(BookmarkCard, 'work_id', orig_prop)

    # Old code accessed BookmarkCard.work_id 300 * 32 = 9,600 times; new code accesses it 0 times.
    assert work_id_reads == 0


def test_write_displayed_eliminates_n_plus_1_selects(tmp_path):
    """Old write_displayed ran 1 SELECT per inserted row (N+1); new runs 0 on new rows and batched on overlap."""
    records = _make_records(1200)
    indexed = tuple(enumerate(records))
    store = BookmarkCacheStore(tmp_path)
    selects: list[str] = []

    def trace(sql: str):
        if sql.lstrip().upper().startswith('SELECT'):
            selects.append(sql)

    try:
        store._db.set_trace_callback(trace)
        # 1. Pure new page of 50 rows -> 0 verification SELECTs (old did 50).
        selects.clear()
        assert store.write_displayed('55', '2026-12-21T00:00:00', indexed[:50], current=lambda: True)
        assert len(selects) == 0

        # 2. Overlapping page (25 existing + 25 new) -> single batched SELECT (old did 50).
        selects.clear()
        assert store.write_displayed('55', '2026-12-21T00:00:00', indexed[25:75], current=lambda: True)
        assert len(selects) <= 1

        # 3. Large overlapping batch (75 existing + 1125 new = 1200 rows) -> chunked batched SELECTs (old did 1200).
        selects.clear()
        assert store.write_displayed('55', '2026-12-21T00:00:00', indexed[:1200], current=lambda: True)
        assert len(selects) <= 4
    finally:
        store._db.set_trace_callback(None)
        store.close()


def test_store_read_caches_unchanged_payload_and_still_detects_direct_sql_changes(tmp_path, monkeypatch):
    """Repeated read() on unchanged snapshot avoids re-parsing JSON, yet detects direct DB mutations."""
    records = _make_records(40)
    stamp = '2026-12-21T01:02:03'
    store = BookmarkCacheStore(tmp_path)
    try:
        assert store.write('55', stamp, records, expected_revision=0)
        loads_count = 0
        orig_loads = bcs.json.loads

        def counted_loads(s, *a, **kw):
            nonlocal loads_count
            loads_count += 1
            return orig_loads(s, *a, **kw)

        monkeypatch.setattr(bcs.json, 'loads', counted_loads)
        first = store.read('55')
        assert first == (records, stamp)
        assert loads_count == 1

        # Unchanged payload: returns equal data without re-parsing JSON.
        second = store.read('55')
        assert second == (records, stamp)
        assert loads_count == 1

        # Direct SQLite update (even without incrementing cache_revision) MUST be detected!
        smaller = records[:5]
        new_payload = json.dumps({'account': '55', 'records': [asdict(r) for r in smaller]},
                                 ensure_ascii=False, separators=(',', ':'))
        store._db.execute('UPDATE snapshot SET payload=? WHERE id=1', (new_payload,))
        third = store.read('55')
        assert third == (smaller, stamp)
        assert loads_count == 2

        # Direct SQLite tampering with wrong account owner MUST still raise!
        bad_payload = json.dumps({'account': '99', 'records': []}, ensure_ascii=False, separators=(',', ':'))
        store._db.execute('UPDATE snapshot SET payload=? WHERE id=1', (bad_payload,))
        with pytest.raises(ValueError, match='bookmark account binding invalid'):
            store.read('55')
    finally:
        store.close()


def test_store_decode_avoids_dataclass_replace_per_row(tmp_path, monkeypatch):
    """Old _decode_rows called dataclasses.replace() on every single row; new constructs RemoteBookmark directly."""
    records = _make_records(60)
    stamp = '2026-12-21T02:00:00'
    store = BookmarkCacheStore(tmp_path)
    try:
        assert store.write('55', stamp, records, expected_revision=0)
        assert store.write_displayed('55', stamp, tuple(enumerate(records)), current=lambda: True)
    finally:
        store.close()

    replace_calls = 0
    if hasattr(bcs, 'replace'):
        orig_replace = bcs.replace

        def counted_replace(*a, **kw):
            nonlocal replace_calls
            replace_calls += 1
            return orig_replace(*a, **kw)

        monkeypatch.setattr(bcs, 'replace', counted_replace)

    reopened = BookmarkCacheStore(tmp_path)
    try:
        got_full = reopened.read('55')
        got_disp = reopened.read_displayed('55')
        assert got_full == (records, stamp)
        assert got_disp == (tuple(enumerate(records)), stamp)
        assert replace_calls == 0
    finally:
        reopened.close()


# ---------------------------------------------------------------------------
# 2. Exhaustive equivalence, generation/epoch, and corruption-detection tests
# ---------------------------------------------------------------------------

def test_bookmark_state_exhaustive_query_and_filter_equivalence_with_oracle():
    records = _make_records(250)
    artworks = tuple(r.as_artwork() for r in records)
    # Include extra artworks with AI type and edge-case fields.
    extras = (
        Artwork('ai-1', 'AI Art テスト', 'AIAuthor', author_id='9001', create_date='2026-06-15T00:00:00',
                bookmark_count=500, x_restrict=0, ai_type=2, viewed=False, tags=('Original', 'ａｂｃ')),
        Artwork('ai-2', 'Non-AI', 'AIAuthor', author_id='9001', create_date='2026-06-15T00:00:00',
                bookmark_count=0, x_restrict=1, ai_type=1, viewed=True, tags=('Original', '  ')),
        Artwork('novel:999', 'Novel Story', 'Writer', author_id='9002', create_date=None,
                bookmark_count=None, x_restrict=None, ai_type=None, viewed=None, tags=('幻想', 'Sci-Fi')),
    )
    all_remote = artworks + extras
    local = all_remote[::3]
    state = BookmarkState(local=local, cached_remote=all_remote, page_size=25)

    queries = ('', 'creator_5', '作品', 'NOVEL:', 'abc', 'ａｂｃ', '999', 'no-such-match-xyz')
    filters_list = (
        LibraryFilters(),
        LibraryFilters(include=frozenset({'original'})),
        LibraryFilters(include=frozenset({'original', 'abc'}), mode='and'),
        LibraryFilters(include=frozenset({'original', 'sci-fi'}), exclude=frozenset({'夜景'}), mode='or'),
        LibraryFilters(exclude=frozenset({'幻想'})),
        LibraryFilters(authors=frozenset({'501', '9001'})),
        LibraryFilters(date_from='2026-04-01', date_to='2026-09-30'),
        LibraryFilters(bookmark_min=2000, include_r18=False),
        LibraryFilters(exclude_ai=True, unread_only=True, unfetched_only=True),
        LibraryFilters(
            include=frozenset({'original'}),
            exclude=frozenset({'青空'}),
            authors=frozenset({'501', '502', '9001'}),
            date_from='2026-01-01',
            date_to='2026-12-31',
            bookmark_min=1,
            include_r18=False,
            exclude_ai=True,
            unread_only=True,
            unfetched_only=True,
        ),
    )

    for flt in filters_list:
        state.set_filters(flt)
        for q in queries:
            state.set_query(q)
            expected = _oracle_matched(state)
            assert state.matched_items == expected
            assert state.visible_items == expected[:state.shown_count]
            assert state.has_more == (len(expected[:state.shown_count]) < len(expected))
            expected_status = 'no_match' if not expected else 'ready'
            assert state.status == expected_status

    # Direct attribute mutation (bypassing set_query / set_filters) must also stay accurate.
    state.query = 'ai-1'
    state.filters = LibraryFilters(exclude_ai=False)
    assert state.matched_items == _oracle_matched(state)
    assert [c.work_id for c in state.matched_items] == ['ai-1']


def test_bookmark_state_generation_epoch_and_mutation_invalidation_contracts():
    r1 = tuple(r.as_artwork() for r in _make_records(60))
    r2 = tuple(r.as_artwork() for r in _make_records(10))
    known = (Artwork(r1[12].work_id, r1[12].title, r1[12].author, bookmark_count=7777),)
    state = BookmarkState(local=r1[:10], cached_remote=r1, page_size=20)

    assert state.select(r1[0].work_id)
    assert state.select(r1[55].work_id)
    assert state.set_query('作品')
    assert len(state.matched_items) == 60

    # replace_known enriches missing bookmark_count and invalidates items/matched caches.
    assert state.items[12].artwork.bookmark_count is None
    assert state.replace_known(known)
    assert state.items[12].artwork.bookmark_count == 7777
    assert state.matched_items[12].artwork.bookmark_count == 7777

    # replace_local updates downloaded badges and keeps selection.
    assert state.items[0].downloaded
    assert state.replace_local(())
    assert not state.items[0].downloaded
    assert not state.matched_items[0].downloaded
    assert state.selected_ids == {r1[0].work_id, r1[55].work_id}

    # Stale epoch rejected; failed fetch keeps old cache; successful fetch prunes selection & invalidates cache.
    ep1 = state.begin_fetch()
    assert ep1 is not None
    state.revisit(False)
    state.revisit(True)
    assert not state.complete_fetch(ep1, r2, ok=True)
    assert len(state.items) == 60

    ep2 = state.begin_fetch()
    assert state.complete_fetch(ep2, (), ok=False, refusal_notice='rate limited')
    assert state.fetch_failed and len(state.items) == 60 and len(state.matched_items) == 60

    ep3 = state.begin_fetch()
    assert state.complete_fetch(ep3, r2, ok=True)
    assert len(state.items) == 10
    assert len(state.matched_items) == 10
    assert state.selected_ids == {r1[0].work_id}
    assert not state.select(r1[55].work_id)

    # adopt_cache invalidates caches and preserves valid selections.
    state.adopt_cache(r1[:5], r1[:2], '2026-12-21T05:00:00')
    assert len(state.items) == 5
    assert state.items[0].downloaded and not state.items[3].downloaded
    assert len(state.matched_items) == 5
    assert state.selected_ids == {r1[0].work_id}


def test_bookmark_cache_store_corruption_and_conflict_contracts(tmp_path):
    records = _make_records(12)
    stamp = '2026-12-21T06:00:00'
    store = BookmarkCacheStore(tmp_path)
    try:
        assert store.write('55', stamp, records, expected_revision=0)
        # Verify byte-for-byte JSON format parity with dataclasses.asdict.
        row = store._db.execute('SELECT payload FROM snapshot WHERE id=1').fetchone()
        expected_json = json.dumps(
            {'account': '55', 'records': [asdict(r) for r in records]},
            ensure_ascii=False,
            separators=(',', ':'),
        )
        assert row == (expected_json,)

        # In-batch duplicate position with same record succeeds; with different record raises.
        assert store.write_displayed('55', stamp, [(0, records[0]), (0, records[0])], current=lambda: True)
        with pytest.raises(ValueError, match='already belongs'):
            store.write_displayed('55', stamp, [(1, records[1]), (1, records[2])], current=lambda: True)
        # Cross-batch conflict rolls back the entire batch atomically.
        with pytest.raises(ValueError, match='already belongs'):
            store.write_displayed('55', stamp, [(2, records[2]), (0, records[3])], current=lambda: True)
        assert store.read_displayed('55') == (((0, records[0]),), stamp)

        # UNIQUE(account, source_stamp, work_id) violation at different position rolls back atomically.
        with pytest.raises(sqlite3.IntegrityError):
            store.write_displayed('55', stamp, [(5, records[5]), (6, records[0])], current=lambda: True)
        assert store.read_displayed('55') == (((0, records[0]),), stamp)

        # current() returning False before/during write leaves DB untouched.
        assert not store.write_displayed('55', stamp, [(1, records[1]), (1, records[2])], current=lambda: False)
        assert store.read_displayed('55') == (((0, records[0]),), stamp)

        # Invalid/corrupted row cases in snapshot payload must all raise ValueError identically to parse_bookmark.
        base_dict = asdict(records[0])
        bad_variants = [
            dict(base_dict, kind='audio'),
            dict(base_dict, visibility='secret'),
            dict(base_dict, remote_id='0'),
            dict(base_dict, remote_id='-5'),
            dict(base_dict, thumbnail=''),
            dict(base_dict, thumbnail='http://i.pximg.net/insecure.jpg'),
            dict(base_dict, thumbnail='https://evil.example/x.jpg'),
            dict(base_dict, thumbnail='https://i.pximg.net/a\nb.jpg'),
            dict(base_dict, thumbnail='https://i.pximg.net/a.jpg#frag'),
            dict(base_dict, thumbnail=' https://i.pximg.net/a.jpg'),
            dict(base_dict, page_count=0),
            dict(base_dict, page_count=1001),
            dict(base_dict, page_count=True),
            dict(base_dict, illustration_type=9),
            dict(base_dict, x_restrict=3),
            dict(base_dict, x_restrict=None),
            dict(base_dict, tags=['ok', 123]),
            dict(base_dict, page_count_known='yes'),
            dict(base_dict, viewed=1),
            'not-a-dict',
        ]
        for variant in bad_variants:
            payload = json.dumps({'account': '55', 'records': [variant]})
            store._db.execute('UPDATE snapshot SET payload=? WHERE id=1', (payload,))
            with pytest.raises(ValueError):
                store.read('55')

        # Duplicate work_id in snapshot must raise ValueError.
        dup_payload = json.dumps({'account': '55', 'records': [base_dict, base_dict]})
        store._db.execute('UPDATE snapshot SET payload=? WHERE id=1', (dup_payload,))
        with pytest.raises(ValueError, match='duplicate bookmark row'):
            store.read('55')

        # Legacy list envelope returns None without raising.
        store._db.execute('UPDATE snapshot SET payload=? WHERE id=1', (json.dumps([base_dict]),))
        assert store.read('55') is None

        # Displayed envelope tampering is detected.
        store._db.execute(
            'UPDATE bookmark_display_page_v1 SET payload=? WHERE account=? AND source_stamp=? AND position=0',
            (json.dumps({'account': '99', 'position': 0, 'record': base_dict}), '55', stamp),
        )
        with pytest.raises(ValueError, match='owner or position changed'):
            store.read_displayed('55')

        # Displayed work_id tampering is detected.
        store._db.execute(
            'UPDATE bookmark_display_page_v1 SET payload=?, work_id=? WHERE account=? AND source_stamp=? AND position=0',
            (json.dumps({'account': '55', 'position': 0, 'record': base_dict}), 'tampered-id', '55', stamp),
        )
        with pytest.raises(ValueError, match='identity changed'):
            store.read_displayed('55')
    finally:
        store.close()


def test_store_decode_handles_edge_case_valid_records_identically_to_parse_bookmark(tmp_path):
    """Ensure fast-path decoding agrees with parse_bookmark on edge cases (leading-zero id, ugoira string, spaces/unicode in URL, string counts)."""
    stamp = '2026-12-21T07:00:00'
    raw_items = [
        {
            'remote_id': '00123',
            'kind': 'illustration',
            'visibility': 'show',
            'title': 'Leading Zero ID',
            'author_id': 42,
            'author_name': 'Author',
            'tags': ['tag1'],
            'thumbnail': 'https://i.pximg.net/path%20with/日本語/img.jpg?v=1',
            'created_at': '2026-01-01T00:00:00+09:00',
            'page_count': '3',
            'illustration_type': 'ugoira',
            'x_restrict': 0,
            'page_count_known': False,
            'viewed': None,
            'bookmark_count': '42',
        },
        {
            'remote_id': 456,
            'kind': 'novel',
            'visibility': 'hide',
            'title': None,
            'author_id': None,
            'author_name': None,
            'tags': None,
            'thumbnail': 'https://i.pximg.net/novel/456.png',
            'created_at': None,
            'page_count': 9999,  # ignored for novel -> 1
            'illustration_type': None,
            'x_restrict': 2,
            'page_count_known': True,
            'viewed': True,
            'bookmark_count': -1,  # malformed negative -> None
        },
    ]
    # Compute reference oracle via parse_bookmark.
    expected = []
    for item in raw_items:
        raw = dict(
            id=item.get('remote_id'), title=item.get('title'), user_id=item.get('author_id'),
            user_name=item.get('author_name'), tags=item.get('tags'), thumb_url=item.get('thumbnail'),
            create_date=item.get('created_at'), page_count=item.get('page_count'),
            type=item.get('illustration_type'), x_restrict=item.get('x_restrict'),
            bookmark_count=item.get('bookmark_count'),
        )
        rec = parse_bookmark(raw, kind=item['kind'], visibility=item['visibility'])
        assert rec is not None
        from dataclasses import replace as dc_replace
        expected.append(dc_replace(rec, page_count_known=item['page_count_known'], viewed=item['viewed']))

    store = BookmarkCacheStore(tmp_path)
    try:
        assert store.write('55', stamp, (), expected_revision=0)
        payload = json.dumps({'account': '55', 'records': raw_items}, ensure_ascii=False)
        store._db.execute('UPDATE snapshot SET payload=? WHERE id=1', (payload,))
        got = store.read('55')
        assert got == (tuple(expected), stamp)
    finally:
        store.close()
