"""Synthetic, offline original-artwork persistence tests."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import io
import json
from pathlib import Path
from threading import Event, Thread
import time

import pytest
from PIL import Image

from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui.job_service import JobService
from pixivvault_nicegui.job_service import JobCancelled
from pixivvault_nicegui.managed_downloads import ManagedDownloadError, ManagedPixivDownloads


def png() -> bytes:
    stream = io.BytesIO()
    Image.new("RGB", (9, 7)).save(stream, format="PNG")
    return stream.getvalue()


def record() -> RemoteBookmark:
    return RemoteBookmark("123", "illustration", "show", "synthetic title", "456", "tester",
                          ("test",), "", "2026-10-23T00:00:00Z", 2, 0, 0)


class Client:
    def __init__(self):
        self.count = 0
        self.urls = 0
        self.identity = 0
        self.payload = png()
        self.after_get = None

    def verify_identity(self):
        self.identity += 1
        self._verified_identity = '456'
        return self._verified_identity

    def get_artwork_original_pages(self, work_id):
        self.urls += 1
        return ("https://i.pximg.net/a", "https://i.pximg.net/b")

    def get_image_bytes(self, url):
        self.count += 1
        if self.after_get:
            self.after_get(self.count)
        return self.payload


class Context:
    def checkpoint(self):
        pass

    def progress(self, done, total):
        pass


class Job:
    kind = "pixiv-illust"
    target_id = "123"


def create(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    client = Client()
    runner = ManagedPixivDownloads(tmp_path / "managed", client, resolve_record=lambda wid: record())
    return runner, client


def test_original_two_pages_and_reuse(tmp_path):
    runner, client = create(tmp_path)
    relative = runner.run(Job(), Context())
    assert client.count == 2
    entries = runner.saved_receipts()
    assert len(entries) == 1 and entries[0][0] == relative
    assert entries[0][1]["source"] == "pixiv-original"
    assert entries[0][1]["page_count"] == 2
    assert runner.read_saved_page(relative, 0, entries[0][2]) == png()
    assert runner.read_saved_page(relative, 1, entries[0][2]) == png()
    assert runner.run(Job(), Context()) == relative
    assert client.count == 2
    runner.close()


def test_view_reuses_full_receipt_decode_and_checks_fresh_bytes(tmp_path, monkeypatch):
    from pixivvault_nicegui.managed_download_catalog import build_managed_library
    from pixivvault_nicegui.local_media_adapter import MediaUnavailable

    runner, client = create(tmp_path)
    relative = runner.run(Job(), Context())
    _, catalog, *_ = build_managed_library(runner)
    original_load = Image.Image.load
    decoded = []

    def count_load(image):
        decoded.append(image.size)
        return original_load(image)

    monkeypatch.setattr(Image.Image, 'load', count_load)
    try:
        assert catalog.get_fresh('123', 0, 'view').data == client.payload
        assert decoded == []
        page = runner.root / relative.replace('receipt.json', 'page-1.png')
        page.write_bytes(client.payload[:-1] + bytes([client.payload[-1] ^ 1]))
        with pytest.raises((ManagedDownloadError, MediaUnavailable)):
            catalog.get_fresh('123', 0, 'view')
    finally:
        catalog.close()
        runner.close()


def test_work_lock_is_shared_and_serializes_same_work(tmp_path):
    runner, _ = create(tmp_path)
    entered = Event()
    release = Event()
    finished = Event()
    first_lock = runner.work_lock('123')
    assert first_lock is runner.work_lock('123')

    def publication():
        with first_lock:
            entered.set()
            assert release.wait(3)
        finished.set()

    thread = Thread(target=publication)
    thread.start()
    try:
        assert entered.wait(2)
        # Acceptance must use the identical lock and cannot pass the active
        # publication window for this same work ID.
        assert not runner.work_lock('123').acquire(blocking=False)
        assert runner.work_lock('124').acquire(blocking=False)
        runner.work_lock('124').release()
    finally:
        release.set()
        thread.join(3)
        runner.close()
    assert finished.is_set() and not thread.is_alive()


def test_corruption_cannot_be_read_or_reused(tmp_path):
    runner, client = create(tmp_path)
    relative = runner.run(Job(), Context())
    receipt = runner.saved_receipts()[0]
    file = runner.root / relative.rsplit("/", 1)[0] / "page-1.png"
    file.write_bytes(b"corrupt")
    with pytest.raises(ManagedDownloadError):
        runner.saved_receipts()
    with pytest.raises(ManagedDownloadError):
        runner.read_saved_page(relative, 0, receipt[2])
    with pytest.raises(ManagedDownloadError):
        runner.run(Job(), Context())
    assert client.count == 2
    runner.close()


def test_single_pinned_page_does_not_decode_the_whole_artwork_again(tmp_path, monkeypatch):
    import pixivvault_nicegui.managed_downloads as module
    runner, _ = create(tmp_path)
    try:
        relative = runner.run(Job(), Context())
        saved = runner.saved_receipts()[0]
        original = module._image
        decoded = []
        def observed(payload):
            decoded.append(1)
            return original(payload)
        monkeypatch.setattr(module, "_image", observed)
        assert runner.read_saved_page(relative, 0, saved[2]) == png()
        assert decoded == [], "one thumbnail request must not decode all saved pages"
        # Complete-save / duplicate validation still checks every stored page ...
        runner._receipt_cache.clear()
        runner.saved_receipts()
        assert len(decoded) == 2
        # ... and a work whose folder has not changed since is then not decoded a second time.
        runner.saved_receipts()
        assert len(decoded) == 2
    finally:
        runner.close()


def test_bad_job_and_record_do_not_access_client(tmp_path):
    runner, client = create(tmp_path)
    with pytest.raises(ManagedDownloadError):
        runner.run(replace(record(), remote_id="999"), Context())
    runner.resolve_record = lambda wid: replace(record(), illustration_type=2)
    with pytest.raises(ManagedDownloadError):
        runner.run(Job(), Context())
    runner.resolve_record = lambda wid: replace(record(), illustration_type=True)
    with pytest.raises(ManagedDownloadError):
        runner.run(Job(), Context())
    assert client.count == client.identity == 0
    runner.close()


def test_marker_bounded_unique_and_bad_json(tmp_path):
    import pixivvault_nicegui.managed_downloads as module
    runner, _ = create(tmp_path)
    root = runner.root
    runner.close()
    marker = root / module.MARKER
    for data in (b' ' * 4097, b'{broken', b'{"version":1,"version":1}',
                 b'[' * 1500 + b'0' + b']' * 1500):
        marker.write_bytes(data)
        with pytest.raises(ManagedDownloadError, match='managed marker rejected'):
            ManagedPixivDownloads(root, Client(), resolve_record=lambda _: record())


def test_receipt_bool_version_and_deep_json_rejected(tmp_path):
    runner, _ = create(tmp_path)
    relative = runner.run(Job(), Context())
    path = runner.root / relative
    source = json.loads(path.read_text('utf-8'))
    for payload in ({**source, 'version': True}, '[' * 1500 + '0' + ']' * 1500):
        path.write_text(json.dumps(payload) if isinstance(payload, dict) else payload, encoding='utf-8')
        with pytest.raises(ManagedDownloadError):
            runner.saved_receipts()
    runner.close()


def test_reparse_flag_and_hardlink_rejected_without_symlink_privileges(tmp_path, monkeypatch):
    import pixivvault_nicegui.managed_downloads as module
    from pixivvault_nicegui.fs_paths import logical_path
    runner, _ = create(tmp_path)
    marker = runner.root / module.MARKER
    original_lstat = Path.lstat

    class StatProxy:
        def __init__(self, actual, **overrides):
            self._actual = actual
            self._overrides = overrides
        def __getattr__(self, name):
            if name in self._overrides:
                return self._overrides[name]
            return getattr(self._actual, name)

    # Linux stat_result has no st_file_attributes: a proxy must return the
    # injected Windows flag without evaluating an absent native attribute.
    from types import SimpleNamespace
    assert StatProxy(SimpleNamespace(), st_file_attributes=0x400).st_file_attributes == 0x400

    def flagged(path):
        info = original_lstat(path)
        if logical_path(path) == marker:
            return StatProxy(info, st_file_attributes=0x400)
        return info

    monkeypatch.setattr(Path, 'lstat', flagged)
    with pytest.raises(ManagedDownloadError, match='reparse'):
        module._read_bounded(marker, 4096)
    monkeypatch.setattr(Path, 'lstat', original_lstat)

    def linked(path):
        info = original_lstat(path)
        return StatProxy(info, st_nlink=2) if logical_path(path) == marker else info

    monkeypatch.setattr(Path, 'lstat', linked)
    with pytest.raises(ManagedDownloadError, match='managed file rejected'):
        module._read_bounded(marker, 4096)
    monkeypatch.setattr(Path, 'lstat', original_lstat)
    runner.close()


def test_foreign_root_and_links_rejected(tmp_path):
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "user-original.jpg").write_bytes(b"original")
    with pytest.raises(ManagedDownloadError):
        ManagedPixivDownloads(foreign, Client(), resolve_record=lambda _: record())
    assert (foreign / "user-original.jpg").read_bytes() == b"original"
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("symlink requires privileges")
    with pytest.raises(ManagedDownloadError):
        ManagedPixivDownloads(link, Client(), resolve_record=lambda _: record())


def test_checkpoint_interrupts_before_receipt(tmp_path):
    runner, client = create(tmp_path)
    class Stop(Exception):
        pass
    class Interrupt(Context):
        calls = 0
        def checkpoint(self):
            self.calls += 1
            if self.calls >= 6:
                raise Stop()
    with pytest.raises(ManagedDownloadError):
        runner.run(Job(), Interrupt())
    assert runner.saved_receipts() == ()
    runner.close()


def test_job_service_synthetic_execution(tmp_path):
    runner, client = create(tmp_path)
    service = JobService(runner.run, storage=runner.storage_path)
    first = service.enqueue("pixiv-illust", "123", "synthetic")
    second = service.enqueue("pixiv-illust", "123", "synthetic")
    assert first.job_id == second.job_id
    limit = time.monotonic() + 5
    while time.monotonic() < limit:
        jobs = service.snapshot()
        if jobs and jobs[0].state in ("done", "error"):
            break
        time.sleep(.02)
    assert service.snapshot()[0].state == "done"
    assert len(runner.saved_receipts()) == 1
    assert client.count == 2
    service.close()
    runner.close()


def test_fsync_failure_does_not_publish(tmp_path, monkeypatch):
    import pixivvault_nicegui.managed_downloads as module
    runner, client = create(tmp_path)
    original = module.os.fsync
    calls = 0

    def fail_after_first(descriptor):
        nonlocal calls
        calls += 1
        if calls == 3:
            raise OSError("synthetic fsync failure")
        return original(descriptor)

    monkeypatch.setattr(module.os, "fsync", fail_after_first)
    with pytest.raises(ManagedDownloadError, match="managed download failed"):
        runner.run(Job(), Context())
    assert runner.saved_receipts() == ()
    monkeypatch.setattr(module.os, "fsync", original)
    assert len(runner.saved_receipts()) == 0
    assert runner.run(Job(), Context())
    runner.close()


def test_stopping_job_after_first_get(tmp_path):
    runner, client = create(tmp_path)

    class Interrupted(Context):
        cancel = False
        def checkpoint(self):
            if self.cancel:
                raise JobCancelled("synthetic stop")

    ctx = Interrupted()
    client.after_get = lambda count: setattr(ctx, "cancel", True)
    with pytest.raises(JobCancelled):
        runner.run(Job(), ctx)
    assert runner.saved_receipts() == ()
    assert client.count == 1
    runner.close()


def test_forged_receipt_fields_and_snapshot_change(tmp_path):
    runner, client = create(tmp_path)
    relative = runner.run(Job(), Context())
    _, receipt, digest = runner.saved_receipts()[0]
    receipt_path = runner.root / relative
    original = receipt_path.read_bytes()
    receipt["source"] = "thumbnail"
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    with pytest.raises(ManagedDownloadError):
        runner.saved_receipts()
    with pytest.raises(ManagedDownloadError):
        runner.read_saved_page(relative, 0, digest)
    receipt_path.write_bytes(original)
    assert runner.read_saved_page(relative, 0, digest) == png()
    with pytest.raises(ManagedDownloadError):
        runner.read_saved_page(relative, 2, digest)
    runner.close()


def test_missing_receipt_and_duplicate_completed_work_are_errors(tmp_path):
    runner, _ = create(tmp_path)
    relative = runner.run(Job(), Context())
    original = runner.root / relative
    second = runner.outputs / ('work-123-' + 'a' * 32)
    second.mkdir()
    with pytest.raises(ManagedDownloadError):
        runner.saved_receipts()
    second.rmdir()
    import shutil
    shutil.copytree(original.parent, second)
    third = runner.outputs / ('work-123-' + 'b' * 32)
    shutil.copytree(original.parent, third)
    with pytest.raises(ManagedDownloadError, match='duplicate completed'):
        runner.saved_receipts()
    shutil.rmtree(second)
    shutil.rmtree(third)
    original.unlink()
    with pytest.raises(ManagedDownloadError):
        runner.saved_receipts()
    runner.close()


def test_original_formats_limits_identity_and_unchanged_source(tmp_path, monkeypatch):
    import pixivvault_nicegui.managed_downloads as module
    for fmt in ('PNG', 'JPEG', 'WEBP'):
        runner, client = create(tmp_path / fmt)
        stream = io.BytesIO()
        Image.new('RGB', (12, 8)).save(stream, format=fmt)
        source = stream.getvalue()
        digest = hashlib.sha256(source).hexdigest()
        client.payload = source
        relative = runner.run(Job(), Context())
        saved = runner.saved_receipts()[0]
        assert saved[1]['page_count'] == 2
        assert client.identity == client.urls == 1 and client.count == 2
        assert all(item['sha256'] == digest for item in saved[1]['files'])
        assert runner.read_saved_page(relative, 0, saved[2]) == source
        assert hashlib.sha256(source).hexdigest() == digest
        runner.close()
    runner, client = create(tmp_path / 'limit')
    monkeypatch.setattr(module, 'MAX_PAGE_BYTES', len(png()) - 1)
    with pytest.raises(ManagedDownloadError):
        runner.run(Job(), Context())
    assert runner.saved_receipts() == ()
    runner.close()


def test_missing_page_repair_restores_all_pages_and_preserves_old_generation(tmp_path):
    from types import SimpleNamespace
    from pixivvault_nicegui.author_download import Difference
    from pixivvault_nicegui.batch_engine import ServicesPort

    runner, client = create(tmp_path)
    try:
        relative_v1 = runner.run(Job(), Context())
        assert client.count == 2 and client.identity == 1 and client.urls == 1
        old_folder = (runner.root / relative_v1).parent
        old_receipt_bytes = (runner.root / relative_v1).read_bytes()
        old_page1_bytes = (old_folder / "page-1.png").read_bytes()

        # Delete page 2 to simulate a missing page on a managed work.
        (old_folder / "page-2.png").unlink()
        with pytest.raises(ManagedDownloadError):
            runner.saved_receipts()

        port = ServicesPort(SimpleNamespace(managed_downloads=runner))
        classified = port.list_bookmarks("show", (record(),))
        assert [(c.work_id, c.difference) for c in classified] == [("123", Difference.NEW)]

        # Re-running downloads a new verified generation with all pages restored.
        relative_v2 = runner.run(Job(), Context())
        assert relative_v2 != relative_v1
        assert relative_v2.startswith("generations/")
        assert client.count == 4 and client.identity == 2 and client.urls == 2

        entries = runner.saved_receipts()
        assert len(entries) == 1 and entries[0][0] == relative_v2
        assert entries[0][1]["page_count"] == 2
        assert runner.read_saved_page(relative_v2, 0, entries[0][2]) == png()
        assert runner.read_saved_page(relative_v2, 1, entries[0][2]) == png()

        # Old generation is retired without physical deletion.
        assert (runner.root / relative_v1).read_bytes() == old_receipt_bytes
        assert (old_folder / "page-1.png").read_bytes() == old_page1_bytes

        # After repair, bookmark classification skips it and run() reuses without network I/O.
        classified_after = port.list_bookmarks("show", (record(),))
        assert [(c.work_id, c.difference) for c in classified_after] == [("123", Difference.SKIPPED)]
        assert runner.run(Job(), Context()) == relative_v2
        assert client.count == 4 and client.identity == 2 and client.urls == 2
    finally:
        root = runner.root
        runner.close()

    # Reopening the store sees the repaired active generation cleanly.
    reopened = ManagedPixivDownloads(root, Client(), resolve_record=lambda wid: record())
    try:
        entries = reopened.saved_receipts()
        assert len(entries) == 1 and entries[0][0] == relative_v2
        assert reopened.read_saved_page(relative_v2, 0, entries[0][2]) == png()
        assert reopened.read_saved_page(relative_v2, 1, entries[0][2]) == png()
    finally:
        reopened.close()


def test_missing_page_repair_failure_preserves_original_generation(tmp_path):
    runner, client = create(tmp_path)
    try:
        relative_v1 = runner.run(Job(), Context())
        old_entry = runner._generations.current("123")
        old_folder = (runner.root / relative_v1).parent
        old_receipt_bytes = (runner.root / relative_v1).read_bytes()
        old_page1_bytes = (old_folder / "page-1.png").read_bytes()

        (old_folder / "page-2.png").unlink()

        # Inject a network error after fetching the first page of the repair attempt.
        def fail_second_page(count):
            if count == 4:
                raise OSError("synthetic network failure")

        client.after_get = fail_second_page
        with pytest.raises(ManagedDownloadError):
            runner.run(Job(), Context())

        # Original active generation and receipt must remain intact.
        assert runner._generations.current("123") == old_entry
        assert (runner.root / relative_v1).read_bytes() == old_receipt_bytes
        assert (old_folder / "page-1.png").read_bytes() == old_page1_bytes
        assert not (old_folder / "page-2.png").exists()

        # Once the transient error clears, a retry completes the repair.
        client.after_get = None
        relative_v2 = runner.run(Job(), Context())
        assert relative_v2 != relative_v1
        entries = runner.saved_receipts()
        assert len(entries) == 1 and entries[0][0] == relative_v2
        assert runner.read_saved_page(relative_v2, 0, entries[0][2]) == png()
        assert runner.read_saved_page(relative_v2, 1, entries[0][2]) == png()
    finally:
        runner.close()


def test_healthy_work_reuse_never_contacts_client(tmp_path):
    runner, client = create(tmp_path)
    try:
        relative = runner.run(Job(), Context())
        assert client.identity == 1 and client.urls == 1 and client.count == 2
        assert runner.run(Job(), Context()) == relative
        assert client.identity == 1 and client.urls == 1 and client.count == 2
    finally:
        runner.close()


def test_permission_error_does_not_trigger_missing_page_repair(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from pixivvault_nicegui.fs_paths import logical_path
    from pixivvault_nicegui.managed_download_requests import ManagedAuthorIntent

    runner, client = create(tmp_path)
    client.get_artwork_update_revision = lambda wid, aid: {
        "author_id": aid, "page_count": 2, "illustration_type": 0,
        "update_date": "2026-10-29T00:00:00Z",
    }
    try:
        relative = runner.run(Job(), Context())
        assert client.count == 2
        folder = (runner.root / relative).parent
        page2 = folder / "page-2.png"

        # PermissionError on a page must fail without triggering repair or network calls.
        original_lstat = Path.lstat

        def deny_page2(path):
            if logical_path(path) == logical_path(page2):
                raise PermissionError("access denied")
            return original_lstat(path)

        runner._receipt_cache.clear()
        monkeypatch.setattr(Path, "lstat", deny_page2)
        with pytest.raises(ManagedDownloadError):
            runner.run(Job(), Context())
        assert client.count == 2 and client.identity == 1 and client.urls == 1

        active = runner._generations.current("123")
        intent = ManagedAuthorIntent(
            record(), "follow", "2026-10-29T00:00:00Z",
            active["sha256"], "updated", active["relative_receipt"],
        )
        with pytest.raises(ManagedDownloadError):
            runner.run(SimpleNamespace(kind="pixiv-illust", target_id="123", job_id="a" * 32),
                       Context(), intent=intent)
        assert client.count == 2 and client.identity == 1 and client.urls == 1
        monkeypatch.setattr(Path, "lstat", original_lstat)
    finally:
        runner.close()


def test_author_intent_missing_page_repair_restores_all_pages_and_enforces_cas(tmp_path):
    from types import SimpleNamespace
    from pixivvault_nicegui.managed_download_requests import ManagedAuthorIntent

    runner, client = create(tmp_path)
    remote_date = "2026-10-29T00:00:00Z"
    client.get_artwork_update_revision = lambda wid, aid: {
        "work_id": wid, "author_id": aid, "page_count": 2,
        "illustration_type": 0, "update_date": remote_date,
    }
    try:
        initial_intent = ManagedAuthorIntent(record(), "follow", remote_date, None, "new")
        relative_v1 = runner.run(
            SimpleNamespace(kind="pixiv-illust", target_id="123", job_id="1" * 32),
            Context(), intent=initial_intent,
        )
        assert client.count == 2 and client.identity == 1 and client.urls == 1
        active_v1 = runner._generations.current("123")
        old_folder = (runner.root / relative_v1).parent
        old_receipt_bytes = (runner.root / relative_v1).read_bytes()
        old_page1_bytes = (old_folder / "page-1.png").read_bytes()

        # Simulate a missing page on a v2 author-downloaded managed work.
        (old_folder / "page-2.png").unlink()

        # Strict reads still fail; diff inspection identifies the repairable missing state.
        with pytest.raises(ManagedDownloadError):
            runner.verified_saved_receipt("123")
        diff_row = runner.saved_receipt_for_diff("123")
        assert diff_row is not None
        assert diff_row[0] == relative_v1
        assert diff_row[2] == active_v1["sha256"]
        assert diff_row[3] == remote_date
        assert diff_row[5] is False
        diff_rows = runner.saved_receipts_with_dates_for_diff()
        assert len(diff_rows) == 1 and diff_rows[0][0] == relative_v1 and diff_rows[0][4] is False

        # Mismatched intents must still fail closed without contacting the client.
        wrong_mode = ManagedAuthorIntent(record(), "follow", remote_date, None, "new")
        with pytest.raises(ManagedDownloadError, match="generation changed"):
            runner.run(SimpleNamespace(kind="pixiv-illust", target_id="123", job_id="2" * 32),
                       Context(), intent=wrong_mode)
        wrong_sha = ManagedAuthorIntent(
            record(), "follow", remote_date, "0" * 64, "updated", relative_v1,
        )
        with pytest.raises(ManagedDownloadError, match="generation changed"):
            runner.run(SimpleNamespace(kind="pixiv-illust", target_id="123", job_id="3" * 32),
                       Context(), intent=wrong_sha)
        wrong_rel = ManagedAuthorIntent(
            record(), "follow", remote_date, active_v1["sha256"], "updated",
            "generations/work-123-" + ("f" * 32) + "/receipt.json",
        )
        with pytest.raises(ManagedDownloadError, match="generation changed"):
            runner.run(SimpleNamespace(kind="pixiv-illust", target_id="123", job_id="4" * 32),
                       Context(), intent=wrong_rel)
        assert client.count == 2 and client.identity == 1 and client.urls == 1

        # Stray file or corrupt surviving page alongside a missing page stays fail-closed.
        stray = old_folder / "stray.txt"
        stray.write_bytes(b"unexpected")
        repair_intent = ManagedAuthorIntent(
            record(), "follow", remote_date, active_v1["sha256"], "updated", relative_v1,
        )
        with pytest.raises(ManagedDownloadError):
            runner.run(SimpleNamespace(kind="pixiv-illust", target_id="123", job_id="5" * 32),
                       Context(), intent=repair_intent)
        stray.unlink()
        (old_folder / "page-1.png").write_bytes(b"corrupt")
        with pytest.raises(ManagedDownloadError):
            runner.run(SimpleNamespace(kind="pixiv-illust", target_id="123", job_id="5" * 32),
                       Context(), intent=repair_intent)
        (old_folder / "page-1.png").write_bytes(old_page1_bytes)
        assert client.count == 2 and client.identity == 1 and client.urls == 1

        # Matching author intent repairs all pages into a new generation and preserves v1.
        repair_job = SimpleNamespace(kind="pixiv-illust", target_id="123", job_id="6" * 32)
        relative_v2 = runner.run(repair_job, Context(), intent=repair_intent)
        assert relative_v2 != relative_v1
        assert relative_v2.startswith("generations/")
        assert client.count == 4 and client.identity == 2 and client.urls == 2

        verified = runner.verified_saved_receipt("123")
        assert verified is not None and verified[0] == relative_v2 and verified[3] == remote_date
        assert runner.read_saved_page(relative_v2, 0, verified[2]) == png()
        assert runner.read_saved_page(relative_v2, 1, verified[2]) == png()
        assert (runner.root / relative_v1).read_bytes() == old_receipt_bytes
        assert (old_folder / "page-1.png").read_bytes() == old_page1_bytes

        # Replaying the exact same committed job/intent reuses v2 without network I/O.
        assert runner.run(repair_job, Context(), intent=repair_intent) == relative_v2
        assert client.count == 4 and client.identity == 2 and client.urls == 2

        # If v2 later loses a page, replaying the old repair_job must NOT reuse broken v2
        # and must fail CAS because expected_receipt_sha256 still points to v1.
        ((runner.root / relative_v2).parent / "page-2.png").unlink()
        with pytest.raises(ManagedDownloadError, match="generation changed"):
            runner.run(repair_job, Context(), intent=repair_intent)
        assert client.count == 4 and client.identity == 2 and client.urls == 2
    finally:
        runner.close()


@pytest.mark.parametrize('from_bookmark', [False, True], ids=['author', 'bookmark'])
def test_author_media_missing_work_classified_and_repaired_via_intent(tmp_path, from_bookmark):
    from types import SimpleNamespace
    from pixivvault_nicegui.author_download import Difference
    from pixivvault_nicegui.author_media import AuthorMediaService
    from pixivvault_nicegui.managed_download_requests import ManagedAuthorIntent

    runner, client = create(tmp_path)
    remote_date = "2026-10-29T00:00:00Z"
    inventory = ({
        "id": "123", "user_id": "456", "type": 0, "page_count": 2,
        "title": "synthetic title", "update_date": remote_date,
    },)
    client.get_author_artworks_complete = lambda uid: inventory
    client.get_user_works = lambda uid, early_exit_checker=None: tuple(
        row for row in inventory if early_exit_checker is None or not early_exit_checker(row)
    )
    client.get_artwork_update_revision = lambda wid, aid: {
        "work_id": wid, "author_id": aid, "page_count": 2,
        "illustration_type": 0, "update_date": remote_date,
    }
    client.get_artwork_download_record = lambda wid: record()

    enqueued = []

    class FakeJobs:
        def __init__(self):
            self._jobs = []
            self._ops = {}

        def snapshot(self):
            return tuple(self._jobs)

        def operation_ids(self, job_id):
            return self._ops.get(job_id, ())

    jobs = FakeJobs()

    def enqueue_managed(intent, operation_id, *, owner=None, return_created=False):
        job = SimpleNamespace(kind="pixiv-illust", target_id=intent.work_id,
                              job_id="7" * 32, state="queued", result=None)
        jobs._jobs.append(job)
        jobs._ops[job.job_id] = (operation_id,)
        enqueued.append((job, intent))
        return (job, True) if return_created else job

    services = SimpleNamespace(
        closing=False,
        live_client=client,
        managed_downloads=runner,
        jobs=jobs,
        static_jobs=jobs,
        novel_jobs=None,
        ugoira=None,
        account_session_revision=lambda: 1,
        remember_managed_author_batch=lambda owner, recs: tuple(recs),
        release_managed_owner=lambda owner: None,
        enqueue_managed_download=enqueue_managed,
    )
    from pixivvault_nicegui.managed_scheduler import submit_author_media_batch

    media = AuthorMediaService(services)
    services.author_media_preview_owned = lambda aid, **kw: media.preview_owned(aid, "illust")
    services.enqueue_author_media = media.enqueue
    try:
        initial = None if from_bookmark else ManagedAuthorIntent(record(), "follow", remote_date, None, "new")
        relative_v1 = runner.run(
            SimpleNamespace(kind="pixiv-illust", target_id="123", job_id="1" * 32),
            Context(), intent=initial,
        )
        active_v1 = runner._generations.current("123")
        ((runner.root / relative_v1).parent / "page-2.png").unlink()

        listing = media.preview_owned("456", "illust")
        assert len(listing.rows) == 1
        candidate = listing.rows[0]
        assert candidate.difference is Difference.MISSING
        assert candidate.eligible is True
        assert candidate.prior_token == active_v1["sha256"]
        assert candidate.payload["expected_relative_receipt"] == relative_v1

        # new_only early-exit must not treat a missing-page work as already saved.
        new_only_rows = media.preview("456", "illust", new_only=True)
        assert [c.difference for c in new_only_rows] == [Difference.MISSING]

        scheduled = submit_author_media_batch(services, ("456",), cancellation=Event())
        assert scheduled == {"accepted": 0, "deferred": 1, "authors": 1}
        assert enqueued == []

        job, created, _ = media.enqueue(candidate, "a" * 32, origin="follow")
        assert created is True
        assert len(enqueued) == 1
        accepted_job, accepted_intent = enqueued[0]
        assert isinstance(accepted_intent, ManagedAuthorIntent)
        assert accepted_intent.mode == "updated"
        assert accepted_intent.expected_receipt_sha256 == active_v1["sha256"]
        assert accepted_intent.expected_relative_receipt == relative_v1

        relative_v2 = runner.run(accepted_job, Context(), intent=accepted_intent)
        assert relative_v2 != relative_v1
        accepted_job.state = "done"
        accepted_job.result = relative_v2

        after = media.preview_owned("456", "illust").rows
        assert [c.difference for c in after] == [Difference.SKIPPED]
        verified = runner.verified_saved_receipt("123")
        assert verified is not None and verified[0] == relative_v2
        assert runner.read_saved_page(relative_v2, 0, verified[2]) == png()
        assert runner.read_saved_page(relative_v2, 1, verified[2]) == png()
    finally:
        media.close()
        runner.close()


@pytest.mark.parametrize("with_intent", [False, True], ids=["no-intent", "author-intent"])
def test_missing_page_repair_concurrent_race_deactivates_old_generation_once(tmp_path, with_intent):
    from threading import Barrier
    from types import SimpleNamespace
    from pixivvault_nicegui.managed_download_requests import ManagedAuthorIntent

    remote_date = "2026-10-29T00:00:00Z"

    def make_client():
        c = Client()
        c.get_artwork_update_revision = lambda wid, aid: {
            "work_id": wid, "author_id": aid, "page_count": 2,
            "illustration_type": 0, "update_date": remote_date,
        }
        return c

    root = tmp_path / "managed"
    client_a = make_client()
    client_b = make_client()
    runner_a = ManagedPixivDownloads(root, client_a, resolve_record=lambda wid: record())
    runner_b = ManagedPixivDownloads(root, client_b, resolve_record=lambda wid: record())
    try:
        if with_intent:
            init_intent = ManagedAuthorIntent(record(), "follow", remote_date, None, "new")
            relative_v1 = runner_a.run(
                SimpleNamespace(kind="pixiv-illust", target_id="123", job_id="1" * 32),
                Context(), intent=init_intent,
            )
        else:
            relative_v1 = runner_a.run(Job(), Context())
        active_v1 = runner_a._generations.current("123")
        ((root / relative_v1).parent / "page-2.png").unlink()

        # Both runners download concurrently and hit commit at the exact same barrier.
        barrier = Barrier(2, timeout=5)
        publish_calls = []

        def wrap_publish(gen, label):
            original = gen.publish

            def spy(*args, **kwargs):
                publish_calls.append(label)
                return original(*args, **kwargs)

            gen.publish = spy

        wrap_publish(runner_a._generations, "a")
        wrap_publish(runner_b._generations, "b")

        client_a.after_get = lambda count: barrier.wait() if count == 4 else None
        client_b.after_get = lambda count: barrier.wait() if count == 2 else None

        results = {}
        errors = {}

        def run_worker(label, runner, job_hex):
            try:
                if with_intent:
                    intent = ManagedAuthorIntent(
                        record(), "follow", remote_date,
                        active_v1["sha256"], "updated", relative_v1,
                    )
                    job = SimpleNamespace(kind="pixiv-illust", target_id="123", job_id=job_hex * 32)
                    results[label] = runner.run(job, Context(), intent=intent)
                else:
                    results[label] = runner.run(Job(), Context())
            except Exception as exc:
                errors[label] = exc

        ta = Thread(target=run_worker, args=("a", runner_a, "a"))
        tb = Thread(target=run_worker, args=("b", runner_b, "b"))
        ta.start()
        tb.start()
        ta.join(timeout=10)
        tb.join(timeout=10)
        assert not ta.is_alive() and not tb.is_alive()

        # Exactly one job wins and transitions v1 -> v2; the loser fails CAS before publish().
        assert len(results) == 1 and len(errors) == 1
        loser_error = next(iter(errors.values()))
        assert isinstance(loser_error, ManagedDownloadError)
        assert "compare-and-swap" in str(loser_error)
        assert len(publish_calls) == 1

        winner_relative = next(iter(results.values()))
        assert winner_relative != relative_v1
        gen_folders = sorted(p.name for p in (root / "generations").iterdir())
        assert len(gen_folders) == 2
        assert runner_a._generations.current("123")["relative_receipt"] == winner_relative
        verified = runner_a.verified_saved_receipt("123")
        assert verified is not None and verified[0] == winner_relative
        assert runner_a.read_saved_page(winner_relative, 0, verified[2]) == png()
        assert runner_a.read_saved_page(winner_relative, 1, verified[2]) == png()
        assert (root / relative_v1).exists()
    finally:
        runner_b.close()
        runner_a.close()


def test_missing_page_repair_work_lock_and_token_prevent_double_deactivation(tmp_path):
    from types import SimpleNamespace
    from pixivvault_nicegui.managed_download_requests import ManagedAuthorIntent

    remote_date = "2026-10-29T00:00:00Z"

    def make_client():
        c = Client()
        c.get_artwork_update_revision = lambda wid, aid: {
            "work_id": wid, "author_id": aid, "page_count": 2,
            "illustration_type": 0, "update_date": remote_date,
        }
        return c

    root = tmp_path / "managed"
    client_main = make_client()
    runner = ManagedPixivDownloads(root, client_main, resolve_record=lambda wid: record())
    other = ManagedPixivDownloads(root, make_client(), resolve_record=lambda wid: record())
    try:
        init_intent = ManagedAuthorIntent(record(), "follow", remote_date, None, "new")
        relative_v1 = runner.run(
            SimpleNamespace(kind="pixiv-illust", target_id="123", job_id="1" * 32),
            Context(), intent=init_intent,
        )
        active_v1 = runner._generations.current("123")
        token_v1 = runner._generations.work_state_token("123")
        ((root / relative_v1).parent / "page-2.png").unlink()

        downloaded = Event()
        proceed_to_commit = Event()
        client_main.after_get = lambda count: (downloaded.set(), proceed_to_commit.wait(5)) if count == 4 else None

        runner_publish_calls = []
        original_publish = runner._generations.publish

        def spy_publish(*args, **kwargs):
            runner_publish_calls.append(args)
            return original_publish(*args, **kwargs)

        runner._generations.publish = spy_publish

        intent_a = ManagedAuthorIntent(
            record(), "follow", remote_date, active_v1["sha256"], "updated", relative_v1,
        )
        intent_b = ManagedAuthorIntent(
            record(), "follow", remote_date, active_v1["sha256"], "updated", relative_v1,
        )
        caught = []

        def run_a():
            try:
                runner.run(
                    SimpleNamespace(kind="pixiv-illust", target_id="123", job_id="a" * 32),
                    Context(), intent=intent_a,
                )
            except Exception as exc:
                caught.append(exc)

        worker = Thread(target=run_a)
        worker.start()
        assert downloaded.wait(5)

        # The other job commits first. Keep the shared lock while releasing the
        # paused job, then verify it observes the advanced token after unlocking.
        relative_v2 = other.run(
            SimpleNamespace(kind="pixiv-illust", target_id="123", job_id="b" * 32),
            Context(), intent=intent_b,
        )
        with runner.work_lock("123"):
            assert runner._generations.work_state_token("123") != token_v1
            proceed_to_commit.set()
            assert worker.is_alive()

        worker.join(timeout=10)
        assert not worker.is_alive()
        assert len(caught) == 1 and isinstance(caught[0], ManagedDownloadError)
        assert "compare-and-swap" in str(caught[0])
        # Losing repair was rejected at work_state_token before publish(); no second deactivation.
        assert runner_publish_calls == []
        gen_folders = sorted(p.name for p in (root / "generations").iterdir())
        assert len(gen_folders) == 2
        assert runner._generations.current("123")["relative_receipt"] == relative_v2
        verified = runner.verified_saved_receipt("123")
        assert verified is not None and verified[0] == relative_v2
    finally:
        other.close()
        runner.close()


def test_missing_page_repair_rejects_stray_file_corrupt_sibling_and_cas_race(tmp_path):
    runner, client = create(tmp_path)
    try:
        relative_v1 = runner.run(Job(), Context())
        folder = (runner.root / relative_v1).parent
        page1_bytes = (folder / "page-1.png").read_bytes()
        (folder / "page-2.png").unlink()

        # Stray file alongside a missing page must stay fail-closed.
        stray = folder / "stray.txt"
        stray.write_bytes(b"unexpected")
        with pytest.raises(ManagedDownloadError):
            runner.run(Job(), Context())
        assert client.count == 2
        stray.unlink()

        # Corrupt surviving page alongside a missing page must stay fail-closed.
        (folder / "page-1.png").write_bytes(b"corrupt")
        with pytest.raises(ManagedDownloadError):
            runner.run(Job(), Context())
        assert client.count == 2
        (folder / "page-1.png").write_bytes(page1_bytes)

        # Concurrent generation advance during repair must be rejected by CAS.
        competing = []

        def publish_competitor(count):
            if count == 3:
                other = ManagedPixivDownloads(runner.root, Client(), resolve_record=lambda wid: record())
                try:
                    competing.append(other.run(Job(), Context()))
                finally:
                    other.close()

        client.after_get = publish_competitor
        with pytest.raises(ManagedDownloadError, match="compare-and-swap"):
            runner.run(Job(), Context())
        assert len(competing) == 1 and competing[0] != relative_v1
        assert runner._generations.current("123")["relative_receipt"] == competing[0]
        entries = runner.saved_receipts()
        assert len(entries) == 1 and entries[0][0] == competing[0]
    finally:
        runner.close()
