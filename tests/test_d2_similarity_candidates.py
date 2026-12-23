"""The D2 filtered ranking uses the same score order as saved similarity."""

from pixivvault_nicegui.similar_saved import search_similar


KEYS = [('q', 1), ('q', 2), ('a', 1), ('a', 2), ('b', 1), ('c', 1)]
VECTORS = [(1., 0.), (1., 0.), (.9, 0.), (.8, 0.), (.7, 0.), (.6, 0.)]


def test_encoded_filtered_search_avoids_scoring_other_works(monkeypatch):
    import struct
    from pixivvault_nicegui import similar_saved

    rows = [('q', 1, 2, struct.pack('<2f', 1., 0.))]
    rows += [(str(i), 1, 2, struct.pack('<2f', .8, 0.)) for i in range(100)]
    scored_rows = []
    original = similar_saved._score_block
    def counted(block_vecs, query_vec, dim, *, indices=None, np_mod=None):
        count = len(indices) if indices is not None else (
            block_vecs.shape[0] if np_mod is not None else len(block_vecs) // dim)
        scored_rows.append(count)
        return original(block_vecs, query_vec, dim, indices=indices, np_mod=np_mod)
    monkeypatch.setattr(similar_saved, '_score_block', counted)
    result = similar_saved.search_similar_encoded(rows, ('q', 1), candidate_work_ids={'1'})
    assert [key for key, _ in result['results']] == [('1', 1)]
    assert sum(scored_rows) == 1


def test_encoded_filtered_search_matches_original_order_and_exclusion():
    import random
    import struct
    from pixivvault_nicegui.similar_saved import search_similar_encoded

    rng = random.Random(712)
    keys = [('q', 1), ('q', 2), ('q', 3)] + [(str(i), p) for i in range(15) for p in (1, 2)]
    for _ in range(200):
        rng.shuffle(keys)
        rows = [(wid, page, 2, struct.pack('<2f', rng.random(), rng.random())) for wid, page in keys]
        vectors = [struct.unpack('<2f', row[3]) for row in rows]
        candidates = {str(i) for i in range(15) if rng.randrange(2)}
        top_k = rng.choice((1, 3, 30))
        expected = search_similar(keys, vectors, ('q', 1), top_k=top_k, candidate_work_ids=candidates)
        actual = search_similar_encoded(rows, ('q', 1), top_k=top_k, candidate_work_ids=candidates)
        assert actual == expected


def test_unfiltered_retains_page_results():
    result = search_similar(KEYS, VECTORS, ('q', 1))
    assert [key for key, _ in result['results']] == [('a', 1), ('a', 2), ('b', 1), ('c', 1)]


def test_filtered_uses_nearest_page_per_candidate_work():
    result = search_similar(KEYS, VECTORS, ('q', 1), candidate_work_ids={'a', 'c'})
    assert [key for key, _ in result['results']] == [('a', 1), ('c', 1)]
    assert result['excluded_same_work'] == 1


def test_empty_candidates_are_not_unfiltered():
    result = search_similar(KEYS, VECTORS, ('q', 1), candidate_work_ids=set())
    assert result['status'] == 'ok'
    assert result['results'] == []


def test_filtered_top_k_counts_works_not_pages():
    result = search_similar(KEYS, VECTORS, ('q', 1), top_k=2, candidate_work_ids={'a', 'b', 'c'})
    assert [key for key, _ in result['results']] == [('a', 1), ('b', 1)]


def test_tag_and_unread_candidates_use_existing_normalization():
    from pixivvault_nicegui.discovery_similarity import SimilarityFilterIndex
    from pixivvault_nicegui.library_filters import LibraryFilters
    from pixivvault_nicegui.models import Artwork

    works = [Artwork('a', '', '', tags=('ＣＡＴ', 'blue'), viewed=False),
             Artwork('b', '', '', tags=('cat', 'blue', 'bad'), viewed=False),
             Artwork('c', '', '', tags=('cat', 'blue'), viewed=True),
             Artwork('d', '', '', tags=('cat',), viewed=None)]
    index = SimilarityFilterIndex(works)
    filters = LibraryFilters(include=frozenset({'CAT', 'blue'}),
                             exclude=frozenset({'bad'}), unread_only=True)
    assert index.candidates(filters) == {'a'}


def test_unread_unknown_matches_existing_library_contract():
    from pixivvault_nicegui.discovery_similarity import SimilarityFilterIndex
    from pixivvault_nicegui.library_filters import LibraryFilters
    from pixivvault_nicegui.models import Artwork

    index = SimilarityFilterIndex([Artwork('a', '', '', viewed=None),
                                   Artwork('b', '', '', viewed=True)])
    assert index.candidates(LibraryFilters(unread_only=True)) == {'a'}


def test_verified_page_allowlist_excludes_candidates_and_origin():
    allowed = {('q', 1), ('a', 2), ('b', 1)}
    result = search_similar(KEYS, VECTORS, ('q', 1), allowed_page_keys=allowed)
    assert [key for key, _ in result['results']] == [('a', 2), ('b', 1)]
    assert result['omitted_unverified'] == 3
    missing = search_similar(KEYS, VECTORS, ('q', 1), allowed_page_keys={('a', 1)})
    assert missing['status'] == 'no_query_embedding'


def test_saved_source_applies_candidate_and_page_constraints():
    import sqlite3
    import struct
    from pathlib import Path
    from threading import RLock
    from unittest.mock import patch
    from pixivvault_nicegui import similar_saved

    conn = sqlite3.connect(':memory:')
    conn.execute('CREATE TABLE work_embeddings (work_id TEXT, page INTEGER, kind TEXT, model TEXT, dim INTEGER, vec BLOB)')
    conn.executemany('INSERT INTO work_embeddings VALUES (?, ?, ?, ?, ?, ?)',
                     [(key[0], key[1], 'composition', similar_saved.MODEL, 2, struct.pack('<2f', *vector))
                      for key, vector in zip(KEYS, VECTORS)])
    source = object.__new__(similar_saved.SavedSimilaritySource)
    source.path = Path('C:/unused.sqlite')
    source._lock = RLock()
    source._closed = False
    source._signature = 1
    source._fingerprint = lambda: 1
    with patch.object(similar_saved.sqlite3, 'connect', return_value=conn):
        result = source.search('q', candidate_work_ids={'a', 'b'},
                               allowed_page_keys={('q', 1), ('a', 2), ('b', 1)})
    assert [key for key, _ in result['results']] == [('a', 2), ('b', 1)]
    assert result['omitted_unverified'] == 3


def test_combined_source_applies_same_constraints():
    import struct
    from types import SimpleNamespace
    from pixivvault_nicegui.managed_similarity import CombinedSimilaritySource, COMPOSITION, STYLE

    rows = [(key[0], key[1], 2, struct.pack('<2f', *vector))
            for key, vector in zip(KEYS, VECTORS)]

    class Index:
        def snapshot_rows(self, *_args, **_kwargs):
            return {COMPOSITION: rows, STYLE: ()}

        def owned_keys(self):
            return set()

    snapshot = SimpleNamespace(receipts=(), revision=1)
    writer = SimpleNamespace(catalog_snapshot=lambda **_kwargs: snapshot)
    source = CombinedSimilaritySource(None, Index(), writer=writer)
    result = source.search('q', candidate_work_ids={'a', 'b'},
                           allowed_page_keys={('q', 1), ('a', 2), ('b', 1)})
    assert [key for key, _ in result['results']] == [('a', 2), ('b', 1)]
    assert result['omitted_unverified'] == 3


def test_page_allowlist_requires_current_verified_generation():
    from types import SimpleNamespace
    from pixivvault_nicegui.discovery_similarity import verified_pages
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState, VERIFIED, PENDING, CORRUPT

    state = MediaVerificationState()
    state.mark('image', 'a', VERIFIED, generation=('a-receipt', 'a-sha'))
    state.mark('image', 'b', PENDING, generation=('b-receipt', 'b-sha'))
    state.mark('image', 'c', CORRUPT, generation=('c-receipt', 'c-sha'))
    state.mark('image', 'd', VERIFIED, generation=('old-receipt', 'old-sha'))
    state.mark('image', 'e', VERIFIED)  # A proof without an exact generation is insufficient.
    receipts = tuple((wid + '-receipt', {'work_id': wid}, wid + '-sha') for wid in 'abcde')
    snapshot = SimpleNamespace(receipts=receipts, source_pages={wid: (0, 2) for wid in 'abcde'})
    assert verified_pages(snapshot, state) == {('a', 1), ('a', 3)}
    assert verified_pages(snapshot, None) == set()


def test_search_coordinator_uses_verified_pages_and_rejects_stale_results():
    from types import SimpleNamespace
    from pixivvault_nicegui.discovery_similarity import VerifiedSimilaritySearch
    from pixivvault_nicegui.library_filters import LibraryFilters
    from pixivvault_nicegui.models import Artwork
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState, VERIFIED, PENDING

    verification = MediaVerificationState()
    verification.mark('image', 'q', VERIFIED, generation=('q-receipt', 'q-sha'))
    verification.mark('image', 'a', VERIFIED, generation=('a-receipt', 'a-sha'))
    verification.mark('image', 'b', PENDING, generation=('b-receipt', 'b-sha'))
    snapshot = SimpleNamespace(receipts=tuple((wid + '-receipt', {'work_id': wid}, wid + '-sha')
                                              for wid in 'qab'),
                               source_pages={wid: (0,) for wid in 'qab'}, revision='1')
    artworks = (Artwork('q', '', '', tags=('blue',)), Artwork('a', '', '', tags=('blue',)),
                Artwork('b', '', '', tags=('blue',)))
    library = SimpleNamespace(works=tuple(SimpleNamespace(artwork=art) for art in artworks))
    writer = SimpleNamespace(_media_verification=verification,
                             catalog_snapshot_tolerant=lambda **kwargs: snapshot)

    class Source:
        def search(self, work, page, **kwargs):
            assert kwargs['allowed_page_keys'] == {('q', 1), ('a', 1)}
            assert kwargs['candidate_work_ids'] == {'q', 'a'}
            return {'status': 'ok', 'results': [(('a', 1), .8)]}

    service = VerifiedSimilaritySearch(Source(), writer, lambda: library)
    result = service.search('q', 1, LibraryFilters(include=frozenset({'blue'})))
    assert result['results'] == [(('a', 1), .8)]
    assert result['query_verified'] is True

    class ChangedSource(Source):
        calls = 0

        def search(self, work, page, **kwargs):
            self.calls += 1
            if self.calls == 1:
                result = super().search(work, page, **kwargs)
                verification.mark('image', 'a', PENDING, generation=('a-receipt', 'a-sha'))
                return result
            assert kwargs['allowed_page_keys'] == {('q', 1)}
            assert kwargs['candidate_work_ids'] == {'q'}
            return {'status': 'ok', 'results': []}

    changed = ChangedSource()
    result = VerifiedSimilaritySearch(changed, writer, lambda: library).search(
        'q', 1, LibraryFilters(include=frozenset({'blue'})))
    assert changed.calls == 2 and result['results'] == [] and result['query_verified'] is True


def test_catalog_verified_subset_skips_pending_and_untracked_without_reading():
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import patch
    from pixivvault_nicegui import managed_downloads
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState, VERIFIED, PENDING

    state = MediaVerificationState()
    state.mark('image', '1', VERIFIED, generation=('receipt-1', 'sha-1'))
    state.mark('image', '2', PENDING, generation=('receipt-2', 'sha-2'))
    entries = {wid: {'work_id': wid, 'relative_receipt': 'receipt-' + wid, 'sha256': 'sha-' + wid}
               for wid in ('1', '2', '3')}
    catalog = {'entries': entries, 'exclusions': {}, 'revision': '1'}
    owner = object.__new__(managed_downloads.ManagedPixivDownloads)
    owner.closed = False
    owner.root = owner.outputs = owner.generation_outputs = Path('S:/unused')
    owner.legacy_quarantine = None
    owner.author_storage = None
    owner._media_verification = state
    owner._generations = SimpleNamespace(state_snapshot=lambda: catalog,
                                         _work_token=lambda _state, wid: wid)
    seen = []
    def receipt(relative, **_kwargs):
        seen.append(relative)
        wid = relative[-1]
        return {'work_id': wid, 'page_count': 1, 'files': [{'sha256': 'x'}]}, 'sha-' + wid
    owner._receipt = receipt
    with patch.object(managed_downloads, '_safe_path', lambda *_args, **_kwargs: None):
        snapshot = owner.catalog_snapshot_tolerant(verify_pages=False, verified_only=True)
    assert seen == ['receipt-1']
    assert [receipt['work_id'] for _, receipt, _ in snapshot.receipts] == ['1']
    assert snapshot.source_pages['1'] == (0,)


def test_combined_verified_search_uses_verified_subset_snapshot():
    import struct
    from types import SimpleNamespace
    from unittest.mock import patch
    from pixivvault_nicegui import managed_similarity
    from pixivvault_nicegui.managed_similarity import CombinedSimilaritySource, COMPOSITION, STYLE

    rows = [(key[0], key[1], 2, struct.pack('<2f', *vector))
            for key, vector in zip(KEYS, VECTORS)]
    class Index:
        def snapshot_rows(self, *_args, **_kwargs):
            return {COMPOSITION: rows, STYLE: ()}
        def owned_keys(self):
            return set()
    snapshot = SimpleNamespace(receipts=(), revision=1)
    calls = []
    def tolerant(**kwargs):
        calls.append(kwargs)
        return snapshot
    writer = SimpleNamespace(catalog_snapshot_tolerant=tolerant)
    source = CombinedSimilaritySource(None, Index(), writer=writer)
    with patch.object(managed_similarity, 'decode_embeddings_pages', side_effect=AssertionError('full matrix')):
        result = source.search('q', allowed_page_keys={('q', 1), ('a', 2)}, verified_only=True)
    assert [key for key, _ in result['results']] == [('a', 2)]
    assert calls == [{'verify_pages': False, 'verified_only': True}] * 2


def test_search_coordinator_shows_only_verified_tag_options():
    from types import SimpleNamespace
    from pixivvault_nicegui.discovery_similarity import VerifiedSimilaritySearch
    from pixivvault_nicegui.models import Artwork
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState, VERIFIED, PENDING

    state = MediaVerificationState()
    state.mark('image', '1', VERIFIED, generation=('r1', 's1'))
    state.mark('image', '2', PENDING, generation=('r2', 's2'))
    catalog = SimpleNamespace(receipts=(('r1', {'work_id': '1'}, 's1'), ('r2', {'work_id': '2'}, 's2')),
                              source_pages={'1': (0,), '2': (0,)}, revision='v1')
    library = SimpleNamespace(works=(SimpleNamespace(artwork=Artwork('1', '', '', tags=('Cat',))),
                                     SimpleNamespace(artwork=Artwork('2', '', '', tags=('secret',)))))
    writer = SimpleNamespace(_media_verification=state, catalog_snapshot_tolerant=lambda **kwargs: catalog)
    search = VerifiedSimilaritySearch(None, writer, lambda: library)
    assert search.available_tags() == ['Cat']
    assert search.page_available('1', 1)
    assert not search.page_available('2', 1)


def test_block_search_matches_legacy_page_ranking_and_filtered_ranking():
    import struct
    from pixivvault_nicegui.similar_saved import search_similar_encoded
    rows = [(key[0], key[1], 2, struct.pack('<2f', *vector))
            for key, vector in zip(KEYS, VECTORS)]
    allowed = {('q', 1), ('q', 2), ('a', 1), ('a', 2), ('b', 1), ('c', 1)}
    for candidates in (None, {'a', 'b', 'c'}, set()):
        expected = search_similar(KEYS, VECTORS, ('q', 1), top_k=2,
                                  candidate_work_ids=candidates, allowed_page_keys=allowed)
        assert search_similar_encoded(rows, ('q', 1), top_k=2,
                                      candidate_work_ids=candidates, allowed_page_keys=allowed) == expected


def test_block_search_rejects_duplicate_valid_page_keys():
    import struct
    import pytest
    from pixivvault_nicegui.similar_saved import search_similar_encoded
    blob = struct.pack('<2f', 1., 0.)
    with pytest.raises(ValueError, match='duplicate embedding identity'):
        search_similar_encoded([('q', 1, 2, blob), ('q', 1, 2, blob)], ('q', 1))


def test_verified_saved_source_ranks_without_materializing_vector_matrix():
    import sqlite3
    import struct
    from pathlib import Path
    from threading import RLock
    from unittest.mock import patch
    from pixivvault_nicegui import similar_saved

    conn = sqlite3.connect(':memory:')
    conn.execute('CREATE TABLE work_embeddings (work_id TEXT, page INTEGER, kind TEXT, model TEXT, dim INTEGER, vec BLOB)')
    conn.executemany('INSERT INTO work_embeddings VALUES (?, ?, ?, ?, ?, ?)',
                     [(key[0], key[1], 'composition', similar_saved.MODEL, 2, struct.pack('<2f', *vector))
                      for key, vector in zip(KEYS, VECTORS)])
    source = object.__new__(similar_saved.SavedSimilaritySource)
    source.path = Path('C:/unused.sqlite')
    source._lock = RLock()
    source._closed = False
    source._signature = 1
    source._fingerprint = lambda: 1
    with (patch.object(similar_saved.sqlite3, 'connect', return_value=conn),
          patch.object(similar_saved, 'decode_embeddings_pages', side_effect=AssertionError('full matrix'))):
        result = source.search('q', verified_only=True,
                               allowed_page_keys={('q', 1), ('a', 1), ('a', 2), ('b', 1)})
    assert [key for key, _ in result['results']] == [('a', 1), ('a', 2), ('b', 1)]


def test_block_search_ties_cutoffs_and_same_work_match_existing_order():
    import random
    import struct
    from pixivvault_nicegui.similar_saved import search_similar_encoded
    rng = random.Random(12)
    for _ in range(100):
        keys = list(dict.fromkeys([('q', 1)] + [
            ('q' if i < 3 else str(i // 3), 1 + i % 3) for i in range(1, 30)]))
        vectors = [(1., 0.)] + [(rng.choice([.3, .5, .7, .9, 1.]), 0.) for _ in keys[1:]]
        rows = [(wid, page, 2, struct.pack('<2f', *vector))
                for (wid, page), vector in zip(keys, vectors)]
        vectors = [struct.unpack('<2f', row[3]) for row in rows]
        candidates = rng.choice([None, set(), {str(i) for i in range(rng.randint(0, 10))}])
        allowed = rng.choice([None, set(keys[::2]), set(keys)])
        top_k = rng.randint(1, 7)
        assert search_similar_encoded(rows, ('q', 1), top_k=top_k,
                                      candidate_work_ids=candidates, allowed_page_keys=allowed) == (
            search_similar(keys, vectors, ('q', 1), top_k=top_k,
                           candidate_work_ids=candidates, allowed_page_keys=allowed))


def _unit_blob_1024(rng, *, base=None, weight=0.0):
    import math
    import struct
    raw = [rng.gauss(0.0, 1.0) for _ in range(1024)]
    raw_norm = math.sqrt(sum(v * v for v in raw))
    vec = [v / raw_norm for v in raw]
    if base is not None and weight > 0.0:
        orth = math.sqrt(max(0.0, 1.0 - weight * weight))
        vec = [weight * b + orth * v for b, v in zip(base, vec)]
        norm = math.sqrt(sum(v * v for v in vec))
        vec = [v / norm for v in vec]
    blob = struct.pack('<1024f', *vec)
    return blob, struct.unpack('<1024f', blob)


def _make_memory_managed_index(entries):
    """Numeric-only in-memory ManagedSimilarityIndex stub (no images/media)."""
    import sqlite3
    from threading import RLock
    from types import SimpleNamespace
    from pixivvault_nicegui.managed_similarity import (
        ManagedSimilarityIndex, MODEL, EGARA_BB_SHA256,
    )
    con = sqlite3.connect(':memory:', isolation_level=None, check_same_thread=False)
    con.executescript(
        'CREATE TABLE pages(work_id TEXT,page INTEGER,model TEXT,source_sha256 TEXT,'
        'receipt_sha256 TEXT,model_sha256 TEXT,PRIMARY KEY(work_id,page,model));'
        'CREATE TABLE work_embeddings(work_id TEXT,kind TEXT,model TEXT,page INTEGER,'
        'dim INTEGER,vec BLOB,PRIMARY KEY(work_id,kind,model,page));'
        'CREATE TABLE legacy_provenance(work_id TEXT,page INTEGER,model TEXT,'
        'db_sha256 TEXT,PRIMARY KEY(work_id,page,model));'
        'CREATE TABLE legacy_cpu_adoption(work_id TEXT,page INTEGER,model TEXT,'
        'db_sha256 TEXT,media_token TEXT,PRIMARY KEY(work_id,page,model));'
    )
    con.execute('BEGIN')
    pages_by_work = {}
    for wid, page, kind, blob in entries:
        pages_by_work.setdefault(wid, set()).add(page - 1)
        con.execute('INSERT OR REPLACE INTO pages VALUES(?,?,?,?,?,?)',
                    (wid, page, MODEL, 'img-' + wid, 'rec-' + wid, EGARA_BB_SHA256))
        con.execute('INSERT OR REPLACE INTO work_embeddings VALUES(?,?,?,?,?,?)',
                    (wid, kind, MODEL, page, 1024, blob))
    con.execute('COMMIT')
    receipts = []
    source_pages = {}
    for wid, pset in sorted(pages_by_work.items()):
        max_p = max(pset)
        files = [{'sha256': 'img-' + wid} for _ in range(max_p + 1)]
        receipts.append(('r-' + wid, {'work_id': wid, 'files': files}, 'rec-' + wid))
        source_pages[wid] = tuple(sorted(pset))
    snapshot = SimpleNamespace(receipts=tuple(receipts), source_pages=source_pages, revision='rev1')
    index = object.__new__(ManagedSimilarityIndex)
    index._conn = con
    index._lock = RLock()
    index._check = lambda: None
    index._mutation_version = 0
    return index, snapshot, con


def test_random_1024d_unit_vectors_equivalence_cold_warm_and_streaming():
    import random
    from types import SimpleNamespace
    from pixivvault_nicegui.managed_similarity import (
        CombinedSimilaritySource, COMPOSITION, STYLE,
    )
    rng = random.Random(20261222)
    q_blob, q_vec = _unit_blob_1024(rng)
    entries = []
    comp_keys, comp_vecs = [], []
    # Mix of strongly correlated (>0.50), boundary, duplicate-work pages, and uncorrelated unit vectors.
    spec = [('1', 1, 1.0), ('1', 2, 0.85), ('1', 3, 0.25)]
    for i in range(2, 60):
        w = 0.8 if i % 4 == 0 else (0.6 if i % 4 == 1 else 0.0)
        spec.append((str(i), 1, w))
        if i % 3 == 0:
            spec.append((str(i), 2, max(0.0, w - 0.1)))
    for wid, page, weight in spec:
        if (wid, page) == ('1', 1):
            blob, vec = q_blob, q_vec
        else:
            blob, vec = _unit_blob_1024(rng, base=q_vec, weight=weight)
        entries.append((wid, page, COMPOSITION, blob))
        entries.append((wid, page, STYLE, blob))
        comp_keys.append((wid, page))
        comp_vecs.append(vec)
    # Sort reference keys/vecs in canonical (str(wid), page) SQL order.
    order = sorted(range(len(comp_keys)), key=lambda i: comp_keys[i])
    ref_keys = [comp_keys[i] for i in order]
    ref_vecs = [comp_vecs[i] for i in order]

    index, snapshot, con = _make_memory_managed_index(entries)
    try:
        writer = SimpleNamespace(catalog_snapshot_tolerant=lambda **_: snapshot)
        cached_source = CombinedSimilaritySource(None, index, writer=writer)
        streaming_source = CombinedSimilaritySource(None, index, writer=writer, cache_max_bytes=1)
        all_allowed = set(ref_keys)
        partial_allowed = {k for idx, k in enumerate(ref_keys) if k == ('1', 1) or idx % 5 != 0}
        for allowed in (all_allowed, partial_allowed):
            for candidates in (None, set(), {str(i) for i in range(2, 40, 2)}, {'2', '4', '8'}):
                expected = dict(search_similar(ref_keys, ref_vecs, ('1', 1),
                                               candidate_work_ids=candidates,
                                               allowed_page_keys=allowed),
                                kind=COMPOSITION)
                cold = CombinedSimilaritySource(None, index, writer=writer).search(
                    '1', candidate_work_ids=candidates, allowed_page_keys=allowed, verified_only=True)
                warm1 = cached_source.search(
                    '1', candidate_work_ids=candidates, allowed_page_keys=allowed, verified_only=True)
                warm2 = cached_source.search(
                    '1', candidate_work_ids=candidates, allowed_page_keys=allowed, verified_only=True)
                streamed = streaming_source.search(
                    '1', candidate_work_ids=candidates, allowed_page_keys=allowed, verified_only=True)
                assert cold == expected
                assert warm1 == expected
                assert warm2 == expected
                assert streamed == expected
        assert streaming_source._cache is None
        assert cached_source._cache is not None
    finally:
        con.close()


def test_generation_cache_reuses_and_invalidates_on_generation_or_commit(monkeypatch):
    import random
    from types import SimpleNamespace
    from pixivvault_nicegui.managed_similarity import (
        CombinedSimilaritySource, COMPOSITION, STYLE,
    )
    rng = random.Random(99)
    q_blob, q_vec = _unit_blob_1024(rng)
    a_blob, _ = _unit_blob_1024(rng, base=q_vec, weight=0.9)
    b_blob, _ = _unit_blob_1024(rng, base=q_vec, weight=0.8)
    entries = [
        ('1', 1, COMPOSITION, q_blob), ('1', 1, STYLE, q_blob),
        ('2', 1, COMPOSITION, a_blob), ('2', 1, STYLE, a_blob),
        ('3', 1, COMPOSITION, b_blob), ('3', 1, STYLE, b_blob),
    ]
    index, snapshot, con = _make_memory_managed_index(entries)
    try:
        state = {'snapshot': snapshot}
        writer = SimpleNamespace(catalog_snapshot_tolerant=lambda **_: state['snapshot'])
        source = CombinedSimilaritySource(None, index, writer=writer)
        allowed = {('1', 1), ('2', 1), ('3', 1)}
        scan_calls = []
        original_iter = index.iter_validated_blocks
        def counted_iter(*args, **kwargs):
            scan_calls.append(1)
            return original_iter(*args, **kwargs)
        monkeypatch.setattr(index, 'iter_validated_blocks', counted_iter)

        first = source.search('1', allowed_page_keys=allowed, verified_only=True)
        second = source.search('1', allowed_page_keys=allowed, verified_only=True)
        assert len(scan_calls) == 1
        assert first == second
        assert [k for k, _ in first['results']] == [('2', 1), ('3', 1)]

        # Narrowing verified allowlist excludes ('2', 1) even on warm cache hit.
        narrowed = source.search('1', allowed_page_keys={('1', 1), ('3', 1)}, verified_only=True)
        assert [k for k, _ in narrowed['results']] == [('3', 1)]
        assert narrowed['omitted_unverified'] == 1
        assert len(scan_calls) == 1

        # Generation change invalidates cache and triggers a fresh validated scan.
        state['snapshot'] = SimpleNamespace(
            receipts=tuple(r for r in snapshot.receipts if r[1]['work_id'] != '2'),
            source_pages={k: v for k, v in snapshot.source_pages.items() if k != '2'},
            revision='rev2',
        )
        after_rev = source.search('1', allowed_page_keys={('1', 1), ('3', 1)}, verified_only=True)
        assert len(scan_calls) == 2
        assert [k for k, _ in after_rev['results']] == [('3', 1)]
        assert after_rev['omitted_unverified'] == 0

        # Managed index mutation invalidates cache too.
        index._mutation_version += 1
        source.search('1', allowed_page_keys={('1', 1), ('3', 1)}, verified_only=True)
        assert len(scan_calls) == 3
    finally:
        con.close()


def test_cancellation_aborts_inflight_and_superseded_searches(monkeypatch):
    import random
    import threading
    import pytest
    from types import SimpleNamespace
    from pixivvault_nicegui.managed_similarity import (
        CombinedSimilaritySource, COMPOSITION, STYLE,
    )
    from pixivvault_nicegui.similar_saved import SearchCancelled

    rng = random.Random(101)
    q_blob, q_vec = _unit_blob_1024(rng)
    entries = [('1', 1, COMPOSITION, q_blob), ('1', 1, STYLE, q_blob)]
    for i in range(2, 20):
        b, _ = _unit_blob_1024(rng, base=q_vec, weight=0.8)
        entries.extend([(str(i), 1, COMPOSITION, b), (str(i), 1, STYLE, b)])
    index, snapshot, con = _make_memory_managed_index(entries)
    try:
        writer = SimpleNamespace(catalog_snapshot_tolerant=lambda **_: snapshot)
        allowed = {(str(i), 1) for i in range(1, 20)}

        # 1. Explicit cancellation callback aborts immediately.
        source = CombinedSimilaritySource(None, index, writer=writer)
        with pytest.raises(SearchCancelled):
            source.search('1', allowed_page_keys=allowed, verified_only=True, cancelled=lambda: True)

        # 2. A newer search supersedes an older in-flight search.
        entered = threading.Event()
        release = threading.Event()
        original_iter = index.iter_validated_blocks

        def paused_first_chunk(*args, **kwargs):
            gen = original_iter(*args, **kwargs)
            first_yield = True
            for item in gen:
                if first_yield and not entered.is_set():
                    first_yield = False
                    entered.set()
                    release.wait(timeout=5.0)
                yield item

        monkeypatch.setattr(index, 'iter_validated_blocks', paused_first_chunk)
        source2 = CombinedSimilaritySource(None, index, writer=writer, cache_max_bytes=1)
        errors = []
        def old_search():
            try:
                source2.search('1', allowed_page_keys=allowed, verified_only=True)
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=old_search)
        thread.start()
        assert entered.wait(timeout=5.0)
        # Start newer search which increments _search_seq; release older thread.
        new_result_holder = []
        def new_search():
            new_result_holder.append(source2.search('1', allowed_page_keys=allowed, verified_only=True))
        t2 = threading.Thread(target=new_search)
        t2.start()
        # Wait until _search_seq advances, then release older thread.
        deadline = 0
        while source2._search_seq < 2 and deadline < 500:
            threading.Event().wait(0.005)
            deadline += 1
        release.set()
        thread.join(timeout=5.0)
        t2.join(timeout=5.0)
        assert len(errors) == 1 and isinstance(errors[0], SearchCancelled)
        assert len(new_result_holder) == 1 and new_result_holder[0]['status'] == 'ok'
    finally:
        con.close()


def test_corrupt_managed_vector_still_rejected_in_chunked_scan():
    import random
    import struct
    import pytest
    from types import SimpleNamespace
    from pixivvault_nicegui.managed_similarity import (
        CombinedSimilaritySource, ManagedSimilarityError, COMPOSITION, STYLE,
    )
    rng = random.Random(7)
    q_blob, _ = _unit_blob_1024(rng)
    for bad_blob in (
        struct.pack('<1024f', *([2.0] + [0.0] * 1023)),       # norm = 4.0 (invalid)
        struct.pack('<1024f', *([float('nan')] + [0.0] * 1023)),  # NaN
        struct.pack('<1024f', *([float('inf')] + [0.0] * 1023)),  # Inf
        b'\x00' * 16,                                             # wrong byte length
    ):
        entries = [
            ('1', 1, COMPOSITION, q_blob), ('1', 1, STYLE, q_blob),
            ('2', 1, COMPOSITION, bad_blob), ('2', 1, STYLE, q_blob),
        ]
        index, snapshot, con = _make_memory_managed_index(entries)
        try:
            writer = SimpleNamespace(catalog_snapshot_tolerant=lambda **_: snapshot)
            source = CombinedSimilaritySource(None, index, writer=writer)
            with pytest.raises(ManagedSimilarityError):
                source.search('1', allowed_page_keys={('1', 1), ('2', 1)}, verified_only=True)
        finally:
            con.close()


def test_combined_frozen_and_managed_streaming_matches_reference(tmp_path):
    import random
    import sqlite3
    from types import SimpleNamespace
    from pixivvault_nicegui.managed_similarity import (
        CombinedSimilaritySource, COMPOSITION, STYLE, MODEL,
    )
    rng = random.Random(314)
    q_blob, q_vec = _unit_blob_1024(rng)
    m_blob, m_vec = _unit_blob_1024(rng, base=q_vec, weight=0.9)
    old_only_blob, old_only_vec = _unit_blob_1024(rng, base=q_vec, weight=0.8)
    replaced_blob, _ = _unit_blob_1024(rng, base=q_vec, weight=0.99)

    frozen = tmp_path / 'frozen.sqlite'
    fcon = sqlite3.connect(frozen)
    fcon.execute('CREATE TABLE work_embeddings(work_id TEXT,kind TEXT,model TEXT,page INTEGER,dim INTEGER,vec BLOB)')
    fcon.executemany('INSERT INTO work_embeddings VALUES(?,?,?,?,?,?)', [
        ('2', COMPOSITION, MODEL, 1, 1024, replaced_blob),  # replaced by managed work '2'
        ('2', STYLE, MODEL, 1, 1024, replaced_blob),
        ('3', COMPOSITION, MODEL, 1, 1024, old_only_blob),  # kept from frozen DB
        ('3', STYLE, MODEL, 1, 1024, old_only_blob),
    ])
    fcon.commit()
    fcon.close()

    index, snapshot, con = _make_memory_managed_index([
        ('1', 1, COMPOSITION, q_blob), ('1', 1, STYLE, q_blob),
        ('2', 1, COMPOSITION, m_blob), ('2', 1, STYLE, m_blob),
    ])
    try:
        writer = SimpleNamespace(catalog_snapshot_tolerant=lambda **_: snapshot)
        allowed = {('1', 1), ('2', 1), ('3', 1)}
        expected = dict(search_similar(
            [('1', 1), ('2', 1), ('3', 1)], [q_vec, m_vec, old_only_vec],
            ('1', 1), allowed_page_keys=allowed), kind=COMPOSITION)
        source = CombinedSimilaritySource(frozen, index, writer=writer)
        try:
            cold = source.search('1', allowed_page_keys=allowed, verified_only=True)
            warm = source.search('1', allowed_page_keys=allowed, verified_only=True)
            assert cold == expected
            assert warm == expected
        finally:
            source.close()
        stream = CombinedSimilaritySource(frozen, index, writer=writer, cache_max_bytes=1)
        try:
            assert stream.search('1', allowed_page_keys=allowed, verified_only=True) == expected
            assert stream._cache is None
        finally:
            stream.close()
    finally:
        con.close()


def test_author_search_and_style_fallback_equivalence():
    import random
    from types import SimpleNamespace
    from pixivvault_nicegui.managed_similarity import (
        CombinedSimilaritySource, COMPOSITION, STYLE,
    )
    rng = random.Random(2026)
    q_blob, q_vec = _unit_blob_1024(rng)
    a_blob, a_vec = _unit_blob_1024(rng, base=q_vec, weight=0.9)
    b_blob, b_vec = _unit_blob_1024(rng, base=q_vec, weight=0.7)
    # Work '1' only has STYLE embedding; '2' and '3' have both.
    entries = [
        ('1', 1, STYLE, q_blob),
        ('2', 1, COMPOSITION, a_blob), ('2', 1, STYLE, a_blob),
        ('3', 1, COMPOSITION, b_blob), ('3', 1, STYLE, b_blob),
    ]
    index, snapshot, con = _make_memory_managed_index(entries)
    try:
        writer = SimpleNamespace(catalog_snapshot_tolerant=lambda **_: snapshot)
        allowed = {('1', 1), ('2', 1), ('3', 1)}
        expected_style = dict(search_similar(
            [('1', 1), ('2', 1), ('3', 1)], [q_vec, a_vec, b_vec],
            ('1', 1), allowed_page_keys=allowed), kind=STYLE)
        source = CombinedSimilaritySource(None, index, writer=writer)
        cold = source.search('1', allowed_page_keys=allowed, verified_only=True)
        warm = source.search('1', allowed_page_keys=allowed, verified_only=True)
        assert cold == expected_style
        assert warm == expected_style

        # Author search: representative '999' has no embedding, falls back to '1' (STYLE).
        chosen, res = source.search_author(('999', '1', '2'), '999',
                                           allowed_page_keys=allowed, verified_only=True)
        assert chosen == '1'
        assert res == expected_style
    finally:
        con.close()


def test_saved_similarity_source_cache_streaming_and_cancellation(tmp_path):
    import random
    import sqlite3
    import pytest
    from pixivvault_nicegui.similar_saved import SavedSimilaritySource, SearchCancelled, MODEL

    rng = random.Random(555)
    q_blob, q_vec = _unit_blob_1024(rng)
    a_blob, a_vec = _unit_blob_1024(rng, base=q_vec, weight=0.9)
    b_blob, b_vec = _unit_blob_1024(rng, base=q_vec, weight=0.75)

    db_path = tmp_path / 'saved.sqlite'
    con = sqlite3.connect(db_path)
    con.execute('CREATE TABLE work_embeddings(work_id TEXT,kind TEXT,model TEXT,page INTEGER,dim INTEGER,vec BLOB)')
    con.executemany('INSERT INTO work_embeddings VALUES(?,?,?,?,?,?)', [
        ('1', 'composition', MODEL, 1, 1024, q_blob),
        ('2', 'composition', MODEL, 1, 1024, a_blob),
        ('3', 'composition', MODEL, 1, 1024, b_blob),
    ])
    con.commit()
    con.close()

    allowed = {('1', 1), ('2', 1), ('3', 1)}
    expected = dict(search_similar(
        [('1', 1), ('2', 1), ('3', 1)], [q_vec, a_vec, b_vec],
        ('1', 1), allowed_page_keys=allowed), kind='composition')

    src = SavedSimilaritySource(db_path)
    try:
        assert src.search('1', allowed_page_keys=allowed, verified_only=True) == expected
        assert src._cache is not None
        assert src.search('1', allowed_page_keys=allowed, verified_only=True) == expected
        with pytest.raises(SearchCancelled):
            src.search('1', allowed_page_keys=allowed, verified_only=True, cancelled=lambda: True)
        src._cache = None
        src._cache_max_bytes = 1
        assert src.search('1', allowed_page_keys=allowed, verified_only=True) == expected
        assert src._cache is None
    finally:
        src.close()
        assert src._cache is None


def test_verified_similarity_search_early_tag_unread_filter_and_cancel(monkeypatch):
    import random
    import pytest
    from types import SimpleNamespace
    from pixivvault_nicegui import similar_saved
    from pixivvault_nicegui.discovery_similarity import VerifiedSimilaritySearch
    from pixivvault_nicegui.library_filters import LibraryFilters
    from pixivvault_nicegui.managed_similarity import CombinedSimilaritySource, COMPOSITION, STYLE
    from pixivvault_nicegui.models import Artwork
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState, VERIFIED

    rng = random.Random(888)
    q_blob, q_vec = _unit_blob_1024(rng)
    entries = [('1', 1, COMPOSITION, q_blob), ('1', 1, STYLE, q_blob)]
    artworks = [Artwork('1', '', '', tags=('blue',), viewed=False)]
    for i in range(2, 50):
        b, _ = _unit_blob_1024(rng, base=q_vec, weight=0.85)
        entries.extend([(str(i), 1, COMPOSITION, b), (str(i), 1, STYLE, b)])
        tags = ('blue',) if i in (2, 3) else ('red',)
        viewed = (i == 3)  # '3' is viewed, so only '2' survives tag='blue' + unread_only=True.
        artworks.append(Artwork(str(i), '', '', tags=tags, viewed=viewed))

    index, snapshot, con = _make_memory_managed_index(entries)
    try:
        state = MediaVerificationState()
        for relative, receipt, digest in snapshot.receipts:
            state.mark('image', receipt['work_id'], VERIFIED, generation=(relative, digest))
        library = SimpleNamespace(works=tuple(SimpleNamespace(artwork=art) for art in artworks))
        writer = SimpleNamespace(_media_verification=state,
                                 catalog_snapshot_tolerant=lambda **_: snapshot)
        source = CombinedSimilaritySource(None, index, writer=writer)
        service = VerifiedSimilaritySearch(source, writer, lambda: library)
        # Warm cache once so we can verify early candidate scoring count on warm search.
        unfiltered = service.search('1', 1, LibraryFilters())
        assert unfiltered['status'] == 'ok' and len(unfiltered['results']) == 30

        scored = []
        orig_score = similar_saved._score_block
        def count_score(block_vecs, query_vec, dim, *, indices=None, np_mod=None):
            scored.append(len(indices) if indices is not None else len(block_vecs) // dim)
            return orig_score(block_vecs, query_vec, dim, indices=indices, np_mod=np_mod)
        monkeypatch.setattr(similar_saved, '_score_block', count_score)

        filters = LibraryFilters(include=frozenset({'blue'}), unread_only=True)
        filtered = service.search('1', 1, filters)
        assert [k for k, _ in filtered['results']] == [('2', 1)]
        assert sum(scored) == 1

        with pytest.raises(similar_saved.SearchCancelled):
            service.search('1', 1, filters, cancelled=lambda: True)
    finally:
        con.close()


def _three_work_index():
    import random
    from pixivvault_nicegui.managed_similarity import COMPOSITION, STYLE
    rng = random.Random(7)
    q_blob, q_vec = _unit_blob_1024(rng)
    a_blob, _ = _unit_blob_1024(rng, base=q_vec, weight=0.9)
    b_blob, _ = _unit_blob_1024(rng, base=q_vec, weight=0.8)
    return _make_memory_managed_index([
        ('1', 1, COMPOSITION, q_blob), ('1', 1, STYLE, q_blob),
        ('2', 1, COMPOSITION, a_blob), ('2', 1, STYLE, a_blob),
        ('3', 1, COMPOSITION, b_blob), ('3', 1, STYLE, b_blob),
    ])


def test_page_analysed_after_the_read_does_not_fail_the_search(monkeypatch):
    """Background analysis commits pages while the user searches (live run 12-23)."""
    from types import SimpleNamespace
    from pixivvault_nicegui.managed_similarity import CombinedSimilaritySource
    index, snapshot, con = _three_work_index()
    try:
        writer = SimpleNamespace(catalog_snapshot_tolerant=lambda **_: snapshot)
        source = CombinedSimilaritySource(None, index, writer=writer)
        allowed = {('1', 1), ('2', 1), ('3', 1)}
        scans = []
        original_iter = index.iter_validated_blocks
        def iter_then_commit(*args, **kwargs):
            scans.append(1)
            yield from original_iter(*args, **kwargs)
            index._mutation_version += 1   # the worker commits right after the read
        monkeypatch.setattr(index, 'iter_validated_blocks', iter_then_commit)
        first = source.search('1', allowed_page_keys=allowed, verified_only=True)
        assert [k for k, _ in first['results']] == [('2', 1), ('3', 1)]
        assert source._cache is None          # a moved snapshot never seeds the cache
        source.search('1', allowed_page_keys=allowed, verified_only=True)
        assert len(scans) == 2
    finally:
        con.close()


def test_catalog_revision_moving_once_is_retried():
    from types import SimpleNamespace
    from pixivvault_nicegui.managed_similarity import CombinedSimilaritySource
    index, snapshot, con = _three_work_index()
    try:
        calls = []
        moved = SimpleNamespace(receipts=snapshot.receipts, source_pages=snapshot.source_pages,
                                revision='rev2')
        def catalog(**_):
            calls.append(1)
            return snapshot if len(calls) == 1 else moved   # a download lands mid-search once
        source = CombinedSimilaritySource(None, index, writer=SimpleNamespace(catalog_snapshot_tolerant=catalog))
        result = source.search('1', allowed_page_keys={('1', 1), ('2', 1), ('3', 1)}, verified_only=True)
        assert [k for k, _ in result['results']] == [('2', 1), ('3', 1)]
    finally:
        con.close()


def test_catalog_that_keeps_moving_still_reports_source_error():
    import itertools
    import pytest
    from types import SimpleNamespace
    from pixivvault_nicegui.managed_similarity import CombinedSimilaritySource, _SOURCE_CHANGED_ATTEMPTS
    from pixivvault_nicegui.similar_saved import SimilaritySourceError
    index, snapshot, con = _three_work_index()
    try:
        counter = itertools.count()
        def catalog(**_):
            return SimpleNamespace(receipts=snapshot.receipts, source_pages=snapshot.source_pages,
                                   revision=f'rev{next(counter)}')
        source = CombinedSimilaritySource(None, index, writer=SimpleNamespace(catalog_snapshot_tolerant=catalog))
        with pytest.raises(SimilaritySourceError):
            source.search('1', allowed_page_keys={('1', 1), ('2', 1), ('3', 1)}, verified_only=True)
        assert next(counter) == 2 * _SOURCE_CHANGED_ATTEMPTS
    finally:
        con.close()


def test_retry_never_supersedes_a_newer_search():
    """A retried search keeps its own sequence number (Dots review 12-23)."""
    import pytest
    from types import SimpleNamespace
    from pixivvault_nicegui.managed_similarity import CombinedSimilaritySource
    from pixivvault_nicegui.similar_saved import SearchCancelled
    index, snapshot, con = _three_work_index()
    try:
        calls = []
        moved = SimpleNamespace(receipts=snapshot.receipts, source_pages=snapshot.source_pages,
                                revision='rev2')
        def catalog(**_):
            calls.append(1)
            if len(calls) == 2:
                source._search_seq += 1          # a newer search is accepted meanwhile
                return moved                     # and this one has to retry
            return snapshot
        source = CombinedSimilaritySource(None, index, writer=SimpleNamespace(catalog_snapshot_tolerant=catalog))
        with pytest.raises(SearchCancelled):
            source.search('1', allowed_page_keys={('1', 1), ('2', 1), ('3', 1)}, verified_only=True)
        assert source._search_seq == 2           # the retry did not take the newer search's turn
    finally:
        con.close()
