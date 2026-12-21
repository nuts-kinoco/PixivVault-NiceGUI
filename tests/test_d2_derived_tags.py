"""D2 derived results are generation-bound and never modify original tags."""

from threading import Event


def test_derived_tags_require_exact_generation_and_model(tmp_path):
    from pixivvault_nicegui.derived_tags import DerivedIdentity, DerivedTagStore

    store = DerivedTagStore(tmp_path)
    identity = DerivedIdentity('1', 0, 'generation-1', 'image-sha-1', 'model-sha-1')
    assert store.read(identity) is None
    assert store.publish(identity, [('blue', .9)])
    assert store.read(identity) == (('blue', .9),)
    assert not store.publish(identity, [('other', .8)])
    assert store.read(DerivedIdentity('1', 0, 'generation-2', 'image-sha-1', 'model-sha-1')) is None
    assert store.read(DerivedIdentity('1', 0, 'generation-1', 'image-sha-2', 'model-sha-1')) is None
    assert store.read(DerivedIdentity('1', 0, 'generation-1', 'image-sha-1', 'model-sha-2')) is None
    store.close()
    reopened = DerivedTagStore(tmp_path)
    assert reopened.read(identity) == (('blue', .9),)
    reopened.close()


def test_successful_empty_prediction_is_not_missing_or_failure(tmp_path):
    from pixivvault_nicegui.derived_tags import DerivedIdentity, DerivedTagStore

    store = DerivedTagStore(tmp_path)
    identity = DerivedIdentity('1', 0, 'generation-1', 'image-sha-1', 'model-sha-1')
    assert store.publish(identity, [])
    assert store.read(identity) == ()
    store.close()


def test_pause_discards_inflight_prediction(tmp_path):
    from pixivvault_nicegui.derived_tags import DerivedIdentity, DerivedTagStore, DerivedTagWorker

    store = DerivedTagStore(tmp_path)
    identity = DerivedIdentity('1', 0, 'generation-1', 'image-sha-1', 'model-sha-1')
    entered, release = Event(), Event()
    def predict(_identity):
        entered.set()
        assert release.wait(5)
        return [('blue', .9)]
    worker = DerivedTagWorker(store, predict, lambda _identity: True)
    try:
        future = worker.submit(identity)
        assert entered.wait(5)
        worker.pause()
        release.set()
        assert future.result(timeout=5) is False
        assert store.read(identity) is None
    finally:
        release.set()
        worker.close()
        store.close()


def test_worker_discards_generation_change_and_resumes(tmp_path):
    from pixivvault_nicegui.derived_tags import DerivedIdentity, DerivedTagStore, DerivedTagWorker

    store = DerivedTagStore(tmp_path)
    identity = DerivedIdentity('1', 0, 'generation-1', 'image-sha-1', 'model-sha-1')
    current = [True]
    def predict(_identity):
        current[0] = False
        return [('blue', .9)]
    worker = DerivedTagWorker(store, predict, lambda _identity: current[0])
    try:
        assert worker.submit(identity).result(timeout=5) is False
        assert store.read(identity) is None
        current[0] = True
        worker.predict = lambda _identity: []
        worker.pause()
        assert worker.submit(identity).result(timeout=5) is False
        worker.resume()
        assert worker.submit(identity).result(timeout=5) is True
        assert store.read(identity) == ()
    finally:
        worker.close()
        store.close()


def test_worker_admits_at_most_one_prediction(tmp_path):
    from pixivvault_nicegui.derived_tags import DerivedIdentity, DerivedTagStore, DerivedTagWorker

    store = DerivedTagStore(tmp_path)
    entered, release = Event(), Event()
    first = DerivedIdentity('1', 0, 'g1', 'i1', 'm1')
    second = DerivedIdentity('2', 0, 'g2', 'i2', 'm1')
    def predict(_identity):
        entered.set()
        assert release.wait(5)
        return []
    worker = DerivedTagWorker(store, predict, lambda _identity: True)
    try:
        future = worker.submit(first)
        assert entered.wait(5)
        assert worker.submit(second).result(timeout=5) is False
        release.set()
        assert future.result(timeout=5) is True
        assert store.read(second) is None
    finally:
        release.set()
        worker.close()
        store.close()


