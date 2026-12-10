"""UC-077: Per-work tolerant managed library listing without weakening strict verification."""
from __future__ import annotations

import io
from types import SimpleNamespace

import pytest
from PIL import Image

from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui.managed_download_catalog import build_managed_library
from pixivvault_nicegui.managed_download_requests import ManagedAuthorIntent
from pixivvault_nicegui.managed_downloads import (
    ManagedDownloadError,
    ManagedPixivDownloads,
    UnreadableManagedWork,
)
from pixivvault_nicegui.services import ApplicationServices


def _png(color: str) -> bytes:
    stream = io.BytesIO()
    Image.new("RGB", (12, 10), color).save(stream, format="PNG")
    return stream.getvalue()


def _seed_managed_works(root, specs: list[tuple[str, str, int]]):
    """Save synthetic multi-page works through the real ManagedPixivDownloads write path."""
    by_id = {
        wid: RemoteBookmark(
            wid, "illustration", "show", f"作品{wid}", author_id, f"作者{author_id}",
            ("test",), "", "2026-10-29T00:00:00Z", pages, 0, 0,
        )
        for wid, author_id, pages in specs
    }
    colors = {"red": _png("red"), "blue": _png("blue"), "green": _png("green")}

    class Client:
        def verify_identity(self):
            self._verified_identity = "999"
            return "999"

        def get_artwork_original_pages(self, work_id):
            count = by_id[work_id].page_count
            return tuple(f"https://i.pximg.net/{work_id}/p{i}.png" for i in range(count))

        def get_artwork_update_revision(self, work_id, author_id):
            rec = by_id[work_id]
            return {
                "author_id": rec.author_id,
                "page_count": rec.page_count,
                "illustration_type": rec.illustration_type,
                "update_date": "2026-10-29T00:00:00Z",
            }

        def get_image_bytes(self, url):
            key = ("red", "blue", "green")[sum(ord(c) for c in url) % 3]
            return colors[key]

    class Context:
        def checkpoint(self):
            pass

        def progress(self, done, total):
            pass

    writer = ManagedPixivDownloads(root, Client(), resolve_record=by_id.__getitem__)
    relatives = {}
    for wid, _, _ in specs:
        relatives[wid] = writer.run(
            SimpleNamespace(kind="pixiv-illust", target_id=wid, job_id=f"{int(wid):032x}"),
            Context(),
            intent=ManagedAuthorIntent(by_id[wid], "follow", "2026-10-29T00:00:00Z", None, "new", None),
        )
    return writer, relatives


def test_all_healthy_works_match_strict_snapshot_and_empty_unreadable(tmp_path):
    writer, _ = _seed_managed_works(tmp_path / "managed", [("400", "10", 2), ("401", "11", 1)])
    try:
        strict = writer.catalog_snapshot()
        tolerant = writer.catalog_snapshot_tolerant()
        assert tolerant == strict
        assert tolerant.unreadable == ()

        snapshot, catalog, artworks = build_managed_library(writer)
        try:
            assert {w.work_id for w in snapshot.works} == {"400", "401"}
            assert {a.work_id for a in artworks} == {"400", "401"}
            assert catalog.unreadable_works == ()
        finally:
            catalog.close()
    finally:
        writer.close()


def test_missing_page_excludes_only_broken_work_and_reports_reason(tmp_path):
    writer, relatives = _seed_managed_works(tmp_path / "managed", [("400", "10", 2), ("401", "11", 1)])
    try:
        missing_page = (writer.root / relatives["400"]).parent / "page-2.png"
        missing_page.unlink()

        # Tolerant listing keeps healthy work 401 and records 400 with reason.
        snapshot, catalog, artworks = build_managed_library(writer)
        try:
            assert [w.work_id for w in snapshot.works] == ["401"]
            assert [a.work_id for a in artworks] == ["401"]
            assert catalog.get("401", 0).data.startswith(b"\x89PNG")
            assert catalog.unreadable_works == (
                UnreadableManagedWork("400", "ページ欠損", relatives["400"]),
            )
        finally:
            catalog.close()

        # Strict verification paths must remain fail-closed.
        with pytest.raises(ManagedDownloadError):
            writer.catalog_snapshot()
        with pytest.raises(ManagedDownloadError):
            writer.saved_receipts()
        with pytest.raises(ManagedDownloadError):
            writer.saved_receipts_with_dates()
        with pytest.raises(ManagedDownloadError):
            writer.verified_saved_receipt("400")
    finally:
        writer.close()


