"""Reproducing tests for viewer next-page latency fixes (E04-C 2026-12-29)."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import io
import os
import random
from threading import Event, Thread
import time
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from PIL import Image

from pixivvault_nicegui import author_zip_catalog, similarity_worker
from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui.gpu_arbiter import GpuInferenceArbiter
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


def _make_synthetic_shared_lease():
    events = []
    held = [False]
    released_ev = Event()

    class SyntheticLease:
        @contextmanager
        def acquire(self, *_args, **_kwargs):
            assert not held[0], 'shared GPU lease acquired while already held'
            held[0] = True
            released_ev.clear()
            events.append('acquired')
            try:
                yield SimpleNamespace(
                    expires=time.time() + 600,
                    renew=lambda: time.time() + 600,
                )
            finally:
                held[0] = False
                events.append('released')
                released_ev.set()

    return SyntheticLease(), events, held, released_ev


def test_similarity_worker_yield_releases_gpu_after_idle_and_reacquires_on_resume(monkeypatch):
    lease, lease_events, lease_held, lease_released = _make_synthetic_shared_lease()
    arbiter = GpuInferenceArbiter(shared_lease=lease)
    monkeypatch.setattr(similarity_worker, 'DEFAULT_GPU_ARBITER', arbiter)

    class Model:
        def __init__(self):
            self.resident = False
            self.load_count = 0
            self.release_count = 0
            self.released = Event()

        def infer(self):
            with arbiter.acquire(self):
                if not self.resident:
                    self.resident = True
                    self.load_count += 1
                    arbiter.retain_session(self)

        def release_session(self):
            assert self.resident
            self.resident = False
            self.release_count += 1
            self.released.set()

    model = Model()
    yielding = [False]
    page1_started = Event()
    page1_release = Event()
    seen = []

    def pages():
        return [('w1', 1), ('w1', 2), ('w1', 3)]

    def analyze(work_id, page, *, is_current):
        assert is_current()
        model.infer()
        seen.append((work_id, page))
        if page == 1:
            page1_started.set()
            assert page1_release.wait(3.0)
        return True

    worker = SimilarityWorker(
        pages,
        analyze,
        idle_seconds=0.35,
        auto=lambda: False,
        yield_when=lambda: yielding[0],
    )
    worker.start()
    try:
        assert page1_started.wait(3.0)
        assert model.resident and model.load_count == 1
        assert lease_held[0] and lease_events == ['acquired']

        # Viewer opens while page 1 finishes; yield lasts longer than idle_seconds.
        yielding[0] = True
        page1_release.set()

        # Before idle_seconds elapses, model and shared lease stay resident.
        time.sleep(0.12)
        assert model.resident and model.release_count == 0
        assert lease_held[0] and lease_events == ['acquired']
        assert seen == [('w1', 1)]

        # Once yielding exceeds idle_seconds, release_idle releases model and shared GPU lease.
        assert model.released.wait(2.0), 'long yield must release retained model via release_idle'
        assert lease_released.wait(2.0), 'long yield must return shared GPU lease for other users (EMA)'
        assert not model.resident and model.release_count == 1
        assert not lease_held[0] and lease_events == ['acquired', 'released']
        assert seen == [('w1', 1)]

        # Simulate another user (EMA) taking and releasing the freed shared GPU lease.
        with lease.acquire() as other_grant:
            assert other_grant is not None and lease_held[0]
        assert not lease_held[0]
        assert lease_events == ['acquired', 'released', 'acquired', 'released']

        # Viewer closes -> worker resumes from page 2 (not page 1) and reacquires GPU + model.
        yielding[0] = False
        worker.notify_yield_changed()
        assert _wait_for(lambda: len(seen) == 3 and worker.status()['phase'] == 'idle', timeout=3.0)
        assert seen == [('w1', 1), ('w1', 2), ('w1', 3)]
        assert model.load_count == 2
        assert _wait_for(lambda: not model.resident and not lease_held[0], timeout=2.0)
        assert lease_events == ['acquired', 'released', 'acquired', 'released', 'acquired', 'released']
    finally:
        page1_release.set()
        yielding[0] = False
        worker.stop(timeout=3.0)


def test_similarity_worker_short_yield_keeps_gpu_and_model_across_reopens(monkeypatch):
    lease, lease_events, lease_held, _ = _make_synthetic_shared_lease()
    arbiter = GpuInferenceArbiter(shared_lease=lease)
    monkeypatch.setattr(similarity_worker, 'DEFAULT_GPU_ARBITER', arbiter)

    class Model:
        def __init__(self):
            self.resident = False
            self.load_count = 0
            self.release_count = 0

        def infer(self):
            with arbiter.acquire(self):
                if not self.resident:
                    self.resident = True
                    self.load_count += 1
                    arbiter.retain_session(self)

        def release_session(self):
            assert self.resident
            self.resident = False
            self.release_count += 1

    model = Model()
    yielding = [False]
    gate = {1: (Event(), Event()), 2: (Event(), Event())}
    seen = []

    def pages():
        return [('w1', 1), ('w1', 2), ('w1', 3)]

    def analyze(work_id, page, *, is_current):
        assert is_current()
        model.infer()
        seen.append((work_id, page))
        if page in gate:
            started, release = gate[page]
            started.set()
            assert release.wait(3.0)
        return True

    worker = SimilarityWorker(
        pages,
        analyze,
        idle_seconds=0.5,
        auto=lambda: False,
        yield_when=lambda: yielding[0],
    )
    worker.start()
    try:
        # First short viewing (< idle_seconds) after page 1.
        assert gate[1][0].wait(3.0)
        yielding[0] = True
        gate[1][1].set()
        time.sleep(0.12)
        assert model.resident and model.release_count == 0 and lease_held[0]
        assert seen == [('w1', 1)]
        yielding[0] = False
        worker.notify_yield_changed()

        # Second short viewing (< idle_seconds) after page 2.
        assert gate[2][0].wait(3.0)
        yielding[0] = True
        gate[2][1].set()
        time.sleep(0.12)
        assert model.resident and model.release_count == 0 and lease_held[0]
        assert seen == [('w1', 1), ('w1', 2)]
        yielding[0] = False
        worker.notify_yield_changed()

        assert _wait_for(lambda: len(seen) == 3 and worker.status()['phase'] == 'idle', timeout=3.0)
        assert seen == [('w1', 1), ('w1', 2), ('w1', 3)]
        assert model.load_count == 1, 'short viewer sessions must not reload the model'
        assert _wait_for(lambda: not model.resident and not lease_held[0], timeout=2.0)
        assert model.release_count == 1
        assert lease_events == ['acquired', 'released']
    finally:
        for _, release in gate.values():
            release.set()
        yielding[0] = False
        worker.stop(timeout=3.0)


def test_similarity_worker_yield_release_reacquires_real_egara_cuda_session(tmp_path, monkeypatch):
    from test_gpuarb_inference import fake_ort, make_egara

    lease, lease_events, lease_held, lease_released = _make_synthetic_shared_lease()
    arbiter = GpuInferenceArbiter(shared_lease=lease)
    monkeypatch.setattr(similarity_worker, 'DEFAULT_GPU_ARBITER', arbiter)
    ort_calls = fake_ort(monkeypatch)
    egara = make_egara(tmp_path, provider='cuda', gpu_arbiter=arbiter)

    yielding = [False]
    page1_started = Event()
    page1_release = Event()
    providers = []

    def pages():
        return [('w1', 1), ('w1', 2)]

    def analyze(_work_id, page, *, is_current):
        assert is_current()
        vectors, provider = egara.infer_with_meta(b'image')
        assert vectors and provider == 'cuda'
        providers.append((page, provider))
        if page == 1:
            page1_started.set()
            assert page1_release.wait(3.0)
        return True

    worker = SimilarityWorker(
        pages,
        analyze,
        idle_seconds=0.15,
        auto=lambda: False,
        yield_when=lambda: yielding[0],
    )
    worker.start()
    try:
        assert page1_started.wait(3.0)
        assert egara.provider_active == 'cuda' and egara._session is not None
        assert lease_held[0]

        yielding[0] = True
        page1_release.set()
        assert lease_released.wait(2.0)
        assert egara._session is None and egara.provider_active is None
        assert not lease_held[0]

        # Closing viewer resumes page 2 and cleanly reloads Egara CUDA session + shared lease.
        yielding[0] = False
        worker.notify_yield_changed()
        assert _wait_for(lambda: len(providers) == 2 and worker.status()['phase'] == 'idle', timeout=3.0)
        assert providers == [(1, 'cuda'), (2, 'cuda')]
        assert [op for op, _ in ort_calls].count('load') == 2
        assert _wait_for(lambda: egara._session is None and not lease_held[0], timeout=2.0)
        assert lease_events == ['acquired', 'released', 'acquired', 'released']
    finally:
        page1_release.set()
        yielding[0] = False
        worker.stop(timeout=3.0)
        egara.close()


def test_similarity_worker_yield_release_retries_when_other_gpu_job_active(monkeypatch):
    lease, lease_events, lease_held, lease_released = _make_synthetic_shared_lease()
    arbiter = GpuInferenceArbiter(shared_lease=lease)
    monkeypatch.setattr(similarity_worker, 'DEFAULT_GPU_ARBITER', arbiter)
    monkeypatch.setattr(similarity_worker, '_IDLE_RELEASE_RETRY_SECONDS', 0.05)

    class Model:
        def __init__(self):
            self.resident = False
            self.load_count = 0
            self.release_count = 0
            self.released = Event()

        def infer(self):
            with arbiter.acquire(self):
                if not self.resident:
                    self.resident = True
                    self.load_count += 1
                    arbiter.retain_session(self)

        def release_session(self):
            assert self.resident
            self.resident = False
            self.release_count += 1
            self.released.set()

    model = Model()
    yielding = [False]
    page1_done = Event()
    other_active = Event()
    other_finish = Event()
    seen = []

    def other_job():
        assert page1_done.wait(3.0)
        with arbiter.acquire(object(), priority=10):
            other_active.set()
            assert other_finish.wait(3.0)

    def pages():
        return [('w1', 1), ('w1', 2)]

    def analyze(work_id, page, *, is_current):
        assert is_current()
        model.infer()
        seen.append((work_id, page))
        if page == 1:
            yielding[0] = True
            page1_done.set()
            assert other_active.wait(3.0)
        return True

    contender = Thread(target=other_job, daemon=True)
    contender.start()
    worker = SimilarityWorker(
        pages,
        analyze,
        idle_seconds=0.1,
        auto=lambda: False,
        yield_when=lambda: yielding[0],
    )
    worker.start()
    try:
        assert other_active.wait(3.0)
        # Even past idle_seconds, another active GPU job prevents eviction.
        time.sleep(0.2)
        assert model.resident and model.release_count == 0 and lease_held[0]

        # Once the other job ends, yield-idle retry releases model and shared lease.
        other_finish.set()
        assert model.released.wait(2.0)
        assert lease_released.wait(2.0)
        assert not model.resident and model.release_count == 1 and not lease_held[0]

        # Viewer closes -> resumes page 2 and reacquires.
        yielding[0] = False
        worker.notify_yield_changed()
        assert _wait_for(lambda: len(seen) == 2 and worker.status()['phase'] == 'idle', timeout=3.0)
        assert seen == [('w1', 1), ('w1', 2)]
        assert model.load_count == 2
        assert _wait_for(lambda: not model.resident and not lease_held[0], timeout=2.0)
        assert lease_events == ['acquired', 'released', 'acquired', 'released']
    finally:
        page1_done.set()
        other_finish.set()
        yielding[0] = False
        contender.join(3.0)
        worker.stop(timeout=3.0)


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
