"""1. サムネール→画像表示の速度: view 配信の無再エンコード化・検証維持・通信セマフォ分離テスト。"""
from __future__ import annotations

import hashlib
import io
import threading
import time
from types import SimpleNamespace

from PIL import Image
import pytest

from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui.library_models import LibrarySnapshot, LibraryWork
from pixivvault_nicegui.local_media_adapter import MediaUnavailable, ReadonlyLocalMediaCatalog
from pixivvault_nicegui.managed_download_catalog import ManagedDownloadCatalog
from pixivvault_nicegui.models import Artwork
from pixivvault_nicegui.remote_media import RemoteBookmarkImages


def _make_jpeg(width: int = 1200, height: int = 900, color=(40, 120, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _make_bmp(width: int = 64, height: int = 48, color=(10, 200, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="BMP")
    return buf.getvalue()


def test_remote_view_serves_verified_jpeg_without_png_reencode():
    raw_jpg = _make_jpeg(1200, 900)

    class Client:
        def get_artwork_pages(self, wid):
            return [f"https://i.pximg.net/img-master/img/{wid}_p0_master1200.jpg"]

        def get_image_bytes(self, url):
            return raw_jpg

    rec = RemoteBookmark(
        "910001", "illustration", "show", "Title", "10", "Author", ("t",),
        "https://i.pximg.net/c/250x250_80_a2/910001.jpg", "2026-11-01", 1, 0, 0, page_count_known=True,
    )
    cat = RemoteBookmarkImages(Client(), (rec,))
    try:
        blob = cat.get("910001", 0, "view")
        assert blob.media_type == "image/jpeg"
        assert blob.data == raw_jpg
        assert blob.etag == '"' + hashlib.sha256(raw_jpg).hexdigest() + '"'
    finally:
        cat.close()


def test_remote_view_rejects_corrupt_bytes():
    class BadClient:
        def get_artwork_pages(self, wid):
            return [f"https://i.pximg.net/img-master/img/{wid}_p0_master1200.jpg"]

        def get_image_bytes(self, url):
            return b"\xff\xd8\xff\xe0corrupt-not-a-valid-jpeg"

    rec = RemoteBookmark(
        "910002", "illustration", "show", "Bad", "10", "Author", (),
        "https://i.pximg.net/c/250x250_80_a2/910002.jpg", "2026-11-01", 1, 0, 0, page_count_known=True,
    )
    cat = RemoteBookmarkImages(BadClient(), (rec,))
    try:
        with pytest.raises(RuntimeError, match="unavailable"):
            cat.get("910002", 0, "view")
    finally:
        cat.close()


def test_remote_view_fetch_is_not_blocked_by_in_flight_thumbnail_network_io():
    """一覧サムネが通信中で止まっていても、ビューアの view 通信が 2枠セマフォで待たされない。"""
    raw_jpg = _make_jpeg(800, 600)
    thumbs_in_flight = threading.Event()
    release_thumbs = threading.Event()
    started = 0
    lock = threading.Lock()

    class BlockingThumbClient:
        def get_artwork_pages(self, wid):
            return [f"https://i.pximg.net/img-master/img/{wid}_p0_master1200.jpg"]

        def get_image_bytes(self, url):
            nonlocal started
            if "thumb" in url:
                with lock:
                    started += 1
                    if started >= 3:
                        thumbs_in_flight.set()
                assert release_thumbs.wait(timeout=3.0)
                return raw_jpg
            return raw_jpg

    recs = tuple(
        RemoteBookmark(
            str(920000 + i), "illustration", "show", f"W{i}", "10", "Author", (),
            f"https://i.pximg.net/c/250x250_80_a2/thumb_{i}.jpg", "2026-11-01", 1, 0, 0, page_count_known=True,
        )
        for i in range(4)
    )
    cat = RemoteBookmarkImages(BlockingThumbClient(), recs)
    workers = [threading.Thread(target=cat.get, args=(str(920000 + i), 0, "thumb")) for i in range(1, 4)]
    try:
        for w in workers:
            w.start()
        assert thumbs_in_flight.wait(timeout=2.0), "サムネ通信が並列開始されなかった"
        view_done = threading.Event()
        view_result = []

        def run_view():
            view_result.append(cat.get("920000", 0, "view"))
            view_done.set()

        vt = threading.Thread(target=run_view)
        vt.start()
        assert view_done.wait(timeout=1.5), "サムネ通信中にビューア view 取得がブロックされた"
        vt.join(timeout=1.0)
        assert view_result and view_result[0].media_type == "image/jpeg"
    finally:
        release_thumbs.set()
        for w in workers:
            w.join(timeout=2.0)
        cat.close()


def test_local_view_serves_verified_jpeg_and_converts_bmp(tmp_path):
    raw_jpg = _make_jpeg(1600, 1200)
    raw_bmp = _make_bmp(64, 48)
    folder = tmp_path / "Author(12)"
    folder.mkdir()
    (folder / "ArtJpg(101)_1.jpg").write_bytes(raw_jpg)
    (folder / "ArtBmp(102)_1.bmp").write_bytes(raw_bmp)
    (folder / "BadJpg(103)_1.jpg").write_bytes(b"\xff\xd8\xff\xe0broken")
    snap = LibrarySnapshot((
        LibraryWork(Artwork("101", "ArtJpg", "Author", page_count=1, author_id="12"), "12"),
        LibraryWork(Artwork("102", "ArtBmp", "Author", page_count=1, author_id="12"), "12"),
        LibraryWork(Artwork("103", "BadJpg", "Author", page_count=1, author_id="12"), "12"),
    ))
    cat = ReadonlyLocalMediaCatalog(tmp_path, snap)
    try:
        jpg_blob = cat.get("101", 0, "view")
        assert jpg_blob.media_type == "image/jpeg"
        assert jpg_blob.data == raw_jpg
        bmp_blob = cat.get("102", 0, "view")
        assert bmp_blob.media_type == "image/png"
        with Image.open(io.BytesIO(bmp_blob.data)) as decoded:
            assert decoded.size == (64, 48)
        with pytest.raises(MediaUnavailable):
            cat.get("103", 0, "view")
    finally:
        cat.close()


def _managed_catalog(raw_jpg, width, height):
    digest = hashlib.sha256(raw_jpg).hexdigest()

    class Writer:
        def __init__(self):
            rec = {
                "version": 1, "source": "pixiv-original", "work_id": "1",
                "author_id": "9", "author_name": "Author", "title": "Work1",
                "tags": ["art"], "created_at": "2026-01-01",
                "saved_at": "2026-10-01T00:00:00+00:00", "illustration_type": 0, "x_restrict": 0,
                "page_count": 1, "files": [{
                    "name": "page-1.jpg", "bytes": len(raw_jpg),
                    "sha256": digest, "format": "jpeg", "width": width, "height": height,
                }],
            }
            self.rows = [("outputs/work-1-" + "1".zfill(32) + "/receipt.json", rec,
                          hashlib.sha256(str(rec).encode()).hexdigest())]

        def read_saved_page(self, relative, page_no, expected_digest):
            return raw_jpg

    writer = Writer()
    return ManagedDownloadCatalog(writer, writer.rows)


def test_managed_view_serves_verified_jpeg_without_png_reencode():
    raw_jpg = _make_jpeg(2000, 1500)
    digest = hashlib.sha256(raw_jpg).hexdigest()
    cat = _managed_catalog(raw_jpg, 2000, 1500)
    try:
        blob = cat.get("1", 0, "view")
        assert blob.media_type == "image/jpeg"
        assert blob.data == raw_jpg
        assert blob.etag == f'"{digest}"'
    finally:
        cat.close()


def test_remote_thumb_close_while_waiting_for_fetch_slot_skips_network_fetch():
    """サムネ通信枠待ちの間に close() されたリクエストは、枠獲得後に通信せず拒否される。"""
    from concurrent.futures import ThreadPoolExecutor

    raw_jpg = _make_jpeg(320, 240)
    four_started = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    started = []

    class Client:
        def get_image_bytes(self, url):
            with lock:
                started.append(url)
                if len(started) == 4:
                    four_started.set()
            assert release.wait(timeout=4.0)
            return raw_jpg

    recs = tuple(
        RemoteBookmark(
            str(930000 + i), "illustration", "show", f"T{i}", "10", "Author", (),
            f"https://i.pximg.net/c/250x250_80_a2/slot_{i}.jpg", "2026-11-01", 1, 0, 0, page_count_known=True,
        )
        for i in range(5)
    )
    cat = RemoteBookmarkImages(Client(), recs)
    try:
        with ThreadPoolExecutor(max_workers=5) as pool:
            try:
                jobs = [pool.submit(cat.get, str(930000 + i), 0, "thumb") for i in range(4)]
                assert four_started.wait(timeout=4.0)
                queued = pool.submit(cat.get, "930004", 0, "thumb")
                deadline = time.monotonic() + 4.0
                while len(cat._flights) != 5 and time.monotonic() < deadline:
                    time.sleep(0.005)
                assert len(cat._flights) == 5
                time.sleep(0.05)
                assert len(started) == 4, "5本目がサムネ通信枠を待たずに通信を開始した"
                cat.close()
            finally:
                release.set()
            for job in jobs:
                with pytest.raises(RuntimeError):
                    job.result(timeout=4.0)
            with pytest.raises(RuntimeError):
                queued.result(timeout=4.0)
            assert len(started) == 4
    finally:
        release.set()
        cat.close()


def test_local_discover_stores_does_not_leak_stale_generation_after_replace_snapshot(tmp_path):
    """_discover_stores() の待ち中に replace_snapshot() された場合、古い探索結果が新世代に残らない。"""
    raw_jpg = _make_jpeg(64, 64)
    folder1 = tmp_path / "AuthorA(10)"
    folder1.mkdir()
    (folder1 / "Old(101)_1.jpg").write_bytes(raw_jpg)

    snap1 = LibrarySnapshot((
        LibraryWork(Artwork("101", "Old", "AuthorA", page_count=1, author_id="10"), "10"),
    ))
    cat = ReadonlyLocalMediaCatalog(tmp_path, snap1)
    entered = threading.Event()
    release = threading.Event()
    orig_discover = cat._discover_stores
    call_count = 0

    def slow_discover():
        nonlocal call_count
        call_count += 1
        result = orig_discover()
        if call_count == 1:
            entered.set()
            assert release.wait(timeout=4.0)
        return result

    cat._discover_stores = slow_discover
    try:
        t = threading.Thread(target=lambda: _swallow(cat.get, "101", 0, "view"))
        t.start()
        assert entered.wait(timeout=4.0)

        folder2 = tmp_path / "AuthorB(20)"
        folder2.mkdir()
        (folder2 / "New(202)_1.jpg").write_bytes(raw_jpg)
        snap2 = LibrarySnapshot((
            LibraryWork(Artwork("202", "New", "AuthorB", page_count=1, author_id="20"), "20"),
        ))
        cat.replace_snapshot(snap2)
        release.set()
        t.join(timeout=4.0)

        assert cat._discovered_stores is None, "古い世代の _discovered_stores が残っている"
        blob = cat.get("202", 0, "view")
        assert blob.media_type == "image/jpeg"
    finally:
        release.set()
        cat.close()


def _swallow(fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except Exception:
        pass


def test_managed_thumb_decode_slot_rechecks_closed_state(monkeypatch):
    """ManagedDownloadCatalog で _DECODE 待ち中に close() されたら Pillow デコードへ進まない。"""
    import pixivvault_nicegui.managed_download_catalog as mdc

    raw_jpg = _make_jpeg(256, 256)
    digest = hashlib.sha256(raw_jpg).hexdigest()

    class Writer:
        def __init__(self):
            rec = {
                "version": 1, "source": "pixiv-original", "work_id": "2",
                "author_id": "9", "author_name": "Author", "title": "Work2",
                "tags": [], "created_at": "2026-01-01",
                "saved_at": "2026-10-01T00:00:00+00:00", "illustration_type": 0, "x_restrict": 0,
                "page_count": 1, "files": [{
                    "name": "page-1.jpg", "bytes": len(raw_jpg),
                    "sha256": digest, "format": "jpeg", "width": 256, "height": 256,
                }],
            }
            self.rows = [("outputs/work-2-" + "2".zfill(32) + "/receipt.json", rec,
                          hashlib.sha256(str(rec).encode()).hexdigest())]

        def read_saved_page(self, relative, page_no, expected_digest):
            return raw_jpg

    writer = Writer()
    cat = ManagedDownloadCatalog(writer, writer.rows)
    gate = threading.BoundedSemaphore(1)
    gate.acquire()
    monkeypatch.setattr(mdc, "_DECODE", gate)

    opened = []
    real_open = mdc.Image.open

    def spy_open(*args, **kwargs):
        opened.append(True)
        return real_open(*args, **kwargs)

    monkeypatch.setattr(mdc.Image, "open", spy_open)

    errors = []
    started_read = threading.Event()
    orig_read = writer.read_saved_page

    def tracked_read(*args, **kwargs):
        started_read.set()
        return orig_read(*args, **kwargs)

    writer.read_saved_page = tracked_read

    def run():
        try:
            cat.get("2", 0, "thumb")
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=run)
    try:
        worker.start()
        assert started_read.wait(timeout=4.0)
        time.sleep(0.05)
        cat.close()
        gate.release()
        worker.join(timeout=4.0)
        assert errors and isinstance(errors[0], MediaUnavailable)
        assert opened == [], "close 済みなのに _DECODE 獲得後に Image.open を実行した"
    finally:
        try:
            gate.release()
        except ValueError:
            pass
        cat.close()
