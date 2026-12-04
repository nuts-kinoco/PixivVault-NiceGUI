"""Regression tests for lock ordering (K1) and mixed/blocked author cards (K2)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import BytesIO
from threading import Event
from types import MethodType, SimpleNamespace
from zipfile import ZIP_STORED, ZipFile

import pytest
from PIL import Image


def _probe_lock_free(lock) -> bool:
    """Return True if another thread can acquire `lock` without blocking."""
    def attempt() -> bool:
        acquired = lock.acquire(blocking=False)
        if acquired:
            lock.release()
        return acquired

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(attempt).result(timeout=5)


def _patterned_png() -> bytes:
    img = Image.new('RGB', (32, 32), 'white')
    for y in range(32):
        for x in range(32):
            if (x // 4 + y // 4) % 2 == 0:
                img.putpixel((x, y), (x * 7 % 256, y * 7 % 256, 40))
    out = BytesIO()
    img.save(out, format='PNG')
    return out.getvalue()


@pytest.mark.parametrize('entry', [
    'url_for',
    'can_open',
    'local_url',
    'prefetch_view_url_for',
    'bookmark_url_for',
])
def test_registry_url_methods_release_lock_before_provider_call(entry):
    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
    from pixivvault_nicegui.library_models import LibraryWork
    from pixivvault_nicegui.local_media_adapter import LegacyRecoveryRequired
    from pixivvault_nicegui.media import DemoImageCatalog
    from pixivvault_nicegui.models import Artwork

    registry = LibraryImageRegistry(DemoImageCatalog(()))
    observed: list[bool] = []
    raise_recovery = False

    class LocalProbe:
        def __init__(self):
            work = LibraryWork(Artwork('101', 'Still', 'Author', author_id='12'), '12')
            novel = LibraryWork(Artwork('novel:202', 'Story', 'Author', author_id='12'), '12',
                                work_type='novel', has_thumbnail_url=True)
            self.works = {'101': work, 'novel:202': novel}

        def supports_novel_cover(self, work_id):
            return work_id == 'novel:202'

        def url(self, work_id, page_no=0, variant='view'):
            observed.append(_probe_lock_free(registry._lock))
            if raise_recovery:
                raise LegacyRecoveryRequired('synthetic unsettled move')
            return f'/media/{work_id}/{page_no}/{variant}.png'

        def close(self):
            pass

    class RemoteProbe:
        def __init__(self):
            self.works = {'novel:202': SimpleNamespace(thumbnail='https://example.invalid/t.jpg')}

        def url(self, work_id, page_no=0, variant='view'):
            observed.append(_probe_lock_free(registry._lock))
            return f'/media/{work_id}/{page_no}/{variant}.png'

        def close(self):
            pass

    token = registry.publish(LocalProbe(), RemoteProbe())
    try:
        if entry == 'url_for':
            assert registry.url_for(token, '101', 0, 'thumb').startswith('/media/101/0/thumb.png?catalog=')
            raise_recovery = True
            assert registry.url_for(token, '101', 0, 'thumb') == ''
        elif entry == 'can_open':
            assert registry.can_open(token, '101') is True
            raise_recovery = True
            assert registry.can_open(token, '101') is False
        elif entry == 'local_url':
            assert registry.local_url('101', variant='thumb').startswith('/media/101/0/thumb.png?catalog=')
            raise_recovery = True
            assert registry.local_url('101', variant='thumb') == ''
        elif entry == 'prefetch_view_url_for':
            assert registry.prefetch_view_url_for(
                token, '101', 0, before_decode=False).startswith('/media/101/0/view.png?catalog=')
        elif entry == 'bookmark_url_for':
            assert registry.bookmark_url_for(token, 'novel:202') == f'/media/novel:202/0/bookmark_thumb.png?catalog={token}'
            assert registry.bookmark_url_for(token, '101').startswith('/media/101/0/thumb.png?catalog=')
        assert observed and all(observed)
        assert registry._versions[token].refs == 0
    finally:
        registry.close()


def test_prefetch_verification_and_url_use_the_same_snapshot():
    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
    from pixivvault_nicegui.media import DemoImageCatalog

    verifying = Event()
    allow_verified = Event()
    closed = Event()
    registry = LibraryImageRegistry(DemoImageCatalog(()))

    def verify(work_id, page_no):
        verifying.set()
        assert allow_verified.wait(timeout=5)
        return True

    original = SimpleNamespace(
        works={'101': object()},
        url=lambda *_: '/media/101/0/view.png',
        has_verified_view_page=verify,
        close=closed.set,
    )
    original_token = registry.publish(original, None)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(registry.prefetch_view_url_for, None, '101', 0, before_decode=True)
            try:
                assert verifying.wait(timeout=5)
                registry.publish(None, None)
                assert not closed.is_set()
            finally:
                allow_verified.set()
            assert pending.result(timeout=5) == f'/media/101/0/view.png?catalog={original_token}&verified_view=1'
        assert closed.is_set()
        assert original_token not in registry._versions
    finally:
        registry.close()


@pytest.mark.parametrize('operation', ['url', 'can_open'])
def test_card_urls_and_concurrent_registry_lookup_do_not_deadlock(tmp_path, monkeypatch, operation):
    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
    from pixivvault_nicegui.media import DemoImageCatalog
    from test_required_legacy_duplicates import setup

    source, store, owner, snapshot, _, _ = setup(tmp_path)
    _, catalog = store.project(snapshot)
    registry = LibraryImageRegistry(DemoImageCatalog(()))
    registry.publish(catalog, None)
    pin = registry.acquire()
    entered_provider = Event()
    original_url = catalog.url

    def watched_url(work_id, page_no=0, variant='view'):
        if work_id == '3':
            entered_provider.set()
        return original_url(work_id, page_no, variant)

    monkeypatch.setattr(catalog, 'url', watched_url)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            with store.card_urls():
                worker = pool.submit(
                    (lambda: pin.url('3', 0, 'thumb'))
                    if operation == 'url'
                    else (lambda: pin.can_open('3'))
                )
                assert entered_provider.wait(timeout=5)
                # Let the fence unwind before joining the worker if the
                # inverted lock order is reintroduced.
                assert _probe_lock_free(registry._lock)
                assert pin.url('2', 0, 'thumb').startswith('/media/2/0/thumb.png?catalog=')
                assert pin.can_open('2') is True
            result = worker.result(timeout=5)
        if operation == 'url':
            assert result.startswith('/media/3/0/thumb.png?catalog=')
        else:
            assert result is True
    finally:
        pin.close()
        registry.close()
        source.close()
        owner.close()


@pytest.mark.asyncio
async def test_open_external_saved_rechecks_a_zip_admitted_before_quarantine(tmp_path, monkeypatch):
    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
    from pixivvault_nicegui.local_media_adapter import MediaUnavailable
    from pixivvault_nicegui.media import DemoImageCatalog
    from test_required_legacy_duplicates import setup
    from test_verifyfix_shelf_readonly import _interrupt_move

    source, legacy, owner, snapshot, root, archive = setup(tmp_path)
    _, catalog = legacy.project(snapshot)
    registry = LibraryImageRegistry(DemoImageCatalog(()))
    registry.publish(catalog, None)
    pin = registry.acquire()
    opened = []
    checked_target = registry.external_target
    interrupted = None

    def admit_then_interrupt(*args):
        nonlocal interrupted
        target = checked_target(*args)
        assert target == archive
        _, interrupted = _interrupt_move(source, legacy, archive, monkeypatch)
        return target

    monkeypatch.setattr(registry, 'external_target', admit_then_interrupt)
    try:
        services = _make_library_services(snapshot, registry, legacy, owner, root, opened, [])
        with pytest.raises(MediaUnavailable, match='legacy source recovery required'):
            await services.open_external_saved('3', catalog_token=pin.token, author_id='92')
        assert opened == []
        assert archive.read_bytes() == interrupted
    finally:
        pin.close()
        registry.close()
        source.close()
        owner.close()


@pytest.mark.parametrize('readonly', [False, True])
def test_external_archive_rejects_a_link_before_normalizing_candidate(tmp_path, monkeypatch, readonly):
    import stat

    from pixivvault_nicegui.local_media_adapter import MediaUnavailable
    from test_required_legacy_duplicates import setup

    source, legacy, owner, _, _, archive = setup(tmp_path, readonly=readonly)
    lstat = type(archive).lstat

    def linked(path):
        # Emulate Windows reporting a link on the candidate. The default test
        # account does not need permission to create real Windows symlinks.
        if path.name == archive.name:
            return SimpleNamespace(st_mode=stat.S_IFLNK, st_file_attributes=0)
        return lstat(path)

    monkeypatch.setattr(type(archive), 'lstat', linked)
    try:
        with pytest.raises(MediaUnavailable):
            legacy.external_archive(archive)
    finally:
        source.close()
        if owner is not None:
            owner.close()


def test_readonly_external_archive_accepts_an_existing_hardlink(tmp_path):
    from test_required_legacy_duplicates import setup

    source, legacy, _, _, root, archive = setup(tmp_path, readonly=True)
    try:
        linked = root / 'Backup(92).zip'
        linked.hardlink_to(archive)
        assert legacy.external_archive(linked) == linked
    finally:
        source.close()


@pytest.mark.parametrize('method', ['url', 'get', 'peek', 'external_target', 'source_page_identity'])
def test_managed_catalog_releases_lock_before_visibility_check(tmp_path, monkeypatch, method):
    from pixivvault_nicegui.managed_download_catalog import build_managed_library
    from test_managed_downloads import Context, Job, create

    owner, _ = create(tmp_path)
    owner.run(Job(), Context())
    _, catalog, _ = build_managed_library(owner)
    observed: list[bool] = []
    original_check = owner.assert_page_visible

    def watched_check(work_id, page_no):
        observed.append(_probe_lock_free(catalog._lock))
        return original_check(work_id, page_no)

    monkeypatch.setattr(owner, 'assert_page_visible', watched_check)
    try:
        if method == 'url':
            assert catalog.url('123', 0, 'thumb') == '/media/123/0/thumb.png'
        elif method == 'get':
            assert catalog.get('123', 0, 'view').data
        elif method == 'peek':
            assert catalog.peek('123', 0, 'view', promote=False) is None
        elif method == 'external_target':
            assert catalog.external_target('123', 0).is_file()
        elif method == 'source_page_identity':
            assert catalog.source_page_identity('123', 0) is not None
        assert observed and all(observed)
    finally:
        catalog.close()
        owner.close()


def test_managed_quarantine_finish_purges_acquires_writer_fence_before_lock(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from pixivvault_nicegui import managed_quarantine
    from test_managed_downloads import Context, Job, create

    owner, _ = create(tmp_path)
    owner.run(Job(), Context())
    quarantine = owner.quarantine
    quarantine.root.mkdir(parents=True, exist_ok=True)
    quarantine.operations.mkdir(parents=True, exist_ok=True)
    observed: list[bool] = []
    original_fence = managed_quarantine.writer_fence

    @contextmanager
    def watched_fence(root, **kwargs):
        observed.append(_probe_lock_free(quarantine._lock))
        with original_fence(root, **kwargs):
            yield

    missing_copy = quarantine.operations / 'synthetic-missing.bin'
    monkeypatch.setattr(managed_quarantine, 'writer_fence', watched_fence)
    monkeypatch.setattr(quarantine, 'location', lambda: quarantine.root)
    monkeypatch.setattr(quarantine, '_pending_purge_files', lambda: [missing_copy])
    try:
        assert quarantine.finish_purges() == 0
        assert observed == [True]
    finally:
        owner.close()


def _make_library_services(snapshot, registry, legacy, owner, legacy_root, opened_paths, recorded_views):
    from pixivvault_nicegui.services import ApplicationServices

    async def record_view(work_id, *, artwork):
        recorded_views.append((work_id, artwork.title))

    svc = SimpleNamespace(
        images=registry,
        acquire_library_images=registry.acquire,
        library_snapshot=lambda: snapshot,
        library_refresh_available=False,
        managed_downloads=owner,
        legacy_quarantine=legacy,
        library_image_root=legacy_root,
        desktop=SimpleNamespace(launcher=object(), open_saved=lambda target: opened_paths.append(target)),
        external_vault=None,
        live_client=None,
        closing=False,
        discovery=None,
        learning=SimpleNamespace(record_view=record_view),
        preferences=None,
    )
    svc.open_external_saved = MethodType(ApplicationServices.open_external_saved, svc)
    return svc


@pytest.mark.asyncio
async def test_mixed_author_card_opens_healthy_work_and_keeps_unsettled_zip_blocked(tmp_path, monkeypatch):
    from nicegui import Client, ui
    from pixivvault_nicegui.composite_library import CompositeLocalCatalog, compose_library
    from pixivvault_nicegui.legacy_quarantine import LegacyQuarantine
    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
    from pixivvault_nicegui.library_models import LibrarySnapshot, LibraryWork
    from pixivvault_nicegui.local_media_adapter import MediaUnavailable
    from pixivvault_nicegui.managed_download_catalog import build_managed_library
    from pixivvault_nicegui.managed_downloads import ManagedPixivDownloads
    from pixivvault_nicegui.duplicate_inspection import ManagedDuplicateInspection
    from pixivvault_nicegui.media import DemoImageCatalog
    from pixivvault_nicegui.models import Artwork
    from pixivvault_nicegui.ui.library_view import LibraryView
    from test_managed_downloads import Client as ManagedClient, Context, Job, record
    from test_required_legacy_duplicates import png
    from test_verifyfix_shelf_readonly import _interrupt_move

    original = tmp_path / 'legacy'
    original.mkdir()
    folder = original / 'Author(91)'
    folder.mkdir()
    (folder / 'Folder(1).png').write_bytes(png())
    (folder / 'Peer(4).png').write_bytes(png())
    archive = original / 'Other(92).zip'
    with ZipFile(archive, 'w', ZIP_STORED) as z:
        z.writestr('Zip(2).png', png())
        z.writestr('Pages(3)_1.png', png())
        z.writestr('Pages(3)_2.png', png())

    # Legacy work '3' is newest so it becomes author '92' representative.
    legacy_snapshot = LibrarySnapshot((
        LibraryWork(Artwork('1', 'Folder', 'AuthorA', author_id='91'), '91',
                    last_backup='2026-01-01T00:00:00+00:00'),
        LibraryWork(Artwork('4', 'Peer', 'AuthorA', author_id='91'), '91',
                    last_backup='2026-01-01T00:00:00+00:00'),
        LibraryWork(Artwork('2', 'Zip', 'MixedAuthor', author_id='92'), '92',
                    last_backup='2026-01-02T00:00:00+00:00'),
        LibraryWork(Artwork('3', 'Pages', 'MixedAuthor', author_id='92', page_count=2), '92',
                    last_backup='2099-01-01T00:00:00+00:00'),
    ))
    managed_rec = replace(record(), author_id='92', author_name='MixedAuthor')
    managed_client = ManagedClient()
    managed_client.payload = _patterned_png()
    owner = ManagedPixivDownloads(tmp_path / 'managed', managed_client, resolve_record=lambda _: managed_rec)
    legacy = LegacyQuarantine(original, legacy_snapshot, owner=owner, source_guard=lambda: None)
    source = ManagedDuplicateInspection(owner, legacy=legacy)
    registry = LibraryImageRegistry(DemoImageCatalog(()))
    client = Client(ui.page('/_test_neon_k_mixed_author'))
    opened_paths = []
    recorded_views = []
    try:
        owner.run(Job(), Context())
        managed_snapshot, managed_catalog, managed_bookmarks = build_managed_library(owner)
        visible_legacy, legacy_catalog = legacy.project(legacy_snapshot)
        composition = compose_library(
            visible_legacy,
            managed_snapshot,
            (),
            managed_bookmarks,
            managed_source_pages=managed_catalog.source_pages,
            managed_original_page_counts={r['work_id']: r['page_count'] for _, r, _ in managed_catalog.receipts},
        )
        composite = CompositeLocalCatalog(composition, legacy_catalog=legacy_catalog,
                                          managed_catalog=managed_catalog)
        registry.publish(composite, None)

        _, interrupted = _interrupt_move(source, legacy, archive, monkeypatch)
        services = _make_library_services(composition.snapshot, registry, legacy, owner,
                                          original, opened_paths, recorded_views)
        with client:
            view = LibraryView(services, navigation_view='downloaded')
            try:
                author = next(item for item in view.state.visible_authors if item.author_id == '92')
                assert author.representative.work_id == '3'
                card = view.author_cards['92']
                assert card['open_without_image'] is True
                assert card['representative_id'] == '123'
                assert card['src'].startswith('/media/123/0/thumb.png?catalog=')
                assert '復旧が必要' in view.recovery_notice.text

                # Clicking/Enter on the author card opens the author's pages.
                await view._author_grid_event({
                    'work_id': '92',
                    'action': 'open',
                    'epoch': view.author_grid.render_epoch,
                })
                assert view.state.selected_author_id == '92'

                # Quarantined representative pages remain blocked and disabled.
                blocked_page = view.page_cards[('3', 0)]
                assert blocked_page['src'] == ''
                assert blocked_page['disabled'] is True
                assert blocked_page['external'] is False
                assert blocked_page['similar'] is False
                view.open_page('3', 0)
                assert not view._viewer_state.viewer_open

                # Same author's healthy managed work remains viewable and external-openable.
                healthy_page = view.page_cards[('123', 0)]
                assert healthy_page['src'].startswith('/media/123/0/thumb.png?catalog=')
                assert healthy_page['disabled'] is False
                assert healthy_page['external'] is True

                with pytest.raises(MediaUnavailable):
                    view._image_provider.get('3', 0)
                assert view._image_provider.get('123', 0).data

                # Author card "保存先を開く" opens the healthy managed target, never the unsettled ZIP.
                view.close_author()
                await view.open_author_saved(author, view._author_session, None)
                assert len(opened_paths) == 1
                assert opened_paths[0].is_relative_to(owner.root)
                assert opened_paths[0] != archive
                assert recorded_views == [('123', 'synthetic title')]
                assert archive.read_bytes() == interrupted
            finally:
                view.close()
    finally:
        client.delete()
        registry.close()
        source.close()
        owner.close()


@pytest.mark.asyncio
async def test_all_blocked_author_card_opens_to_disabled_pages_without_weakening_quarantine(
        tmp_path, monkeypatch):
    from nicegui import Client, ui
    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
    from pixivvault_nicegui.local_media_adapter import MediaUnavailable
    from pixivvault_nicegui.media import DemoImageCatalog
    from pixivvault_nicegui.ui import library_view
    from pixivvault_nicegui.ui.library_view import LibraryView
    from test_required_legacy_duplicates import setup
    from test_verifyfix_shelf_readonly import _interrupt_move

    source, legacy, owner, snapshot, original, archive = setup(tmp_path)
    visible, catalog = legacy.project(snapshot)
    registry = LibraryImageRegistry(DemoImageCatalog(()))
    registry.publish(catalog, None)
    client = Client(ui.page('/_test_neon_k_all_blocked_author'))
    opened_paths = []
    recorded_views = []
    notices = []
    monkeypatch.setattr(library_view, 'notify_action', lambda message, **_kw: notices.append(message))
    try:
        _, interrupted = _interrupt_move(source, legacy, archive, monkeypatch)
        services = _make_library_services(visible, registry, legacy, owner,
                                          original, opened_paths, recorded_views)
        with client:
            view = LibraryView(services, navigation_view='downloaded')
            try:
                card = view.author_cards['92']
                assert card['src'] == ''
                assert card['open_without_image'] is True
                assert '復旧が必要' in view.recovery_notice.text

                # Matches original Flet: clicking an author with placeholder still opens the author view.
                await view._author_grid_event({
                    'work_id': '92',
                    'action': 'open',
                    'epoch': view.author_grid.render_epoch,
                })
                assert view.state.selected_author_id == '92'
                assert view.page_cards
                for page_card in view.page_cards.values():
                    assert page_card['src'] == ''
                    assert page_card['disabled'] is True
                    assert page_card['external'] is False
                    assert page_card['similar'] is False
                view.open_page('3', 0)
                assert not view._viewer_state.viewer_open

                # Opening saved destination fails cleanly without launching or recording history.
                view.close_author()
                author = next(item for item in view.state.visible_authors if item.author_id == '92')
                await view.open_author_saved(author, view._author_session, None)
                assert opened_paths == []
                assert recorded_views == []
                assert notices == ['保存場所を開けませんでした。']
                with pytest.raises(MediaUnavailable):
                    view._image_provider.get('3', 0)
                assert archive.read_bytes() == interrupted
            finally:
                view.close()
    finally:
        client.delete()
        registry.close()
        source.close()
        owner.close()


@pytest.mark.asyncio
async def test_open_external_saved_never_redirects_healthy_folder_to_unsettled_zip(tmp_path, monkeypatch):
    from pixivvault_nicegui.duplicate_inspection import ManagedDuplicateInspection
    from pixivvault_nicegui.legacy_quarantine import LegacyQuarantine
    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
    from pixivvault_nicegui.library_models import LibrarySnapshot, LibraryWork
    from pixivvault_nicegui.local_media_adapter import MediaUnavailable
    from pixivvault_nicegui.managed_downloads import ManagedPixivDownloads
    from pixivvault_nicegui.media import DemoImageCatalog
    from pixivvault_nicegui.models import Artwork
    from test_required_legacy_duplicates import png
    from test_verifyfix_shelf_readonly import _interrupt_move

    original = tmp_path / 'legacy'
    original.mkdir()
    folder_a = original / 'Author(91)'
    folder_a.mkdir()
    (folder_a / 'Folder(1).png').write_bytes(png())
    (folder_a / 'Peer(4).png').write_bytes(png())
    folder_b = original / 'Author(92)'
    folder_b.mkdir()
    healthy_file = folder_b / 'Healthy(99).png'
    healthy_file.write_bytes(_patterned_png())
    archive = original / 'Other(92).zip'
    with ZipFile(archive, 'w', ZIP_STORED) as z:
        z.writestr('Zip(2).png', png())
        z.writestr('Pages(3)_1.png', png())
        z.writestr('Pages(3)_2.png', png())

    snapshot = LibrarySnapshot((
        LibraryWork(Artwork('1', 'Folder', 'AuthorA', author_id='91'), '91'),
        LibraryWork(Artwork('4', 'Peer', 'AuthorA', author_id='91'), '91'),
        LibraryWork(Artwork('2', 'Zip', 'MixedAuthor', author_id='92'), '92'),
        LibraryWork(Artwork('3', 'Pages', 'MixedAuthor', author_id='92', page_count=2), '92'),
        LibraryWork(Artwork('99', 'Healthy', 'MixedAuthor', author_id='92'), '92'),
    ))
    owner = ManagedPixivDownloads(tmp_path / 'managed', object(), resolve_record=lambda _: None)
    legacy = LegacyQuarantine(original, snapshot, owner=owner, source_guard=lambda: None)
    source = ManagedDuplicateInspection(owner, legacy=legacy)
    visible, catalog = legacy.project(snapshot)
    registry = LibraryImageRegistry(DemoImageCatalog(()))
    registry.publish(catalog, None)
    pin = registry.acquire()
    opened_paths = []
    recorded_views = []
    try:
        _, interrupted = _interrupt_move(source, legacy, archive, monkeypatch)
        services = _make_library_services(visible, registry, legacy, owner,
                                          original, opened_paths, recorded_views)
        await services.open_external_saved('99', catalog_token=pin.token, author_id='92')
        assert opened_paths == [healthy_file.resolve()]
        assert opened_paths[0] != archive

        with pytest.raises(MediaUnavailable):
            await services.open_external_saved('3', catalog_token=pin.token, author_id='92')
        assert len(opened_paths) == 1
        assert archive.read_bytes() == interrupted
    finally:
        pin.close()
        registry.close()
        source.close()
        owner.close()
