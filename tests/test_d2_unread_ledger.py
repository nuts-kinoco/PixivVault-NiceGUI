"""New-arrival unread is separate from existing browsing history."""

import pytest


def test_completion_seen_while_pending_does_not_become_new_after_reverification(tmp_path):
    from pixivvault_nicegui.unread_ledger import UnreadLedger

    ledger = UnreadLedger(tmp_path)
    try:
        assert ledger.initialize('user-a', set(), set(), fully_verified=True)
        assert not ledger.saved_completion('user-a', 'pending', verified=False, available_at='2026-12-22T00:00:00Z')
        assert not ledger.saved_completion('user-a', 'pending', verified=True, available_at='2026-12-23T00:00:00Z')
        assert ledger.unread('user-a', {'pending'}) == ()
    finally:
        ledger.close()


def test_initial_baseline_is_not_fabricated_as_unread(tmp_path):
    from pixivvault_nicegui.unread_ledger import UnreadLedger

    ledger = UnreadLedger(tmp_path)
    assert not ledger.initialize('user-a', {'old', 'pending-old'}, {'old'}, fully_verified=False)
    assert ledger.unread('user-a', {'old'}) == ()
    assert ledger.initialize('user-a', {'old', 'pending-old'}, {'old'}, fully_verified=True)
    assert ledger.unread('user-a', {'old'}) == ()
    assert not ledger.saved_completion('user-a', 'pending-old', verified=True, available_at='2026-12-22T00:00:00Z')
    ledger.close()


def test_only_verified_new_save_completion_creates_unread(tmp_path):
    from pixivvault_nicegui.unread_ledger import UnreadLedger

    ledger = UnreadLedger(tmp_path)
    ledger.initialize('user-a', {'old'}, {'old'}, fully_verified=True)
    assert not ledger.saved_completion('user-a', 'pending', verified=False, available_at='2026-12-22T00:00:00Z')
    assert ledger.saved_completion('user-a', 'new', verified=True, available_at='2026-12-22T00:00:00Z')
    assert not ledger.saved_completion('user-a', 'new', verified=True, available_at='2026-12-23T00:00:00Z')
    assert ledger.unread('user-a', set()) == ()
    assert ledger.unread('user-a', {'new'}) == ('new',)
    assert ledger.unread('user-b', {'new'}) == ()
    ledger.close()


def test_only_confirmed_display_marks_read_and_survives_reopen(tmp_path):
    from pixivvault_nicegui.unread_ledger import UnreadLedger

    ledger = UnreadLedger(tmp_path)
    ledger.initialize('user-a', set(), set(), fully_verified=True)
    ledger.saved_completion('user-a', 'new', verified=True, available_at='2026-12-22T00:00:00Z')
    assert not ledger.displayed('user-a', 'new', verified=False, displayed_at='2026-12-22T00:01:00Z')
    assert ledger.unread('user-a', {'new'}) == ('new',)
    assert ledger.displayed('user-a', 'new', verified=True, displayed_at='2026-12-22T00:01:00Z')
    assert not ledger.displayed('user-a', 'new', verified=True, displayed_at='2026-12-22T00:02:00Z')
    ledger.close()
    reopened = UnreadLedger(tmp_path)
    assert reopened.unread('user-a', {'new'}) == ()
    assert not reopened.saved_completion('user-a', 'new', verified=True, available_at='2026-12-23T00:00:00Z')
    reopened.close()


def test_unread_order_is_stable_and_hidden_when_unverified(tmp_path):
    from pixivvault_nicegui.unread_ledger import UnreadLedger

    ledger = UnreadLedger(tmp_path)
    ledger.initialize('user-a', set(), set(), fully_verified=True)
    for wid, stamp in (('2', '2026-12-22T01:00:00Z'), ('1', '2026-12-22T01:00:00Z'),
                       ('3', '2026-12-22T02:00:00Z')):
        assert ledger.saved_completion('user-a', wid, verified=True, available_at=stamp)
    assert ledger.unread('user-a', {'1', '2', '3'}) == ('3', '1', '2')
    assert ledger.unread('user-a', {'1', '2'}) == ('1', '2')
    ledger.close()


