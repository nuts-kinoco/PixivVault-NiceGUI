"""Regression for author similarity; opaque verified-index control data only.

One search reads inside one index snapshot, so a concurrent analysis write waits
for the search and is seen by the next one.
"""
from threading import Event, RLock, Thread
from time import monotonic
import struct
from types import SimpleNamespace as NS

import pytest

from pixivvault_nicegui import managed_similarity as ms
from pixivvault_nicegui.similar_saved import SearchCancelled


UNIT = struct.pack('<1024f', 1, *([0] * 1023))
PROOF = ('opaque-source-token', 'opaque-generation-token')
REP, SIB, OTHER = '1', '2', '3'


class ControlIndex(ms.ManagedSimilarityIndex):
    def __init__(self, size, update=None):
        self._lock = RLock()
        self._mutation_version = 1
        self._conn = NS(execute=self.sql, close=lambda: None)
        self._closed = False
        self.ids = tuple(str(n) for n in range(100, 100 + size))
        self.vectors = {ms.COMPOSITION: set(self.ids), ms.STYLE: set(self.ids)}
        self.reading = False
        self.writes = []
        self.composition_batches = []
        self.request_tick = Event()
        self.tick_done = Event()
        self.writer_ready = Event()
        self.stop = Event()
        self.update = update
        self.attempts = 0

    def _check(self):
        assert not self._closed

    def sql(self, statement, args=()):
        if statement == 'BEGIN':
            assert not self.reading
            self.reading = True
            return
        if statement == 'ROLLBACK':
            assert self.reading
            self.reading = False
            return
        if statement.startswith('SELECT e.dim'):
            wid, pg, _, kind, _ = args
            assert pg == 1
            return NS(fetchone=lambda: (1024, UNIT, *PROOF) if wid in self.vectors[kind] else None)
        if statement.startswith('SELECT COUNT(*)'):
            return NS(fetchone=lambda: (len(self.vectors[args[1]]),))
        assert statement.startswith('SELECT e.work_id') and self.reading
        kind = args[1]
        rows = sorted(self.vectors[kind])
        cursor = iter(rows)

        def fetchmany(limit):
            result = []
            for wid in cursor:
                result.append((wid, 1, 1024, UNIT, *PROOF))
                if len(result) == limit:
                    break
            if kind == ms.COMPOSITION and result:
                self.composition_batches.append(len(result))
            return result

        return NS(fetchmany=fetchmany)

    def iter_validated_blocks(self, kind, *args, **kwargs):
        yield from super().iter_validated_blocks(kind, *args, **kwargs)
        if kind != ms.COMPOSITION or self.update is None:
            return
        self.attempts += 1
        self.update(self)

    def write_style(self):
        with self._lock:
            assert not self.reading
            self.vectors[ms.STYLE].symmetric_difference_update({OTHER})
            self._mutation_version += 1
            self.writes.append((OTHER, self._mutation_version, monotonic()))

    def worker(self):
        # Tick at the requested cadence; the completed COMPOSITION read is the
        # handoff, so the write is never inside the pinned transaction.
        while not self.stop.wait(0.2):
            self.write_style()
            if len(self.writes) >= 2:
                self.writer_ready.set()
            if self.request_tick.is_set():
                self.request_tick.clear()
                self.tick_done.set()

    def assert_writer_held(self):
        self.tick_done.clear()
        self.request_tick.set()
        assert not self.tick_done.wait(0.5), 'a write landed inside the search snapshot'


def make_source(index, *, revisions=None, removed_after_first_read=()):
    allowed = frozenset((wid, 1) for wid in (*index.ids, REP, SIB, OTHER))
    receipts = tuple(('opaque', {'work_id': wid, 'files': ({'sha256': PROOF[0]},)}, PROOF[1])
                     for wid, _ in allowed)
    pages = {wid: (0,) for wid, _ in allowed}

    reads = []

    def snapshot(**kwargs):
        assert kwargs == {'verify_pages': False, 'verified_only': True}
        reads.append(1)
        gone = set(removed_after_first_read) if len(reads) > 1 else set()
        return NS(revision=next(revisions) if revisions is not None else 1,
                  receipts=tuple(item for item in receipts if item[1]['work_id'] not in gone),
                  source_pages={wid: nums for wid, nums in pages.items() if wid not in gone})

    return ms.CombinedSimilaritySource(None, index, writer=NS(catalog_snapshot_tolerant=snapshot),
                                        cache_max_bytes=0), allowed


def search_author(source, allowed, **kwargs):
    return source.search_author((REP, SIB), REP, allowed_page_keys=allowed, verified_only=True, **kwargs)