def test_corrupt_page_and_stray_file_report_distinct_reasons(tmp_path):
    writer, relatives = _seed_managed_works(
        tmp_path / "managed", [("400", "10", 1), ("401", "11", 1), ("402", "12", 1)]
    )
    try:
        page400 = (writer.root / relatives["400"]).parent / "page-1.png"
        page400.write_bytes(page400.read_bytes() + b"\x00")
        stray401 = (writer.root / relatives["401"]).parent / "stray.txt"
        stray401.write_bytes(b"unexpected")

        snapshot, catalog, _ = build_managed_library(writer)
        try:
            assert [w.work_id for w in snapshot.works] == ["402"]
            assert catalog.unreadable_works == (
                UnreadableManagedWork("400", "ページ破損", relatives["400"]),
                UnreadableManagedWork("401", "保存フォルダ不整合", relatives["401"]),
            )
        finally:
            catalog.close()
    finally:
        writer.close()


def test_corrupt_index_still_fails_whole_library_build(tmp_path):
    writer, _ = _seed_managed_works(tmp_path / "managed", [("400", "10", 1), ("401", "11", 1)])
    try:
        (writer.root / "active-generations.json").write_bytes(b"{corrupt json")
        with pytest.raises(ManagedDownloadError):
            writer.catalog_snapshot_tolerant()
        with pytest.raises(ManagedDownloadError):
            build_managed_library(writer)
    finally:
        writer.close()


@pytest.mark.asyncio
async def test_services_startup_refresh_and_library_view_report_unreadable_work(tmp_path):
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.library_view import LibraryView
    from test_managed_download_services import FakeSource

    root = tmp_path / "managed"
    writer, relatives = _seed_managed_works(root, [("400", "10", 2), ("401", "11", 1)])
    missing_page = (writer.root / relatives["400"]).parent / "page-2.png"
    original_bytes = missing_page.read_bytes()
    writer.close()

    # Delete one page before startup.
    missing_page.unlink()

    services = ApplicationServices(live_client=FakeSource(), pixiv_download_root=root)
    client = Client(ui.page("/_test_uc077_library_unreadable"))
    try:
        # Startup builds the library with the healthy work and records the broken one.
        assert [w.work_id for w in services.library_snapshot().works] == ["401"]
        assert services.managed_unreadable_works() == (
            UnreadableManagedWork("400", "ページ欠損", relatives["400"]),
        )
        notice = services.managed_unreadable_notice()
        assert "1件" in notice and "400" in notice and "ページ欠損" in notice
        assert any("400" in entry.message and "ページ欠損" in entry.message
                   for entry in services.shared_log.snapshot())

        with client:
            view = LibraryView(services, navigation_view="downloaded")
            try:
                assert not view.load_error
                assert list(view.author_cards.keys()) == ["11"]
                assert "1件" in view.recovery_notice.text
                assert "400" in view.recovery_notice.text
                assert "ページ欠損" in view.recovery_notice.text

                # Restore the missing page and refresh: both works appear and notice clears.
                missing_page.write_bytes(original_bytes)
                await services.refresh_library_snapshot()
                view.reload(preserve=True)

                assert {w.work_id for w in services.library_snapshot().works} == {"400", "401"}
                assert services.managed_unreadable_works() == ()
                assert services.managed_unreadable_notice() == ""
                assert view.recovery_notice.text == ""
                assert set(view.author_cards.keys()) == {"10", "11"}

                # Delete again while running and refresh: 400 excluded, 401 stays, notice returns.
                missing_page.unlink()
                await services.refresh_library_snapshot()
                view.reload(preserve=True)

                assert [w.work_id for w in services.library_snapshot().works] == ["401"]
                assert "1件" in view.recovery_notice.text
                assert "400" in view.recovery_notice.text
                assert "ページ欠損" in view.recovery_notice.text
            finally:
                view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_services_healthy_startup_leaves_notice_and_log_empty(tmp_path):
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.library_view import LibraryView
    from test_managed_download_services import FakeSource

    root = tmp_path / "managed"
    writer, _ = _seed_managed_works(root, [("400", "10", 2), ("401", "11", 1)])
    writer.close()

    services = ApplicationServices(live_client=FakeSource(), pixiv_download_root=root)
    client = Client(ui.page("/_test_uc077_library_healthy"))
    try:
        assert {w.work_id for w in services.library_snapshot().works} == {"400", "401"}
        assert services.managed_unreadable_works() == ()
        assert services.managed_unreadable_notice() == ""
        assert services.shared_log.snapshot() == ()

        with client:
            view = LibraryView(services, navigation_view="downloaded")
            try:
                assert not view.load_error
                assert set(view.author_cards.keys()) == {"10", "11"}
                assert view.recovery_notice.text == ""
            finally:
                view.close()
    finally:
        client.delete()
        services.close()