def test_derived_store_refuses_unmarked_database(tmp_path):
    import sqlite3
    import pytest
    from pixivvault_nicegui.derived_tags import DerivedTagStore

    path = tmp_path / 'd2-derived-tags-v1.sqlite3'
    connection = sqlite3.connect(str(path))
    connection.execute('CREATE TABLE unrelated (value TEXT)')
    connection.commit()
    connection.close()
    with pytest.raises(ValueError):
        DerivedTagStore(tmp_path)
    connection = sqlite3.connect(str(path))
    assert [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")] == ['unrelated']
    connection.close()


def test_backfill_preference_is_separate_and_defaults_off(tmp_path):
    from pixivvault_nicegui.preferences import PreferencesStore

    store = PreferencesStore(tmp_path / 'preferences.sqlite')
    before = store.snapshot()
    assert before.values['local_saved_tag_backfill_enabled'] == '0'
    assert before.values['local_tagger_enabled'] == '1'
    store.update({'local_saved_tag_backfill_enabled': '1'}, expected_revision=before.revision)
    assert store.snapshot().values['local_saved_tag_backfill_enabled'] == '1'
    assert store.snapshot().values['local_tagger_enabled'] == '1'
    store.close()


def test_backfill_uses_only_verified_tagless_saved_work_and_rechecks(tmp_path):
    import hashlib
    from types import SimpleNamespace
    from pixivvault_nicegui.derived_tags import DerivedTagStore, SavedTagBackfill
    from pixivvault_nicegui.models import Artwork
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState, VERIFIED, PENDING

    data = b'test-input'
    digest = hashlib.sha256(data).hexdigest()
    state = MediaVerificationState()
    state.mark('image', '1', VERIFIED, generation=('receipt-1', 'generation-1'))
    state.mark('image', '2', VERIFIED, generation=('receipt-2', 'generation-2'))
    state.mark('image', '3', PENDING, generation=('receipt-3', 'generation-3'))
    receipts = tuple(('receipt-' + wid, {'work_id': wid, 'files': [{'sha256': digest}]},
                      'generation-' + wid) for wid in ('1', '2', '3'))
    catalog = SimpleNamespace(receipts=receipts, source_pages={'1': (0,), '2': (0,), '3': (0,)})
    library = SimpleNamespace(works=(SimpleNamespace(artwork=Artwork('1', '', '', tags=())),
                                     SimpleNamespace(artwork=Artwork('2', '', '', tags=('original',))),
                                     SimpleNamespace(artwork=Artwork('3', '', '', tags=()))))
    reads, predictions = [], []
    def read_saved_page(relative, page, generation):
        reads.append((relative, page, generation))
        return data
    writer = SimpleNamespace(_media_verification=state,
        catalog_snapshot_tolerant=lambda **kwargs: catalog,
        verified_saved_receipt=lambda wid, **kwargs: next((r for r in receipts if r[1]['work_id'] == wid), None),
        read_saved_page=read_saved_page, assert_page_visible=lambda *_: None)
    tagger = SimpleNamespace(metadata_fingerprint=lambda: 'model-1',
        predict_with_fingerprint=lambda content: (predictions.append(content) or ('model-1', [('blue', .9)])))
    enabled = [False]
    store = DerivedTagStore(tmp_path)
    backfill = SavedTagBackfill(store, writer, tagger, lambda: library, lambda: enabled[0])
    try:
        assert backfill.start() is None
        assert not reads and not predictions
        enabled[0] = True
        assert backfill.start().result(timeout=5) == 1
        assert len(reads) == len(predictions) == 1
        assert backfill.tags_for('1') == (('blue', .9),)
        assert backfill.snapshot() == {'1': (('blue', .9),)}
        assert backfill.tags_for('2') is None
        state.mark('image', '1', PENDING, generation=('receipt-1', 'generation-1'))
        assert backfill.tags_for('1') is None
        assert backfill.snapshot() == {}
    finally:
        backfill.close()
        store.close()


def test_services_only_construct_backfill_after_explicit_enable(tmp_path, monkeypatch):
    from threading import RLock
    from types import SimpleNamespace
    from pixivvault_nicegui import derived_tags
    from pixivvault_nicegui.services import ApplicationServices

    settings = {'local_saved_tag_backfill_enabled': '0'}
    created = []
    class Store:
        def __init__(self, root):
            created.append(('store', root))
        def close(self):
            pass
    class Backfill:
        def __init__(self, *args, **kwargs):
            created.append(('backfill', args))
        def start(self):
            created.append(('start',))
        def pause(self):
            created.append(('pause',))
        def resume(self):
            created.append(('resume',))
    monkeypatch.setattr(derived_tags, 'DerivedTagStore', Store)
    monkeypatch.setattr(derived_tags, 'SavedTagBackfill', Backfill)
    services = object.__new__(ApplicationServices)
    services.closing = False
    services.preferences = SimpleNamespace(get_setting=lambda key, default=None: settings.get(key, default))
    services.discovery_root = tmp_path
    services.managed_downloads = object()
    services.local_tagger = object()
    services._saved_tag_backfill = None
    services._saved_tag_store = None
    services._saved_tag_lock = RLock()
    services.settled_managed_save_revision = lambda: 1
    services.sync_saved_tag_backfill()
    assert created == []
    settings['local_saved_tag_backfill_enabled'] = '1'
    services.sync_saved_tag_backfill()
    assert [item[0] for item in created] == ['store', 'backfill', 'resume', 'start']
    settings['local_saved_tag_backfill_enabled'] = '0'
    services.sync_saved_tag_backfill()
    assert created[-1] == ('pause',)


async def test_backfill_switch_persists_without_changing_existing_tagger_setting(tmp_path):
    from nicegui import Client, ui
    from pixivvault_nicegui.preferences import PreferencesStore
    from pixivvault_nicegui.ui.preferences_view import PreferencesView

    class Manager:
        status = '未検出'
        def verify(self):
            return self.status
    store = PreferencesStore(tmp_path / 'preferences.sqlite')
    client = Client(ui.page('/_d2_backfill_settings'))
    try:
        with client:
            view = PreferencesView(store, tagger=Manager())
            view.open()
            assert view.saved_tag_backfill.value is False
            view.saved_tag_backfill.set_value(True)
            assert view.save()
            assert store.get_setting('local_saved_tag_backfill_enabled') == '1'
            assert store.get_setting('local_tagger_enabled') == '1'
            view.close()
    finally:
        client.delete()
        store.close()


def test_similarity_filter_ai_tags_are_opt_in_and_original_tags_take_priority():
    from pixivvault_nicegui.discovery_similarity import SimilarityFilterIndex
    from pixivvault_nicegui.library_filters import LibraryFilters
    from pixivvault_nicegui.models import Artwork

    works = [Artwork('1', '', '', tags=('Blue',)), Artwork('2', '', '', tags=())]
    derived = {'1': (('BLUE', .8), ('sky', .7)), '2': (('sky', .9),)}
    filters = LibraryFilters(include=frozenset({'sky'}))
    assert SimilarityFilterIndex(works).candidates(filters) == set()
    assert SimilarityFilterIndex(works, ai_tags=derived).candidates(filters) == {'1', '2'}
    assert works[0].tags == ('Blue',)


def test_similarity_search_labels_and_matches_only_opted_in_ai():
    from types import SimpleNamespace
    from pixivvault_nicegui.discovery_similarity import VerifiedSimilaritySearch
    from pixivvault_nicegui.library_filters import LibraryFilters
    from pixivvault_nicegui.models import Artwork
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState, VERIFIED

    state = MediaVerificationState()
    for wid in ('1', '2'):
        state.mark('image', wid, VERIFIED, generation=('r' + wid, 'g' + wid))
    catalog = SimpleNamespace(receipts=tuple(('r' + wid, {'work_id': wid}, 'g' + wid)
                                              for wid in ('1', '2')),
                              source_pages={'1': (0,), '2': (0,)}, revision='1')
    library = SimpleNamespace(works=(SimpleNamespace(artwork=Artwork('1', '', '', tags=('Blue',))),
                                     SimpleNamespace(artwork=Artwork('2', '', '', tags=()))))
    writer = SimpleNamespace(_media_verification=state, catalog_snapshot_tolerant=lambda **_kwargs: catalog)
    seen = []
    class Source:
        def search(self, *_args, **kwargs):
            seen.append(kwargs['candidate_work_ids'])
            return {'status': 'ok', 'results': []}
    derived = {'1': (('blue', .9),), '2': (('sky', .8),)}
    source = VerifiedSimilaritySearch(Source(), writer, lambda: library, derived_tags=lambda: derived)
    filters = LibraryFilters(include=frozenset({'sky'}))
    source.search('1', 1, filters)
    assert seen[-1] == set()
    source.search('1', 1, filters, include_ai=True)
    assert seen[-1] == {'2'}
    labels = source.available_tags(include_ai=True)
    assert labels['Blue'] == 'Blue'
    assert labels['sky'] == 'sky（AI予測）'


def test_library_tag_filter_includes_predictions_only_when_selected():
    from pixivvault_nicegui.library_filters import LibraryFilters
    from pixivvault_nicegui.library_models import LibrarySnapshot, LibraryWork
    from pixivvault_nicegui.library_state import LibraryState
    from pixivvault_nicegui.models import Artwork

    art = Artwork('1', 'title', 'author', tags=())
    state = LibraryState(LibrarySnapshot((LibraryWork(art, 'author-id'),)))
    state.set_ai_tags({'1': (('sky', .9),)})
    state.set_filters(LibraryFilters(include=frozenset({'sky'})))
    assert state.matched_author_count == 0
    state.set_filters(LibraryFilters(include=frozenset({'sky'}), include_ai_tags=True))
    assert state.matched_author_count == 1
    assert art.tags == ()
