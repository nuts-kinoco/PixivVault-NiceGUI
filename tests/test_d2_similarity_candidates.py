"""The D2 filtered ranking uses the same score order as saved similarity."""

from pixivvault_nicegui.similar_saved import search_similar


KEYS = [('q', 1), ('q', 2), ('a', 1), ('a', 2), ('b', 1), ('c', 1)]
VECTORS = [(1., 0.), (1., 0.), (.9, 0.), (.8, 0.), (.7, 0.), (.6, 0.)]


def test_encoded_filtered_search_avoids_scoring_other_works(monkeypatch):
    import struct
    from pixivvault_nicegui import similar_saved

    rows = [('q', 1, 2, struct.pack('<2f', 1., 0.))]
    rows += [(str(i), 1, 2, struct.pack('<2f', .8, 0.)) for i in range(100)]
    calls = []
    original = similar_saved.math.fsum
    def counted(values):
        calls.append(1)
        return original(values)
    monkeypatch.setattr(similar_saved.math, 'fsum', counted)
    result = similar_saved.search_similar_encoded(rows, ('q', 1), candidate_work_ids={'1'})
    assert [key for key, _ in result['results']] == [('1', 1)]
    assert len(calls) == 1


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
    import pytest
    from pixivvault_nicegui.discovery_similarity import VerifiedSimilaritySearch
    from pixivvault_nicegui.library_filters import LibraryFilters
    from pixivvault_nicegui.models import Artwork
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState, VERIFIED, PENDING
    from pixivvault_nicegui.similar_saved import SimilaritySourceError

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
        def search(self, work, page, **kwargs):
            result = super().search(work, page, **kwargs)
            verification.mark('image', 'a', PENDING, generation=('a-receipt', 'a-sha'))
            return result

    with pytest.raises(SimilaritySourceError):
        VerifiedSimilaritySearch(ChangedSource(), writer, lambda: library).search(
            'q', 1, LibraryFilters(include=frozenset({'blue'})))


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
