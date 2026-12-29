"""Reproducing tests for viewer next-page latency fixes (E04-C 2026-12-29)."""
from __future__ import annotations

import asyncio
import io
import os
import random
from threading import Event
import time
from zipfile import ZipFile

import pytest
from PIL import Image

from pixivvault_nicegui import author_zip_catalog
from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
from pixivvault_nicegui.local_media_adapter import MediaUnavailable
from pixivvault_nicegui.managed_download_catalog import build_managed_library
from pixivvault_nicegui.managed_downloads import (
    MAX_PAGE_BYTES,
    ManagedDownloadError,
    ManagedPixivDownloads,
    _read_bounded,
)
from pixivvault_nicegui.media import DemoImageCatalog
from pixivvault_nicegui.saved_media_guard import VERIFIED, MediaVerificationState
from pixivvault_nicegui.shared_image_cache import SharedImageCache
from pixivvault_nicegui.similarity_worker import SimilarityWorker


def _wait_for(predicate, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _noisy_png(width=180, height=180, seed=7) -> bytes:
    rng = random.Random(seed)
    img = Image.frombytes('RGB', (width, height), rng.randbytes(width * height * 3))
    buf = io.BytesIO()
    img.save(buf, format='PNG', compress_level=1)
    return buf.getvalue()


# --- Candidate 1: SimilarityWorker foreground viewer yield ---


def test_similarity_worker_yields_to_foreground_viewer_and_resumes():
    yielding = [False]
    page1_started = Event()
    page1_release = Event()
    seen = []

    def pages():
        return [('w1', 1), ('w1', 2), ('w1', 3)]

    def analyze(work_id, page, *, is_current):
        assert is_current()
        seen.append((work_id, page))
        if page == 1:
            page1_started.set()
            assert page1_release.wait(3.0)
        return True

    worker = SimilarityWorker(
        pages,
        analyze,
        idle_seconds=60,
        auto=lambda: False,
        yield_when=lambda: yielding[0],
    )
    worker.start()
    try:
        assert page1_started.wait(3.0)
        # Foreground viewer opens while page 1 is in flight.
        yielding[0] = True
        page1_release.set()
        time.sleep(0.25)
        assert seen == [('w1', 1)], 'worker must not start next page while foreground viewer is active'
        assert worker.status()['phase'] == 'running'

        # Explicit wake while yielding must not bypass yield or busy-spin.
        worker.wake()
        time.sleep(0.15)
        assert seen == [('w1', 1)]

        # Viewer closes -> resumes immediately without restarting from page 1.
        yielding[0] = False
        worker.notify_yield_changed()
        assert _wait_for(lambda: len(seen) >= 3 and worker.status()['phase'] == 'idle', timeout=3.0)
        assert seen[:3] == [('w1', 1), ('w1', 2), ('w1', 3)]
    finally:
        page1_release.set()
        yielding[0] = False
        worker.stop(timeout=3.0)


def test_similarity_worker_stops_promptly_while_yielding():
    yielding = [True]
    seen = []
    worker = SimilarityWorker(
        lambda: [('w1', 1)],
        lambda *a, **k: (seen.append(a), True)[1],
        idle_seconds=60,
        auto=lambda: False,
        yield_when=lambda: yielding[0],
    )
    worker.start()
    try:
        time.sleep(0.15)
        assert seen == []
        t0 = time.monotonic()
        worker.stop(timeout=2.0)
        assert time.monotonic() - t0 < 1.0
        assert seen == []
    finally:
        if worker.status()['phase'] != 'stopped':
            yielding[0] = False
            worker.stop(timeout=2.0)


@pytest.mark.asyncio
async def test_service_similarity_worker_uses_foreground_viewers(tmp_path):
    from test_i_inference_auto_20261117 import make_similarity_services

    class ViewerOwner:
        pass

    services, seen = await make_similarity_services(tmp_path)
    owner = ViewerOwner()
    try:
        services.register_foreground_view(owner)
        assert services.start_similarity_auto() is True
        await asyncio.sleep(0.25)
        assert seen == [], 'SimilarityWorker must yield while foreground viewer is registered'

        services.unregister_foreground_view(owner)
        assert await asyncio.to_thread(_wait_for, lambda: len({w for w, _ in seen}) == 3, 5.0)
    finally:
        services.unregister_foreground_view(owner)
        await asyncio.to_thread(services.close)


# --- Candidate 2: _read_bounded avoids 256MiB buffer allocation ---


def test_read_bounded_allocates_by_file_size_and_enforces_limit(tmp_path, monkeypatch):
    payload = b'x' * 4096
    path = tmp_path / 'sample.bin'
    path.write_bytes(payload)
    empty = tmp_path / 'empty.bin'
    empty.write_bytes(b'')

    read_sizes = []
    original_open = type(path).open

    class TrackingStream:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

        def fileno(self):
            return self._inner.fileno()

        def read(self, size=-1):
            read_sizes.append(size)
            return self._inner.read(size)

    def tracked_open(self, *args, **kwargs):
        return TrackingStream(original_open(self, *args, **kwargs))

    monkeypatch.setattr(type(path), 'open', tracked_open)
    assert _read_bounded(path, MAX_PAGE_BYTES) == payload
    assert read_sizes == [len(payload) + 1]

    # Exact-limit and empty files remain accepted; over-limit files remain rejected.
    assert _read_bounded(path, len(payload)) == payload
    with pytest.raises(ManagedDownloadError):
        _read_bounded(path, len(payload) - 1)
    assert _read_bounded(empty, 0) == b''


def test_read_bounded_rejects_concurrent_resize_during_read(tmp_path, monkeypatch):
    path = tmp_path / 'resize.bin'
    path.write_bytes(b'abcd')
    original_open = type(path).open

    class GrowingStream:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

        def fileno(self):
            return self._inner.fileno()

        def read(self, size=-1):
            # Simulate concurrent append before read finishes.
            return self._inner.read(size) + b'!'

    monkeypatch.setattr(type(path), 'open', lambda self, *a, **kw: GrowingStream(original_open(self, *a, **kw)))
    with pytest.raises(ManagedDownloadError):
        _read_bounded(path, 1024)


# --- Candidate 3: author-zip cached view avoids full file/ZIP reread ---


@pytest.mark.parametrize('mode', ['folder', 'zip'])
def test_author_zip_cached_view_skips_full_reread_and_detects_changes(tmp_path, monkeypatch, mode):
    from test_author_storage_20261219 import open_writer

    payload = _noisy_png(180, 180, seed=11)
    assert len(payload) > 4096 * 4  # Larger than 3x sample window
    if mode == 'folder':
        folder = tmp_path / 'artist(456)'
        folder.mkdir()
        target = folder / 'story(777)_1.png'
        target.write_bytes(payload)
        (folder / 'story(777)_2.png').write_bytes(_noisy_png(180, 180, seed=12))
    else:
        target = tmp_path / 'artist(456).zip'
        with ZipFile(target, 'w') as zf:
            zf.writestr('story(777)_1.png', payload)
            zf.writestr('story(777)_2.png', _noisy_png(180, 180, seed=12))

    writer = open_writer(tmp_path)
    cache = SharedImageCache(max_bytes=16 * 1024 * 1024)
    try:
        _, catalog, _ = build_managed_library(writer)
        catalog.configure_cache(cache)

        # First view read decodes and caches.
        first = catalog.get('777', 0, 'view')
        assert first.data == payload

        # Cached view read must not call full author_zip_catalog.read or ZipFile.open.
        full_reads = []
        orig_read = author_zip_catalog.read

        def traced_read(*args, **kwargs):
            full_reads.append(args)
            return orig_read(*args, **kwargs)

        zip_opens = []
        orig_zip_open = ZipFile.open

        def traced_zip_open(self, *args, **kwargs):
            zip_opens.append(args)
            return orig_zip_open(self, *args, **kwargs)

        monkeypatch.setattr(author_zip_catalog, 'read', traced_read)
        monkeypatch.setattr(ZipFile, 'open', traced_zip_open)

        second = catalog.get('777', 0, 'view')
        assert second.data == payload
        assert full_reads == [], 'cached author-zip view must not re-read entire file/ZIP'
        assert zip_opens == [], 'cached author-zip view must not decompress ZIP member'

        # Mutate the file/ZIP -> must be detected and rejected.
        if mode == 'folder':
            # Same size + preserved exact mtime_ns, changed head bytes -> probe detects sample change & full-verifies!
            st = target.stat()
            mutated = bytes([payload[0] ^ 0xFF]) + payload[1:]
            target.write_bytes(mutated)
            os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))
            with pytest.raises(MediaUnavailable):
                catalog.get('777', 0, 'view')
            assert len(full_reads) >= 1, 'sample mismatch must fall through to full verification'
        else:
            with ZipFile(target, 'w') as zf:
                zf.writestr('story(777)_1.png', _noisy_png(180, 180, seed=99))
                zf.writestr('story(777)_2.png', _noisy_png(180, 180, seed=12))
            with pytest.raises(MediaUnavailable):
                catalog.get('777', 0, 'view')
    finally:
        cache.close()
        writer.close()


