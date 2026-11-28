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


def test_managed_view_serves_verified_jpeg_without_png_reencode():
    raw_jpg = _make_jpeg(2000, 1500)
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
                    "sha256": digest, "format": "jpeg", "width": 2000, "height": 1500,
                }],
            }
            self.rows = [("outputs/work-1-" + "1".zfill(32) + "/receipt.json", rec,
                          hashlib.sha256(str(rec).encode()).hexdigest())]

        def read_saved_page(self, relative, page_no, expected_digest):
            return raw_jpg

    writer = Writer()
    cat = ManagedDownloadCatalog(writer, writer.rows)
    try:
        blob = cat.get("1", 0, "view")
        assert blob.media_type == "image/jpeg"
        assert blob.data == raw_jpg
        assert blob.etag == f'"{digest}"'
    finally:
        cat.close()
