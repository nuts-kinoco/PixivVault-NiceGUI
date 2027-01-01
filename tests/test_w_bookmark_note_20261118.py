from types import SimpleNamespace

import pytest

from pixivvault_nicegui.batch_engine import ServicesPort
from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui.services import ApplicationServices
from test_w_dl_screen_20261118 import finish, make


@pytest.mark.asyncio
@pytest.mark.parametrize("native", (False, True))
@pytest.mark.parametrize("target", ("both", "illust", "novel"))
async def test_bookmark_note_matches_candidates_after_type_change(tmp_path, native, target):
    services, client, view = make(tmp_path)
    try:
        services.managed_downloads = SimpleNamespace(verified_saved_receipt=lambda *_a, **_k: None)
        services.author_media = SimpleNamespace(_proof=lambda *_: None) if native else None
        view.set_mode("bookmark")
        while view.target_type != target:
            view.cycle_type()
        # Same cached-input route selection and list classifier as the run, without starting it.
        kinds = ApplicationServices._bookmark_routes(("show",), target)["kinds"]
        records = tuple(RemoteBookmark(str(i), k, "show", "stub", "10", "stub", (), "", "",
                                       1, t, 0) for i, (k, t) in enumerate(
            (("illustration", 0), ("illustration", 1), ("illustration", 2), ("novel", None)), 1) if k in kinds)
        rows = ServicesPort(services).list_bookmarks("show", records)
        names = {"1": "イラスト", "2": "漫画", "3": "うごイラ", "4": "小説"}
        expected = "・".join(names[row.work_id] for row in rows) or "なし"
        label = next(n for n in client.elements.values() if n.props.get("data-testid") == "unified-bm-scope")
        assert label.text == "対象：" + expected
    finally:
        finish(services, client)


@pytest.mark.asyncio
@pytest.mark.parametrize(('target', 'expected'), (
    ('both', '対象：イラスト・漫画・うごイラ（小説の保存は保留）'),
    ('novel', '対象：なし（小説の保存は保留）'),
    ('illust', '対象：イラスト・漫画・うごイラ'),
))
async def test_bookmark_note_marks_unavailable_novel_writer(tmp_path, target, expected):
    services, client, view = make(tmp_path)
    try:
        services.managed_downloads = SimpleNamespace(author_storage=object())
        services._novel_writer_unavailable = True
        view.set_mode("bookmark")
        while view.target_type != target:
            view.cycle_type()
        label = next(n for n in client.elements.values() if n.props.get("data-testid") == "unified-bm-scope")
        assert label.text == expected
    finally:
        finish(services, client)