# --- Candidate 4: preload_blob_valid validates only the requested page ---


def test_preload_blob_valid_reads_only_requested_page(tmp_path, monkeypatch):
    pages = [_noisy_png(64, 64, seed=20 + i) for i in range(5)]

    class Client:
        def verify_identity(self):
            return '456'

        def get_artwork_original_pages(self, work_id):
            return tuple(f'https://i.pximg.net/{work_id}_p{i}.png' for i in range(len(pages)))

        def get_image_bytes(self, url, **_kw):
            idx = int(url.rsplit('_p', 1)[1].split('.')[0])
            return pages[idx]

    class Job:
        job_id = 'job-5'
        target_id = '123'
        kind = 'pixiv-illust'

    class Ctx:
        def checkpoint(self):
            pass

        def progress(self, *a, **kw):
            pass

    rec = RemoteBookmark(
        '123', 'illustration', 'show', 'work', '456', 'author',
        ('tag',), '', '2026-01-01T00:00:00Z', len(pages), 1, 0,
    )
    writer = ManagedPixivDownloads(tmp_path, Client(), resolve_record=lambda _: rec)
    cache = SharedImageCache(max_bytes=16 * 1024 * 1024)
    reg = LibraryImageRegistry(DemoImageCatalog(()), shared_cache=cache)
    try:
        rel = writer.run(Job(), Ctx())
        row = writer.saved_receipts()[0]
        writer._media_verification = MediaVerificationState()
        writer._media_verification.mark('image', '123', VERIFIED, generation=(rel, row[2]))
        _, catalog, _ = build_managed_library(writer)
        reg.publish(catalog, None)
        pin = reg.acquire()
        try:
            assert pin.warm_shelf_page('123', 2, lambda: True)
            blob = catalog.peek('123', 2, 'view', promote=False)
            assert blob is not None

            read_pages = []
            orig_read = writer.read_saved_page

            def traced_read(relative, page_no, digest):
                read_pages.append(page_no)
                return orig_read(relative, page_no, digest)

            monkeypatch.setattr(writer, 'read_saved_page', traced_read)
            assert catalog.preload_blob_valid('123', 2, blob) is True
            assert read_pages == [2], f'expected only requested page [2] to be read, got {read_pages}'

            # Corrupting the requested page must still reject cached preload.
            target = writer.root / rel.rsplit('/', 1)[0] / row[1]['files'][2]['name']
            target.write_bytes(b'corrupt')
            with pytest.raises((ValueError, RuntimeError)):
                catalog.preload_blob_valid('123', 2, blob)
        finally:
            pin.close()
    finally:
        reg.close()
        cache.close()
        writer.close()