def test_receipt_does_not_swallow_non_per_work_managed_errors(tmp_path, monkeypatch):
    """R2: _receipt must not silently turn unknown or subclass ManagedDownloadError into per-work defects."""
    from pixivvault_nicegui import managed_downloads as md

    writer, relatives = _seed_managed_works(tmp_path / "managed", [("400", "10", 2), ("401", "11", 1)])
    try:
        # Clear receipt cache so _receipt executes full verification.
        writer._receipt_cache.clear()

        # 1. Unknown ManagedDownloadError (not in per-work whitelist) must propagate, not be hidden.
        real_read = md._read_bounded

        def raise_unknown(path, limit):
            if "work-400-" in str(path):
                raise ManagedDownloadError("unexpected store failure")
            return real_read(path, limit)

        monkeypatch.setattr(md, "_read_bounded", raise_unknown)
        with pytest.raises(ManagedDownloadError, match="unexpected store failure"):
            writer.catalog_snapshot_tolerant()
        with pytest.raises(ManagedDownloadError, match="unexpected store failure"):
            writer.saved_receipts_with_dates_tolerant()

        # 2. ManagedDownloadError subclass (ManagedPageQuarantined) must propagate untouched.
        def raise_quarantined(path, limit):
            if "work-400-" in str(path):
                raise md.ManagedPageQuarantined("managed page is quarantined")
            return real_read(path, limit)

        monkeypatch.setattr(md, "_read_bounded", raise_quarantined)
        with pytest.raises(md.ManagedPageQuarantined):
            writer.catalog_snapshot_tolerant()

        # 3. _read_bounded raising 'managed file rejected' classifies accurately as 保存ファイル不整合.
        def raise_file_rejected(path, limit):
            if "work-400-" in str(path) and path.name == "receipt.json":
                raise ManagedDownloadError("managed file rejected")
            return real_read(path, limit)

        monkeypatch.setattr(md, "_read_bounded", raise_file_rejected)
        snap = writer.catalog_snapshot_tolerant()
        assert [r[1]["work_id"] for r in snap.receipts] == ["401"]
        assert snap.unreadable == (
            UnreadableManagedWork("400", "保存ファイル不整合", relatives["400"]),
        )
    finally:
        writer.close()


