"""Reproducing tests for remaining viewer next-page (E04-C) latency spikes (2026-12-30)."""
from __future__ import annotations

import asyncio
import io
import random
from threading import Event
import time
from types import SimpleNamespace
from zipfile import ZipFile

from nicegui import Client, ui
from PIL import Image
import pytest

from pixivvault_nicegui import author_zip_catalog
from pixivvault_nicegui.author_zip_catalog import ExternalBinding
from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
from pixivvault_nicegui.local_tag_view import LocalTagView
from pixivvault_nicegui.managed_download_catalog import build_managed_library
from pixivvault_nicegui.media import DemoImageCatalog
from pixivvault_nicegui.metadata_ledger import ManagedMetadataLedger
from pixivvault_nicegui.saved_media_guard import VERIFIED, MediaVerificationState
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.shared_image_cache import SharedImageCache
from pixivvault_nicegui.ui.library_view import LibraryView
from test_author_storage_20261219 import open_writer


def _wait_for(predicate, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _png(width=64, height=64, seed=1) -> bytes:
    rng = random.Random(seed)
    img = Image.frombytes('RGB', (width, height), rng.randbytes(width * height * 3))
    buf = io.BytesIO()
    img.save(buf, format='PNG', compress_level=1)
    return buf.getvalue()


# --- 1. AuthorStorage.can_open O(1) lookup & managed short-circuit ---


def test_author_storage_can_open_avoids_linear_scan_and_short_circuits_managed(tmp_path, monkeypatch):
    sample = _png(32, 32, seed=10)
    # Create 40 external works (120 pages) across ZIP and folder + 1 managed work.
    zip_path = tmp_path / 'ArtistZip(1001).zip'
    with ZipFile(zip_path, 'w') as zf:
        for w in range(20):
            wid = str(500001 + w)
            for p in range(1, 4):
                zf.writestr(f'Work{w}({wid}){"" if p == 1 else f"_{p}"}.png', sample)
    folder = tmp_path / 'ArtistDir(1002)'
    folder.mkdir()
    target_file = folder / 'Target(600001)_2.png'
    for w in range(20):
        wid = str(600001 + w)
        for p in range(1, 4):
            name = f'Target({wid}){"" if p == 1 else f"_{p}"}.png' if w == 0 else f'Dir{w}({wid}){"" if p == 1 else f"_{p}"}.png'
            (folder / name).write_bytes(sample)

    writer = open_writer(tmp_path)
    try:
        # Save a managed work inside writer.root (under storage.base).
        class ClientStub:
            def verify_identity(self):
                return '1003'

            def get_artwork_original_pages(self, wid):
                return (f'https://i.pximg.net/{wid}_p0.png',)

            def get_image_bytes(self, _url, **_kw):
                return sample

        rec = RemoteBookmark(
            '700001', 'illustration', 'show', 'Managed', '1003', 'ManagedAuthor',
            ('t',), '', '2026-12-01T00:00:00Z', 1, 1, 0,
        )
        writer.client = ClientStub()
        writer.resolve_record = lambda _: rec
        rel = writer.run(
            SimpleNamespace(job_id='j-canopen', target_id='700001', kind='pixiv-illust'),
            SimpleNamespace(checkpoint=lambda: None, progress=lambda *a, **k: None),
        )
        managed_page = writer.root / rel
        assert managed_page.is_file()

        storage = writer.author_storage
        rows = storage.discover({'700001'})
        assert len(rows) == 40
        ledger_zip = tmp_path / 'ManagedAuthor(1003).zip'
        assert ledger_zip.is_file()

        # Warm index once if lazy, then count ExternalBinding.path calls on subsequent can_open calls.
        assert storage.can_open(zip_path) is True
        assert storage.can_open(target_file) is True
        assert storage.can_open(folder) is True
        assert storage.can_open(ledger_zip) is True
        assert storage.can_open(managed_page) is False
        assert storage.can_open(tmp_path / 'unknown.png') is False

        path_calls = 0
        orig_path = ExternalBinding.path

        def counted_path(self, parent, index):
            nonlocal path_calls
            path_calls += 1
            return orig_path(self, parent, index)

        monkeypatch.setattr(ExternalBinding, 'path', counted_path)
        assert storage.can_open(zip_path) is True
        assert storage.can_open(target_file) is True
        assert storage.can_open(folder) is True
        assert storage.can_open(ledger_zip) is True
        assert storage.can_open(managed_page) is False
        assert storage.can_open(tmp_path / 'not_registered(9999).zip') is False
        assert path_calls == 0, f'can_open() must not linearly scan external_bindings (called path() {path_calls} times)'
    finally:
        writer.close()


# --- 2. ViewerController defers _prepare_viewer_folder until after _image_loaded ---


@pytest.mark.asyncio
async def test_viewer_move_page_defers_folder_storage_until_image_loaded(tmp_path, monkeypatch):
    from pixivvault_nicegui import viewer_folders

    pages = [_png(64, 64, seed=20 + i) for i in range(3)]
    folder = tmp_path / 'Artist(1001)'
    folder.mkdir()
    for i, raw in enumerate(pages, 1):
        (folder / f'Healing(57126499){"" if i == 1 else f"_{i}"}.png').write_bytes(raw)

    writer = open_writer(tmp_path)
    writer._media_verification = MediaVerificationState(initializing=False)
    lib_snap, catalog, _ = build_managed_library(writer)
    cache = SharedImageCache(max_bytes=16 * 1024 * 1024)
    registry = LibraryImageRegistry(DemoImageCatalog(()), shared_cache=cache)
    registry.publish(catalog, None)

    services = ApplicationServices(0)
    services.managed_downloads = writer
    services.images.close()
    services.images = registry
    services.library = lib_snap
    services.shared_image_cache = cache
    services.desktop = SimpleNamespace(launcher=object(), open_saved=lambda _: None)

    storage_calls = []
    orig_vws = viewer_folders.viewer_work_storage

    def traced_vws(svc, art, page_no, **kw):
        storage_calls.append((art.work_id, page_no))
        return orig_vws(svc, art, page_no, **kw)

    monkeypatch.setattr(viewer_folders, 'viewer_work_storage', traced_vws)

    client = Client(ui.page('/_test_defer_folder'))
    try:
        with client:
            view = LibraryView(services, navigation_view='downloaded')
            view.open_author('1001')
            view.open_page('57126499', 0)
            await asyncio.sleep(0.05)
            assert storage_calls == [], 'open_page must not race viewer_work_storage before image load'

            # Once page 0 finishes loading, folder resolution runs.
            view._image_loaded(SimpleNamespace(args=view._image_url))
            assert await asyncio.to_thread(_wait_for, lambda: len(storage_calls) == 1 and view.viewer.context_items['folder'].enabled, 3.0)
            assert storage_calls == [('57126499', 0)]

            # Moving to page 1 must NOT run viewer_work_storage before page 1 loads.
            storage_calls.clear()
            view.move_page(1)
            await asyncio.sleep(0.05)
            assert storage_calls == [], 'move_page must not race viewer_work_storage with GET/HEAD /media'
            assert not view.viewer.context_items['folder'].enabled

            # After page 1 loads, folder resolution runs and re-enables the folder menu item.
            view._image_loaded(SimpleNamespace(args=view._image_url))
            assert await asyncio.to_thread(_wait_for, lambda: len(storage_calls) == 1 and view.viewer.context_items['folder'].enabled, 3.0)
            assert storage_calls == [('57126499', 1)]
            view.close()
    finally:
        client.delete()
        services.close()
        writer.close()
        cache.close()


# --- 3. Background enumerations avoid full-library author-zip decode ---


def test_background_catalog_enumerations_avoid_full_author_zip_decode(tmp_path, monkeypatch):
    pages = [_png(64, 64, seed=30 + i) for i in range(3)]
    with ZipFile(tmp_path / 'Artist(1001).zip', 'w') as zf:
        for i, raw in enumerate(pages, 1):
            zf.writestr(f'Healing(57126499){"" if i == 1 else f"_{i}"}.png', raw)

    writer = open_writer(tmp_path)
    services = ApplicationServices(0)
    services.managed_downloads = writer
    services.managed_metadata = ManagedMetadataLedger(
        writer.root,
        active_receipt_sha256=lambda wid: (r := writer.verified_saved_receipt(wid, verify_pages=False)) and r[2],
    )
    try:
        # Prime external discovery once via display listing (metadata only).
        snap = writer.catalog_snapshot_for_display()
        assert len(snap.receipts) == 1

        # Guard: enumerations must NOT decompress or decode author-zip payloads!
        monkeypatch.setattr(
            author_zip_catalog,
            'read',
            lambda *a, **kw: pytest.fail('author_zip_catalog.read called during background enumeration'),
        )
        monkeypatch.setattr(
            ZipFile,
            'open',
            lambda *a, **kw: pytest.fail('ZipFile.open called during background enumeration'),
        )

        # 3a. SimilarityWorker page enumeration
        monkeypatch.setattr(type(services), 'similarity_analysis_enabled', property(lambda self: True))
        sim_pages = list(services._similarity_pages())
        assert sim_pages == [('57126499', 1), ('57126499', 2), ('57126499', 3)]

        # 3b. Metadata candidate enumeration
        candidates = services._metadata_candidates(services.managed_metadata, 50)
        assert [c.work_id for c in candidates] == ['57126499']

        # 3c. Metadata status count
        status = services.managed_metadata_status()
        assert status.total == 1
    finally:
        services.close()
        writer.close()


# --- 4. LocalTagView yields to foreground viewer ---


def test_local_tag_view_yields_to_foreground_viewer_and_stops_promptly():
    yielding = [True]
    predicted = []
    image_reads = []

    class FakeTagger:
        def metadata_fingerprint(self):
            return 'fp-1'

        def current_fingerprint(self):
            return 'fp-1'

        def subscribe_invalidation(self, _cb):
            return lambda: None

        def predict_with_fingerprint(self, data):
            predicted.append(data)
            return 'fp-1', (('tag_a', 0.9),)

    def local_image(wid):
        image_reads.append(wid)
        return b'img-bytes'

    works = [SimpleNamespace(artwork=SimpleNamespace(work_id='101', tags=()))]
    view = LocalTagView(
        FakeTagger(),
        local_image,
        lambda: works,
        lambda: ('101',),
        image_token=lambda wid: ('tok', wid),
        yield_when=lambda: yielding[0],
    )
    try:
        view.refresh_async()
        time.sleep(0.2)
        assert image_reads == [] and predicted == [], 'LocalTagView must yield while foreground viewer is active'

        # Release foreground viewer -> promptly scans and publishes.
        yielding[0] = False
        view.notify_yield_changed()
        assert _wait_for(lambda: len(predicted) == 1 and view.current_tags('101') == ('tag_a',), timeout=3.0)
    finally:
        yielding[0] = False
        view.close()


def test_local_tag_view_closes_promptly_while_yielding():
    yielding = [True]

    class FakeTagger:
        def metadata_fingerprint(self):
            return 'fp-1'

        def current_fingerprint(self):
            return 'fp-1'

        def subscribe_invalidation(self, _cb):
            return lambda: None

        def predict_with_fingerprint(self, _data):
            return 'fp-1', (('tag_a', 0.9),)

    works = [SimpleNamespace(artwork=SimpleNamespace(work_id='101', tags=()))]
    view = LocalTagView(
        FakeTagger(),
        lambda _wid: b'img-bytes',
        lambda: works,
        lambda: ('101',),
        image_token=lambda wid: ('tok', wid),
        yield_when=lambda: yielding[0],
    )
    view.refresh_async()
    time.sleep(0.1)
    t0 = time.monotonic()
    view.close()
    assert time.monotonic() - t0 < 2.0


# --- 5. Automatic metadata backfill yields to foreground viewer ---


@pytest.mark.asyncio
async def test_automatic_metadata_backfill_yields_to_foreground_viewer(tmp_path):
    from test_i_metadata_auto_20261117 import Transport, make_services

    class ViewerOwner:
        pass

    services = await make_services(tmp_path)
    owner = ViewerOwner()
    transport = Transport()
    try:
        services.register_foreground_view(owner)
        summary = await asyncio.to_thread(
            services.run_managed_metadata_all, transport=transport, automatic=True,
        )
        assert summary.stopped == 'download_busy'
        assert summary.filled == 0
        assert transport.calls == []

        # Once viewer closes, automatic metadata backfill proceeds normally.
        services.unregister_foreground_view(owner)
        resumed = await asyncio.to_thread(
            services.run_managed_metadata_all, transport=transport, automatic=True,
        )
        assert resumed.stopped == ''
        assert resumed.filled >= 1
    finally:
        services.unregister_foreground_view(owner)
        await asyncio.to_thread(services.close)
