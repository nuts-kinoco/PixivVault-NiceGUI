"""Tests for Optimization #2: metadata-keyed local thumbnail disk cache and decode concurrency."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from io import BytesIO
import hashlib
import os
import random
from threading import Barrier, Event
from zipfile import ZIP_DEFLATED, ZipFile

from PIL import Image
import pytest

from pixivvault_nicegui import local_media_adapter as local_media
from pixivvault_nicegui.library_models import LibrarySnapshot, LibraryWork
from pixivvault_nicegui.local_media_adapter import (
    MediaAmbiguous,
    MediaUnavailable,
    ReadonlyLocalMediaCatalog,
)
from pixivvault_nicegui.models import Artwork
from pixivvault_nicegui.shared_image_cache import DiskThumbnailCache, SharedImageCache


def _jpeg_bytes(color: tuple[int, int, int], *, size=(640, 480), pad_comment: int = 0) -> bytes:
    img = Image.new("RGB", size, color)
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=95)
    raw = buf.getvalue()
    if pad_comment > 0:
        # Insert a valid JPEG COM segment right after SOI (FF D8) to make a large valid JPEG
        # without changing pixel content.
        assert raw[:2] == b"\xff\xd8"
        chunks = []
        remaining = pad_comment
        rng = random.Random(20261221)
        while remaining > 0:
            chunk_len = min(remaining, 60000)
            chunks.append(b"\xff\xfe" + (chunk_len + 2).to_bytes(2, "big") + rng.randbytes(chunk_len))
            remaining -= chunk_len
        raw = raw[:2] + b"".join(chunks) + raw[2:]
    return raw


def _same_size_jpegs(color_a: tuple[int, int, int], color_b: tuple[int, int, int], *, target_size: int) -> tuple[bytes, bytes]:
    """Create two valid JPEGs of different colors with the exact same byte length."""
    def padded(color: tuple[int, int, int]) -> bytes:
        base = _jpeg_bytes(color, size=(320, 240))
        extra = target_size - len(base)
        assert extra >= 8
        # Build one or more COM segments whose total encoded byte length equals `extra`.
        chunks = []
        rem = extra
        while rem > 0:
            # Each COM segment is 4-byte header (FF FE + 2-byte len) + payload.
            if rem <= 60004:
                payload = rem - 4
            else:
                # Leave at least 4 bytes for the next segment.
                payload = min(60000, rem - 8)
            chunks.append(b"\xff\xfe" + (payload + 2).to_bytes(2, "big") + (b"X" * payload))
            rem -= payload + 4
        out = base[:2] + b"".join(chunks) + base[2:]
        assert len(out) == target_size
        return out

    return padded(color_a), padded(color_b)


def _pixel(blob) -> tuple[int, int, int]:
    with Image.open(BytesIO(blob.data)) as img:
        return img.convert("RGB").getpixel((0, 0))


def _snapshot(work_ids: list[str], *, author_id: str = "12", work_type: str = "illust") -> LibrarySnapshot:
    return LibrarySnapshot(tuple(
        LibraryWork(Artwork(wid, f"Work{wid}", "Author", page_count=1), author_id, work_type=work_type)
        for wid in work_ids
    ))


# --- Fail-before / Pass-after tests (optimization invariants) ---


def test_warm_disk_hit_regular_file_skips_full_read_and_full_sha256(tmp_path, monkeypatch):
    """Warm disk cache hit for a regular image must not read the whole file or SHA-256 its body."""
    folder = tmp_path / "media" / "Author(12)"
    folder.mkdir(parents=True)
    large_jpeg = _jpeg_bytes((220, 40, 40), size=(640, 480), pad_comment=256 * 1024)
    assert len(large_jpeg) > 256 * 1024
    img_path = folder / "Art(101)_1.jpg"
    img_path.write_bytes(large_jpeg)

    snap = _snapshot(["101"])
    disk = DiskThumbnailCache(tmp_path / "disk", max_bytes=16 * 1024 * 1024)
    shared = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
    try:
        cold_cat = ReadonlyLocalMediaCatalog(tmp_path / "media", snap)
        cold_cat.configure_cache(shared)
        cold_blob = cold_cat.get("101", 0, "thumb")
        cold_cat.close()

        # New catalog + new memory namespace (RAM empty, DiskThumbnailCache warm).
        warm_shared = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
        warm_cat = ReadonlyLocalMediaCatalog(tmp_path / "media", snap)
        warm_cat.configure_cache(warm_shared)
        try:
            bytes_read = 0
            real_checked_open = warm_cat._checked_open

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
            def counting_open(path):
                with real_checked_open(path) as stream:
                    yield CountingStream(stream)

            monkeypatch.setattr(warm_cat, "_checked_open", counting_open)
            monkeypatch.setattr(
                local_media,
                "open_bounded_image",
                lambda *a, **k: (_ for _ in ()).throw(AssertionError("unexpected pixel decode")),
            )
            sha_lengths = []
            real_sha256 = hashlib.sha256

            def tracked_sha256(data=b"", *args, **kwargs):
                sha_lengths.append(len(data))
                return real_sha256(data, *args, **kwargs)

            monkeypatch.setattr(local_media.hashlib, "sha256", tracked_sha256)

            warm_blob = warm_cat.get("101", 0, "thumb")
            assert warm_blob.data == cold_blob.data
            assert warm_blob.etag == cold_blob.etag
            assert bytes_read <= 16 * 1024, f"expected bounded probe read, got {bytes_read} bytes"
            assert all(n < 64 * 1024 for n in sha_lengths), f"unexpected full-file sha256: {sha_lengths}"
        finally:
            warm_cat.close()
            # Keep disk open for outer cleanup by detaching before closing warm_shared.
            warm_shared.disk = None
            warm_shared.close()
    finally:
        shared.close()


def test_warm_disk_hit_zip_member_skips_decompression(tmp_path, monkeypatch):
    """Warm disk cache hit for a ZIP member must not decompress the member bytes."""
    media = tmp_path / "media"
    media.mkdir()
    large_jpeg = _jpeg_bytes((40, 200, 60), size=(640, 480), pad_comment=256 * 1024)
    with ZipFile(media / "Author(12).zip", "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("Work(101)/101_p0.jpg", large_jpeg)

    snap = _snapshot(["101"])
    disk = DiskThumbnailCache(tmp_path / "disk", max_bytes=16 * 1024 * 1024)
    shared = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
    try:
        cold_cat = ReadonlyLocalMediaCatalog(media, snap)
        cold_cat.configure_cache(shared)
        cold_blob = cold_cat.get("101", 0, "thumb")
        cold_cat.close()

        warm_shared = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
        warm_cat = ReadonlyLocalMediaCatalog(media, snap)
        warm_cat.configure_cache(warm_shared)
        try:
            warm_cat._ensure_index()
            monkeypatch.setattr(
                ZipFile,
                "open",
                lambda *a, **k: (_ for _ in ()).throw(AssertionError("unexpected ZIP member decompression")),
            )
            monkeypatch.setattr(
                local_media,
                "open_bounded_image",
                lambda *a, **k: (_ for _ in ()).throw(AssertionError("unexpected pixel decode")),
            )
            warm_blob = warm_cat.get("101", 0, "thumb")
            assert warm_blob.data == cold_blob.data
            assert warm_blob.etag == cold_blob.etag
        finally:
            warm_cat.close()
            warm_shared.disk = None
            warm_shared.close()
    finally:
        shared.close()


def test_cold_disk_miss_skips_full_source_sha256(tmp_path, monkeypatch):
    """Cold thumbnail generation must build disk_key from metadata/sample without full-source SHA-256."""
    folder = tmp_path / "media" / "Author(12)"
    folder.mkdir(parents=True)
    large_jpeg = _jpeg_bytes((40, 120, 220), size=(640, 480), pad_comment=256 * 1024)
    (folder / "Art(101)_1.jpg").write_bytes(large_jpeg)

    snap = _snapshot(["101"])
    disk = DiskThumbnailCache(tmp_path / "disk", max_bytes=16 * 1024 * 1024)
    shared = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
    catalog = ReadonlyLocalMediaCatalog(tmp_path / "media", snap)
    catalog.configure_cache(shared)
    try:
        sha_lengths = []
        real_sha256 = hashlib.sha256

        def tracked_sha256(data=b"", *args, **kwargs):
            sha_lengths.append(len(data))
            return real_sha256(data, *args, **kwargs)

        monkeypatch.setattr(local_media.hashlib, "sha256", tracked_sha256)
        blob = catalog.get("101", 0, "thumb")
        assert blob.media_type == "image/png"
        assert all(n < 64 * 1024 for n in sha_lengths), f"unexpected full-source sha256: {sha_lengths}"
    finally:
        catalog.close()
        shared.close()


def test_cold_parallel_thumbnail_decode_allows_more_than_two_slots(tmp_path, monkeypatch):
    """Cold thumbnail decoding must allow at least 4 concurrent decoders (relaxed from 2)."""
    folder = tmp_path / "media" / "Author(12)"
    folder.mkdir(parents=True)
    work_ids = [str(200 + i) for i in range(4)]
    for wid in work_ids:
        (folder / f"Art({wid})_1.jpg").write_bytes(_jpeg_bytes((100, 120, 200), size=(64, 64)))

    catalog = ReadonlyLocalMediaCatalog(tmp_path / "media", _snapshot(work_ids))
    try:
        catalog._ensure_index()
        barrier = Barrier(4)
        real_thumb = local_media.thumbnail_png

        def synced_thumb(img):
            barrier.wait(timeout=3.0)
            return real_thumb(img)

        monkeypatch.setattr(local_media, "thumbnail_png", synced_thumb)
        with ThreadPoolExecutor(max_workers=4) as pool:
            blobs = list(pool.map(lambda wid: catalog.get(wid, 0, "thumb"), work_ids))
        assert len(blobs) == 4
        assert all(b.media_type == "image/png" for b in blobs)
    finally:
        catalog.close()


# --- Contract, cache, generation, and corruption detection tests ---


@pytest.mark.parametrize("target_size", [8 * 1024, 64 * 1024])
def test_same_size_same_mtime_overwrite_invalidates_disk_thumbnail_cache(tmp_path, target_size):
    """Overwriting a file with same byte size and same mtime_ns must still invalidate the thumbnail."""
    folder = tmp_path / "media" / "Author(12)"
    folder.mkdir(parents=True)
    red_jpg, blue_jpg = _same_size_jpegs((240, 10, 10), (10, 10, 240), target_size=target_size)
    path = folder / "Art(101)_1.jpg"
    path.write_bytes(red_jpg)
    orig_stat = path.stat()

    snap = _snapshot(["101"])
    disk = DiskThumbnailCache(tmp_path / "disk", max_bytes=16 * 1024 * 1024)
    shared = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
    try:
        cat1 = ReadonlyLocalMediaCatalog(tmp_path / "media", snap)
        cat1.configure_cache(shared)
        first = cat1.get("101", 0, "thumb")
        assert _pixel(first)[0] > 200 and _pixel(first)[2] < 50
        cat1.close()

        # Overwrite in place preserving size AND exact mtime_ns.
        with path.open("r+b") as f:
            f.write(blue_jpg)
        os.utime(path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
        new_stat = path.stat()
        assert new_stat.st_size == orig_stat.st_size
        assert new_stat.st_mtime_ns == orig_stat.st_mtime_ns

        cat2 = ReadonlyLocalMediaCatalog(tmp_path / "media", snap)
        cat2.configure_cache(shared)
        second = cat2.get("101", 0, "thumb")
        assert _pixel(second)[2] > 200 and _pixel(second)[0] < 50
        assert second.etag != first.etag
        cat2.close()
    finally:
        shared.close()


def test_same_size_same_mtime_corruption_is_detected_and_not_served_from_disk_cache(tmp_path):
    """Corrupting a cached source file (even keeping size and mtime_ns) must fail closed."""
    folder = tmp_path / "media" / "Author(12)"
    folder.mkdir(parents=True)
    valid_jpg = _jpeg_bytes((20, 220, 20), size=(320, 240), pad_comment=40 * 1024)
    path = folder / "Art(101)_1.jpg"
    path.write_bytes(valid_jpg)
    orig_stat = path.stat()

    snap = _snapshot(["101"])
    disk = DiskThumbnailCache(tmp_path / "disk", max_bytes=16 * 1024 * 1024)
    shared = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
    try:
        cat1 = ReadonlyLocalMediaCatalog(tmp_path / "media", snap)
        cat1.configure_cache(shared)
        assert cat1.get("101", 0, "thumb").media_type == "image/png"
        cat1.close()

        # Corrupt header and body with identical byte length and identical mtime_ns.
        with path.open("r+b") as f:
            f.write(b"\x00" * len(valid_jpg))
        os.utime(path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))

        cat2 = ReadonlyLocalMediaCatalog(tmp_path / "media", snap)
        cat2.configure_cache(shared)
        with pytest.raises(MediaUnavailable):
            cat2.get("101", 0, "thumb")
        cat2.close()
    finally:
        shared.close()


def test_zip_member_same_size_same_mtime_replacement_invalidates_disk_cache(tmp_path):
    """Replacing a ZIP member with same size and restoring archive mtime_ns must miss stale cache."""
    media = tmp_path / "media"
    media.mkdir()
    red_jpg, blue_jpg = _same_size_jpegs((240, 10, 10), (10, 10, 240), target_size=32 * 1024)
    zip_path = media / "Author(12).zip"
    with ZipFile(zip_path, "w") as archive:
        archive.writestr("Work(101)/101_p0.jpg", red_jpg)
    orig_stat = zip_path.stat()

    snap = _snapshot(["101"])
    disk = DiskThumbnailCache(tmp_path / "disk", max_bytes=16 * 1024 * 1024)
    shared = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
    try:
        cat1 = ReadonlyLocalMediaCatalog(media, snap)
        cat1.configure_cache(shared)
        first = cat1.get("101", 0, "thumb")
        assert _pixel(first)[0] > 200
        cat1.close()

        with ZipFile(zip_path, "w") as archive:
            archive.writestr("Work(101)/101_p0.jpg", blue_jpg)
        os.utime(zip_path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
        assert zip_path.stat().st_size == orig_stat.st_size
        assert zip_path.stat().st_mtime_ns == orig_stat.st_mtime_ns

        cat2 = ReadonlyLocalMediaCatalog(media, snap)
        cat2.configure_cache(shared)
        second = cat2.get("101", 0, "thumb")
        assert _pixel(second)[2] > 200
        assert second.etag != first.etag
        cat2.close()
    finally:
        shared.close()


def test_deleted_or_corrupted_zip_fails_closed_even_when_disk_cache_warm(tmp_path):
    """Deleting a regular file or corrupting a ZIP must never serve a stale cached thumbnail."""
    media = tmp_path / "media"
    folder = media / "Author(12)"
    folder.mkdir(parents=True)
    file_path = folder / "Art(101)_1.jpg"
    file_path.write_bytes(_jpeg_bytes((200, 100, 50), size=(64, 64)))
    zip_path = media / "Author(22).zip"
    with ZipFile(zip_path, "w") as archive:
        archive.writestr("Work(202)/202_p0.jpg", _jpeg_bytes((50, 100, 200), size=(64, 64)))

    snap = LibrarySnapshot((
        LibraryWork(Artwork("101", "Work101", "Author1", page_count=1), "12"),
        LibraryWork(Artwork("202", "Work202", "Author2", page_count=1), "22"),
    ))
    disk = DiskThumbnailCache(tmp_path / "disk", max_bytes=16 * 1024 * 1024)
    shared = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
    try:
        cat1 = ReadonlyLocalMediaCatalog(media, snap)
        cat1.configure_cache(shared)
        assert cat1.get("101", 0, "thumb").media_type == "image/png"
        assert cat1.get("202", 0, "thumb").media_type == "image/png"
        cat1.close()

        cat2 = ReadonlyLocalMediaCatalog(media, snap)
        cat2.configure_cache(shared)
        # Pre-index before deletion/corruption so get() reaches the runtime probe path.
        cat2._ensure_index()

        file_path.unlink()
        zip_path.write_bytes(b"corrupted zip data")

        with pytest.raises(MediaUnavailable):
            cat2.get("101", 0, "thumb")
        with pytest.raises(MediaUnavailable):
            cat2.get("202", 0, "thumb")
        cat2.close()
    finally:
        shared.close()


def test_replace_snapshot_rejects_obsolete_warm_disk_thumbnail_request(tmp_path, monkeypatch):
    """Concurrent replace_snapshot during a warm disk lookup must raise obsolete MediaUnavailable."""
    folder = tmp_path / "media" / "Author(12)"
    folder.mkdir(parents=True)
    (folder / "Art(101)_1.jpg").write_bytes(_jpeg_bytes((180, 30, 180), size=(64, 64)))

    snap = _snapshot(["101"])
    disk = DiskThumbnailCache(tmp_path / "disk", max_bytes=16 * 1024 * 1024)
    shared = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
    try:
        cat1 = ReadonlyLocalMediaCatalog(tmp_path / "media", snap)
        cat1.configure_cache(shared)
        cat1.get("101", 0, "thumb")
        cat1.close()

        cat2 = ReadonlyLocalMediaCatalog(tmp_path / "media", snap)
        cat2.configure_cache(shared)
        cat2._ensure_index()
        entered, release = Event(), Event()
        real_disk_get = disk.get

        def blocked_disk_get(identity):
            entered.set()
            assert release.wait(5)
            return real_disk_get(identity)

        monkeypatch.setattr(disk, "get", blocked_disk_get)
        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(cat2.get, "101", 0, "thumb")
            assert entered.wait(5)
            cat2.replace_snapshot(LibrarySnapshot(()))
            release.set()
            with pytest.raises(MediaUnavailable, match="obsolete"):
                fut.result(timeout=5)
        cat2.close()
    finally:
        shared.close()


def test_shared_cache_clear_forces_regeneration_and_duplicate_copy_still_checks_bytes(tmp_path):
    """Clearing SharedImageCache invalidates disk entries; duplicate files still compare full bytes."""
    media = tmp_path / "media"
    first_dir = media / "Author(12)"
    second_dir = media / "Alias(12)"
    first_dir.mkdir(parents=True)
    second_dir.mkdir(parents=True)
    red_jpg, blue_jpg = _same_size_jpegs((230, 20, 20), (20, 20, 230), target_size=32 * 1024)
    (first_dir / "Art(101)_1.jpg").write_bytes(red_jpg)
    (second_dir / "Art(101)_1.jpg").write_bytes(red_jpg)

    snap = _snapshot(["101"])
    disk = DiskThumbnailCache(tmp_path / "disk", max_bytes=16 * 1024 * 1024)
    shared = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
    try:
        cat1 = ReadonlyLocalMediaCatalog(media, snap)
        cat1.configure_cache(shared)
        blob = cat1.get("101", 0, "thumb")
        assert _pixel(blob)[0] > 200
        cat1.close()

        # Make the duplicate copy diverge while disk cache is warm -> must raise MediaAmbiguous.
        (second_dir / "Art(101)_1.jpg").write_bytes(blue_jpg)
        cat2 = ReadonlyLocalMediaCatalog(media, snap)
        cat2.configure_cache(shared)
        with pytest.raises(MediaAmbiguous):
            cat2.get("101", 0, "thumb")
        cat2.close()

        # Restore identical copy, clear cache, and verify regeneration works.
        (second_dir / "Art(101)_1.jpg").write_bytes(red_jpg)
        assert shared.clear() >= 1
        cat3 = ReadonlyLocalMediaCatalog(media, snap)
        cat3.configure_cache(shared)
        regenerated = cat3.get("101", 0, "thumb")
        assert regenerated.data == blob.data
        assert cat3.get_fresh("101", 0, "thumb").data == blob.data
        cat3.close()
    finally:
        shared.close()


def test_novel_cover_shares_warm_disk_cache_without_full_reread(tmp_path, monkeypatch):
    """Novel thumb/cover variants share the metadata-keyed disk cache without re-reading the full file."""
    folder = tmp_path / "media" / "Author(12)" / "Novel(101)"
    folder.mkdir(parents=True)
    cover_jpg = _jpeg_bytes((240, 180, 20), size=(400, 400), pad_comment=128 * 1024)
    (folder / "cover_101.jpg").write_bytes(cover_jpg)

    snap = _snapshot(["novel:101"], work_type="novel")
    disk = DiskThumbnailCache(tmp_path / "disk", max_bytes=16 * 1024 * 1024)
    shared = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
    try:
        cat1 = ReadonlyLocalMediaCatalog(tmp_path / "media", snap)
        cat1.configure_cache(shared)
        thumb_blob = cat1.get("novel:101", 0, "thumb")
        cat1.close()

        warm_shared = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
        cat2 = ReadonlyLocalMediaCatalog(tmp_path / "media", snap)
        cat2.configure_cache(warm_shared)
        try:
            monkeypatch.setattr(
                local_media,
                "open_bounded_image",
                lambda *a, **k: (_ for _ in ()).throw(AssertionError("unexpected cover decode")),
            )
            cover_blob = cat2.get("novel:101", 0, "cover")
            assert cover_blob.data == thumb_blob.data
        finally:
            cat2.close()
            warm_shared.disk = None
            warm_shared.close()
    finally:
        shared.close()
