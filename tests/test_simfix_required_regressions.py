"""Similarity state regressions without application startup, media, or a database."""
import asyncio
from threading import Event, RLock
from types import SimpleNamespace as NS

import pytest

from pixivvault_nicegui import managed_similarity as managed
from pixivvault_nicegui.similar_saved import SearchCancelled


def _catalog_writer():
    snapshot = NS(revision=1, receipts=(), source_pages={})
    return NS(catalog_snapshot_tolerant=lambda **_: snapshot)


def test_similarity_unanalysed_page_survives_other_page_writes(monkeypatch):
    proof = ('proof', 'version')
    origin, count = ('1', 1), ('count-token', 1)

    class Index(managed.ManagedSimilarityIndex):
        def __init__(self):
            self._lock = RLock()
            self._mutation_version = 5
            self._conn = NS(execute=self.sql)
            self.scans = []
            self.writes = []

        def _check(self):
            pass  # No open handle. The read-version checks remain real.

        def sql(self, statement, *args):
            if statement in ('BEGIN', 'ROLLBACK'):
                return None
            if statement.startswith('SELECT e.dim'):
                return NS(fetchone=lambda: None)
            if statement.startswith('SELECT COUNT(*)'):
                return NS(fetchone=lambda: (1,))
            assert statement.startswith('SELECT e.work_id')
            chunks = iter(([(count[0], count[1], 1024, None, *proof)], []))
            return NS(fetchmany=lambda _n: next(chunks))

        def iter_validated_blocks(self, kind, *args, **kwargs):
            self.scans.append((kind, self._mutation_version))
            yield from super().iter_validated_blocks(kind, *args, **kwargs)
            if kind == managed.COMPOSITION:
                # The real read lock is no longer held at this point. As with
                # batch analysis of another page, only the index advances.
                with self._lock:
                    self._mutation_version += 1
                    self.writes.append(self._mutation_version)

    monkeypatch.setattr(managed.ManagedSimilarityIndex, '_live_map',
                        staticmethod(lambda _: {origin: proof, count: proof}))

    def count_only(blobs, **_):
        assert all(blob is None for blob in blobs)
        return ()
    monkeypatch.setattr(managed, '_validate_managed_chunk', count_only)
    index = Index()
    source = managed.CombinedSimilaritySource(None, index, writer=_catalog_writer(),
                                              cache_max_bytes=0)
    try:
        result = source.search(*origin, allowed_page_keys={origin, count}, verified_only=True)
        assert result['status'] == managed.STATUS_NO_QUERY_EMBEDDING
        assert result['results'] == []
        assert result['pool_size'] == 1
        assert index.scans[0] == (managed.COMPOSITION, 5)
        assert index.writes == [6]
        assert source._cache is None
    finally:
        source.close()


@pytest.mark.parametrize('clear_first', [True, False])
def test_similarity_clear_and_tag_use_last_real_event(monkeypatch, clear_first):
    from nicegui import Client, core, ui
    from pixivvault_nicegui.ui.similar_view import SimilarView

    calls = []

    class Provider:
        def available_tags(self, **_):
            return ['red', 'Blue']

        def search(self, _origin, _page, filters, **_):
            calls.append((sorted(filters.include), sorted(filters.exclude)))
            return {'status': 'ok', 'results': []}

    def dispatch(element, event_type, value):
        listener = next(item for item in element._event_listeners.values()
                        if item.type == event_type)
        element._handle_event({'listener_id': listener.id, 'args': value})

    async def run():
        monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
        client = Client(ui.page(f'/_pv_simfix_clear_order_{clear_first}'))
        try:
            with client:
                view = SimilarView(NS(), lambda *_: None, verified_search=Provider())
                try:
                    await view.show('opaque-control', '', 1)
                    view.filter_include.set_value(['red'])
                    await asyncio.wait_for(view._wait_for_search(view._search_task), 2)
                    assert view.clear_filters.visible
                    calls.clear()
                    def clear():
                        dispatch(view.clear_filters, 'click', [])
                    def tag():
                        value = view.filter_exclude._value_to_model_value(['Blue'])
                        dispatch(view.filter_exclude, 'update:modelValue', value)
                    first, second = (clear, tag) if clear_first else (tag, clear)
                    first()
                    second()
                    await asyncio.wait_for(view._wait_for_search(view._search_task), 2)
                    assert calls == [([], ['blue'] if clear_first else [])]
                    assert not view.filter_include.value
                    assert view.filter_exclude.value == (['Blue'] if clear_first else [])
                finally:
                    view.close()
        finally:
            client.delete()

    asyncio.run(run())


def test_similarity_frozen_source_cache_and_explicit_cancel(monkeypatch):
    phases = []
    explicit_cancel = Event()
    interrupt_cold_read = False

    class SQL:
        def execute(self, statement, *args):
            if statement == 'PRAGMA query_only=ON':
                return None
            if statement.startswith('PRAGMA table_info'):
                return [(0, k) for k in ('work_id', 'page', 'kind', 'model', 'dim', 'vec')]
            if statement.startswith('SELECT dim, COUNT(*)'):
                phases.append('grouped')
                return [(1024, 1)]  # An opaque count; the merge endpoints have no data.
            assert statement.startswith('SELECT work_id,page,dim,vec')
            phases.append('old-read')
            if interrupt_cold_read:
                explicit_cancel.set()
            return NS(fetchmany=lambda _size: [])

        def close(self):
            phases.append('old-close')

    def connect(_uri, *, uri):
        assert uri
        return SQL()  # Does not open SQLite or a file.

    monkeypatch.setattr(managed, 'sqlite3', NS(connect=connect, Error=managed.sqlite3.Error))
    monkeypatch.setattr(managed, 'sqlite_readonly_uri', lambda *_, **__: 'opaque-not-a-path')

    def blocks(*args, read_version, **kwargs):
        assert read_version == 5
        phases.append('managed-read')
        return iter(())
    index = NS(_mutation_version=5, owned_keys=lambda: (), count_kind_rows=lambda _: 0,
               iter_validated_blocks=blocks)
    def make_source():
        source = managed.CombinedSimilaritySource(None, index, writer=_catalog_writer())
        source.old = NS(path=object(), _lock=RLock(), _closed=False, _signature='frozen',
                        _check_fingerprint=lambda **_: 'frozen', close=lambda: None)
        return source

    source = make_source()
    try:
        kwargs = {'allowed_page_keys': {('1', 1)}, 'verified_only': True}
        cold = source.search('1', **kwargs)
        warm = source.search('1', **kwargs)
        assert cold == warm
        assert warm['status'] == managed.STATUS_EMPTY_POOL
        assert phases == ['grouped', 'managed-read', 'old-read', 'old-close', 'old-close']
        assert source._cache is not None
    finally:
        source.close()
    source = make_source()
    try:
        interrupt_cold_read = True
        with pytest.raises(SearchCancelled):
            source.search('1', cancelled=explicit_cancel.is_set, **kwargs)
        assert explicit_cancel.is_set()
        assert source._cache is None
    finally:
        source.close()