@pytest.mark.asyncio
async def test_single_missing_page_tolerant_across_all_readonly_paths(tmp_path):
    """R3: With one work missing a page, (a) library, (b) capacity, (c) metadata candidates/status,
    (d) scheduler saved reconciliation, (e) browsing history/discovery saved check & extension counts
    all succeed for healthy works and aggregate the broken work reason in managed_unreadable_works.
    """
    from threading import Event
    from pixivvault_nicegui.extension_application import ExtensionApplication
    from pixivvault_nicegui.managed_capacity import measure_managed_capacities
    from pixivvault_nicegui.managed_scheduler import submit_author_batch

    root = tmp_path / "managed"
    writer, relatives = _seed_managed_works(root, [("400", "10", 2), ("401", "11", 1)])
    missing_page = (writer.root / relatives["400"]).parent / "page-2.png"
    writer.close()
    missing_page.unlink()

    class SchedulerClient:
        _verified_identity = "999"

        def close(self):
            pass

        def verify_identity(self):
            return "999"

        def require_identity(self):
            return "999"

        def get_author_artworks_complete(self, author_id):
            if author_id == "10":
                return (
                    {
                        "id": "400", "user_id": "10", "type": 0, "title": "作品400",
                        "page_count": 2, "update_date": "2026-10-29T00:00:00Z",
                    },
                )
            if author_id == "11":
                return (
                    {
                        "id": "401", "user_id": "11", "type": 0, "title": "作品401",
                        "page_count": 1, "update_date": "2026-10-29T00:00:00Z",
                    },
                    {
                        "id": "402", "user_id": "11", "type": 0, "title": "新作402",
                        "page_count": 1, "update_date": "2026-10-30T00:00:00Z",
                    },
                )
            return ()

        def get_author_artworks(self, author_id):
            return self.get_author_artworks_complete(author_id)

        def get_artwork_download_record(self, work_id):
            return RemoteBookmark(
                work_id, "illustration", "show", f"作品{work_id}", "11", "作者11",
                ("test",), "", "2026-10-30T00:00:00Z", 1, 0, 0,
            )

        def get_artwork_original_pages(self, work_id):
            return (f"https://i.pximg.net/{work_id}/p0.png",)

        def get_artwork_update_revision(self, work_id, author_id):
            return {
                "author_id": author_id, "page_count": 1, "illustration_type": 0,
                "update_date": "2026-10-30T00:00:00Z",
            }

        def get_image_bytes(self, url):
            return _png("blue")

    expected_unreadable = (
        UnreadableManagedWork("400", "ページ欠損", relatives["400"]),
    )

    services = ApplicationServices(
        live_client=SchedulerClient(),
        pixiv_download_root=root,
        discovery_root=tmp_path / "discovery",
    )
    try:
        # (a) Library construction
        assert [w.work_id for w in services.library_snapshot().works] == ["401"]
        assert services.managed_unreadable_works() == expected_unreadable

        # Clear aggregated state to prove each downstream path re-populates managed_unreadable_works.
        services._managed_unreadable_works = ()

        # (b) Capacity measurement
        values, failed, _active = measure_managed_capacities(services.managed_downloads, ("10", "11"))
        assert "11" in values and values["11"] > 0
        assert failed == ()
        assert services.managed_unreadable_works() == expected_unreadable

        # (c) Metadata backfill candidate selection & status counting
        services._managed_unreadable_works = ()
        ledger = services._provision_metadata_for_run()
        candidates = services._metadata_candidates(ledger, 10)
        assert [c.work_id for c in candidates] == ["401"]
        assert services.managed_unreadable_works() == expected_unreadable

        services._managed_unreadable_works = ()
        services._metadata_total_cache = None
        status = services.managed_metadata_status()
        assert status.total == 1
        assert services.managed_unreadable_works() == expected_unreadable

        # (e) Browsing history / discovery saved check, saved_author_counts, author snapshot, extension
        services._managed_unreadable_works = ()
        saved_ids = services.saved_discovery_ids()
        assert "401" in saved_ids and "400" not in saved_ids
        assert services.managed_unreadable_works() == expected_unreadable

        # Also check browsing/discovery review snapshot saved判定 via DiscoveryLearningService.
        if services.discovery is not None:
            services._managed_unreadable_works = ()
            assert "401" in services.discovery.saved_ids()
            assert "400" not in services.discovery.saved_ids()
            assert services.managed_unreadable_works() == expected_unreadable

        services._managed_unreadable_works = ()
        counts = services.saved_author_counts()
        assert counts.get("11") == 1 and "10" not in counts
        assert services.managed_unreadable_works() == expected_unreadable

        services._managed_unreadable_works = ()
        author_saved = await services.snapshot_author_saved_works()
        assert author_saved["401"][3] is True
        assert author_saved["400"][2:] == (relatives["400"], False)
        assert services.managed_unreadable_works() == expected_unreadable

        services._managed_unreadable_works = ()
        original_index, original_model = services.similarity_index, services._egara_model_path
        services.similarity_index, services._egara_model_path = object(), tmp_path
        try:
            sim_pages = services._similarity_pages()
            assert sim_pages == (("401", 1),)
            assert services.managed_unreadable_works() == expected_unreadable
        finally:
            services.similarity_index, services._egara_model_path = original_index, original_model

        ext = ExtensionApplication(services, tmp_path / "ext_jobs.sqlite3")
        try:
            services._managed_unreadable_works = ()
            assert ext.work_status("401") == {"downloaded": True}
            assert ext.work_status("400") == {"downloaded": False}
            assert ext.author_status("11") == {"downloaded": 1, "total": 1}
            assert ext.author_status("10") == {"downloaded": 0, "total": 0}
            assert services.managed_unreadable_works() == expected_unreadable
        finally:
            ext.close()
        # (d) Scheduler saved reconciliation (submit_author_batch)
        services._managed_unreadable_works = ()
        services.author_media = None
        result = submit_author_batch(services, ("10", "11"), cancellation=Event())
        assert result["authors"] == 2
        assert result["accepted"] == 1  # only healthy new work 402
        assert services.managed_unreadable_works() == expected_unreadable

    finally:
        services.close()