def test_coordinator_waits_for_complete_verification_and_checks_receipt(tmp_path):
    from types import SimpleNamespace
    from pixivvault_nicegui.unread_ledger import UnreadCoordinator, UnreadLedger, UnreadPending, saved_completion_proof
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState, VERIFIED, PENDING

    state = MediaVerificationState(initializing=True)
    state.mark('image', 'old', VERIFIED, generation=('old-receipt', 'old-gen'))
    state.mark('image', 'waiting', PENDING, generation=('waiting-receipt', 'waiting-gen'))
    entries = {'old': {'relative_receipt': 'old-receipt', 'sha256': 'old-gen'},
               'waiting': {'relative_receipt': 'waiting-receipt', 'sha256': 'waiting-gen'}}
    receipts = [('old-receipt', {'work_id': 'old'}, 'old-gen')]
    writer = SimpleNamespace(_media_verification=state,
        _generations=SimpleNamespace(state_snapshot=lambda: {'revision': 'v1', 'entries': dict(entries)},
                                     current=lambda wid, **_: entries.get(wid),
                                     work_state_token=lambda wid, **_: 'token-' + wid),
        assert_page_visible=lambda *_: None,
        catalog_snapshot_tolerant=lambda **kwargs: SimpleNamespace(receipts=tuple(receipts), revision='v1',
            source_pages={wid: (0,) for wid in entries}, work_tokens={wid: 'token-' + wid for wid in entries}))
    ledger = UnreadLedger(tmp_path)
    coordinator = UnreadCoordinator(ledger, writer, lambda: 'user-a')

    def complete(wid):
        proof = saved_completion_proof(writer, wid, entries[wid]['relative_receipt'])
        return coordinator.saved_completion(wid, '2026-12-22T00:00:00Z', proof=proof)

    assert not coordinator.initialize()
    state.finish_initialization()
    assert not coordinator.initialize()
    state.mark('image', 'waiting', VERIFIED, generation=('waiting-receipt', 'waiting-gen'))
    receipts.append(('waiting-receipt', {'work_id': 'waiting'}, 'waiting-gen'))
    assert coordinator.initialize()
    assert not complete('old')
    entries['pending'] = {'relative_receipt': 'pending-receipt', 'sha256': 'pending-gen'}
    state.mark('image', 'pending', PENDING, generation=('pending-receipt', 'pending-gen'))
    assert not complete('pending')
    state.mark('image', 'pending', VERIFIED, generation=('pending-receipt', 'pending-gen'))
    receipts.append(('pending-receipt', {'work_id': 'pending'}, 'pending-gen'))
    assert not complete('pending')
    entries['new'] = {'relative_receipt': 'new-receipt', 'sha256': 'new-gen'}
    state.mark('image', 'new', VERIFIED, generation=('new-receipt', 'new-gen'))
    receipts.append(('new-receipt', {'work_id': 'new'}, 'new-gen'))
    assert complete('new')
    assert coordinator.unread() == ('new',)
    state.mark('image', 'new', PENDING, generation=('new-receipt', 'new-gen'))
    identity = SimpleNamespace(work_id='new', relative_receipt='new-receipt', receipt_sha256='new-gen',
                               source_page_no=0, work_state_token='token-new')
    with pytest.raises(UnreadPending):
        coordinator.displayed('new', '2026-12-22T00:01:00Z', identity=identity)
    assert coordinator.unread() == ()
    state.mark('image', 'new', VERIFIED, generation=('new-receipt', 'new-gen'))
    assert coordinator.unread() == ('new',)
    wrong = SimpleNamespace(work_id='new', relative_receipt='old-receipt', receipt_sha256='old-gen',
                            source_page_no=0, work_state_token='token-new')
    assert not coordinator.displayed('new', '2026-12-22T00:02:00Z', identity=wrong)
    assert coordinator.displayed('new', '2026-12-22T00:02:00Z', identity=identity)
    assert coordinator.unread() == ()
    ledger.close()


