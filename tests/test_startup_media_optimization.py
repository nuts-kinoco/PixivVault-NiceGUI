"""Synthetic offline tests for startup media verification optimization.

Tests UI blocking time, priority verification, interruptible chunked background
verification, conservative persistent verification cache (size/mtime/receipt SHA-256),
and exact parity of corruption detection with full synchronous scans.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import io
import os
from pathlib import Path
import socket
import time
from types import SimpleNamespace
import zipfile

from PIL import Image
import pytest
import pytest_asyncio

from pixivvault_nicegui import managed_downloads as md
from pixivvault_nicegui import managed_ugoira as mu
from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui.managed_downloads import ManagedPixivDownloads
from pixivvault_nicegui.managed_ugoira import ManagedUgoiraJobs
from pixivvault_nicegui.media_parity_policy import parse_ugoira_manifest
from pixivvault_nicegui.native_profile_activation import NativeMediaStartup
from pixivvault_nicegui.services import ApplicationServices


@pytest_asyncio.fixture(autouse=True)
async def _block_external_network(monkeypatch):
    def deny(*_args, **_kwargs):
        raise AssertionError('unexpected network access in offline test')

    monkeypatch.setattr(socket, 'getaddrinfo', deny)
    monkeypatch.setattr(socket.socket, 'connect', deny)
    yield


def _png_bytes(color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new('RGB', (16, 16), color=color).save(buf, format='PNG')
    return buf.getvalue()


def _make_record(work_id: str, *, author_id: str = '700') -> RemoteBookmark:
    return RemoteBookmark(
        work_id, 'illustration', 'show', f'Synthetic {work_id}', author_id, 'Author',
        ('tag',), '', '2026-10-01T00:00:00Z', 1, 0, 0,
    )


class _SyntheticClient:
    def __init__(self):
        self._images: dict[str, bytes] = {}

    def verify_identity(self):
        return '700'

    def get_artwork_update_revision(self, work_id, author_id):
        return {
            'author_id': author_id,
            'page_count': 1,
            'illustration_type': 0,
            'update_date': '2026-10-01T00:00:00Z',
        }

    def get_artwork_original_pages(self, work_id):
        return (f'https://i.pximg.net/synthetic/{work_id}_p0.png',)

    def get_image_bytes(self, url):
        wid = url.rsplit('/', 1)[-1].split('_')[0]
        if wid not in self._images:
            n = int(wid) % 250
            self._images[wid] = _png_bytes((n, (n * 3) % 250, (n * 7) % 250))
        return self._images[wid]

    def close(self):
        pass


class _Ctx:
    def checkpoint(self):
        pass

    def progress(self, done, total):
        pass


def _seed_managed_works(root: Path, count: int, monkeypatch) -> tuple[Path, list[str]]:
    """Create synthetic saved works (v5 generations) with deterministic increasing saved_at."""
    from pixivvault_nicegui.managed_download_requests import ManagedAuthorIntent

    base = datetime(2026, 10, 1, 0, 0, 0, tzinfo=timezone.utc)
    tick = [0]

    class _FakeDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            val = base + timedelta(seconds=tick[0])
            tick[0] += 1
            return val if tz is None else val.astimezone(tz)

    monkeypatch.setattr(md, 'datetime', _FakeDateTime)
    client = _SyntheticClient()
    records = {str(1000 + i): _make_record(str(1000 + i)) for i in range(count)}
    writer = ManagedPixivDownloads(root, client, resolve_record=lambda wid: records[wid])
    try:
        work_ids = []
        for i in range(count):
            wid = str(1000 + i)
            job = SimpleNamespace(kind='pixiv-illust', target_id=wid, job_id=f'{i + 1:032x}')
            intent = ManagedAuthorIntent(
                records[wid], 'follow', '2026-10-01T00:00:00Z', None, 'new', None,
            )
            writer.run(job, _Ctx(), intent=intent)
            work_ids.append(wid)
        return root, list(reversed(work_ids))
    finally:
        writer.close()
        monkeypatch.setattr(md, 'datetime', datetime)


def _make_ugoira_zip(color: tuple[int, int, int], work_id: str = '50001') -> tuple[bytes, object]:
    f1 = _png_bytes(color)
    f2 = _png_bytes(((color[0] + 40) % 250, color[1], color[2]))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_STORED) as zf:
        zf.writestr('000000.png', f1)
        zf.writestr('000001.png', f2)
    manifest = parse_ugoira_manifest({
        'originalSrc': f'https://i.pximg.net/img-zip-ugoira/offline/{work_id}_ugoira.zip',
        'frames': [{'file': '000000.png', 'delay': 100}, {'file': '000001.png', 'delay': 120}],
    }, work_id=work_id)
    return buf.getvalue(), manifest


def _seed_ugoira_jobs(root: Path, count: int) -> list[str]:
    owner = ManagedUgoiraJobs(root)
    try:
        job_ids = []
        for i in range(count):
            raw_zip, manifest = _make_ugoira_zip((20 + i * 20, 80, 140), work_id=str(50001 + i))
            job = owner.enqueue(f'op-{i}', raw_zip, manifest, output='frames')
            job_ids.append(job.job_id)
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            snap = owner.jobs.snapshot()
            if len(snap) == count and all(j.state == 'done' for j in snap):
                break
            time.sleep(0.02)
        assert all(j.state == 'done' for j in owner.jobs.snapshot())
        return job_ids
    finally:
        owner.close()


@pytest.mark.asyncio
async def test_startup_does_not_block_ui_while_verifying_many_works(tmp_path, monkeypatch):
    """Startup UI readiness must not wait for full page hashing/decoding of all works."""
    root, _ = _seed_managed_works(tmp_path / 'managed', 24, monkeypatch)
    cache_file = root / '.pixivvault-receipt-verify-cache.json'
    if cache_file.exists():
        cache_file.unlink()

    original_image = md._image
    decoded = []

    def slow_image(data):
        time.sleep(0.05)  # 24 * 50ms = 1.2s if verified synchronously
        decoded.append(1)
        return original_image(data)

    monkeypatch.setattr(md, '_image', slow_image)

    startup = NativeMediaStartup()
    if hasattr(startup, 'priority_limit'):
        startup.priority_limit = 4
        startup.chunk_size = 4
        startup.yield_seconds = 0.005
    services = ApplicationServices(
        live_client=_SyntheticClient(),
        pixiv_download_root=root,
        _startup=startup,
    )
    services.native_profile = SimpleNamespace(start_startup_auth_check=lambda: None)
    try:
        t0 = time.monotonic()
        startup.start(services)
        await startup.drain()
        ui_wait = time.monotonic() - t0
        assert startup.ready
        assert ui_wait < 0.70, f'UI blocked for {ui_wait:.3f}s waiting on full verification'
        assert len(decoded) < 24, f'all {len(decoded)} works were decoded before UI became ready'
        assert hasattr(startup, 'drain_background')
        await startup.drain_background()
        assert len(decoded) == 24
        assert len(services.library_snapshot().works) == 24
    finally:
        await services.drain_startup_discovery()
        services.close()


@pytest.mark.asyncio
async def test_startup_prioritizes_visible_works_and_interrupts_background(tmp_path, monkeypatch):
    """Priority works are verified before ready; remaining works run in interruptible background chunks."""
    root, newest_first = _seed_managed_works(tmp_path / 'managed', 16, monkeypatch)
    cache_file = root / '.pixivvault-receipt-verify-cache.json'
    if cache_file.exists():
        cache_file.unlink()

    verified_order = []
    original_verify = ManagedPixivDownloads._verify_receipt

    def tracked_verify(self, relative, *args, **kwargs):
        verify_pages = kwargs.get('verify_pages', True)
        res = original_verify(self, relative, *args, **kwargs)
        if verify_pages:
            wid = relative.split('/')[1].split('-')[1]
            verified_order.append(wid)
            time.sleep(0.015)
        return res

    monkeypatch.setattr(ManagedPixivDownloads, '_verify_receipt', tracked_verify)

    startup = NativeMediaStartup()
    assert hasattr(startup, 'priority_limit')
    startup.priority_limit = 3
    startup.chunk_size = 2
    startup.yield_seconds = 0.02

    services = ApplicationServices(
        live_client=_SyntheticClient(),
        pixiv_download_root=root,
        _startup=startup,
    )
    services.native_profile = SimpleNamespace(start_startup_auth_check=lambda: None)
    try:
        startup.start(services)
        await startup.drain()
        assert startup.ready
        assert set(newest_first[:3]) <= set(verified_order)
        assert len(verified_order) <= 5
        startup.cancel_background()
        await startup.drain_background()
        assert startup.background_cancelled
        assert len(verified_order) < 16
    finally:
        await services.drain_startup_discovery()
        services.close()


def test_persistent_verify_cache_skips_unchanged_works_across_reopen(tmp_path, monkeypatch):
    """Reopening the store skips page hashing/decoding for unchanged cached works."""
    root, _ = _seed_managed_works(tmp_path / 'managed', 6, monkeypatch)

    writer1 = ManagedPixivDownloads(root, _SyntheticClient(), resolve_record=lambda wid: _make_record(wid))
    try:
        snap1 = writer1.catalog_snapshot_tolerant(verify_pages=True)
        assert len(snap1.receipts) == 6
    finally:
        writer1.close()

    decoded = []
    original_image = md._image
    monkeypatch.setattr(md, '_image', lambda data: decoded.append(1) or original_image(data))

    writer2 = ManagedPixivDownloads(root, _SyntheticClient(), resolve_record=lambda wid: _make_record(wid))
    try:
        snap2 = writer2.catalog_snapshot_tolerant(verify_pages=True)
        assert len(snap2.receipts) == 6
        assert snap2.receipts == snap1.receipts
        assert snap2.unreadable == ()
        assert decoded == [], f'expected 0 page decodes on warm cache, got {len(decoded)}'
    finally:
        writer2.close()


@pytest.mark.parametrize('mutation', [
    'size_change',
    'mtime_change_same_size',
    'missing_page',
    'extra_file',
    'receipt_tampered_same_size_mtime',
])
def test_persistent_verify_cache_is_conservative_and_detects_all_corruption(tmp_path, monkeypatch, mutation):
    """Any change in file size, mtime, directory listing, or receipt hash invalidates cache."""
    root, _ = _seed_managed_works(tmp_path / 'managed', 4, monkeypatch)

    writer1 = ManagedPixivDownloads(root, _SyntheticClient(), resolve_record=lambda wid: _make_record(wid))
    try:
        snap1 = writer1.catalog_snapshot_tolerant(verify_pages=True)
        assert len(snap1.receipts) == 4 and snap1.unreadable == ()
        rel, receipt, _ = snap1.receipts[0]
        target_wid = receipt['work_id']
        folder = (writer1.root / rel).parent
        page_path = folder / receipt['files'][0]['name']
        receipt_path = folder / 'receipt.json'
    finally:
        writer1.close()

    # Verify persistent cache file was actually written.
    assert (root / '.pixivvault-receipt-verify-cache.json').is_file()

    if mutation == 'receipt_tampered_same_size_mtime':
        # Reopen with warm persistent cache first, then tamper receipt bytes preserving
        # exact file size AND mtime so both in-memory and persistent caches must check SHA-256.
        decoded = []
        original_image = md._image
        monkeypatch.setattr(md, '_image', lambda data: decoded.append(1) or original_image(data))
        writer2 = ManagedPixivDownloads(root, _SyntheticClient(), resolve_record=lambda wid: _make_record(wid))
        try:
            warm = writer2.catalog_snapshot_tolerant(verify_pages=True)
            assert len(warm.receipts) == 4 and decoded == []
            raw = receipt_path.read_bytes()
            st = receipt_path.stat()
            folder_st = folder.stat()
            tampered = raw.replace(b'Author', b'Hacker', 1)
            assert len(tampered) == len(raw)
            receipt_path.write_bytes(tampered)
            os.utime(receipt_path, ns=(st.st_atime_ns, st.st_mtime_ns))
            os.utime(folder, ns=(folder_st.st_atime_ns, folder_st.st_mtime_ns))
            # Check with persistent cache path (in-memory cleared) as well.
            writer2._receipt_cache.clear()
            snap2 = writer2.catalog_snapshot_tolerant(verify_pages=True)
            assert len(snap2.receipts) == 3
            assert target_wid not in {r[1]['work_id'] for r in snap2.receipts}
            assert len(snap2.unreadable) == 1
            assert snap2.unreadable[0].work_id == target_wid
            assert snap2.unreadable[0].reason == '領収書不整合'
            assert len(decoded) <= 1
        finally:
            writer2.close()
        return

    if mutation == 'size_change':
        page_path.write_bytes(page_path.read_bytes() + b'\x00')
        expected_reason = 'ページ破損'
    elif mutation == 'mtime_change_same_size':
        orig = page_path.read_bytes()
        st = page_path.stat()
        page_path.write_bytes(b'\xff' * len(orig))
        os.utime(page_path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        expected_reason = 'ページ破損'
    elif mutation == 'missing_page':
        page_path.unlink()
        expected_reason = 'ページ欠損'
    elif mutation == 'extra_file':
        (folder / 'unexpected.bin').write_bytes(b'junk')
        expected_reason = '保存フォルダ不整合'
    else:
        raise AssertionError(mutation)

    decoded = []
    original_image = md._image
    monkeypatch.setattr(md, '_image', lambda data: decoded.append(1) or original_image(data))

    writer2 = ManagedPixivDownloads(root, _SyntheticClient(), resolve_record=lambda wid: _make_record(wid))
    try:
        snap2 = writer2.catalog_snapshot_tolerant(verify_pages=True)
        assert len(snap2.receipts) == 3
        assert target_wid not in {r[1]['work_id'] for r in snap2.receipts}
        assert len(snap2.unreadable) == 1
        assert snap2.unreadable[0].work_id == target_wid
        assert snap2.unreadable[0].reason == expected_reason
        # The 3 untouched works stayed cached; only the mutated work (if its page bytes
        # were intact, e.g. extra_file or tampered receipt) may decode its single page.
        assert len(decoded) <= (1 if mutation in ('extra_file', 'receipt_tampered_same_size_mtime') else 0)
    finally:
        writer2.close()


@pytest.mark.asyncio
async def test_background_verification_matches_full_scan_corruption_conclusions(tmp_path, monkeypatch):
    """After background verification completes, visible works and unreadable list match full sync scan."""
    root, newest_first = _seed_managed_works(tmp_path / 'managed', 12, monkeypatch)
    cache_file = root / '.pixivvault-receipt-verify-cache.json'
    if cache_file.exists():
        cache_file.unlink()

    w_corrupt, w_missing, w_extra = newest_first[5], newest_first[8], newest_first[10]
    probe = ManagedPixivDownloads(root, _SyntheticClient(), resolve_record=lambda wid: _make_record(wid))
    try:
        idx = probe._generations.entries()
        for wid, kind in ((w_corrupt, 'corrupt'), (w_missing, 'missing'), (w_extra, 'extra')):
            folder = (probe.root / idx[wid]['relative_receipt']).parent
            if kind == 'corrupt':
                (folder / 'page-1.png').write_bytes(b'broken-bytes')
            elif kind == 'missing':
                (folder / 'page-1.png').unlink()
            else:
                (folder / 'stray.txt').write_bytes(b'x')
        baseline = probe.catalog_snapshot_tolerant(verify_pages=True)
        baseline_visible = {r[1]['work_id'] for r in baseline.receipts}
        baseline_unreadable = {(u.work_id, u.reason) for u in baseline.unreadable}
        assert baseline_unreadable == {
            (w_corrupt, 'ページ破損'),
            (w_missing, 'ページ欠損'),
            (w_extra, '保存フォルダ不整合'),
        }
    finally:
        probe.close()

    if cache_file.exists():
        cache_file.unlink()

    startup = NativeMediaStartup()
    assert hasattr(startup, 'priority_limit')
    startup.priority_limit = 3
    startup.chunk_size = 2
    startup.yield_seconds = 0.005

    services = ApplicationServices(
        live_client=_SyntheticClient(),
        pixiv_download_root=root,
        _startup=startup,
    )
    services.native_profile = SimpleNamespace(start_startup_auth_check=lambda: None)
    try:
        startup.start(services)
        await startup.drain()
        assert startup.ready
        await startup.drain_background()
        assert startup.background_done and not startup.background_failed

        actual_visible = {w.work_id for w in services.library_snapshot().works}
        actual_unreadable = {(u.work_id, u.reason) for u in services.managed_unreadable_works()}
        assert actual_visible == baseline_visible
        assert actual_unreadable == baseline_unreadable
    finally:
        await services.drain_startup_discovery()
        services.close()


def test_ugoira_persistent_cache_skips_unchanged_and_catches_corruption(tmp_path, monkeypatch):
    """Ugoira recovery caches unchanged completed jobs across reopen and still catches tampering."""
    ugoira_root = tmp_path / 'ugoira'
    job_ids = _seed_ugoira_jobs(ugoira_root, 5)
    assert len(job_ids) == 5

    owner1 = ManagedUgoiraJobs(ugoira_root)
    owner1.close()

    inspected = []
    orig_inspect = mu.inspect_ugoira_archive
    monkeypatch.setattr(mu, 'inspect_ugoira_archive', lambda *a, **kw: inspected.append(1) or orig_inspect(*a, **kw))

    owner2 = ManagedUgoiraJobs(ugoira_root)
    try:
        assert all(j.state == 'done' for j in owner2.jobs.snapshot())
        assert inspected == [], f'expected 0 ugoira archive inspections on warm cache, got {len(inspected)}'
        target_job = owner2.jobs.snapshot()[0]
        target_id = target_job.job_id
        frame_file = (owner2.root / target_job.result).parent / '000000.png'
    finally:
        owner2.close()

    frame_file.write_bytes(b'corrupted-frame')
    owner3 = ManagedUgoiraJobs(ugoira_root)
    try:
        reconciled = {j.job_id: j.state for j in owner3.jobs.snapshot()}
        assert reconciled[target_id] != 'done', 'corrupted ugoira frame was missed by cache'
        assert sum(state == 'done' for state in reconciled.values()) == 4
    finally:
        owner3.close()


@pytest.mark.asyncio
async def test_ugoira_startup_verifies_in_background_without_blocking_ui(tmp_path, monkeypatch):
    """Ugoira full verification runs in background steps and still demotes damaged jobs."""
    ugoira_root = tmp_path / 'ugoira'
    _seed_ugoira_jobs(ugoira_root, 6)
    cache_file = ugoira_root / '.pixivvault-ugoira-verify-cache.json'
    if cache_file.exists():
        cache_file.unlink()

    # Corrupt the oldest ugoira job's frame file so background verification must catch it.
    probe = ManagedUgoiraJobs(ugoira_root)
    try:
        oldest = probe.jobs.snapshot()[0]
        damaged_id = oldest.job_id
        frame_file = (probe.root / oldest.result).parent / '000000.png'
    finally:
        probe.close()
    if cache_file.exists():
        cache_file.unlink()
    frame_file.write_bytes(b'damaged-ugoira-frame')

    inspected = []
    orig_inspect = mu.inspect_ugoira_archive

    def slow_inspect(*a, **kw):
        time.sleep(0.05)  # 6 * 50ms = 300ms if synchronous
        inspected.append(1)
        return orig_inspect(*a, **kw)

    monkeypatch.setattr(mu, 'inspect_ugoira_archive', slow_inspect)

    startup = NativeMediaStartup()
    assert hasattr(startup, 'background_steps')
    startup.yield_seconds = 0.005
    owner = ManagedUgoiraJobs(ugoira_root, startup_checks=startup)
    services = SimpleNamespace(
        closing=False,
        native_profile=SimpleNamespace(start_startup_auth_check=lambda: None),
        refresh_library_snapshot=asyncio.coroutine(lambda: None) if hasattr(asyncio, 'coroutine') else None,
    )

    async def noop_refresh():
        return None

    services.refresh_library_snapshot = noop_refresh
    try:
        t0 = time.monotonic()
        startup.start(services)
        await startup.drain()
        ui_wait = time.monotonic() - t0
        assert startup.ready
        assert ui_wait < 0.2, f'UI blocked for {ui_wait:.3f}s on ugoira recovery'
        assert len(inspected) < 6
        await startup.drain_background()
        assert startup.background_done and not startup.background_failed
        states = {j.job_id: j.state for j in owner.jobs.snapshot()}
        assert states[damaged_id] != 'done'
        assert sum(s == 'done' for s in states.values()) == 5
    finally:
        startup.cancel_background()
        await startup.drain_background()
        owner.close()


def test_author_storage_persistent_verify_cache_skips_unchanged_and_catches_corruption(tmp_path, monkeypatch):
    """Persistent verification cache also works when author_storage is attached (Native layout)."""
    from pixivvault_nicegui.author_storage import AuthorStorage
    from pixivvault_nicegui.native_profile import (
        ROOT_NAMES, STORAGE_FOLDER, STORAGE_IDENTITY, STORAGE_MARKER,
    )
    import json

    save_parent = tmp_path / 'save'
    base = save_parent / STORAGE_FOLDER
    managed_root = base / ROOT_NAMES['pixiv_download_root']
    base.mkdir(parents=True)
    (base / STORAGE_MARKER).write_bytes(STORAGE_IDENTITY)
    _seed_managed_works(managed_root, 4, monkeypatch)

    writer1 = ManagedPixivDownloads(managed_root, _SyntheticClient(), resolve_record=lambda wid: _make_record(wid))
    try:
        storage1 = AuthorStorage(None, writer1)
        writer1.author_storage = storage1
        writer1._generations.author_storage = storage1
        snap1 = writer1.catalog_snapshot_tolerant(verify_pages=True)
        assert len(snap1.receipts) == 4 and snap1.unreadable == ()
    finally:
        writer1.close()

    decoded = []
    original_image = md._image
    monkeypatch.setattr(md, '_image', lambda data: decoded.append(1) or original_image(data))

    writer2 = ManagedPixivDownloads(managed_root, _SyntheticClient(), resolve_record=lambda wid: _make_record(wid))
    try:
        storage2 = AuthorStorage(None, writer2)
        writer2.author_storage = storage2
        writer2._generations.author_storage = storage2
        snap2 = writer2.catalog_snapshot_tolerant(verify_pages=True)
        assert len(snap2.receipts) == 4 and snap2.unreadable == ()
        assert decoded == [], f'expected 0 decodes with author_storage warm cache, got {len(decoded)}'
        rel, receipt, _ = snap2.receipts[0]
        page = (writer2.root / rel).parent / receipt['files'][0]['name']
        page.write_bytes(page.read_bytes() + b'x')
        snap3 = writer2.catalog_snapshot_tolerant(verify_pages=True)
        assert len(snap3.receipts) == 3 and len(snap3.unreadable) == 1
        assert snap3.unreadable[0].reason == 'ページ破損'
    finally:
        writer2.close()