def test_corrupt_index_still_fails_all_tolerant_read_paths(tmp_path):
    """R3: Store-level corruption (index) must still fail closed on every tolerant read path."""
    from threading import Event
    from pixivvault_nicegui.extension_application import ExtensionApplication
    from pixivvault_nicegui.managed_capacity import measure_managed_capacities
    from pixivvault_nicegui.managed_scheduler import submit_author_batch
    from test_managed_download_services import FakeSource

    root = tmp_path / "managed"
    writer, _ = _seed_managed_works(root, [("400", "10", 1), ("401", "11", 1)])
    writer.close()

    services = ApplicationServices(live_client=FakeSource(), pixiv_download_root=root)
    ledger = services._provision_metadata_for_run()
    ext = ExtensionApplication(services, tmp_path / "ext_jobs.sqlite3")
    try:
        # Corrupt the index after startup.
        (root / "active-generations.json").write_bytes(b"{corrupt json")

        # (a) Library construction
        with pytest.raises(ManagedDownloadError):
            build_managed_library(services.managed_downloads)
        # (b) Capacity measurement
        with pytest.raises(ManagedDownloadError):
            measure_managed_capacities(services.managed_downloads, ("10", "11"))
        # (c) Metadata backfill candidate selection
        with pytest.raises(ManagedDownloadError):
            services._metadata_candidates(ledger, 10)
        services._metadata_total_cache = None
        with pytest.raises(ManagedDownloadError):
            services.managed_metadata_status()
        # (d) Scheduler saved reconciliation
        services.author_media = None
        with pytest.raises(ManagedDownloadError):
            submit_author_batch(services, ("11",), cancellation=Event())
        # (e) Browsing history / discovery saved check & counts & extension
        with pytest.raises(ManagedDownloadError):
            services.saved_discovery_ids()
        with pytest.raises(ManagedDownloadError):
            services.saved_author_counts()
        with pytest.raises(ManagedDownloadError):
            ext.author_status("11")
    finally:
        ext.close()
        services.close()


def test_verify_pages_false_scan_preserves_existing_page_corruption_reason(tmp_path):
    """A verify_pages=False read must not erase a 'ページ破損' reason detected by verify_pages=True."""
    from test_managed_download_services import FakeSource

    root = tmp_path / "managed"
    writer, relatives = _seed_managed_works(root, [("400", "10", 1), ("401", "11", 1)])
    page400 = (writer.root / relatives["400"]).parent / "page-1.png"
    page400.write_bytes(page400.read_bytes() + b"\x00")
    writer.close()

    services = ApplicationServices(live_client=FakeSource(), pixiv_download_root=root)
    try:
        expected = (UnreadableManagedWork("400", "ページ破損", relatives["400"]),)
        assert services.managed_unreadable_works() == expected

        # Running a verify_pages=False count/status must not clear 'ページ破損'.
        services._metadata_total_cache = None
        services.managed_metadata_status()
        assert services.managed_unreadable_works() == expected
        services.saved_author_counts()
        assert services.managed_unreadable_works() == expected
    finally:
        services.close()


@pytest.mark.parametrize("failure_kind", ["store-io", "store-validation", "legacy-uncertain"])
def test_relocation_store_failure_reaches_tolerant_preview_and_repair(tmp_path, monkeypatch, failure_kind):
    from pixivvault_nicegui import managed_downloads as md
    from test_managed_downloads import Context, Job, create

    writer, reader = create(tmp_path)
    try:
        relative = writer.run(Job(), Context())
        (writer.root / relative).with_name("page-2.png").unlink()
        error = {
            "store-io": OSError("synthetic relocation failure"),
            "store-validation": ManagedDownloadError("managed file rejected"),
            "legacy-uncertain": md.LegacyV5Uncertain(),
        }[failure_kind]

        def fail(*, recover=True):
            raise error

        monkeypatch.setattr(writer._generations, "relocation_proofs", fail)
        downloads = reader.count
        for read in (writer.catalog_snapshot_tolerant, writer.saved_receipts_with_dates_for_diff,
                     lambda: writer.run(Job(), Context())):
            with pytest.raises(ManagedDownloadError) as exc:
                read()
            if failure_kind == "legacy-uncertain":
                assert exc.value is error
            else:
                assert exc.value.store_level is True
        assert reader.count == downloads
        assert writer._generations.current("123")["relative_receipt"] == relative
    finally:
        writer.close()