def test_baseline_rejects_untracked_old_generation_even_after_startup(tmp_path):
    from types import SimpleNamespace
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState
    from pixivvault_nicegui.unread_ledger import UnreadCoordinator, UnreadLedger

    state = MediaVerificationState()
    entries = {'old': {'relative_receipt': 'old-receipt', 'sha256': 'old-gen'}}
    writer = SimpleNamespace(_media_verification=state,
        _generations=SimpleNamespace(state_snapshot=lambda: {'revision': 'v1', 'entries': entries}),
        catalog_snapshot_tolerant=lambda **kwargs: SimpleNamespace(receipts=(), revision='v1'))
    ledger = UnreadLedger(tmp_path)
    try:
        assert not UnreadCoordinator(ledger, writer, lambda: 'user-a').initialize()
    finally:
        ledger.close()


def test_viewer_records_unread_only_after_current_image_load():
    from types import SimpleNamespace
    from pixivvault_nicegui.ui.viewer_controller import ViewerController, _SPREAD_DEFAULTS

    events = []
    ai_events = []
    accepted = [False]
    def finish(_token):
        if accepted[0]:
            return False
        accepted[0] = True
        return True
    controller = object.__new__(ViewerController)
    controller._viewer_active = True
    controller._image_url = '/media/current'
    controller._image_token = object()
    controller._request_serial = 1
    controller._quality = 'view'
    controller._quality_available = True
    controller._viewer_state = SimpleNamespace(finish_image=finish,
        selected_artwork=SimpleNamespace(work_id='1'), selected_page=0, selected_id='1')
    controller.viewer_image = SimpleNamespace(style=lambda *_: None, props={})
    controller.viewer = SimpleNamespace(root=SimpleNamespace(props={}), set_zoom_ready=lambda *_: None,
        set_quality_mode=lambda *_args, **_kwargs: None, set_status=lambda *_: None,
        download_button=SimpleNamespace(set_enabled=lambda *_: None))
    controller.services = SimpleNamespace(managed_downloads=None, record_saved_display=lambda identity: events.append(identity.work_id))
    controller._unread_display_identity = SimpleNamespace(work_id='1')
    controller._load_displayed_ai_tags = lambda identity: ai_events.append(identity.work_id)
    controller._viewer_save = SimpleNamespace(busy=False)
    controller.dialog = SimpleNamespace(open=lambda: None)
    controller._record_displayed_work = lambda: None
    controller._stage2_pin = None
    controller._prefetch_next_view_page = lambda: None
    controller._spread_settings = _SPREAD_DEFAULTS.copy()
    controller._spread_space = False
    controller._spread_animation = False
    controller._spread_peer_result = None
    controller._image_loaded(SimpleNamespace(args='/media/other'))
    assert events == []
    controller._image_loaded(SimpleNamespace(args='/media/current'))
    controller._image_loaded(SimpleNamespace(args='/media/current'))
    assert events == ['1']
    assert ai_events == ['1']


def test_unread_write_rolls_back_when_verification_changes_before_commit(tmp_path):
    from pixivvault_nicegui.unread_ledger import UnreadLedger

    ledger = UnreadLedger(tmp_path)
    try:
        ledger.initialize('user-a', set(), set(), fully_verified=True)
        assert not ledger.saved_completion('user-a', 'new', verified=True,
            available_at='2026-12-22T00:00:00Z', validate=lambda: False)
        assert ledger.unread('user-a', {'new'}) == ()
        assert ledger.saved_completion('user-a', 'new', verified=True,
            available_at='2026-12-22T00:01:00Z', validate=lambda: True)
        assert not ledger.displayed('user-a', 'new', verified=True,
            displayed_at='2026-12-22T00:02:00Z', validate=lambda: False)
        assert ledger.unread('user-a', {'new'}) == ('new',)
    finally:
        ledger.close()


