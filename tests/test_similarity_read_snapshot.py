"""One search = one index read snapshot, while analysis keeps writing (12-24 redesign).

Synthetic numeric index only: work IDs and float32 unit vectors, no images.
"""
from contextlib import closing
from hashlib import sha256
import math
import random
import sqlite3
import struct
import threading
import time
from threading import RLock
from types import SimpleNamespace

import pytest

from pixivvault_nicegui.discovery_similarity import VerifiedSimilaritySearch
from pixivvault_nicegui.legacy_similarity_inputs import LegacySimilarityInputs
from pixivvault_nicegui.library_filters import LibraryFilters
from pixivvault_nicegui.managed_similarity import (
    COMPOSITION, EGARA_BB_SHA256, MODEL, STYLE, CombinedSimilaritySource, ManagedSimilarityIndex,
)
from pixivvault_nicegui.saved_media_guard import CORRUPT, VERIFIED, MediaVerificationState
from pixivvault_nicegui.similar_saved import SavedSimilaritySource, SearchCancelled, SimilaritySourceError

ANALYSABLE = ('no_query_embedding', 'empty_pool')
AUTHOR_BASE = 500000
OTHER_BASE = 100000
NO_FILTERS = LibraryFilters()


def _img(wid, page):
    return sha256(f'img-{wid}-{page}'.encode()).hexdigest()


def _rec(wid):
    return sha256(f'rec-{wid}'.encode()).hexdigest()


class _Vectors:
    """Unit vectors with a chosen cosine to one base vector (pure Python, no numpy)."""

    def __init__(self, seed=11, pool=48):
        rng = random.Random(seed)
        self.rng = random.Random(seed + 1)
        self.base = self._unit([rng.gauss(0, 1) for _ in range(1024)])
        self.noise = []
        for _ in range(pool):
            raw = [rng.gauss(0, 1) for _ in range(1024)]
            dot = sum(a * b for a, b in zip(raw, self.base))
            self.noise.append(self._unit([a - dot * b for a, b in zip(raw, self.base)]))
        self._cache = {}

    @staticmethod
    def _unit(vec):
        norm = math.sqrt(sum(v * v for v in vec))
        return [v / norm for v in vec]

    def blob(self, weight=0.9):
        pick = self.rng.randrange(len(self.noise))
        key = (weight, pick)
        if key not in self._cache:
            orth = math.sqrt(max(0.0, 1 - weight * weight))
            vec = self._unit([weight * b + orth * n for b, n in zip(self.base, self.noise[pick])])
            self._cache[key] = struct.pack('<1024f', *vec)
        return self._cache[key]


def _index():
    con = sqlite3.connect(':memory:', isolation_level=None, check_same_thread=False)
    con.executescript(
        'CREATE TABLE pages(work_id TEXT,page INTEGER,model TEXT,source_sha256 TEXT,'
        'receipt_sha256 TEXT,model_sha256 TEXT,PRIMARY KEY(work_id,page,model));'
        'CREATE TABLE work_embeddings(work_id TEXT,kind TEXT,model TEXT,page INTEGER,'
        'dim INTEGER,vec BLOB,PRIMARY KEY(work_id,kind,model,page));'
        'CREATE TABLE legacy_provenance(work_id TEXT,page INTEGER,model TEXT,'
        'db_sha256 TEXT,PRIMARY KEY(work_id,page,model));'
        'CREATE TABLE legacy_cpu_adoption(work_id TEXT,page INTEGER,model TEXT,'
        'db_sha256 TEXT,media_token TEXT,PRIMARY KEY(work_id,page,model));')
    index = object.__new__(ManagedSimilarityIndex)
    index._conn = con
    index._lock = RLock()
    index._check = lambda: None
    index._closed = False
    index._mutation_version = 0
    return index, con


