"""Startup dialog and library page-card acceptance without server or media."""
import json
import sys
from types import SimpleNamespace as NS

import pytest

from pixivvault_nicegui import bootstrap, crash_entry, native_startup
from pixivvault_nicegui.library_models import LibraryWork, PageRef
from pixivvault_nicegui.models import Artwork
from pixivvault_nicegui.ui.library_view import LibraryView
from pixivvault_nicegui.viewer_page_catalog import ViewerPageCatalog, ViewerPagePin


@pytest.mark.skipif(sys.platform != "win32", reason="Windows packaged entry")
@pytest.mark.parametrize("entry", ["explicit", "launch-json", "default"])
def test_packaged_unowned_profile_shows_actionable_notice_before_exit(tmp_path, monkeypatch, entry):
    from ctypes import windll
    import multiprocessing
    from pixivvault_nicegui import crash_evidence
    from test_first_local_start_20261114 import workspace
    from pixivvault_nicegui.test_owner_runtime import isolated_test_workspace

    fake_local = tmp_path / "local"
    fake_local.mkdir()
    profile = fake_local / "PixivVault-NiceGUI-Profile"
    profile.mkdir()
    existing = profile / "leave-unchanged.txt"
    existing.write_text("owner file", encoding="utf-8")
    notice = []
    args = ["PixivVault.exe"]
    if entry == "explicit":
        args += ["--native", "--profile-root", str(profile)]
    elif entry == "launch-json":
        (tmp_path / "PixivVault.launch.json").write_text(
            json.dumps({"profile_root": str(profile)}), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.setattr(native_startup, "_application_folder", lambda: tmp_path)
    monkeypatch.delenv("PIXIVVAULT_PROFILE_ROOT", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(fake_local))
    monkeypatch.setattr(windll.user32, "MessageBoxW", lambda *args: notice.append(args))
    monkeypatch.setattr(multiprocessing, "freeze_support", lambda: None)
    monkeypatch.setattr(crash_evidence, "install", lambda: None)
    monkeypatch.setattr(bootstrap, "register_pages", lambda **kw: pytest.fail("started app"))
    with isolated_test_workspace(workspace(tmp_path)), monkeypatch.context() as frozen:
        frozen.setattr(sys, "frozen", True, raising=False)
        assert crash_entry.main() == 2

    assert len(notice) == 1
    _, message, title, _ = notice[0]
    assert "起動設定" in title
    assert all(word in message for word in ("フォルダー", "専用", "権限"))
    assert str(profile) not in message
    assert list(profile.iterdir()) == [existing] and existing.read_text() == "owner file"


def test_unowned_profile_keeps_parse_args_diagnostic(tmp_path, capsys):
    profile = tmp_path / "unowned"
    profile.mkdir()
    with pytest.raises(SystemExit) as error:
        bootstrap.parse_args(["--native", "--check", "--profile-root", str(profile)])
    assert error.value.code == 2
    assert "起動設定" in capsys.readouterr().err
    assert not list(profile.iterdir())


def _view():
    view = LibraryView.__new__(LibraryView)
    view.services = NS(desktop=None)
    view.similarity = None
    view._image_provider = NS(
        url=lambda wid, page, variant: f"/media/{wid}/{page}/{variant}.png",
        can_open=lambda _wid: True,
    )
    return view


def _sparse_catalog(pages, total):
    owner = NS()
    row = {
        "record": dict(author_id="8", page_count=total, title="", author_name="",
                       created_at="", tags=[], illustration_type=1, x_restrict=0),
        "file": dict(bytes=1, width=1, height=1),
        "saved_at": "2026-12-26T00:00:00+09:00",
    }
    entries = tuple((ViewerPagePin(owner, "123", "8", page, total, "a" * 64), row)
                    for page in pages)
    return ViewerPageCatalog({"123": entries})


@pytest.mark.parametrize(("pages", "labels"), [((4,), ("p.5",)), ((1, 4), ("p.2", "p.5")),
                                              ((0,), ("p.1",))])
def test_sparse_saved_cards_show_source_pages_and_keep_route_indices(pages, labels):
    catalog = _sparse_catalog(pages, 7)
    view = _view()
    work = catalog.works["123"]
    assert work.page_count == len(pages)
    for index, label in enumerate(labels):
        card = view._make_page_card(PageRef(work, index))
        assert card["page_no"] == index and card["work_id"] == f"123/{index}"
        assert card["src"] == f"/media/123/{index}/thumb.png"
        assert card["info"].startswith(f"{label} ／ 部分保存 ／ ")
        assert card["partial_saved"]


def test_regular_work_card_keeps_legacy_page_number_and_status():
    work = LibraryWork(Artwork("123", "", "", author_id="8", page_count=3), "8")
    card = _view()._make_page_card(PageRef(work, 1))
    assert card["info"] == "p.2 ／ 保存日 不明"
    assert card["downloaded"] and not card.get("partial_saved")