def test_unread_service_does_not_initialize_without_verified_account():
    from pixivvault_nicegui.services import ApplicationServices

    services = ApplicationServices(0)
    try:
        assert not services.schedule_unread_initialization()
        assert not services.record_saved_display('1')
    finally:
        services.close()


def test_library_new_unread_filter_keeps_existing_history_filter_independent():
    from pixivvault_nicegui.library_filters import LibraryFilters
    from pixivvault_nicegui.library_models import LibrarySnapshot, LibraryWork
    from pixivvault_nicegui.library_state import LibraryState
    from pixivvault_nicegui.models import Artwork

    first = Artwork('1', 'first', 'author', tags=('blue',), viewed=True)
    second = Artwork('2', 'second', 'author', tags=('red',), viewed=False)
    state = LibraryState(LibrarySnapshot((LibraryWork(first, 'author-id'), LibraryWork(second, 'author-id'))))
    state.set_new_unread({'2'}, enabled=True)
    state.set_filters(LibraryFilters(include=frozenset({'blue'})))
    assert state.matched_author_count == 0
    state.set_filters(LibraryFilters(include=frozenset({'red'})))
    assert state.matched_author_count == 1
    assert state.open_author('author-id')
    assert {page.work.work_id for page in state.visible_pages} == {'2'}
    state.close_author()
    state.set_new_unread(set(), enabled=False)
    state.set_filters(LibraryFilters(unread_only=True))
    assert state.matched_author_count == 0  # Existing representative-history rule remains unchanged.


async def test_library_unread_controls_remain_present_and_disable_at_zero():
    from nicegui import Client, ui
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ui.library_view import LibraryView

    services = ApplicationServices(0)
    services.new_unread_snapshot = lambda: ()
    services._unread_account = lambda: 'user-a'
    client = Client(ui.page('/_d2_unread_zero'))
    try:
        with client:
            view = LibraryView(services)
            await view._refresh_new_unread()
            assert view.new_unread_filter.text == '新着未読（0件）'
            assert view.new_unread_button.text == '新着未読を巡回'
            assert not view.new_unread_button.enabled
            assert view.new_unread_button.visible
    finally:
        client.delete()
        services.close()


async def test_unread_tour_freezes_order_and_only_records_displayed_work():
    import asyncio
    from types import SimpleNamespace
    from nicegui import Client, ui
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ui.library_view import LibraryView

    services = ApplicationServices(3)
    ids = [work.work_id for work in services.library_snapshot().works[:2]]
    unread = list(reversed(ids))
    displayed = []
    services._unread_account = lambda: 'user-a'
    services.new_unread_snapshot = lambda: tuple(unread)
    services.verified_saved_first_page = lambda wid: 0 if wid in ids else None
    services.record_saved_display = lambda identity: displayed.append(identity.work_id)
    client = Client(ui.page('/_d2_unread_tour'))
    try:
        with client:
            view = LibraryView(services)
            view._saved_display_identity = lambda wid, _page: SimpleNamespace(work_id=wid)
            await view.start_new_unread_tour()
            assert view._viewer_state.selected_id == unread[0]
            assert view._viewer_work_ids() == tuple(unread)
            assert displayed == []
            view._image_loaded(SimpleNamespace(args=view._image_url))
            assert displayed == [unread[0]]
            first, second = unread
            unread.pop(0)
            assert view._viewer_work_ids() == (first, second)
            view.move_work(1)
            await asyncio.sleep(.05)
            assert view._viewer_state.selected_id == second
            view.close_viewer(restore_focus=False)
            assert displayed == [first]
            assert view._unread_tour is None
    finally:
        client.delete()
        services.close()


