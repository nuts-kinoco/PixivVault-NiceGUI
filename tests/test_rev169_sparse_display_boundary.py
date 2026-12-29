"""Metadata-only regression for rev169: legacy sparse display versus managed receipts."""
from __future__ import annotations

import ast
from pathlib import Path
import subprocess
from types import SimpleNamespace

from pixivvault_nicegui.author_zip_catalog import Store, _pages, _rows
from pixivvault_nicegui.managed_downloads import ManagedPixivDownloads


def test_legacy_sparse_page_selection_matches_physical_number():
    source = Path("S:/Projects/PixivVault/tools/scan_style_embeddings.py")
    if not source.is_file():
        import pytest
        pytest.skip("local original Flet source not present")
    original = subprocess.check_output(
        ["git", "-C", str(source.parents[1]), "show",
         "3ac3aa0d47a64785251593bcb09bb2d5f6df374b:tools/scan_style_embeddings.py"],
        encoding="utf-8-sig",
    )
    fn = next(node for node in ast.parse(original).body
              if isinstance(node, ast.FunctionDef) and node.name == "pick_all_pages")
    ns = {"_IMAGE_EXT": {".png", "png"}}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(source), "exec"), ns)
    rows = [("store", "work(123)_3.png", 3, ".png"), ("store", "work(123)_1.png", 1, ".png")]
    assert [item[2] for item in ns["pick_all_pages"](rows)] == [1, 3]


def test_noncontiguous_archive_pages_are_not_a_complete_managed_receipt():
    store = Store("author(456).zip", (1,), "author", "2026-12-29T00:00:00+00:00")
    partial = _pages([("work(123)_1.png", 1, (1,)), ("work(123)_3.png", 1, (3,))], store, ())
    assert list(partial["123"]) == [1, 3]
    assert _rows("456", partial) == {}
    full = _pages([("work(123)_1.png", 1, (1,)), ("work(123)_2.png", 1, (2,))], store, ())
    assert _rows("456", full)["123"][0][1]["page_count"] == 2


def test_external_listing_table_is_also_a_scheduler_receipt_source():
    marker = {"page_count": 2}
    held = SimpleNamespace(
        closed=False,
        _generations=SimpleNamespace(current=lambda wid: None),
        author_storage=SimpleNamespace(external={}),
        _receipt=lambda relative, verify_pages: (marker, "digest"),
    )
    read = ManagedPixivDownloads.verified_saved_receipt
    assert read(held, "123", verify_pages=False) is None
    held.author_storage.external["123"] = ("relative", marker, "digest")
    assert read(held, "123", verify_pages=False) == ("relative", marker, "digest", None, None)


def test_viewer_fence_interprets_number_as_original_zero_based_page():
    import pytest
    from pixivvault_nicegui.managed_downloads import _external_page, ManagedPageQuarantined

    digest = "a" * 64
    rel = f"author-zip/work-123-{digest[:32]}/receipt.json"
    receipt = {"work_id": "123", "author_id": "456", "page_count": 3}
    binding = SimpleNamespace(proofs={})
    owner = SimpleNamespace(
        closed=False,
        author_storage=SimpleNamespace(
            external={"123": (rel, receipt, digest)},
            author_held=lambda aid: False,
            external_bindings={("456", digest): binding},
        ),
        _generations=SimpleNamespace(
            state_snapshot=lambda recover: {"entries": {}, "operations": {}, "exclusions": {}},
        ),
        legacy_quarantine=SimpleNamespace(excluded_pages=lambda wid, recover: {2}),
    )

    # Real page 3 must remain excluded. Compacting the holes into index 1
    # would let this fence consider the excluded page visible.
    with pytest.raises(ManagedPageQuarantined):
        _external_page(owner, rel, digest, 2)
    assert _external_page(owner, rel, digest, 1) == (receipt, binding)