def _insert(con, wid, page, kinds, blob):
    con.execute('INSERT OR REPLACE INTO pages VALUES(?,?,?,?,?,?)',
                (wid, page, MODEL, _img(wid, page), _rec(wid), EGARA_BB_SHA256))
    for kind in kinds:
        con.execute('INSERT OR REPLACE INTO work_embeddings VALUES(?,?,?,?,?,?)',
                    (wid, kind, MODEL, page, 1024, blob))


class _Library:
    """15,000 saved pages: an author with 400 one-page works plus two-page works."""

    def __init__(self, *, total_pages=15000, author_works=400):
        self.author = [str(AUTHOR_BASE + i) for i in range(1, author_works + 1)]
        self.pages = {wid: (0,) for wid in self.author}
        n_other = (total_pages - author_works) // 2
        self.other = [str(OTHER_BASE + i) for i in range(1, n_other + 1)]
        for wid in self.other:
            self.pages[wid] = (0, 1)
        self.revision = 0
        self.lock = threading.Lock()

    def snapshot(self, drop=(), extra=()):
        pages = {wid: p for wid, p in self.pages.items() if wid not in drop}
        pages.update(extra)
        receipts = tuple((f'r/{wid}', {'work_id': wid, 'page_count': len(p),
                                       'files': [{'sha256': _img(wid, i + 1)} for i in range(len(p))]},
                          _rec(wid)) for wid, p in pages.items())
        return SimpleNamespace(receipts=receipts, source_pages=pages,
                               revision=f'rev-{len(pages)}-{",".join(sorted(drop))}')

    def allowed(self):
        return frozenset((wid, p + 1) for wid, pages in self.pages.items() for p in pages)


def _verified_search(source, catalog, works):
    state = SimpleNamespace(is_verified_generation=lambda kind, wid, gen: True)
    writer = SimpleNamespace(_media_verification=state, catalog_snapshot_tolerant=catalog)
    library = SimpleNamespace(works=[SimpleNamespace(artwork=SimpleNamespace(
        work_id=wid, tags=('tagA',) if int(wid) % 2 else ('tagB',), viewed=False)) for wid in works])
    source.writer = writer
    return VerifiedSimilaritySearch(source, writer, lambda: library)


class _Writer(threading.Thread):
    """Background analysis: commit another page every 50-200 ms via the real commit()."""

    def __init__(self, index, keys, vectors):
        super().__init__(daemon=True)
        self.index, self.keys, self.vectors = index, list(keys), vectors
        self.stop = threading.Event()
        self.commits = 0
        self.wrote = threading.Event()
        self.error = None
        self.rng = random.Random(5)

    def run(self):
        try:
            for wid, page in self.keys:
                if self.stop.wait(self.rng.uniform(.05, .2)):
                    return
                blob = self.vectors.blob(.5)
                self.index.commit(wid, page, _img(wid, page), _rec(wid),
                                  {STYLE: blob, COMPOSITION: blob})
                self.commits += 1
                self.wrote.set()
        except BaseException as error:   # pragma: no cover - reported by the test
            self.error = error