async def test_two_windows_keep_tour_order_and_refresh_after_display():
    from types import SimpleNamespace
    from nicegui import Client, ui
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ui.library_view import LibraryView

    services = ApplicationServices(3)
    ids = [work.work_id for work in services.library_snapshot().works[:2]]
    unread = list(reversed(ids))
    services._unread_account = lambda: 'user-a'
    services.new_unread_snapshot = lambda: tuple(unread)
    services.verified_saved_first_page = lambda wid: 0 if wid in ids else None
    def displayed(identity):
        unread.remove(identity.work_id)
        services._unread_revision += 1
    services.record_saved_display = displayed
    first = Client(ui.page('/_d2_unread_window_a'))
    second = Client(ui.page('/_d2_unread_window_b'))
    try:
        with first:
            a = LibraryView(services)
            a._saved_display_identity = lambda wid, _page: SimpleNamespace(work_id=wid)
            await a._refresh_new_unread()
            await a.start_new_unread_tour()
        with second:
            b = LibraryView(services)
            await b._refresh_new_unread()
        before = a._viewer_work_ids()
        with first:
            a._image_loaded(SimpleNamespace(args=a._image_url))
            assert a._viewer_work_ids() == before
        with second:
            await b._refresh_after_managed_save()
            assert b.new_unread_filter.text == '新着未読（1件）'
        with first:
            a.close_viewer(restore_focus=False)
            await a._refresh_after_managed_save()
            assert a.new_unread_filter.text == '新着未読（1件）'
    finally:
        first.delete()
        second.delete()
        services.close()


def test_two_ledger_connections_preserve_read_state_across_restart(tmp_path):
    from pixivvault_nicegui.unread_ledger import UnreadLedger

    a = UnreadLedger(tmp_path)
    b = UnreadLedger(tmp_path)
    try:
        assert a.initialize('user-a', set(), set(), fully_verified=True)
        assert a.saved_completion('user-a', 'new', verified=True, available_at='2026-12-22T00:00:00Z')
        assert b.unread('user-a', {'new'}) == ('new',)
        assert b.displayed('user-a', 'new', verified=True, displayed_at='2026-12-22T00:01:00Z')
        assert a.unread('user-a', {'new'}) == ()
    finally:
        b.close()
        a.close()
    reopened = UnreadLedger(tmp_path)
    try:
        assert reopened.unread('user-a', {'new'}) == ()
        assert not reopened.saved_completion('user-a', 'new', verified=True, available_at='2026-12-23T00:00:00Z')
    finally:
        reopened.close()


