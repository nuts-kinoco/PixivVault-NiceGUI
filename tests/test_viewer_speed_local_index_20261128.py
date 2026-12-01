"""1. サムネール→画像表示の速度: ReadonlyLocalMediaCatalog の作者単位オンデマンドインデックス。"""
from __future__ import annotations

import io
from zipfile import ZipFile

from PIL import Image

from pixivvault_nicegui.library_models import LibrarySnapshot, LibraryWork
from pixivvault_nicegui.local_media_adapter import ReadonlyLocalMediaCatalog
from pixivvault_nicegui.models import Artwork


def _jpg(color=(30, 100, 180)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def test_local_media_get_indexes_only_requested_author_until_full_index(tmp_path):
    raw = _jpg()
    works = []
    for a in range(1, 21):
        aid = str(1000 + a)
        wid = str(100000 + a)
        works.append(LibraryWork(Artwork(wid, f"Work{wid}", f"Author{a}", page_count=1, author_id=aid), aid))
        if a <= 10:
            d = tmp_path / f"Author{a}({aid})"
            d.mkdir()
            (d / f"Work{wid}({wid})_1.jpg").write_bytes(raw)
        else:
            with ZipFile(tmp_path / f"Author{a}({aid}).zip", "w") as zf:
                zf.writestr(f"Work{wid}({wid})_1.jpg", raw)
    snap = LibrarySnapshot(tuple(works))
    cat = ReadonlyLocalMediaCatalog(tmp_path, snap)
    try:
        blob = cat.get("100001", 0, "view")
        assert blob.data == raw
        # 要求した作者(1001)のみがインデックスされ、他の作者(1002..1020)のZIP/フォルダは走査していない
        assert ("100001", 0) in cat._locations
        assert ("100002", 0) not in cat._locations
        assert ("100015", 0) not in cat._locations
        assert not cat._indexed

        # 別作者(ZIP)を要求したらその作者だけ追加インデックスされる
        blob_zip = cat.get("100015", 0, "view")
        assert blob_zip.data == raw
        assert ("100015", 0) in cat._locations
        assert ("100016", 0) not in cat._locations

        # 引数なしの _ensure_index() は互換のため全作者をインデックスする
        cat._ensure_index()
        assert cat._indexed
        assert ("100002", 0) in cat._locations
        assert ("100020", 0) in cat._locations
    finally:
        cat.close()


def test_storage_discovery_skips_stat_for_unrelated_root_names(tmp_path, monkeypatch):
    from pixivvault_nicegui import local_media_adapter as media

    folder = tmp_path / 'Author(1001)'
    folder.mkdir()
    (tmp_path / 'unrelated.txt').write_bytes(b'data')
    (folder / 'Work(100001)_1.jpg').write_bytes(_jpg())
    catalog = ReadonlyLocalMediaCatalog(tmp_path, LibrarySnapshot((
        LibraryWork(Artwork('100001', 'Work', 'Author', page_count=1, author_id='1001'), '1001'),)))
    scandir = media.os.scandir
    called = []

    class Entry:
        def __init__(self, entry):
            self.name, self.path, self._entry = entry.name, entry.path, entry

        def is_dir(self, **kwargs):
            return self._entry.is_dir(**kwargs)

        def stat(self, **kwargs):
            called.append(self.name)
            return self._entry.stat(**kwargs)

    from contextlib import contextmanager

    @contextmanager
    def observed(path):
        with scandir(path) as source:
            yield (Entry(entry) for entry in source)

    monkeypatch.setattr(media.os, 'scandir', observed)
    try:
        assert catalog.get('100001', 0, 'view').data == _jpg()
        assert 'unrelated.txt' not in called
        assert 'Author(1001)' in called
    finally:
        catalog.close()
