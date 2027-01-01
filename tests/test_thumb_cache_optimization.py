"""Offline synthetic tests for thumbnail disk cache and shared image cache optimization.

Covers:
1. Optimization proof tests (fail on unoptimized baseline, pass after optimization):
   - Single SHA-256 verification on DiskThumbnailCache.get()
   - Bounded file read size (no 32 MiB allocation per thumbnail read)
   - SharedImageCache.put() disk I/O does not block concurrent memory reads
   - DiskThumbnailCache.get() executes file I/O and verification concurrently across threads
   - Sub-quadratic (O(log N)) eviction rather than O(N^2) full scans
   - Single-lstat startup directory scan instead of 5 stat/lstat calls per entry
2. Behavioral, security, generation, concurrency, and corruption-detection parity contracts.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import os
from pathlib import Path
import socket
import threading
import time

from PIL import Image
import pytest

import pixivvault_nicegui.shared_image_cache as sic
from pixivvault_nicegui.media import ImageBlob
from pixivvault_nicegui.shared_image_cache import (
    DiskThumbnailCache,
    ImageCacheError,
    SharedImageCache,
    shelf_cache_warm,
)


@pytest.fixture(autouse=True)
def _block_network(monkeypatch):
    def deny(*_args, **_kwargs):
        raise AssertionError("network access is forbidden in offline cache tests")

    monkeypatch.setattr(socket, "getaddrinfo", deny)
    monkeypatch.setattr(socket.socket, "connect", deny)


def _png_blob(color: tuple[int, int, int] = (12, 34, 56), size: tuple[int, int] = (16, 16)) -> ImageBlob:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="PNG")
    data = buf.getvalue()
    return ImageBlob(data, "image/png", '"' + hashlib.sha256(data).hexdigest() + '"')


def _cache_filename(identity: str) -> str:
    return hashlib.sha256(identity.encode("utf-8")).hexdigest() + ".cache"


def _write_raw_cache_entry(root: Path, identity: str, png_bytes: bytes, *, mtime_ns: int | None = None) -> Path:
    path = root / _cache_filename(identity)
    path.write_bytes(hashlib.sha256(png_bytes).digest() + png_bytes)
    if mtime_ns is not None:
        os.utime(path, ns=(mtime_ns, mtime_ns))
    return path


# ---------------------------------------------------------------------------
# 1. Optimization proof tests (FAIL on baseline, PASS after optimization)
# ---------------------------------------------------------------------------


def test_disk_get_hashes_png_payload_only_once(tmp_path, monkeypatch):
    disk = DiskThumbnailCache(tmp_path / "thumbs", max_bytes=1024 * 1024)
    blob = _png_blob((10, 20, 30), size=(32, 32))
    try:
        disk.put("single-hash-key", blob)
        real_sha256 = hashlib.sha256
        png_hash_calls = 0

        def counting_sha256(data=b"", *args, **kwargs):
            nonlocal png_hash_calls
            if data == blob.data:
                png_hash_calls += 1
            return real_sha256(data, *args, **kwargs)

        monkeypatch.setattr(sic.hashlib, "sha256", counting_sha256)
        loaded = disk.get("single-hash-key")
        assert loaded == blob
        assert png_hash_calls == 1
    finally:
        disk.close()


def test_disk_get_uses_bounded_file_read_not_32mib_buffer(tmp_path, monkeypatch):
    disk = DiskThumbnailCache(tmp_path / "thumbs", max_bytes=12 * 1024**3)
    blob = _png_blob((40, 50, 60), size=(16, 16))
    try:
        disk.put("bounded-read-key", blob)
        target = disk.root / _cache_filename("bounded-read-key")
        expected_size = target.stat().st_size
        read_sizes: list[int | None] = []

        class _SpyStream:
            def __init__(self, inner):
                self._inner = inner

            def read(self, size=-1):
                read_sizes.append(size)
                return self._inner.read(size)

            def __getattr__(self, item):
                return getattr(self._inner, item)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return self._inner.__exit__(exc_type, exc, tb)

        real_open = open
        real_path_open = Path.open

        def spy_open(file, mode="r", *args, **kwargs):
            stream = real_open(file, mode, *args, **kwargs)
            if "rb" in mode and str(file).endswith(".cache"):
                return _SpyStream(stream)
            return stream

        def spy_path_open(self, mode="r", *args, **kwargs):
            stream = real_path_open(self, mode, *args, **kwargs)
            if "rb" in mode and self.name.endswith(".cache"):
                return _SpyStream(stream)
            return stream

        monkeypatch.setattr("builtins.open", spy_open)
        monkeypatch.setattr(Path, "open", spy_path_open)

        loaded = disk.get("bounded-read-key")
        assert loaded == blob
        assert len(read_sizes) == 1
        assert 0 < read_sizes[0] <= expected_size + 1
    finally:
        disk.close()


def test_shared_put_disk_io_does_not_block_concurrent_memory_reads(tmp_path):
    disk = DiskThumbnailCache(tmp_path / "thumbs", max_bytes=1024 * 1024)
    entered = threading.Event()
    release = threading.Event()
    real_put = disk.put

    class _SlowDiskProxy:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, item):
            return getattr(self._inner, item)

        def put(self, identity, blob):
            entered.set()
            assert release.wait(3.0)
            return real_put(identity, blob)

        def _put_guarded(self, identity, blob, commit_check=None):
            entered.set()
            assert release.wait(3.0)
            if hasattr(self._inner, "_put_guarded"):
                return self._inner._put_guarded(identity, blob, commit_check=commit_check)
            return real_put(identity, blob)

    cache = SharedImageCache(max_bytes=1024 * 1024, disk=_SlowDiskProxy(disk))
    ns = cache.namespace()
    hot_blob = _png_blob((90, 10, 10))
    new_blob = _png_blob((10, 90, 10))
    try:
        ns.put(("hot", 0, "thumb"), hot_blob)
        writer = threading.Thread(
            target=lambda: ns.put(("slow", 0, "thumb"), new_blob, disk_key="slow-disk-key")
        )
        writer.start()
        assert entered.wait(2.0)

        reader_done = threading.Event()
        reader_result: list[ImageBlob | None] = []

        def _read_hot():
            reader_result.append(ns.get(("hot", 0, "thumb")))
            assert ns.peek_memory(("hot", 0, "thumb")) == hot_blob
            assert cache.stats()["entries"] >= 2
            reader_done.set()

        reader = threading.Thread(target=_read_hot)
        reader.start()
        try:
            assert reader_done.wait(1.0), "memory reads blocked while disk.put() was in flight"
            assert reader_result == [hot_blob]
        finally:
            release.set()
            writer.join(timeout=3.0)
            reader.join(timeout=3.0)
    finally:
        ns.close()
        cache.close()


def test_disk_get_runs_in_parallel_across_threads(tmp_path, monkeypatch):
    disk = DiskThumbnailCache(tmp_path / "thumbs", max_bytes=1024 * 1024)
    blob_a = _png_blob((1, 2, 3), size=(24, 24))
    blob_b = _png_blob((4, 5, 6), size=(24, 24))
    try:
        disk.put("par-a", blob_a)
        disk.put("par-b", blob_b)

        barrier = threading.Barrier(2, timeout=1.5)
        real_sha256 = hashlib.sha256

        def barrier_sha256(data=b"", *args, **kwargs):
            if data == blob_a.data or data == blob_b.data:
                barrier.wait()
            return real_sha256(data, *args, **kwargs)

        monkeypatch.setattr(sic.hashlib, "sha256", barrier_sha256)
        with ThreadPoolExecutor(max_workers=2) as pool:
            fa = pool.submit(disk.get, "par-a")
            fb = pool.submit(disk.get, "par-b")
            assert fa.result(timeout=3.0) == blob_a
            assert fb.result(timeout=3.0) == blob_b
    finally:
        disk.close()


def test_disk_eviction_is_subquadratic_not_o_n_squared(tmp_path, monkeypatch):
    root = tmp_path / "evict"
    root.mkdir()
    (root / ".pixivvault-thumbnail-cache").write_text(DiskThumbnailCache.MARKER, encoding="ascii")
    blob = _png_blob((7, 8, 9), size=(4, 4))
    entry_size = 32 + len(blob.data)
    count = 3000
    base_ns = 1_700_000_000_000_000_000

    # Create a small real cache, then populate _entries via disk files?
    # To avoid slow file creation/deletion in unit test while keeping exact _evict algorithm,
    # seed 1 real file then exercise _evict on 3,000 synthetic entries with unlink/safe mocked.
    disk = DiskThumbnailCache(root, max_bytes=10**9)
    try:
        # Mock unlink and node check so we measure pure Python algorithmic complexity of _evict
        monkeypatch.setattr(sic, "_safe_node", lambda _p: True)
        if hasattr(sic, "_safe_node_path"):
            monkeypatch.setattr(sic, "_safe_node_path", lambda _p: True)
        monkeypatch.setattr(os, "unlink", lambda _p: None)
        monkeypatch.setattr(Path, "unlink", lambda _self, missing_ok=False: None)

        if hasattr(disk, "_record_entry"):
            for i in range(count):
                disk._record_entry(f"{i:064x}.cache", entry_size, base_ns + i)
        else:
            for i in range(count):
                disk._entries[f"{i:064x}.cache"] = (entry_size, base_ns + i)

        t0 = time.perf_counter()
        disk.configure(500 * entry_size)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        assert disk.bytes == 500 * entry_size
        assert len(disk._entries) == 500
        # Old O(N^2) takes ~800-1500ms pure Python CPU here; O(N log N) takes <15ms.
        assert elapsed_ms < 150.0, f"eviction appears quadratic: {elapsed_ms:.1f} ms"
    finally:
        disk.close()


def test_disk_init_scans_each_cache_entry_with_single_lstat(tmp_path, monkeypatch):
    root = tmp_path / "scan"
    root.mkdir()
    (root / ".pixivvault-thumbnail-cache").write_text(DiskThumbnailCache.MARKER, encoding="ascii")
    blob = _png_blob((11, 22, 33), size=(4, 4))
    n = 30
    for i in range(n):
        _write_raw_cache_entry(root, f"scan-{i}", blob.data)

    cache_stat_calls = 0
    real_os_lstat = os.lstat
    real_os_stat = os.stat
    real_path_lstat = Path.lstat
    real_path_stat = Path.stat

    def _is_cache(p) -> bool:
        return str(p).endswith(".cache")

    def spy_os_lstat(path, *args, **kwargs):
        nonlocal cache_stat_calls
        if _is_cache(path):
            cache_stat_calls += 1
        return real_os_lstat(path, *args, **kwargs)

    def spy_os_stat(path, *args, **kwargs):
        nonlocal cache_stat_calls
        if _is_cache(path):
            cache_stat_calls += 1
        return real_os_stat(path, *args, **kwargs)

    def spy_path_lstat(self, *args, **kwargs):
        nonlocal cache_stat_calls
        if _is_cache(self):
            cache_stat_calls += 1
        return real_path_lstat(self, *args, **kwargs)

    def spy_path_stat(self, *args, **kwargs):
        nonlocal cache_stat_calls
        if _is_cache(self):
            cache_stat_calls += 1
        return real_path_stat(self, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", spy_os_lstat)
    monkeypatch.setattr(os, "stat", spy_os_stat)
    monkeypatch.setattr(Path, "lstat", spy_path_lstat)
    monkeypatch.setattr(Path, "stat", spy_path_stat)

    disk = DiskThumbnailCache(root, max_bytes=10 * 1024 * 1024)
    try:
        assert len(disk._entries) == n
        # Old code did 5 stat/lstat calls per .cache file (150 for n=30).
        assert cache_stat_calls <= n, f"expected <= {n} stat calls, got {cache_stat_calls}"
    finally:
        disk.close()


# ---------------------------------------------------------------------------
# 2. Behavioral, security, generation, corruption & concurrency contracts
# ---------------------------------------------------------------------------


def _fixed_size_png_blob(seed: int) -> ImageBlob:
    base = _png_blob((seed % 256, (seed * 3) % 256, (seed * 7) % 256), size=(8, 8)).data
    # Append deterministic trailing padding after IEND? No: embed a fixed-length tEXt chunk before IEND so PNG stays valid and exact length.
    tag = f"id-{seed:06d}".encode("ascii")
    import struct
    import zlib
    pad_len = max(0, 160 - len(base))
    payload = b"Comment\x00" + tag + b"x" * pad_len
    chunk = struct.pack(">I", len(payload)) + b"tEXt" + payload + struct.pack(">I", zlib.crc32(b"tEXt" + payload) & 0xFFFFFFFF)
    data = base[:-12] + chunk + base[-12:]
    return ImageBlob(data, "image/png", '"' + hashlib.sha256(data).hexdigest() + '"')


def test_disk_eviction_order_parity_with_mtime_and_future_mtime(tmp_path):
    root = tmp_path / "order"
    root.mkdir()
    (root / ".pixivvault-thumbnail-cache").write_text(DiskThumbnailCache.MARKER, encoding="ascii")
    b1 = _fixed_size_png_blob(1)
    b2 = _fixed_size_png_blob(2)
    b3 = _fixed_size_png_blob(3)
    b4 = _fixed_size_png_blob(4)
    size = 32 + len(b1.data)
    assert len(b1.data) == len(b2.data) == len(b3.data) == len(b4.data)

    now_ns = time.time_ns()
    _write_raw_cache_entry(root, "oldest", b1.data, mtime_ns=now_ns - 300_000_000_000)
    _write_raw_cache_entry(root, "middle", b2.data, mtime_ns=now_ns - 200_000_000_000)
    _write_raw_cache_entry(root, "future", b3.data, mtime_ns=now_ns + 3_600_000_000_000)

    disk = DiskThumbnailCache(root, max_bytes=size * 3)
    try:
        # Reading 'oldest' promotes its timestamp to now_ns, making 'middle' the oldest!
        assert disk.get("oldest") == b1
        # Adding 'newest' must evict 'middle', keeping 'oldest', 'future', and 'newest'.
        disk.put("newest", b4)
        assert disk.bytes == size * 3
        assert disk.get("middle") is None
        assert disk.get("oldest") == b1
        assert disk.get("newest") == b4

        # Shrinking to 1 entry must keep 'future' (largest mtime_ns, untouched by get()).
        disk.configure(size)
        assert disk.bytes == size
        assert disk.get("future") == b3
        assert disk.get("oldest") is None
        assert disk.get("newest") is None
    finally:
        disk.close()


def test_disk_corruption_detection_parity(tmp_path):
    disk = DiskThumbnailCache(tmp_path / "corrupt", max_bytes=1024 * 1024)
    blob = _png_blob((70, 80, 90), size=(16, 16))
    try:
        # 1. Truncated (< 40 bytes)
        disk.put("trunc", blob)
        (disk.root / _cache_filename("trunc")).write_bytes(b"short")
        assert disk.get("trunc") is None

        # 2. Bad PNG magic even with valid SHA-256 header
        disk.put("bad-magic", blob)
        fake = b"NOTAPNG!" + b"x" * 64
        (disk.root / _cache_filename("bad-magic")).write_bytes(hashlib.sha256(fake).digest() + fake)
        assert disk.get("bad-magic") is None

        # 3. Flipped payload bit
        disk.put("bad-body", blob)
        p = disk.root / _cache_filename("bad-body")
        raw = bytearray(p.read_bytes())
        raw[-1] ^= 0xFF
        p.write_bytes(bytes(raw))
        assert disk.get("bad-body") is None

        # 4. Flipped SHA-256 header bit
        disk.put("bad-hdr", blob)
        p = disk.root / _cache_filename("bad-hdr")
        raw = bytearray(p.read_bytes())
        raw[0] ^= 0x01
        p.write_bytes(bytes(raw))
        assert disk.get("bad-hdr") is None

        # 5. Missing file on disk
        disk.put("missing", blob)
        (disk.root / _cache_filename("missing")).unlink()
        assert disk.get("missing") is None

        # 6. Oversized file tampered on disk beyond max_bytes
        disk.put("oversized", blob)
        small_limit = 32 + len(blob.data)
        disk.configure(small_limit * 2)
        big_png = blob.data + b"\x00" * (small_limit * 3)
        (disk.root / _cache_filename("oversized")).write_bytes(hashlib.sha256(big_png).digest() + big_png)
        assert disk.get("oversized") is None

        # 7. Non-PNG blobs are silently ignored by put()
        non_png = ImageBlob(b"\xff\xd8\xff\xe0jpeg", "image/jpeg", '"e"')
        disk.put("jpeg-key", non_png)
        assert disk.get("jpeg-key") is None
    finally:
        disk.close()


def test_disk_security_boundaries_and_tamper_detection(tmp_path):
    blob = _png_blob((20, 30, 40), size=(8, 8))

    # 1. Unmarked nonempty directory rejected
    nonempty = tmp_path / "nonempty"
    nonempty.mkdir()
    (nonempty / "stranger.txt").write_text("hi", encoding="ascii")
    with pytest.raises(ImageCacheError):
        DiskThumbnailCache(nonempty, max_bytes=4096)

    # 2. Unknown file in marked root rejected on init
    unknown = tmp_path / "unknown"
    unknown.mkdir()
    (unknown / ".pixivvault-thumbnail-cache").write_text(DiskThumbnailCache.MARKER, encoding="ascii")
    (unknown / "not-a-cache.dat").write_bytes(b"123")
    with pytest.raises(ImageCacheError):
        DiskThumbnailCache(unknown, max_bytes=4096)

    # 3. Leftover 32-hex .tmp file is cleaned up on init
    stale_tmp = tmp_path / "stale_tmp"
    stale_tmp.mkdir()
    (stale_tmp / ".pixivvault-thumbnail-cache").write_text(DiskThumbnailCache.MARKER, encoding="ascii")
    tmp_file = stale_tmp / ("a" * 32 + ".tmp")
    tmp_file.write_bytes(b"partial")
    d_tmp = DiskThumbnailCache(stale_tmp, max_bytes=4096)
    try:
        assert not tmp_file.exists()
    finally:
        d_tmp.close()

    # 4. Hardlinked .cache file rejected on init
    hard_root = tmp_path / "hard_init"
    hard_root.mkdir()
    (hard_root / ".pixivvault-thumbnail-cache").write_text(DiskThumbnailCache.MARKER, encoding="ascii")
    saved = tmp_path / "saved_artwork.png"
    saved.write_bytes(hashlib.sha256(blob.data).digest() + blob.data)
    os.link(saved, hard_root / _cache_filename("hardlinked"))
    with pytest.raises(ImageCacheError):
        DiskThumbnailCache(hard_root, max_bytes=4096)

    # 5. Exclusive owner lock prevents concurrent open
    live_root = tmp_path / "live"
    disk = DiskThumbnailCache(live_root, max_bytes=1024 * 1024)
    try:
        with pytest.raises(ImageCacheError):
            DiskThumbnailCache(live_root, max_bytes=1024 * 1024)

        disk.put("k1", blob)
        assert disk.get("k1") == blob

        # Hardlink replacing an existing cache entry: get returns None, clear/put rejects
        entry_path = live_root / _cache_filename("k1")
        entry_path.unlink()
        os.link(saved, entry_path)
        assert disk.get("k1") is None
        with pytest.raises(ImageCacheError):
            disk.put("k1", blob)
        with pytest.raises(ImageCacheError):
            disk.clear()
        # Restore regular file so we can test marker tampering
        entry_path.unlink()
        disk.put("k1", blob)

        # 6. Immediate same-length marker tamper detection on get/put/configure/clear
        marker = live_root / ".pixivvault-thumbnail-cache"
        tampered_same_len = DiskThumbnailCache.MARKER[:-1] + "2"
        assert len(tampered_same_len) == len(DiskThumbnailCache.MARKER)
        marker.write_text(tampered_same_len, encoding="ascii")
        with pytest.raises(ImageCacheError):
            disk.get("k1")
        with pytest.raises(ImageCacheError):
            disk.get("nonexistent-key")
        with pytest.raises(ImageCacheError):
            disk.put("k2", blob)
        with pytest.raises(ImageCacheError):
            disk.configure(4096)
        with pytest.raises(ImageCacheError):
            disk.clear()

        # Restore marker and test deletion
        marker.write_text(DiskThumbnailCache.MARKER, encoding="ascii")
        assert disk.get("k1") == blob
        marker.unlink()
        with pytest.raises((ImageCacheError, FileNotFoundError)):
            disk.get("k1")
        marker.write_text(DiskThumbnailCache.MARKER, encoding="ascii")
    finally:
        disk.close()

    # 7. Closed cache raises ImageCacheError
    with pytest.raises(ImageCacheError):
        disk.get("k1")
    with pytest.raises(ImageCacheError):
        disk.put("k2", blob)
    with pytest.raises(ImageCacheError):
        disk.configure(4096)
    with pytest.raises(ImageCacheError):
        disk.clear()


def test_closed_namespace_blocks_late_disk_publication(tmp_path, monkeypatch):
    disk = DiskThumbnailCache(tmp_path / "ns_close", max_bytes=1024 * 1024)
    cache = SharedImageCache(max_bytes=1024 * 1024, disk=disk)
    ns = cache.namespace()
    blob = _png_blob((55, 66, 77))

    entered = threading.Event()
    release = threading.Event()
    real_open = open

    def pausing_open(file, mode="r", *args, **kwargs):
        stream = real_open(file, mode, *args, **kwargs)
        if "xb" in mode and str(file).endswith(".tmp"):
            entered.set()
            assert release.wait(3.0)
        return stream

    real_path_open = Path.open

    def pausing_path_open(self, mode="r", *args, **kwargs):
        stream = real_path_open(self, mode, *args, **kwargs)
        if "xb" in mode and self.name.endswith(".tmp"):
            entered.set()
            assert release.wait(3.0)
        return stream

    monkeypatch.setattr("builtins.open", pausing_open)
    monkeypatch.setattr(Path, "open", pausing_path_open)

    try:
        writer = threading.Thread(
            target=lambda: ns.put(("w", 0, "thumb"), blob, disk_key="late-publish")
        )
        writer.start()
        assert entered.wait(2.0)

        close_done = threading.Event()
        files_at_close: list[set[Path]] = []

        def _close_ns():
            ns.close()
            files_at_close.append(set(disk.root.glob("*.cache")))
            close_done.set()

        closer = threading.Thread(target=_close_ns)
        closer.start()
        time.sleep(0.05)
        release.set()
        closer.join(timeout=3.0)
        writer.join(timeout=3.0)
        assert close_done.is_set()

        # After ns.close() returns, no .tmp file may remain, and NO new .cache file
        # may appear on disk after ns.close() has returned.
        assert list(disk.root.glob("*.tmp")) == []
        assert set(disk.root.glob("*.cache")) == files_at_close[0]
    finally:
        cache.close()


def test_cache_clear_blocks_stale_generation_disk_and_memory_refill(tmp_path, monkeypatch):
    disk = DiskThumbnailCache(tmp_path / "gen_clear", max_bytes=1024 * 1024)
    cache = SharedImageCache(max_bytes=1024 * 1024, disk=disk)
    ns = cache.namespace()
    blob = _png_blob((88, 99, 11))
    gen = ns.generation

    entered = threading.Event()
    release = threading.Event()
    real_open = open
    real_path_open = Path.open

    def pausing_open(file, mode="r", *args, **kwargs):
        stream = real_open(file, mode, *args, **kwargs)
        if "xb" in mode and str(file).endswith(".tmp"):
            entered.set()
            assert release.wait(3.0)
        return stream

    def pausing_path_open(self, mode="r", *args, **kwargs):
        stream = real_path_open(self, mode, *args, **kwargs)
        if "xb" in mode and self.name.endswith(".tmp"):
            entered.set()
            assert release.wait(3.0)
        return stream

    monkeypatch.setattr("builtins.open", pausing_open)
    monkeypatch.setattr(Path, "open", pausing_path_open)

    try:
        writer = threading.Thread(
            target=lambda: ns.put(("w", 0, "thumb"), blob, disk_key="stale-gen", generation=gen)
        )
        writer.start()
        assert entered.wait(2.0)

        clear_result: list[int] = []

        def _clear():
            clear_result.append(cache.clear())

        clearer = threading.Thread(target=_clear)
        clearer.start()
        time.sleep(0.05)
        release.set()
        clearer.join(timeout=3.0)
        writer.join(timeout=3.0)

        assert len(clear_result) == 1
        assert list(disk.root.glob("*.tmp")) == []
        assert list(disk.root.glob("*.cache")) == []
        assert disk.bytes == 0
        assert ns.get(("w", 0, "thumb"), disk_key="stale-gen") is None
        assert cache.stats()["entries"] == 0
    finally:
        ns.close()
        cache.close()


def test_cache_close_drains_inflight_disk_writes_cleanly(tmp_path):
    disk = DiskThumbnailCache(tmp_path / "close_drain", max_bytes=1024 * 1024)
    cache = SharedImageCache(max_bytes=1024 * 1024, disk=disk)
    ns = cache.namespace()
    blobs = [_png_blob((i * 7 % 256, i * 13 % 256, i * 19 % 256)) for i in range(16)]
    errors: list[BaseException] = []

    def _writer(tid: int):
        try:
            for j in range(12):
                idx = (tid * 3 + j) % len(blobs)
                ns.put((tid, j, "thumb"), blobs[idx], disk_key=f"drain-{idx}")
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_writer, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    time.sleep(0.02)
    cache.close()
    for t in threads:
        t.join(timeout=5.0)
        assert not t.is_alive()
    assert errors == []
    assert list(disk.root.glob("*.tmp")) == []


def test_concurrent_windows_get_put_evict_clear_configure_stress(tmp_path):
    blobs = [_png_blob((i * 11 % 256, i * 23 % 256, i * 37 % 256), size=(16, 16)) for i in range(24)]
    entry_size = 32 + len(blobs[0].data)
    disk = DiskThumbnailCache(tmp_path / "stress", max_bytes=entry_size * 12)
    errors: list[BaseException] = []
    stop = threading.Event()

    def _worker(tid: int):
        try:
            for step in range(40):
                if stop.is_set():
                    break
                key = f"k-{(tid * 5 + step) % 24}"
                blob = blobs[(tid * 5 + step) % 24]
                if tid % 3 == 0:
                    disk.put(key, blob)
                elif tid % 3 == 1:
                    got = disk.get(key)
                    if got is not None:
                        assert got == blob
                else:
                    if step % 10 == 0:
                        disk.configure(entry_size * (6 if (step // 10) % 2 == 0 else 14))
                    elif step % 15 == 7:
                        disk.clear()
                    else:
                        got = disk.get(key)
                        if got is not None:
                            assert got == blob
        except BaseException as exc:
            errors.append(exc)
            stop.set()

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(_worker, i) for i in range(8)]
            for f in futs:
                f.result(timeout=20.0)
        assert errors == []
        assert list(disk.root.glob("*.tmp")) == []
        actual_disk_bytes = sum(p.stat().st_size for p in disk.root.glob("*.cache"))
        assert disk.bytes == actual_disk_bytes
        assert disk.bytes <= disk.max_bytes
    finally:
        disk.close()


def test_shared_cache_shelf_warm_and_retirement_contracts(tmp_path):
    disk = DiskThumbnailCache(tmp_path / "shared_contract", max_bytes=1024 * 1024)
    b1 = _png_blob((100, 10, 10), size=(16, 16))
    b2 = _png_blob((10, 100, 10), size=(16, 16))
    b3 = _png_blob((10, 10, 100), size=(16, 16))
    cache = SharedImageCache(max_bytes=len(b1.data) + len(b2.data), disk=disk)
    ns1 = cache.namespace()
    ns2 = cache.namespace()
    try:
        # shelf_cache_warm never writes to disk and is evicted first
        with shelf_cache_warm(lambda: True):
            ns1.put(("warm", 0, "thumb"), b1, disk_key="warm-no-disk")
        assert list(disk.root.glob("*.cache")) == []
        assert ns1.peek_memory(("warm", 0, "thumb")) == b1

        ns1.put(("fg1", 0, "thumb"), b2, shared_key="sk-2", disk_key="fg1-disk")
        assert ns1.peek_memory(("warm", 0, "thumb")) == b1
        # Adding fg2 exceeds budget -> warm entry must be evicted first, keeping fg1
        ns1.put(("fg2", 0, "thumb"), b3, shared_key="sk-3", disk_key="fg2-disk")
        assert ns1.peek_memory(("warm", 0, "thumb")) is None
        assert ns1.peek_memory(("fg1", 0, "thumb")) == b2

        # Closing ns1 retires shared entries; ns2 adopts them without disk hit
        ns1.close()
        adopted = ns2.get(("adopted", 0, "thumb"), shared_key="sk-2")
        assert adopted == b2

        # Generation-scoped metadata
        gen = cache.generation
        cache.put_meta("pages:1", ("u0",), generation=gen)
        assert cache.get_meta("pages:1", generation=gen) == ("u0",)
        cache.clear()
        assert cache.get_meta("pages:1", generation=gen) is None
    finally:
        ns2.close()
        cache.close()