def test_concurrent_display_and_new_save_preserve_both_updates(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from pixivvault_nicegui.unread_ledger import UnreadLedger

    a, b = UnreadLedger(tmp_path), UnreadLedger(tmp_path)
    try:
        assert a.initialize('user-a', set(), set(), fully_verified=True)
        assert a.saved_completion('user-a', 'first', verified=True, available_at='2026-12-22T00:00:00Z')
        ready = Barrier(2)
        def mark_read():
            ready.wait(timeout=5)
            return a.displayed('user-a', 'first', verified=True, displayed_at='2026-12-22T00:01:00Z')
        def save_second():
            ready.wait(timeout=5)
            return b.saved_completion('user-a', 'second', verified=True, available_at='2026-12-22T00:02:00Z')
        with ThreadPoolExecutor(max_workers=2) as executor:
            read = executor.submit(mark_read)
            save = executor.submit(save_second)
            assert read.result(timeout=10)
            assert save.result(timeout=10)
        assert a.unread('user-a', {'first', 'second'}) == ('second',)
        assert b.unread('user-a', {'first', 'second'}) == ('second',)
    finally:
        b.close()
        a.close()


@pytest.mark.parametrize('race', ['none', 'unrelated', 'superseded', 'deferred', 'display-first'])
def test_service_connects_completion_and_verified_display_events(tmp_path, monkeypatch, race):
    from threading import Event, RLock
    from types import SimpleNamespace
    from pixivvault_nicegui.managed_downloads import ManagedPageIdentity
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState, PENDING, VERIFIED
    from pixivvault_nicegui.services import ApplicationServices

    state = MediaVerificationState()
    entries = {'old': {'relative_receipt': 'old-r', 'sha256': 'old-g'}}
    revision = ['v1']
    state.mark('image', 'old', VERIFIED, generation=('old-r', 'old-g'))
    def catalog(**_kwargs):
        rows = tuple((item['relative_receipt'], {'work_id': wid}, item['sha256'])
                     for wid, item in entries.items()
                     if state.is_verified_generation('image', wid, (item['relative_receipt'], item['sha256'])))
        return SimpleNamespace(receipts=rows, revision=revision[0],
                               source_pages={wid: (0,) for wid in entries},
                               work_tokens={wid: 'token-' + wid for wid in entries})
    writer = SimpleNamespace(_media_verification=state, catalog_snapshot_tolerant=catalog,
        _generations=SimpleNamespace(state_snapshot=lambda **_: {'revision': revision[0], 'entries': dict(entries)},
                                     current=lambda wid, **_: entries.get(wid),
                                     work_state_token=lambda wid, **_: 'token-' + wid),
        assert_page_visible=lambda *_: None)
    services = object.__new__(ApplicationServices)
    services.closing = False
    services.discovery_root = tmp_path
    services.managed_downloads = writer
    services._unread_lock = RLock()
    services._unread_executor = services._unread_ledger = services._unread_coordinator = None
    services._unread_pending = {}
    services._unread_revision = services._managed_save_revision = 0
    services.sync_saved_tag_backfill = lambda: None
    reader, account = object(), ['user-a']
    services._verified_visual_account = lambda: (reader, account[0])
    release = Event()

    def drain():
        services._unread_executor.submit(lambda: None).result(timeout=5)

    try:
        assert services.schedule_unread_initialization()
        drain()
        assert services.new_unread_snapshot() == ()
        services._prepare_unread_baseline('new', 'job-new', 1, True)
        entries['new'] = {'relative_receipt': 'new-r', 'sha256': 'new-g'}
        revision[0] = 'v2'
        state.mark('image', 'new', VERIFIED, generation=('new-r', 'new-g'))

        def finish(relative):
            services._managed_job_finished(SimpleNamespace(state='done', kind='pixiv-illust',
                                                           target_id='new', result=relative, job_id='job-new', attempt=1))

        if race == 'unrelated':
            ledger = services._unread_ledger
            original = ledger.saved_completion
            original_catalog = writer.catalog_snapshot_tolerant
            changed_during_scan = False

            def change_during_catalog(**kwargs):
                nonlocal changed_during_scan
                if not changed_during_scan:
                    changed_during_scan = True
                    state.mark('image', 'old', PENDING, generation=('old-r', 'old-g'))
                return original_catalog(**kwargs)

            def concurrent(*args, validate, **kwargs):
                def changed():
                    state.finish_pending('image', 'old', ('old-r', 'old-g'), VERIFIED)
                    return validate()
                return original(*args, validate=changed, **kwargs)

            monkeypatch.setattr(writer, 'catalog_snapshot_tolerant', change_during_catalog)
            monkeypatch.setattr(ledger, 'saved_completion', concurrent)
        if race in ('superseded', 'deferred'):
            services._unread_executor.submit(release.wait, 5)
        if race == 'display-first':
            identity = ManagedPageIdentity('new', 0, 1, 'author', 'new-r', 'new-g', 'token-new')
            assert services.record_saved_display(identity)
            drain()
            finish('new-r')
            drain()
            assert services.new_unread_snapshot() == ()
            return
        finish('new-r')
        if race == 'superseded':
            entries['new'] = {'relative_receipt': 'replacement-r', 'sha256': 'replacement-g'}
            revision[0] = 'v3'
            state.mark('image', 'new', VERIFIED, generation=('replacement-r', 'replacement-g'))
            release.set()
            drain()
            assert services.new_unread_snapshot() == ()
            finish('replacement-r')
        elif race == 'deferred':
            state.mark('image', 'new', PENDING, generation=('new-r', 'new-g'))
            release.set()
            drain()
            assert services.new_unread_snapshot() == ()
            state.finish_pending('image', 'new', ('new-r', 'new-g'), VERIFIED)
            services.schedule_unread_initialization()
        drain()
        if race == 'superseded':
            # The replacement did not begin a first save; its repeat terminal event is not new.
            stale = ManagedPageIdentity('new', 0, 1, 'author', 'new-r', 'new-g', 'token-new')
            assert services.record_saved_display(stale)
            drain()
            assert services.new_unread_snapshot() == ()
            assert services._unread_ledger._conn.execute(
                "SELECT available_at,read_at FROM seen WHERE account='user-a' AND work_id='new'"
            ).fetchone() == (None, None)
            return
        assert services.new_unread_snapshot() == ('new',)
        relative, generation = entries['new'].values()
        identity = ManagedPageIdentity('new', 0, 1, 'author', relative, generation, 'token-new')
        if race == 'deferred':
            state.mark('image', 'new', PENDING, generation=(relative, generation))
        assert services.record_saved_display(identity)
        drain()
        if race == 'deferred':
            state.finish_pending('image', 'new', (relative, generation), VERIFIED)
            services.schedule_unread_initialization()
            drain()
        assert services.new_unread_snapshot() == ()
        account[0] = 'user-b'
        assert services.new_unread_snapshot() is None
    finally:
        release.set()
        if services._unread_executor is not None:
            services._unread_executor.shutdown(wait=True)
        if services._unread_ledger is not None:
            services._unread_ledger.close()


def test_changed_verification_is_unknown_not_verified_zero(tmp_path):
    from types import SimpleNamespace
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState, VERIFIED, PENDING
    from pixivvault_nicegui.unread_ledger import UnreadCoordinator, UnreadLedger

    state = MediaVerificationState()
    state.mark('image', '1', VERIFIED, generation=('r1', 'g1'))
    entries = {'1': {'relative_receipt': 'r1', 'sha256': 'g1'}}
    def changing(**_kwargs):
        state.mark('image', '1', PENDING, generation=('r1', 'g1'))
        return SimpleNamespace(receipts=(), revision='v1')
    writer = SimpleNamespace(_media_verification=state, catalog_snapshot_tolerant=changing,
        _generations=SimpleNamespace(state_snapshot=lambda: {'revision': 'v1', 'entries': entries}))
    ledger = UnreadLedger(tmp_path)
    try:
        ledger.initialize('user-a', {'1'}, {'1'}, fully_verified=True)
        assert UnreadCoordinator(ledger, writer, lambda: 'user-a').unread() is None
    finally:
        ledger.close()


def test_first_verified_source_page_maps_to_first_visible_viewer_page():
    from types import SimpleNamespace
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState, VERIFIED
    from pixivvault_nicegui.services import ApplicationServices

    state = MediaVerificationState()
    state.mark('image', '1', VERIFIED, generation=('receipt', 'generation'))
    checks = []
    catalog = SimpleNamespace(receipts=(('receipt', {'work_id': '1'}, 'generation'),),
                              source_pages={'1': (2, 3)})
    writer = SimpleNamespace(_media_verification=state,
        catalog_snapshot_tolerant=lambda **_kwargs: catalog,
        assert_page_visible=lambda wid, page: checks.append((wid, page)))
    services = object.__new__(ApplicationServices)
    services.managed_downloads = writer
    services.closing = False
    assert services.verified_saved_first_page('1') == 0
    assert checks == [('1', 2)]
