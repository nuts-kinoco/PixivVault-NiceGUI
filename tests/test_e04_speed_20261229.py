"""E04 A (Library first display) and D (Learning display) speed & safety contracts."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
import os
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock
from zipfile import ZIP_DEFLATED, ZipFile

from nicegui import Client, ui
from PIL import Image
import pytest

from pixivvault_nicegui import (
    author_zip_catalog,
    managed_download_catalog,
    managed_downloads,
)
from pixivvault_nicegui.discovery_learning import DiscoveryLearningService
from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
from pixivvault_nicegui.local_media_adapter import MediaUnavailable
from pixivvault_nicegui.managed_download_catalog import build_managed_library
from pixivvault_nicegui.native_saved_artworks import NativeSavedArtworks
from pixivvault_nicegui.remote_media import RemoteBookmarkImages
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.shared_image_cache import DiskThumbnailCache, SharedImageCache
from pixivvault_nicegui.ui import media_views
from pixivvault_nicegui.ui.library_view import LibraryView
from test_author_storage_20261219 import open_writer
from test_local_thumb_cache_opt2 import _jpeg_bytes, _same_size_jpegs
from test_managed_downloads import Client as StubDownloadClient, Context as StubContext, record as managed_record
from test_native_saved_artworks_rev18 import scope_for
from z_learning_support_20261118 import FakeImages, FakeServices, open_discovery_view


# ---------------------------------------------------------------------------
# E04 A: ManagedDownloadCatalog warm disk cache + parallel cold decode
# ---------------------------------------------------------------------------


def test_managed_author_zip_warm_disk_hit_skips_decompression_and_decode(tmp_path, monkeypatch):
    img_dir = tmp_path / "imgs"
    img_dir.mkdir()
    large_jpeg = _jpeg_bytes((220, 50, 50), size=(640, 480), pad_comment=256 * 1024)
    with ZipFile(img_dir / "Author(101).zip", "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("Work(2001).jpg", large_jpeg)

    disk = DiskThumbnailCache(tmp_path / "disk", max_bytes=16 * 1024 * 1024)
    writer1 = open_writer(img_dir)
    shared1 = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
    try:
        snap1, _, _ = writer1.catalog_snapshot_priority()
        _, cat1, _ = build_managed_library(writer1, snapshot=snap1)
        cat1.configure_cache(shared1)
        cold_blob = cat1.get("2001", 0, "thumb")
        assert cold_blob.media_type == "image/png"
        cat1.close()
    finally:
        shared1.disk = None
        shared1.close()
        writer1.close()

    # Cold restart: new writer, new catalog, empty RAM cache, warm DiskThumbnailCache.
    writer2 = open_writer(img_dir)
    shared2 = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
    try:
        snap2, _, _ = writer2.catalog_snapshot_priority()
        _, cat2, _ = build_managed_library(writer2, snapshot=snap2)
        cat2.configure_cache(shared2)
        monkeypatch.setattr(
            ZipFile, "open",
            lambda *a, **k: pytest.fail("warm disk hit must not decompress ZIP member"),
        )
        monkeypatch.setattr(
            managed_download_catalog, "open_bounded_image",
            lambda *a, **k: pytest.fail("warm disk hit must not decode image"),
        )
        monkeypatch.setattr(
            managed_downloads, "_image",
            lambda *a, **k: pytest.fail("warm disk hit must not inspect image pixels"),
        )
        warm_blob = cat2.get("2001", 0, "thumb")
        assert warm_blob.data == cold_blob.data
        assert warm_blob.etag == cold_blob.etag
        cat2.close()
    finally:
        shared2.close()
        writer2.close()


def test_managed_author_folder_warm_disk_hit_skips_full_read_and_decode(tmp_path, monkeypatch):
    img_dir = tmp_path / "imgs"
    folder = img_dir / "Author(102)"
    folder.mkdir(parents=True)
    large_jpeg = _jpeg_bytes((40, 200, 80), size=(640, 480), pad_comment=256 * 1024)
    (folder / "Work(2002).jpg").write_bytes(large_jpeg)

    disk = DiskThumbnailCache(tmp_path / "disk", max_bytes=16 * 1024 * 1024)
    writer1 = open_writer(img_dir)
    shared1 = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
    try:
        snap1, _, _ = writer1.catalog_snapshot_priority()
        _, cat1, _ = build_managed_library(writer1, snapshot=snap1)
        cat1.configure_cache(shared1)
        cold_blob = cat1.get("2002", 0, "thumb")
        cat1.close()
    finally:
        shared1.disk = None
        shared1.close()
        writer1.close()

    writer2 = open_writer(img_dir)
    shared2 = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
    try:
        snap2, _, _ = writer2.catalog_snapshot_priority()
        _, cat2, _ = build_managed_library(writer2, snapshot=snap2)
        cat2.configure_cache(shared2)
        bytes_read = 0
        real_open = author_zip_catalog._open_archive_bytes

        from contextlib import contextmanager

        class CountingStream:
            def __init__(self, inner):
                self._inner = inner

            def read(self, n=-1):
                nonlocal bytes_read
                chunk = self._inner.read(n)
                bytes_read += len(chunk)
                return chunk

            def __getattr__(self, name):
                return getattr(self._inner, name)

        @contextmanager
        def counted_open(path):
            with real_open(path) as stream:
                yield CountingStream(stream)

        monkeypatch.setattr(author_zip_catalog, "_open_archive_bytes", counted_open)
        monkeypatch.setattr(
            managed_download_catalog, "open_bounded_image",
            lambda *a, **k: pytest.fail("warm disk hit must not decode image"),
        )
        monkeypatch.setattr(
            managed_downloads, "_image",
            lambda *a, **k: pytest.fail("warm disk hit must not inspect image pixels"),
        )
        warm_blob = cat2.get("2002", 0, "thumb")
        assert warm_blob.data == cold_blob.data
        assert warm_blob.etag == cold_blob.etag
        assert bytes_read <= 16 * 1024, f"expected bounded sample read, got {bytes_read} bytes"
        cat2.close()
    finally:
        shared2.close()
        writer2.close()


def _stub_client(payload: bytes):
    client = StubDownloadClient()
    client.payload = payload
    return client


def test_managed_receipt_warm_disk_hit_skips_full_read_and_decode(tmp_path, monkeypatch):
    large_jpeg = _jpeg_bytes((40, 120, 230), size=(640, 480), pad_comment=256 * 1024)
    root = tmp_path / "managed"
    root.mkdir()
    client = _stub_client(large_jpeg)
    writer1 = managed_downloads.ManagedPixivDownloads(root, client, resolve_record=lambda _: managed_record())
    disk = DiskThumbnailCache(tmp_path / "disk", max_bytes=16 * 1024 * 1024)
    shared1 = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
    try:
        job = SimpleNamespace(job_id="j1", target_id="123", kind="pixiv-illust", attempt=1)
        writer1.run(job, StubContext())
        _, cat1, _ = build_managed_library(writer1)
        cat1.configure_cache(shared1)
        cold_blob = cat1.get("123", 0, "thumb")
        cat1.close()
    finally:
        shared1.disk = None
        shared1.close()
        writer1.close()

    writer2 = managed_downloads.ManagedPixivDownloads(root, client, resolve_record=lambda _: managed_record())
    shared2 = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
    try:
        _, cat2, _ = build_managed_library(writer2)
        cat2.configure_cache(shared2)
        monkeypatch.setattr(
            writer2, "read_saved_page",
            lambda *a, **k: pytest.fail("warm disk hit must not read full original page"),
        )
        monkeypatch.setattr(
            managed_download_catalog, "open_bounded_image",
            lambda *a, **k: pytest.fail("warm disk hit must not decode image"),
        )
        warm_blob = cat2.get("123", 0, "thumb")
        assert warm_blob.data == cold_blob.data
        assert warm_blob.etag == cold_blob.etag
        cat2.close()
    finally:
        shared2.close()
        writer2.close()


def test_managed_cold_parallel_thumbnail_decode_allows_more_than_two_slots(tmp_path, monkeypatch):
    img_dir = tmp_path / "imgs"
    img_dir.mkdir()
    work_ids = [str(4001 + i) for i in range(4)]
    for i, wid in enumerate(work_ids):
        with ZipFile(img_dir / f"Author{i}({500 + i}).zip", "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr(f"Work({wid}).jpg", _jpeg_bytes((100, 120 + i * 20, 200), size=(64, 64)))

    writer = open_writer(img_dir)
    try:
        snap, _, _ = writer.catalog_snapshot_priority()
        _, cat, _ = build_managed_library(writer, snapshot=snap)
        barrier = Barrier(4)
        real_thumb = managed_download_catalog.thumbnail_png

        def synced_thumb(img):
            barrier.wait(timeout=3.0)
            return real_thumb(img)

        monkeypatch.setattr(managed_download_catalog, "thumbnail_png", synced_thumb)
        with ThreadPoolExecutor(max_workers=4) as pool:
            blobs = list(pool.map(lambda wid: cat.get(wid, 0, "thumb"), work_ids))
        assert len(blobs) == 4
        assert all(b.media_type == "image/png" for b in blobs)
        cat.close()
    finally:
        writer.close()


def test_managed_author_zip_tamper_fails_closed_even_with_warm_disk_cache(tmp_path):
    img_dir = tmp_path / "imgs"
    img_dir.mkdir()
    zip_path = img_dir / "Author(105).zip"
    with ZipFile(zip_path, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("Work(2005).jpg", _jpeg_bytes((220, 20, 20), size=(128, 128)))

    disk = DiskThumbnailCache(tmp_path / "disk", max_bytes=16 * 1024 * 1024)
    writer = open_writer(img_dir)
    shared = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
    try:
        snap, _, _ = writer.catalog_snapshot_priority()
        _, cat1, _ = build_managed_library(writer, snapshot=snap)
        cat1.configure_cache(shared)
        cat1.get("2005", 0, "thumb")
        cat1.close()

        # Replace the ZIP after listing/caching; warm cache must fail closed.
        with ZipFile(zip_path, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr("Work(2005).jpg", _jpeg_bytes((20, 20, 220), size=(128, 128)))
        _, cat2, _ = build_managed_library(writer, snapshot=snap)
        shared2 = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
        cat2.configure_cache(shared2)
        try:
            with pytest.raises(MediaUnavailable):
                cat2.get("2005", 0, "thumb")
        finally:
            cat2.close()
            shared2.disk = None
            shared2.close()
    finally:
        shared.close()
        writer.close()


def test_managed_folder_same_size_same_mtime_overwrite_rejects_warm_disk_cache(tmp_path):
    img_dir = tmp_path / "imgs"
    folder = img_dir / "Author(106)"
    folder.mkdir(parents=True)
    red_jpg, blue_jpg = _same_size_jpegs((240, 10, 10), (10, 10, 240), target_size=64 * 1024)
    target = folder / "Work(2006).jpg"
    target.write_bytes(red_jpg)
    orig_stat = target.stat()

    disk = DiskThumbnailCache(tmp_path / "disk", max_bytes=16 * 1024 * 1024)
    writer1 = open_writer(img_dir)
    shared1 = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
    try:
        snap1, _, _ = writer1.catalog_snapshot_priority()
        _, cat1, _ = build_managed_library(writer1, snapshot=snap1)
        cat1.configure_cache(shared1)
        first = cat1.get("2006", 0, "thumb")
        cat1.close()
    finally:
        shared1.disk = None
        shared1.close()
        writer1.close()

    with target.open("r+b") as handle:
        handle.write(blue_jpg)
    os.utime(target, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))

    writer2 = open_writer(img_dir)
    shared2 = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
    try:
        snap2, _, _ = writer2.catalog_snapshot_priority()
        _, cat2, _ = build_managed_library(writer2, snapshot=snap2)
        cat2.configure_cache(shared2)
        second = cat2.get("2006", 0, "thumb")
        assert second.etag != first.etag
        with Image.open(BytesIO(second.data)) as img:
            r, _, b = img.convert("RGB").getpixel((0, 0))
            assert b > 200 and r < 50
        cat2.close()
    finally:
        shared2.close()
        writer2.close()


def test_managed_quarantined_page_rejected_even_with_warm_disk_cache(tmp_path):
    from test_managed_quarantine import plan_for
    from pixivvault_nicegui.duplicate_inspection import ManagedDuplicateInspection

    large_jpeg = _jpeg_bytes((180, 90, 40), size=(320, 240), pad_comment=64 * 1024)
    root = tmp_path / "managed"
    root.mkdir()
    client = _stub_client(large_jpeg)
    writer = managed_downloads.ManagedPixivDownloads(root, client, resolve_record=lambda _: managed_record())
    disk = DiskThumbnailCache(tmp_path / "disk", max_bytes=16 * 1024 * 1024)
    shared1 = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
    inspection = ManagedDuplicateInspection(writer)
    try:
        job = SimpleNamespace(job_id="j1", target_id="123", kind="pixiv-illust", attempt=1)
        writer.run(job, StubContext())
        snap, _, _ = writer.catalog_snapshot_priority()
        _, cat1, _ = build_managed_library(writer, snapshot=snap)
        cat1.configure_cache(shared1)
        # Warm disk thumbnail cache for page 1 (source page index 1, 1-based "123:2").
        cat1.get("123", 1, "thumb")

        plan = plan_for(inspection, "123:2")
        result = inspection.execute(plan, operation_id="a" * 32)
        assert [item.key for item in result.committed] == ["123:2"]

        shared2 = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
        _, cat2, _ = build_managed_library(writer, snapshot=snap)
        cat2.configure_cache(shared2)
        try:
            with pytest.raises(MediaUnavailable):
                cat2.get("123", 1, "thumb")
        finally:
            cat2.close()
            shared2.disk = None
            shared2.close()
        cat1.close()
    finally:
        inspection.close()
        shared1.close()
        writer.close()


def test_retained_root_warm_disk_hit_skips_decompression(tmp_path, monkeypatch):
    old, current = tmp_path / "old", tmp_path / "current"
    old.mkdir()
    current.mkdir()
    scope = scope_for(tmp_path / "profile", old, current)
    large_jpeg = _jpeg_bytes((200, 120, 60), size=(640, 480), pad_comment=256 * 1024)
    with ZipFile(old / "Author(777).zip", "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("Work(7771).jpg", large_jpeg)
    open_writer(old).close()

    disk = DiskThumbnailCache(tmp_path / "disk", max_bytes=16 * 1024 * 1024)
    shared1 = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
    history1 = NativeSavedArtworks(current, (old,), profile_scope=scope)
    _, cat1, _ = history1.build(None)
    cat1.configure_cache(shared1)
    try:
        cold_blob = cat1.get("7771", 0, "thumb")
    finally:
        cat1.close()
        shared1.disk = None
        shared1.close()

    shared2 = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
    history2 = NativeSavedArtworks(current, (old,), profile_scope=scope)
    _, cat2, _ = history2.build(None)
    cat2.configure_cache(shared2)
    try:
        monkeypatch.setattr(
            ZipFile, "open",
            lambda *a, **k: pytest.fail("retained warm disk hit must not decompress ZIP"),
        )
        warm_blob = cat2.get("7771", 0, "thumb")
        assert warm_blob.data == cold_blob.data
        assert warm_blob.etag == cold_blob.etag
    finally:
        cat2.close()
        shared2.close()


# ---------------------------------------------------------------------------
# E04 A: MediaLibraryView lazy sub-tabs + LibraryFilterPanel DeferredSlot
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_media_library_defers_unselected_subtabs_and_filter_panel_slot(monkeypatch):
    created = []

    class DummySubView:
        def __init__(self, kind):
            created.append(kind)
            self.root = ui.column()
            self.active = False

        def set_active(self, active):
            self.active = bool(active)

        def close(self):
            pass

    monkeypatch.setattr(media_views, "NovelLibraryView", lambda services: DummySubView("novel"))
    monkeypatch.setattr(media_views, "UgoiraLibraryView", lambda services: DummySubView("ugoira"))

    services = ApplicationServices(6)
    services.managed_downloads = SimpleNamespace()
    services.novel_jobs = SimpleNamespace()
    services.ugoira = SimpleNamespace()
    client = Client(ui.page("/_e04_media_lazy"))
    try:
        with client:
            view = media_views.MediaLibraryView(services, navigation_view="downloaded", active=True)
            assert created == [], f"unused subviews created on first open: {created}"
            assert "illustration" in view.views
            assert "novel" not in view.views and "ugoira" not in view.views
            lib_view = view.views["illustration"]
            assert not lib_view.filter_panel._content_slot.props.get("active")
            lib_view.filter_panel.toggle()
            assert lib_view.filter_panel._content_slot.props.get("active") is True

            view.select("novel")
            assert created == ["novel"] and view.views["novel"].active
            assert not lib_view.active
            view.select("ugoira")
            assert created == ["novel", "ugoira"] and view.views["ugoira"].active
            view.close()
    finally:
        client.delete()
        services.managed_downloads = services.novel_jobs = services.ugoira = None
        services.close()


# ---------------------------------------------------------------------------
# E04 D: Discovery DB load O(N) + Learning reentry redundant update elimination
# ---------------------------------------------------------------------------


def test_discovery_database_and_refill_reuse_cached_records(tmp_path, monkeypatch):
    class DummyReader:
        pass

    svc = DiscoveryLearningService(tmp_path, DummyReader())
    db = svc._database()
    with db._transaction() as conn:
        for i in range(60):
            cand = {
                "work_id": str(600000 + i),
                "author_id": str(200 + (i % 10)),
                "author_name": f"Author{i % 10}",
                "title": f"Work {i}",
                "tags": ["tag1", "tag2"],
                "thumbnail_url": "https://i.pximg.net/c/250x250_80_a2/img-master/img/2026/01/01/00/00/00/1_p0_square1200.jpg",
                "source": "ranking",
            }
            conn.execute("INSERT INTO managed_discovery_candidate VALUES (?,?)", (cand["work_id"], json.dumps(cand)))
    svc.close()

    svc2 = DiscoveryLearningService(tmp_path, DummyReader())
    record_calls = 0
    orig_record_for = DiscoveryLearningService._record_for

    def counted_record_for(candidate):
        nonlocal record_calls
        record_calls += 1
        return orig_record_for(candidate)

    monkeypatch.setattr(DiscoveryLearningService, "_record_for", staticmethod(counted_record_for))
    try:
        svc2._database()
        assert record_calls == 60
        assert len(svc2.artworks) == 60
        # open_session and refill_snapshot must reuse _candidate_media without re-parsing every record.
        svc2._open_session()
        assert record_calls == 60, f"expected cached reuse in _open_session, got {record_calls} calls"
    finally:
        svc2.close()


@pytest.mark.asyncio
async def test_learning_reentry_avoids_duplicate_button_updates_and_noop_trend_measure(tmp_path, monkeypatch):
    registry = LibraryImageRegistry(FakeImages())

    def acquire(services, records, *, is_current):
        services.images = registry
        return registry.acquire_catalog(
            RemoteBookmarkImages(services.live_client, records, is_current=is_current)
        )

    monkeypatch.setattr(FakeServices, "acquire_ranking_images", acquire)
    view, _, _, cleanup = await open_discovery_view(tmp_path, monkeypatch)
    try:
        src = view.picture.props["src"]
        view._on_loaded(SimpleNamespace(args=src))
        assert view.state.ready

        # First trend measurement initializes layout state.
        measure_event = SimpleNamespace(args={"width": 1280, "height": 720, "viewport": 500, "aspect": 1.0})
        view._on_trend_measure(measure_event)

        set_trend_open = Mock(wraps=view._set_trend_open)
        monkeypatch.setattr(view, "_set_trend_open", set_trend_open)
        # Identical measurement must be a no-op (no DOM churn).
        view._on_trend_measure(measure_event)
        set_trend_open.assert_not_called()

        # Reentry with unchanged picture must update buttons once, not twice.
        with view.client:
            view.set_active(False)
            update_buttons = Mock(wraps=view._update_buttons)
            monkeypatch.setattr(view, "_update_buttons", update_buttons)
            view.set_active(True)
            assert update_buttons.call_count == 1
    finally:
        await cleanup()
        registry.close()
