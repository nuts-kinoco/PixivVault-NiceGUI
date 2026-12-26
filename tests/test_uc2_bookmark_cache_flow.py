"""Account-bound scalar metadata through the bookmark cache and normal save/filter entry points.

No images, authentication, transport or application server. The only media calls use a
scalar sentinel; no page payload is created, stored, or decoded.
"""
import asyncio
import hashlib
import json
from types import SimpleNamespace as NS

import pytest

STAMP = "2026-12-24T00:00:00+00:00"


def rows():
    from pixivvault_nicegui.bookmark_remote_adapter import parse_bookmark

    return tuple(
        parse_bookmark(
            dict(id=str(101 + i), user_id="21", title="", user_name="", tags=[],
                 thumb_url="https://i.pximg.net/scalar", type=0, page_count=1,
                 create_date="2026-12-24", x_restrict=0, ai_type=flag),
            kind="illustration", visibility="show",
        ) for i, flag in enumerate((2, 1, 0, None))
    )


def write_cache(root):
    from pixivvault_nicegui.bookmark_cache_store import BookmarkCacheStore

    store = BookmarkCacheStore(root)
    try:
        records = rows()
        assert store.write("11", STAMP, records, expected_revision=0)
        assert store.write_displayed("11", STAMP, enumerate(records), current=lambda: True)
    finally:
        store.close()


def test_scalar_copy_and_metadata_serializers_have_distinct_contracts():
    from copy import copy, deepcopy
    from dataclasses import replace
    from pixivvault_nicegui.managed_download_requests import _spec

    record = rows()[0]
    assert replace(record, viewed=True).ai_type == 2
    assert "ai_type" not in _spec(record)  # unchanged durable v1 request
    from dataclasses import asdict
    assert copy(record).ai_type == 2
    assert asdict(record)["ai_type"] == 2
    assert deepcopy(record).ai_type == 2


def test_full_and_displayed_cache_restore_known_unknown_and_old_optional_key(tmp_path):
    from pixivvault_nicegui.bookmark_cache_store import BookmarkCacheStore, _decode_row, _record_to_dict

    write_cache(tmp_path)
    store = BookmarkCacheStore(tmp_path)
    try:
        assert [x.ai_type for x in store.read("11")[0]] == [2, 1, 0, None]
        assert [x.ai_type for _, x in store.read_displayed("11")[0]] == [2, 1, 0, None]
        assert store.read("12") is None and store.read_displayed("12") is None
        row = _record_to_dict(rows()[0])
        row.pop("ai_type", None)
        assert _decode_row(row).ai_type is None
        for invalid in (False, "2", 3, [], {}):
            assert _decode_row(dict(row, ai_type=invalid)).ai_type is None
    finally:
        store.close()