def _populate(con, library, vectors, n_analysed=3000):
    con.execute('BEGIN')
    analysed = library.other[:n_analysed // 2]
    for wid in analysed:
        for page in (1, 2):
            _insert(con, wid, page, (STYLE, COMPOSITION), vectors.blob())
    con.execute('COMMIT')
    return [(wid, p) for wid in library.other[n_analysed // 2:] for p in (1, 2)]


def _run_with_writer(index, pending, vectors, body):
    writer = _Writer(index, pending, vectors)
    writer.start()
    try:
        assert writer.wrote.wait(5)   # search only once analysis is already writing
        body()
    finally:
        writer.stop.set()
        writer.join(5)
    assert writer.error is None
    assert writer.commits > 0
    return writer


@pytest.mark.parametrize('representative_verified', [True, False])
def test_author_all_unanalysed_stays_analysable_under_concurrent_writes(representative_verified):
    library = _Library()
    vectors = _Vectors()
    index, con = _index()
    try:
        pending = _populate(con, library, vectors)
        source = CombinedSimilaritySource(None, index)
        catalog_snapshot = library.snapshot()
        search = _verified_search(source, lambda **_: catalog_snapshot, library.pages)
        author = list(library.author)
        representative = author[0] if representative_verified else str(AUTHOR_BASE + 999)
        if not representative_verified:
            author.insert(0, representative)
        outcomes = []

        def body():
            for _ in range(15):
                chosen, result = search.search(representative, 1, NO_FILTERS, author_ids=author)
                outcomes.append((chosen, result['status'], result['query_verified']))

        _run_with_writer(index, pending, vectors, body)
        assert len(outcomes) == 15
        for chosen, status, verified in outcomes:
            assert status in ANALYSABLE and verified is True
            assert chosen == library.author[0]
        assert not con.in_transaction
    finally:
        con.close()


@pytest.mark.parametrize('kinds', [(COMPOSITION,), (STYLE,)], ids=['composition', 'style'])
def test_author_only_last_work_analysed_is_the_origin_every_time(kinds):
    library = _Library()
    vectors = _Vectors()
    index, con = _index()
    try:
        pending = _populate(con, library, vectors)
        last = library.author[-1]
        con.execute('BEGIN')
        _insert(con, last, 1, kinds, vectors.blob(1.0))
        con.execute('COMMIT')
        source = CombinedSimilaritySource(None, index)
        catalog_snapshot = library.snapshot()
        search = _verified_search(source, lambda **_: catalog_snapshot, library.pages)
        outcomes = []

        def body():
            for _ in range(15):
                outcomes.append(search.search(library.author[0], 1, NO_FILTERS,
                                              author_ids=library.author))

        _run_with_writer(index, pending, vectors, body)
        assert len(outcomes) == 15
        for chosen, result in outcomes:
            assert chosen == last
            assert result['status'] == 'ok' and result['kind'] == kinds[0]
            assert result['results'] and result['query_verified'] is True
    finally:
        con.close()


@pytest.mark.parametrize('scenario', ['empty_pool', 'unanalysed_origin', 'analysed_origin'])
def test_page_entry_with_filters_never_fails_and_releases_the_read(scenario):
    library = _Library(total_pages=4000, author_works=0)
    vectors = _Vectors()
    index, con = _index()
    try:
        if scenario == 'empty_pool':
            # The worker analyses pages that are not in the verified catalog.
            pending = [(str(900000 + i), 1) for i in range(1, 400)]
        else:
            pending = _populate(con, library, vectors, n_analysed=1500)
        origin = library.other[0] if scenario == 'analysed_origin' else library.other[-1]
        if scenario == 'analysed_origin':
            con.execute('BEGIN')
            _insert(con, origin, 1, (STYLE, COMPOSITION), vectors.blob(1.0))
            con.execute('COMMIT')
        source = CombinedSimilaritySource(None, index)
        catalog_snapshot = library.snapshot()
        search = _verified_search(source, lambda **_: catalog_snapshot, library.pages)
        filters = LibraryFilters(include=frozenset({'taga'}))
        expected = {'empty_pool': 'empty_pool', 'unanalysed_origin': 'no_query_embedding',
                    'analysed_origin': 'ok'}[scenario]
        outcomes = []

        def body():
            for _ in range(15):
                outcomes.append(search.search(origin, 1, filters))
                outcomes.append(search.search(origin, 1, NO_FILTERS))
                time.sleep(.02)   # fast empty-pool searches must still overlap later writes

        writer = _run_with_writer(index, pending, vectors, body)
        assert writer.commits > 1
        assert len(outcomes) == 30
        for result in outcomes:
            assert result['status'] == expected and result['query_verified'] is True
        assert not con.in_transaction

        # The read was released: a page written after the search shows in the next one.
        if scenario == 'analysed_origin':
            target = next(w for w in library.other[1:] if int(w) % 2
                          and not index.has_owned_key(w, 1))
            blob = vectors.blob(.99)
            committed = []
            thread = threading.Thread(target=lambda: committed.append(index.commit(
                target, 1, _img(target, 1), _rec(target), {STYLE: blob, COMPOSITION: blob})))
            thread.start()
            thread.join(2)
            assert committed == [True]
            result = search.search(origin, 1, filters)
            assert (target, 1) in [key for key, _ in result['results']]
    finally:
        con.close()


def _small(vectors):
    index, con = _index()
    con.execute('BEGIN')
    _insert(con, '1', 1, (STYLE, COMPOSITION), vectors.blob(1.0))
    for wid in ('2', '3', '4'):
        _insert(con, wid, 1, (STYLE, COMPOSITION), vectors.blob(.9))
    con.execute('COMMIT')
    return index, con


def _small_catalog(wids):
    pages = {wid: (0,) for wid in wids}
    receipts = tuple((f'r/{wid}', {'work_id': wid, 'page_count': 1,
                                   'files': [{'sha256': _img(wid, 1)}]}, _rec(wid)) for wid in wids)
    return SimpleNamespace(receipts=receipts, source_pages=pages, revision='rev-' + ','.join(wids))


@pytest.fixture
def changing_catalog(tmp_path):
    """Let each read change the real search inputs, including the frozen DB path."""
    vectors = _Vectors()
    index, con = _small(vectors)
    state = MediaVerificationState()
    for wid in map(str, range(1, 30)):
        state.mark('image', wid, VERIFIED, generation=(f'r/{wid}', _rec(wid)))
    library = SimpleNamespace(works=tuple(SimpleNamespace(artwork=SimpleNamespace(
        work_id=wid, tags=('keep', 't' + wid), viewed=False)) for wid in '1234'))
    calls = []
    present = set('12346')
    source = legacy = None

    def make(change, *, mixed=False, derived_tags=lambda: {}):
        nonlocal source, legacy

        def catalog(**kwargs):
            assert kwargs == dict(verify_pages=False, verified_only=True)
            n = len(calls) + 1
            unreadable = change(n, present, state)
            snapshot = _small_catalog(sorted(present - {unreadable}))
            snapshot.unreadable = (SimpleNamespace(work_id=unreadable),) if unreadable else ()
            calls.append(snapshot)
            return snapshot

        writer = SimpleNamespace(catalog_snapshot_tolerant=catalog, _media_verification=state)
        old = None
        if mixed:
            frozen = tmp_path / 'frozen.sqlite'
            with closing(sqlite3.connect(frozen)) as db:
                db.execute('CREATE TABLE work_embeddings(work_id TEXT,kind TEXT,model TEXT,'
                           'page INTEGER,dim INTEGER,vec BLOB)')
                db.execute('INSERT INTO work_embeddings VALUES(?,?,?,?,?,?)',
                           ('3', COMPOSITION, MODEL, 1, 1024, vectors.blob()))
                db.commit()
            old = SavedSimilaritySource(frozen)
            legacy = LegacySimilarityInputs(tmp_path, SimpleNamespace(works=()), old)
        source = CombinedSimilaritySource(old, index, writer=writer, legacy=legacy)
        return VerifiedSimilaritySearch(source, writer, lambda: library, derived_tags=derived_tags), calls

    try:
        yield make
    finally:
        if source:
            source.close()
        if legacy:
            legacy.close()
        con.close()


@pytest.mark.parametrize('mixed', [False, True])
@pytest.mark.parametrize('author_ids', [None, ('1', '4')])
@pytest.mark.parametrize('turn_at', [2, 3])
def test_single_unreadable_before_quarantine_drops_only_that_work(changing_catalog, mixed, author_ids, turn_at):
    def change(n, present, state):
        if turn_at == 3 and n == 2:
            present.remove('2')  # force a second attempt
        if n == turn_at:
            return '3'
        if n == turn_at + 1:
            present.remove('3')

    search, calls = changing_catalog(change, mixed=mixed)
    result = search.search('1', 1, LibraryFilters(include=('keep',)), author_ids=author_ids)
    payload = result[1] if author_ids else result
    assert payload['status'] == 'ok'
    assert {key[0] for key, _ in payload['results']} == ({'2', '4'} if turn_at == 2 else {'4'})
    assert len(calls) == 4


@pytest.mark.parametrize('damage', ['corrupt', 'unreadable'])
def test_tags_drop_damaged_contributors_on_retry(changing_catalog, damage):
    def change(n, present, state):
        if n == 2:
            present.remove('4')
        if n == 3:
            if damage == 'unreadable':
                return '3'
            state.mark('image', '3', CORRUPT, generation=('r/3', _rec('3')))
            present.remove('3')

    search, calls = changing_catalog(change)
    assert search.available_tags() == ['keep', 't1', 't2']
    assert len(calls) == 4


@pytest.mark.parametrize('damage', ['corrupt', 'unreadable'])
def test_tags_ignore_damage_to_a_work_without_labels(changing_catalog, damage):
    def change(n, present, state):
        if n == 2:
            if damage == 'unreadable':
                return '6'
            state.mark('image', '6', CORRUPT, generation=('r/6', _rec('6')))
            present.remove('6')

    search, calls = changing_catalog(change)
    assert search.available_tags() == ['keep', 't1', 't2', 't3', 't4']
    assert len(calls) == 2


@pytest.mark.parametrize('prediction', ['new label', ' KEEP ', ' '])
def test_only_ai_labels_actually_added_count_as_dependencies(changing_catalog, prediction):
    def change(n, present, state):
        if n == 2:
            return '6'

    search, calls = changing_catalog(change, derived_tags=lambda: {'6': ((prediction, .9),)})
    assert search.available_tags(include_ai=True) == {tag: tag for tag in ('keep', 't1', 't2', 't3', 't4')}
    assert len(calls) == (4 if prediction == 'new label' else 2)


@pytest.mark.parametrize('author_ids', [None, ('1', '4')])
def test_filter_options_and_ranking_use_one_verified_read_pair(changing_catalog, author_ids):
    search, calls = changing_catalog(lambda *_: None, derived_tags=lambda: {'2': [('sky', .9)]})
    result = search.search('1', 1, NO_FILTERS, author_ids=author_ids, include_ai=True, with_tags=True)
    payload = result[1] if author_ids else result
    assert len(calls) == 2
    assert payload['tag_options'] == search.available_tags(include_ai=True)
    assert payload['tag_options']['sky'] == 'sky（AI予測）'
    plain = search.search('1', 1, NO_FILTERS, author_ids=author_ids, include_ai=True)
    assert payload['results'] == (plain[1] if author_ids else plain)['results']


def test_combined_search_checks_tag_contributors_outside_ranking_filter(changing_catalog):
    search, _ = changing_catalog(lambda n, *_: '2' if n == 2 else None)
    result = search.search('1', 1, LibraryFilters(include=frozenset({'t3'})), with_tags=True)
    assert result['tag_options'] == ['keep', 't1', 't3', 't4']
    assert [key for key, _ in result['results']] == [('3', 1)]


def test_changed_receipt_at_same_revision_restarts_search(changing_catalog):
    search, calls = changing_catalog(lambda *_: None)
    writer = search.writer
    read = writer.catalog_snapshot_tolerant

    def regenerated(**kwargs):
        snapshot = read(**kwargs)
        if len(calls) > 1:
            generation = ('r/3', _rec('new'))
            writer._media_verification.mark('image', '3', VERIFIED, generation=generation)
            snapshot.receipts = tuple((path, receipt, generation[1] if path == 'r/3' else digest)
                                      for path, receipt, digest in snapshot.receipts)
        return snapshot

    writer.catalog_snapshot_tolerant = regenerated
    result = search.search('1', 1, NO_FILTERS)
    assert {key[0] for key, _ in result['results']} == {'2', '4'}
    assert len(calls) == 4 and len({s.revision for s in calls}) == 1


def test_legacy_merge_holds_one_index_snapshot_through_author_selection_and_ranking(changing_catalog):
    search, calls = changing_catalog(lambda *_: None, mixed=True)
    index = search.source.new
    statements = []
    index._conn.set_trace_callback(statements.append)
    result = search.search('1', 1, NO_FILTERS, author_ids=('1', '4'))
    assert result[1]['status'] == 'ok' and len(calls) == 2
    assert statements.count('BEGIN') == statements.count('ROLLBACK') == 1
    start, end = statements.index('BEGIN'), statements.index('ROLLBACK')
    reads = [i for i, sql in enumerate(statements) if 'FROM work_embeddings' in sql]
    assert len(reads) >= 3 and start < min(reads) <= max(reads) < end
    assert not index._conn.in_transaction


@pytest.mark.parametrize('author_ids', [None, ('1', '4')])
def test_legacy_search_accepts_continuous_additions(changing_catalog, author_ids):
    def change(n, present, state):
        if n >= 2:
            present.add(str(10 + n))

    search, calls = changing_catalog(change, mixed=True)
    result = search.search('1', 1, NO_FILTERS, author_ids=author_ids)
    if author_ids:
        chosen, result = result
        assert chosen == '1'
    assert result['status'] == 'ok'
    assert {key[0] for key, _ in result['results']} == {'2', '3', '4'}
    assert len(calls) == 2


def test_download_landing_during_search_does_not_fail():
    vectors = _Vectors()
    index, con = _small(vectors)
    try:
        calls = []

        def catalog(**_):
            calls.append(1)   # every read sees one more downloaded work
            return _small_catalog(('1', '2', '3', '4') + tuple(str(10 + i) for i in range(len(calls))))

        source = CombinedSimilaritySource(None, index)
        search = _verified_search(source, catalog, ('1', '2', '3', '4'))
        result = search.search('1', 1, NO_FILTERS)
        assert result['status'] == 'ok'
        assert {k for k, _ in result['results']} == {('2', 1), ('3', 1), ('4', 1)}
        chosen, result = search.search('2', 1, NO_FILTERS, author_ids=('2', '3'))
        assert chosen == '2' and result['status'] == 'ok'
        assert search.available_tags() == ['tagA', 'tagB']
    finally:
        con.close()


def test_result_work_removed_during_search_is_excluded_or_retried():
    vectors = _Vectors()
    index, con = _small(vectors)
    try:
        calls = []

        def catalog(**_):
            calls.append(1)   # work 3 is quarantined after the first catalog read
            return _small_catalog(('1', '2', '3', '4') if len(calls) == 1 else ('1', '2', '4'))

        source = CombinedSimilaritySource(None, index)
        search = _verified_search(source, catalog, ('1', '2', '3', '4'))
        result = search.search('1', 1, NO_FILTERS)
        assert {k for k, _ in result['results']} == {('2', 1), ('4', 1)}
    finally:
        con.close()


def test_catalog_that_keeps_removing_works_reports_source_error():
    vectors = _Vectors()
    index, con = _small(vectors)
    try:
        calls = []

        def catalog(**_):
            calls.append(1)   # each read quarantines a different work than the previous one
            dropped = ('2', '3', '4')[len(calls) % 3]
            return _small_catalog(tuple(w for w in ('1', '2', '3', '4') if w != dropped))

        source = CombinedSimilaritySource(None, index, writer=SimpleNamespace(catalog_snapshot_tolerant=catalog))
        with pytest.raises(SimilaritySourceError):
            source.search('1', allowed_page_keys={('1', 1), ('2', 1), ('3', 1), ('4', 1)},
                          verified_only=True)
        assert len(calls) == 6   # three attempts, each with a before and an after read
    finally:
        con.close()


def test_origin_removed_during_search_is_retried():
    vectors = _Vectors()
    index, con = _small(vectors)
    try:
        calls = []

        def catalog(**_):
            calls.append(1)
            return _small_catalog(('1', '2', '3', '4') if len(calls) == 1 else ('2', '3', '4'))

        source = CombinedSimilaritySource(None, index, writer=SimpleNamespace(catalog_snapshot_tolerant=catalog))
        result = source.search('1', allowed_page_keys={('1', 1), ('2', 1), ('3', 1), ('4', 1)},
                               verified_only=True)
        assert result['status'] in ANALYSABLE   # retried against the catalog without work 1
        assert len(calls) >= 3
    finally:
        con.close()


def test_cancelled_scan_rolls_back_and_releases_the_index_at_once():
    vectors = _Vectors()
    index, con = _small(vectors)
    try:
        source = CombinedSimilaritySource(None, index, writer=SimpleNamespace(
            catalog_snapshot_tolerant=lambda **_: _small_catalog(('1', '2', '3', '4'))))
        original = index.iter_validated_blocks
        seen = []

        def cancel_inside(*args, **kwargs):
            seen.append(con.in_transaction)
            source._search_seq += 1            # a newer search supersedes this one mid-scan
            yield from original(*args, **kwargs)

        index.iter_validated_blocks = cancel_inside
        with pytest.raises(SearchCancelled):
            source.search('1', allowed_page_keys={('1', 1), ('2', 1), ('3', 1), ('4', 1)},
                          verified_only=True)
        del index.iter_validated_blocks
        assert seen == [True]                  # the scan ran inside the search's snapshot
        assert not con.in_transaction
        blob = vectors.blob(.9)
        done = []
        thread = threading.Thread(target=lambda: done.append(
            index.commit('5', 1, _img('5', 1), _rec('5'), {STYLE: blob, COMPOSITION: blob})))
        thread.start()
        thread.join(2)
        assert done == [True]
        result = source.search('1', allowed_page_keys={('1', 1), ('2', 1), ('3', 1), ('4', 1)},
                               verified_only=True)
        assert result['status'] == 'ok'
    finally:
        con.close()


@pytest.mark.parametrize('turn_at', [2, 3, 4])
def test_work_turning_corrupt_is_removed_even_during_retry(turn_at):
    vectors = _Vectors()
    index, con = _small(vectors)
    try:
        state = MediaVerificationState()
        works = ('1', '2', '3', '4', '5')
        for wid in works:
            state.mark('image', wid, VERIFIED, generation=(f'r/{wid}', _rec(wid)))
        calls = []

        def catalog(**_):
            calls.append(1)
            if len(calls) == turn_at:          # found corrupt while another download lands
                state.mark('image', '3', CORRUPT, generation=('r/3', _rec('3')))
            added = works if len(calls) >= turn_at else works[:4]
            if turn_at > 2 and len(calls) >= 2:
                added = tuple(w for w in added if w != '2')  # reads 3/4 now belong to a retry
            return _small_catalog(tuple(w for w in added if state.status('image', w) != CORRUPT))

        writer = SimpleNamespace(catalog_snapshot_tolerant=catalog, _media_verification=state)
        search = VerifiedSimilaritySearch(CombinedSimilaritySource(None, index, writer=writer),
                                          writer, lambda: SimpleNamespace(works=()))
        result = search.search('1', 1, LibraryFilters())
        assert result['status'] == 'ok'
        assert {key[0] for key, _ in result['results']} == ({'2', '4'} if turn_at == 2 else {'4'})
        assert len(calls) == (6 if turn_at == 4 else 4)
    finally:
        con.close()


def test_author_search_hashes_the_catalog_once_per_snapshot(monkeypatch):
    vectors = _Vectors()
    index, con = _small(vectors)
    try:
        unanalysed = tuple(str(n) for n in range(100, 160))
        wids = ('1', '2', '3', '4') + unanalysed
        source = CombinedSimilaritySource(None, index, writer=SimpleNamespace(
            catalog_snapshot_tolerant=lambda **_: _small_catalog(wids)))
        allowed = {(wid, 1) for wid in wids}
        source.search('1', allowed_page_keys=allowed, verified_only=True)      # warm the cache
        original = CombinedSimilaritySource._snapshot_signature
        hashed = []

        def counting(current):
            hashed.append(1)
            return original(current)

        monkeypatch.setattr(CombinedSimilaritySource, '_snapshot_signature', staticmethod(counting))
        chosen, result = source.search_author(unanalysed, unanalysed[0],
                                              allowed_page_keys=allowed, verified_only=True)
        assert result['status'] in ANALYSABLE
        assert len(hashed) <= 4, len(hashed)
    finally:
        con.close()


def test_settings_reveal_gives_way_to_every_kind_of_user_input():
    from pixivvault_nicegui.ui.preferences_view import _reveal_control_js
    script = _reveal_control_js('c1')
    for event in ('keydown', 'pointerdown', 'wheel', 'touchmove'):
        assert f"addEventListener('{event}'" in script, event


@pytest.mark.parametrize('turn_at', [2, 3, 4])
@pytest.mark.parametrize('added', [False, True])
@pytest.mark.parametrize('damage', ['corrupt', 'unreadable'])
@pytest.mark.parametrize('victim', ['1', '3', '6'])      # origin, candidate, excluded by the filter
def test_damage_excludes_only_the_affected_work_during_search(victim, damage, added, turn_at):
    vectors = _Vectors()
    index, con = _small(vectors)          # 1-4 analysed; 6 is never analysed and filtered out
    try:
        state = MediaVerificationState()
        works = ('1', '2', '3', '4', '6', '8')
        for wid in works + ('5',):
            state.mark('image', wid, VERIFIED, generation=(f'r/{wid}', _rec(wid)))
        calls = []

        def catalog(**_):
            calls.append(1)
            hit = len(calls) >= turn_at
            if hit and damage == 'corrupt':
                state.mark('image', victim, CORRUPT, generation=(f'r/{victim}', _rec(victim)))
            present = works + (('5',) if added and hit else ())
            if turn_at > 2 and len(calls) >= 2:
                present = tuple(w for w in present if w != '8')  # force retry before injecting damage
            snapshot = _small_catalog(tuple(w for w in present if not (hit and w == victim)))
            snapshot.unreadable = ((SimpleNamespace(work_id=victim),)
                                   if hit and damage == 'unreadable' else ())
            return snapshot

        library = SimpleNamespace(works=tuple(
            SimpleNamespace(artwork=SimpleNamespace(
                work_id=wid, tags=('skip',) if wid == '6' else ('keep',), viewed=False))
            for wid in works + ('5',)))
        writer = SimpleNamespace(catalog_snapshot_tolerant=catalog, _media_verification=state)
        search = VerifiedSimilaritySearch(CombinedSimilaritySource(None, index, writer=writer),
                                          writer, lambda: library)
        filters = LibraryFilters(include=('keep',))
        result = search.search('1', 1, filters)
        if victim == '1':
            assert result['status'] == 'no_query_embedding'
            assert not result['query_verified'] and not result['results']
        else:
            assert result['status'] == 'ok' and result['query_verified']
            assert {key[0] for key, _ in result['results']} == {'2', '3', '4'} - {victim}
        if victim == '6':
            assert len(calls) == (2 if turn_at == 2 else 4)
        else:
            assert len(calls) == (6 if turn_at == 4 else 4)
    finally:
        con.close()
