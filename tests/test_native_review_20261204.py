"""Regression checks for the isolated Native candidate review."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import sqlite3
from threading import Event
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from test_verifyfix_shelf_readonly import _interrupt_move


def test_new_legacy_reader_blocks_disk_intent_without_recovery(tmp_path, monkeypatch):
    from pixivvault_nicegui.legacy_quarantine import LegacyQuarantine
    from pixivvault_nicegui.local_media_adapter import MediaUnavailable
    from test_required_legacy_duplicates import setup
    source, writer, owner, snapshot, _, archive = setup(tmp_path)
    reader = None
    pinned = None
    try:
        _, pinned = writer.project(snapshot)
        _, interrupted = _interrupt_move(source, writer, archive, monkeypatch)
        reader = LegacyQuarantine(writer.catalog.root, snapshot, owner=owner)
        # This retains the same pinned page map, as another open viewer can.
        pinned.store = reader
        assert not reader._physical.blocked_sources
        with pytest.raises(MediaUnavailable):
            pinned.url('3', 0)
        assert pinned.get('4', 0).data
        assert archive.read_bytes() == interrupted
    finally:
        if pinned is not None:
            pinned.close()
        if reader is not None:
            reader.close()
        source.close()
        owner.close()


@pytest.mark.parametrize('method,args', [('state_snapshot', ()), ('relocation_proofs', ()),
                                         ('assert_page_visible', ('123', 0))])
def test_fold_precheck_cannot_run_across_locked_validation(tmp_path, monkeypatch, method, args):
    from test_managed_downloads import Context, Job, create
    owner, _ = create(tmp_path)
    try:
        owner.run(Job(), Context())
        generations = owner._generations
        start, precheck = Event(), Event()
        prior = generations._recover_if_pending

        def watch(**kwargs):
            precheck.set()
            return prior(**kwargs)

        def read():
            start.set()
            return getattr(generations, method)(*args, recover=False)

        monkeypatch.setattr(generations, '_recover_if_pending', watch)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with generations._lock:
                job = pool.submit(read)
                assert start.wait(2)
                raced = precheck.wait(0.2)
            job.result(3)
        assert not raced
    finally:
        owner.close()


@pytest.mark.asyncio
async def test_background_position_failure_reaches_the_saved_shelf(tmp_path, monkeypatch):
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView
    from test_author_shelf_rollout_20261201 import _fixture_shelf
    services, catalog, cache = _fixture_shelf(tmp_path)
    client = Client(ui.page('/_test_native_review_write_failure'))
    try:
        with client:
            hub = AuthorBrowseView(services, None)
            try:
                hub.show_saved('92', 'Archive')
                shelf = hub.saved_gallery
                shelf.open('101', 1)
                catalog.get('101', 1)
                with monkeypatch.context() as patch:
                    def fail(_):
                        raise sqlite3.OperationalError('synthetic write failure')
                    patch.setattr(services.preferences, '_write_author_reading_positions', fail)
                    shelf._image_loaded(SimpleNamespace(args=shelf._image_url))
                    future = services.preferences._reading_position_job
                    with pytest.raises(sqlite3.OperationalError):
                        await asyncio.wrap_future(future)
                    async def wait_for_notice():
                        while '保存できません' not in hub.status.text:
                            await asyncio.sleep(.01)
                    await asyncio.wait_for(wait_for_notice(), timeout=2)
                    assert '101' not in shelf.positions
                    assert not services.preferences.author_reading_positions('92')
            finally:
                hub.close()
    finally:
        client.delete()
        services.images.close()
        services.preferences.close()
        cache.close()


def test_configured_root_author_store_wins_over_an_archive_copy(tmp_path):
    from PIL import Image
    from pixivvault_nicegui.local_media_adapter import ReadonlyLocalMediaCatalog
    from test_local_media_adapter import snapshot, png
    direct = tmp_path / 'Author(12)'
    direct.mkdir()
    (direct / 'Work(101)_1.png').write_bytes(png('red'))
    copy = tmp_path / 'Backup'
    copy.mkdir()
    with ZipFile(copy / 'Author(12).zip', 'w') as archive:
        archive.writestr('Work(101)_1.png', png('blue'))
    catalog = ReadonlyLocalMediaCatalog(tmp_path, snapshot(pages=2))
    try:
        with Image.open(BytesIO(catalog.get('101', 0).data)) as image:
            assert image.getpixel((0, 0)) == (255, 0, 0)
    finally:
        catalog.close()


def test_scoped_invalid_report_refusal_keeps_online_queue_for_later(monkeypatch):
    from pixivvault_nicegui.external_vault import _ScopedReadNotSent
    from pixivvault_nicegui.external_vault_transport import ShaftTransport, _PendingInvalid
    from test_external_vault import profile
    transport = ShaftTransport(lambda *_a, **_kw: pytest.fail('unexpected send'), oauth_profiles=[profile()])
    pending = _PendingInvalid('synthetic')
    transport._pending_invalid[('1', 'synthetic-digest')] = pending
    payload = {'due': 15, 'generation': transport._online_generation}
    transport._online.append(payload)

    def stop(*_args, **_kwargs):
        raise _ScopedReadNotSent('stale-page')

    monkeypatch.setattr(transport, '_signed', stop)
    with pytest.raises(_ScopedReadNotSent, match='stale-page'):
        transport.online_tick(15)
    assert not pending.sending
    assert transport._online == [payload]


@pytest.mark.asyncio
async def test_stop_during_metadata_release_cannot_cancel_next_run(tmp_path, monkeypatch):
    from test_i_metadata_auto_20261117 import Transport, WORKS, make_services
    services = await make_services(tmp_path)
    cleared, retry = Event(), Event()

    class PauseAfterClear(Event):
        def clear(self):
            super().clear()
            if not cleared.is_set():
                cleared.set()
                assert retry.wait(3)

        def set(self):
            super().set()

        def is_set(self):
            return super().is_set()

    transport = Transport()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(services, '_metadata_cancel_event', PauseAfterClear())
            first = asyncio.create_task(asyncio.to_thread(
                services.run_managed_metadata_all, transport=transport, limit=1))
            try:
                assert await asyncio.to_thread(cleared.wait, 3)
                stop = asyncio.create_task(asyncio.to_thread(services.stop_managed_metadata))
                await asyncio.wait({stop}, timeout=.25)
            finally:
                retry.set()
            await first
            await stop
            second = await asyncio.to_thread(services.run_managed_metadata_all, transport=transport)
        assert second.filled == len(WORKS) - 1
    finally:
        await asyncio.to_thread(services.close)

@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['author', 'work'])
@pytest.mark.parametrize('opened', [True, False])
async def test_external_library_open_records_selected_work_only_after_launch(
        monkeypatch, action, opened):
    from pixivvault_nicegui.ui import library_view

    picked = SimpleNamespace(work_id='101', title='Selected work')
    work = SimpleNamespace(work_id='101', artwork=picked)
    author = SimpleNamespace(author_id='12', representative=work)
    calls = []

    async def launch(work_id, page=1, **kwargs):
        calls.append(('launch', work_id, page))
        if not opened:
            raise OSError('fixture launcher refused the file')

    async def record(work_id, *, artwork):
        calls.append(('record', work_id, artwork.title))

    ui = library_view.LibraryView.__new__(library_view.LibraryView)
    ui.services = SimpleNamespace(desktop=object(), open_external_saved=launch,
                                  discovery=None, learning=SimpleNamespace(record_view=record))
    ui.active, ui.closed, ui.load_error = True, False, False
    ui.subview = 'downloaded'
    ui._author_session, ui._page_session = object(), object()
    ui.state = SimpleNamespace(generation=1, snapshot=SimpleNamespace(work_for_id=lambda _: work))
    ui.author_cards = {'12': {'representative_id': '101'}}
    ui.page_cards = {('101', 2): object()}
    ui._image_provider = SimpleNamespace(token='saved', can_open_external=lambda _: True)
    monkeypatch.setattr(library_view, 'notify_action', lambda *args, **kwargs: None)

    if action == 'author':
        await ui.open_author_saved(author, ui._author_session, None)
    else:
        await ui.open_external('101', 2, 1, ui._page_session)

    expected = [('launch', '101', 1 if action == 'author' else 3)]
    if opened:
        expected.append(('record', '101', 'Selected work'))
    assert calls == expected


@pytest.mark.asyncio
async def test_ranking_public_author_switch_uses_the_saved_catalog(tmp_path):
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView
    from pixivvault_nicegui.ui.ranking_view import _ViewServices
    from test_author_shelf_rollout_20261201 import _fixture_shelf
    from test_p3_viewer_author import Images, Reader

    svc, catalog, cache = _fixture_shelf(tmp_path)
    reader = Reader()
    svc.acquire_ranking_images = lambda records: Images()
    ranking_scope = _ViewServices(svc)
    ranking_scope.images = Images()
    client = Client(ui.page('/_ranking_public_to_saved_catalog'))
    try:
        with client:
            hub = AuthorBrowseView(ranking_scope, reader)
            try:
                await hub.show('92', 'Archive')
                assert reader.authors == [('92', 'interactive')]
                hub._show_saved_tab()
                assert hub.saved_gallery.local_pin.shelf_can_open('101')
                assert hub.saved_tab.props['aria-pressed'] == 'true'
                assert reader.authors == [('92', 'interactive')]
            finally:
                hub.close()
    finally:
        client.delete()
        svc.images.close()
        svc.preferences.close()
        cache.close()


def test_completed_oauth_payout_survives_report_admission_refusal(monkeypatch):
    from pixivvault_nicegui.external_vault import _ScopedReadNotSent
    from pixivvault_nicegui.external_vault_transport import ShaftTransport
    from test_external_vault import profile
    from test_oauth_send_boundary import payout

    transport = ShaftTransport(lambda *_a, **_kw: pytest.fail('unexpected send'), oauth_profiles=[profile()])
    token = dict(access_token='generated-access', refresh_token='generated-refresh', expires_in=3600)
    monkeypatch.setattr(transport, '_signed', lambda *a, **kw: payout())
    monkeypatch.setattr(transport, '_refresh_oauth', lambda *_: (token, dict(token, user={'id': 42})))

    def refuse_report(_now):
        raise _ScopedReadNotSent('stale-page')

    monkeypatch.setattr(transport, 'online_tick', refuse_report)
    recovered = transport.fetch_account('1', 'generated', {}, 1000)
    assert recovered['access_token'] == token['access_token']
    assert len(transport._online) == 1


def test_read_blocks_both_pending_before_generations_for_the_same_zip(tmp_path):
    import json
    from hashlib import sha256
    from uuid import uuid4
    from pixivvault_nicegui.local_media_adapter import MediaUnavailable
    from test_required_legacy_duplicates import png, setup
    source, store, owner, snapshot, _, archive = setup(tmp_path)
    _, catalog = store.project(snapshot)
    try:
        physical = store._physical
        physical._ensure()
        for key, member in [('2:1', 'Zip(2).png'), ('3:1', 'Pages(3)_1.png')]:
            unit = uuid4().hex
            backup = physical._unit(unit)
            backup.mkdir()
            before = backup / 'before'
            with ZipFile(before, 'w') as file:
                file.writestr(member, png())
            journal = physical.journals / unit
            journal.mkdir()
            (journal / 'intent.json').write_text(json.dumps(dict(
                identity=physical.identity, unit=unit, kind='zip', source=archive.name,
                key=key, before_sha256=sha256(before.read_bytes()).hexdigest())))
        archive.rename(archive.with_suffix('.interrupted'))
        blocked = []
        for work in ('2', '3'):
            try:
                catalog.url(work, 0)
            except MediaUnavailable:
                blocked.append(work)
        assert blocked == ['2', '3']
        assert catalog.get('4', 0).data
    finally:
        catalog.close()
        source.close()
        owner.close()


def test_card_batch_holds_os_fence_for_the_cached_exclusions(tmp_path):
    from pixivvault_nicegui.managed_downloads import ManagedDownloadError
    from pixivvault_nicegui.managed_root_writer import writer_fence
    from test_required_legacy_duplicates import setup
    source, store, owner, snapshot, _, _ = setup(tmp_path)
    _, catalog = store.project(snapshot)

    def writer_admitted():
        try:
            with writer_fence(store.catalog.root, blocking=False):
                return True
        except ManagedDownloadError:
            return False

    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            with store.card_urls():
                assert catalog.url('2', 0)
                with store.card_urls():
                    assert not executor.submit(writer_admitted).result(timeout=5)
                assert catalog.url('3', 0)
            assert executor.submit(writer_admitted).result(timeout=5)
    finally:
        catalog.close()
        source.close()
        owner.close()


def test_failed_position_write_keeps_last_commit_and_accepts_later_position(tmp_path, monkeypatch):
    from pixivvault_nicegui.author_shelf import ShelfReadingPosition
    from pixivvault_nicegui.preferences import PreferencesError, PreferencesStore
    store = PreferencesStore(tmp_path / 'preferences.sqlite3')
    committed, rejected, latest = [ShelfReadingPosition(i, str(i) * 64) for i in (1, 2, 3)]
    entered, release = Event(), Event()
    write = store._write_author_reading_positions

    def reject_one(updates):
        if rejected in updates.values():
            entered.set()
            assert release.wait(5)
            raise PreferencesError('synthetic failed commit')
        return write(updates)

    try:
        store.save_author_reading_position('92', '101', committed)
        with monkeypatch.context() as patch:
            patch.setattr(store, '_write_author_reading_positions', reject_one)
            failed = store.queue_author_reading_position('92', '101', rejected)
            assert entered.wait(5)
            later = store.queue_author_reading_position('92', '102', latest)
            release.set()
            with pytest.raises(PreferencesError):
                failed.result(timeout=5)
            if later is not failed:
                later.result(timeout=5)
            assert store.author_reading_positions('92') == {'101': committed, '102': latest}
            assert store.author_reading_position('92', '101') == committed
        store.close()
        reopened = PreferencesStore(store.path)
        try:
            assert reopened.author_reading_positions('92') == {'101': committed, '102': latest}
        finally:
            reopened.close()
    finally:
        release.set()
        store.close()


def test_pending_legacy_archive_has_no_thumbnail_but_folder_remains_readable(tmp_path, monkeypatch):
    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
    from pixivvault_nicegui.local_media_adapter import MediaUnavailable
    from pixivvault_nicegui.media import DemoImageCatalog
    from test_required_legacy_duplicates import setup

    source, store, owner, snapshot, _, archive = setup(tmp_path)
    _, catalog = store.project(snapshot)
    registry = LibraryImageRegistry(DemoImageCatalog(()))
    registry.publish(catalog, None)
    try:
        _, interrupted = _interrupt_move(source, store, archive, monkeypatch)
        pin = registry.acquire()
        try:
            assert pin.url('3', 0, 'thumb') == ''
            assert pin.bookmark_url('3') == ''
            with pytest.raises(MediaUnavailable):
                pin.url('3', 0, 'view')
            with pytest.raises(MediaUnavailable):
                pin.get('3')
            with pytest.raises(MediaUnavailable):
                pin.external_target('3')
            assert pin.url('4', 0, 'thumb')
            assert pin.get('4').data
        finally:
            pin.close()
        assert archive.read_bytes() == interrupted
    finally:
        registry.close()
        source.close()
        owner.close()