def test_author_unanalysed_during_15000_page_scan_with_point_two_second_writer():
    index = ControlIndex(15_000, lambda item: item.assert_writer_held())
    source, allowed = make_source(index)
    thread = Thread(target=index.worker, name='isolated-similarity-metadata-writer')
    ms._numpy()
    thread.start()
    try:
        assert index.writer_ready.wait(4)
        before = monotonic()
        writes_before_search = len(index.writes)
        assert writes_before_search >= 2
        try:
            chosen, result = search_author(source, allowed)
        finally:
            print('AUTHOR_15000', {
                'page_rows_per_completed_scan': (sum(index.composition_batches) // index.attempts
                                                 if index.attempts else 0),
                'chunk_batches': len(index.composition_batches),
                'attempts': index.attempts, 'writer_interval_s': 0.2,
                'elapsed_s': round(monotonic() - before, 4),
                'write_times_from_request_s': [round(t - before, 4) for _, _, t in index.writes],
                'write_ids_and_versions': [(wid, rev) for wid, rev, _ in index.writes],
                'first_two_write_gap_s': round(index.writes[1][2] - index.writes[0][2], 4),
                'writes_before_search': writes_before_search,
            })
        assert chosen == REP and result['status'] == ms.STATUS_NO_QUERY_EMBEDDING
        assert result['results'] == [] and result['pool_size'] == 15_000
        assert index.tick_done.wait(4), 'the held write did not resume after the search'
        assert index.attempts == 1 and len(index.writes) > writes_before_search
        assert all(wid == OTHER for wid, _, _ in index.writes)
        assert sum(index.composition_batches) == 15_000 and len(index.composition_batches) > 1
        assert source._cache is None and not index.reading
    finally:
        index.stop.set()
        thread.join(5)
        assert not thread.is_alive()
        source.close()
        index.close()


@pytest.mark.parametrize('target,kind', [(REP, ms.STYLE), (SIB, ms.COMPOSITION)])
def test_author_reselects_when_either_eligible_first_page_is_analysed(target, kind):
    def analyse():
        with index._lock:
            assert not index.reading
            index.vectors[kind].add(target)
            index._mutation_version += 1
            index.writes.append(target)

    writer = Thread(target=analyse)

    def land_during_the_search(item):
        item.update = None
        writer.start()
        writer.join(0.3)
        assert writer.is_alive() and not item.writes     # held until the search is done

    index = ControlIndex(2, land_during_the_search)
    source, allowed = make_source(index)
    try:
        chosen, result = search_author(source, allowed)
        assert chosen == REP and result['status'] == ms.STATUS_NO_QUERY_EMBEDDING
        writer.join(4)
        assert index.writes == [target] and index.attempts == 1
        chosen, result = search_author(source, allowed)  # the next search starts from it
        assert chosen == target and result['status'] == 'ok' and result['results']
    finally:
        source.close()
        index.close()


@pytest.mark.parametrize('removed,attempts', [((), 1), ((OTHER,), 2)])
def test_author_true_catalog_generation_change_still_restarts_read(removed, attempts):
    index = ControlIndex(2, lambda item: None)
    # A new revision with the same works keeps the answer; a work that is gone
    # restarts the read and never reuses a result from the older proof.
    source, allowed = make_source(index, revisions=iter((1, 2, 2, 2)),
                                  removed_after_first_read=removed)
    try:
        chosen, result = search_author(source, allowed)
        assert chosen == REP and result['status'] == ms.STATUS_NO_QUERY_EMBEDDING
        assert index.attempts == attempts
        assert source._cache is None
    finally:
        source.close()
        index.close()


@pytest.mark.parametrize('cancel', [False, True])
def test_author_real_failure_or_cancel_during_style_is_not_converted(cancel):
    class Index(ControlIndex):
        def iter_validated_blocks(self, kind, *args, **kwargs):
            if kind == ms.STYLE:
                if cancel:
                    raise SearchCancelled()
                raise ms.SimilaritySourceError()
            yield from super().iter_validated_blocks(kind, *args, **kwargs)

    index = Index(2)
    source, allowed = make_source(index)
    try:
        with pytest.raises(SearchCancelled if cancel else ms.SimilaritySourceError):
            search_author(source, allowed)
    finally:
        source.close()
        index.close()


def test_author_retry_does_not_overtake_later_page_query():
    newer, threads = [], []

    def start_newer(item):
        item.update = None
        threads.append(Thread(target=lambda: newer.append(
            source.search(item.ids[0], 1, allowed_page_keys=allowed, verified_only=True))))
        threads[0].start()
        deadline = monotonic() + 4
        while source._search_seq < 2 and monotonic() < deadline:
            threads[0].join(0.01)
        assert source._search_seq == 2

    index = ControlIndex(2, start_newer)
    source, allowed = make_source(index)
    try:
        with pytest.raises(SearchCancelled):
            search_author(source, allowed)
        threads[0].join(4)
        assert len(newer) == 1 and newer[0]['status'] == 'ok'
        assert source._search_seq == 2 and index.attempts == 1
    finally:
        source.close()
        index.close()