def save_restored_cache(cache, parent, monkeypatch):
    from pixivvault_nicegui import managed_downloads as md, services as smod
    from pixivvault_nicegui.bookmark_cache_store import BookmarkCacheStore
    from pixivvault_nicegui.managed_download_requests import ManagedDownloadRequests
    from pixivvault_nicegui.native_profile import STORAGE_FOLDER, STORAGE_IDENTITY, STORAGE_MARKER, ROOT_NAMES
    from pixivvault_nicegui.library_filters import LibraryFilters
    from pixivvault_nicegui.managed_download_catalog import build_managed_library, _receipt
    from pixivvault_nicegui.ui.managed_download_view import ManagedDownloadView

    # Already-verified scalar identity double: no secrets, identity lookups,
    # remote bookmark refresh, detail re-fetch, or external connection.
    reader = NS(_verified_identity="11")
    monkeypatch.setattr(smod, "generate_demo_artworks", lambda count: ())
    svc = smod.ApplicationServices(0)
    storage = parent / STORAGE_FOLDER
    storage.mkdir(parents=True)
    (storage / STORAGE_MARKER).write_bytes(STORAGE_IDENTITY)
    svc.live_client = reader
    svc._bookmark_cache_store = BookmarkCacheStore(cache)
    svc.bookmark_auto_refresh_enabled = lambda: True
    svc._publish_images = lambda *a, **kw: None  # no image provider or server
    media_calls = []
    def page_ids(wid):
        media_calls.append(wid)
        return ["page-id"]
    writer = md.ManagedPixivDownloads(storage / ROOT_NAMES["pixiv_download_root"],
                                      NS(verify_identity=lambda: None, get_artwork_original_pages=page_ids),
                                      resolve_record=svc._resolve_managed_record)
    svc.managed_downloads = writer
    svc._managed_requests = ManagedDownloadRequests(writer.root)
    accepted = []
    def submit(kind, target, *, title, operation_id):
        job = NS(kind=kind, target_id=target, job_id=operation_id, state="queued")
        accepted.append(job)
        return job
    svc.static_jobs = NS(snapshot=lambda: tuple(accepted), enqueue=submit,
                         operation_ids=lambda job_id: (job_id,))
    # sha256 must consume bytes. This is a one-byte inert unit, not a file
    # or any encoded image. No media decoder or encoder is involved.
    unit = b"!"
    monkeypatch.setattr(md, "read_saved_image", lambda *a: unit)
    monkeypatch.setattr(md, "_image", lambda b: ("png", "png", 1, 1) if b is unit else pytest.fail())
    # The production CAS validates every published source. Model its existing
    # author-storage binding as a memory scalar; preserve the actual CAS and receipt.
    from pixivvault_nicegui import managed_generations as generations
    monkeypatch.setattr(generations, "_image", md._image)
    monkeypatch.setattr(writer._generations, "author_storage",
                        NS(binding=lambda author, digest: ("scalar", ("unit",)),
                           read=lambda binding, page, entry: unit), raising=False)
    write, read = md._write, md._read_bounded
    monkeypatch.setattr(md, "_write", lambda path, data: None if path.name == "page-1.png" else write(path, data))
    monkeypatch.setattr(md, "_read_bounded", lambda path, *a, **kw:
                        unit if path.name == "page-1.png" else read(path, *a, **kw))
    def proof(relative):
        raw = (writer.root / relative).read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        return _receipt(relative, json.loads(raw), digest), digest
    monkeypatch.setattr(writer, "_receipt", proof)
    def unexpected_save_failure(stage, error):
        raise AssertionError(("scalar fixture publication", stage)) from error
    monkeypatch.setattr(md, "_warn_save_failure", unexpected_save_failure)
    context = NS(checkpoint=lambda: None, progress=lambda *a: None)
    catalog = None
    try:
        assert asyncio.run(svc.restore_bookmark_cache(verified_only=True))
        view = NS(services=svc, _owner=None, _direct_records={}, _author_records={})
        assert ManagedDownloadView._load_cached(view)
        assert tuple(view.records) == ("101", "102", "103", "104")
        receipt_rows = []
        for wid, record in view.records.items():
            operation = "scalar-" + wid
            job = ManagedDownloadView._enqueue_owned(view, record, operation)
            svc._managed_job_records[job.job_id] = svc._managed_requests.load(operation)
            relative = svc._run_managed_job(job, context)
            job.state = "done"
            rec, digest = proof(relative)
            assert writer._generations.current(wid)["sha256"] == digest
            assert "ai_type" not in rec
            receipt_rows.append((relative, rec, digest))
        assert len(accepted) == 4 and media_calls == list(view.records)
        assert not any(p.suffix.lower() in (".png", ".jpg", ".webp") for p in writer.root.rglob("*"))
        snapshot = NS(receipts=tuple(receipt_rows), source_pages={w:(0,) for w in view.records}, unreadable=())
        lib, catalog, _ = build_managed_library(writer, snapshot=snapshot)
        works = tuple(lib.work_for_id(w).artwork for w in view.records)
        def matched(filters):
            return [a.work_id for a in works if filters.matches_artwork(a)]
        observed = [a.ai_type for a in works]
        assert matched(LibraryFilters()) == list(view.records)
        assert matched(LibraryFilters(date_from="2027-01-01")) == []
        assert matched(LibraryFilters(exclude_ai=True)) == ["102", "103", "104"], observed
        assert observed == [2, 1, 0, None]
        return observed
    finally:
        if catalog is not None:
            catalog.close()
        svc._bookmark_cache_store.close()
        svc._bookmark_cache_store = None
        svc.managed_downloads = svc.static_jobs = svc.live_client = None
        writer.close()
        svc.close()


def test_queued_save_after_cache_reopen_excludes_only_known_ai(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    write_cache(cache)
    assert save_restored_cache(cache, tmp_path / "native", monkeypatch) == [2, 1, 0, None]

def test_displayed_cache_can_be_replayed_and_appended_by_1588c53e(tmp_path):
    import subprocess
    from pixivvault_nicegui.bookmark_cache_store import BookmarkCacheStore

    source = subprocess.check_output(["git", "show", "1588c53e:src/pixivvault_nicegui/bookmark_cache_store.py"], text=True, encoding="utf-8")
    namespace = {"__name__": "pixivvault_nicegui._legacy_bookmark_cache", "__package__": "pixivvault_nicegui"}
    exec(compile(source, "1588c53e:bookmark_cache_store.py", "exec"), namespace)
    current = BookmarkCacheStore(tmp_path)
    try:
        assert current.write_displayed("11", STAMP, [(0, rows()[0])], current=lambda: True)
    finally:
        current.close()
    old = namespace["BookmarkCacheStore"](tmp_path)
    try:
        assert old.write_displayed("11", STAMP, [(0, rows()[0]), (1, rows()[1])], current=lambda: True)
        assert len(old.read_displayed("11")[0]) == 2
    finally:
        old.close()
    current = BookmarkCacheStore(tmp_path)
    try:
        assert [record.ai_type for _, record in current.read_displayed("11")[0]] == [2, None]
    finally:
        current.close()
