"""D2 parity regression: remaining buttons that were icons in original Flet keep original icons, tooltips and aria-labels."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.author_download import AuthorTarget
from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui.job_service import JobService
from pixivvault_nicegui.recommendation_state import (
    RecommendationGroup,
    RecommendationSnapshot,
    RecommendationWork,
)
from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView
from pixivvault_nicegui.ui.job_views import QueueView
from pixivvault_nicegui.ui.managed_download_view import ManagedDownloadView
from pixivvault_nicegui.ui.similar_view import SimilarView


def _tooltip_texts(element) -> list[str]:
    return [child.text for child in element.descendants() if isinstance(child, ui.tooltip)]


def _click_handlers(button):
    return [listener.handler for listener in button._event_listeners.values() if listener.type == "click"]


def _by_testid(root, testid: str):
    return [el for el in root.descendants() if el.props.get("data-testid") == testid]


@pytest.mark.asyncio
async def test_learning_review_undo_buttons_match_original_undo_icon_and_execute(tmp_path, monkeypatch):
    from z_learning_support_20261118 import open_discovery_view, settled

    view, _, _, cleanup = await open_discovery_view(tmp_path, monkeypatch, route="/_d2_review_undo_icon")
    try:
        judged = []
        for choice in ("like", "skip"):
            view._on_loaded(SimpleNamespace(args=view._image_url))
            wid = view.state.current_artwork.work_id
            assert view.judge(choice, dict(work_id=wid, generation=view.state.generation, operation_id=f"op-{choice}"))
            await settled(view)
            judged.append(wid)

        with view.client:
            await view.open_review()
            for wid in judged:
                matches = _by_testid(view.review_content, f"learning-review-undo-{wid}")
                assert len(matches) == 1
                button = matches[0]
                assert button.text == ""
                assert button.props.get("icon") == "undo"
                assert button.props.get("aria-label") == "取り消す"
                assert _tooltip_texts(button) == ["取り消す"]
                assert "pv-hit28" in button.classes

            target_wid = judged[0]
            undo_btn = _by_testid(view.review_content, f"learning-review-undo-{target_wid}")[0]
            handlers = _click_handlers(undo_btn)
            assert handlers
            from nicegui import background_tasks
            before_tasks = set(background_tasks.running_tasks)
            result = handlers[0](SimpleNamespace(sender=undo_btn, client=view.client, args={}))
            if asyncio.iscoroutine(result):
                await result
            new_tasks = set(background_tasks.running_tasks) - before_tasks
            if new_tasks:
                await asyncio.gather(*new_tasks)
            await settled(view)
            restore_matches = _by_testid(view.review_content, f"learning-review-restore-{target_wid}")
            assert len(restore_matches) == 1
            assert restore_matches[0].text == "元に戻す"
    finally:
        await cleanup()


@pytest.mark.asyncio
async def test_managed_download_sort_direction_star_and_remove_icons_and_toggle(monkeypatch):
    monkeypatch.setattr(core, "loop", asyncio.get_running_loop())
    bm = RemoteBookmark(
        "501", "illustration", "show", "作品A", "10", "作者A", (),
        "https://i.pximg.net/a.jpg", "", 1, 0, 0,
    )
    toggled = []

    class FakeServices:
        managed_downloads = object()
        jobs = object()

        def download_candidates(self):
            return (bm,)

        async def set_followed_author_favorite(self, uid, *, owner, account_id, expected, favorite):
            toggled.append((uid, expected, favorite))
            return True

    client = Client(ui.page("/_d2_managed_icons"))
    try:
        with client:
            view = ManagedDownloadView(FakeServices())
            view.follow_authors = (
                AuthorTarget("10", "Alpha", "follow", False, account_id="1"),
                AuthorTarget("20", "Beta", "follow", True, account_id="1"),
            )
            view._render_follow_list()

            direction = view.follow_direction
            assert direction.props.get("data-testid") == "managed-download-follow-direction"
            assert direction.text == ""
            assert direction.props.get("icon") == "arrow_upward"
            assert direction.props.get("aria-label") == "昇順"
            assert _tooltip_texts(direction) == ["昇順"]
            assert "pv-hit28" in direction.classes

            before_order = [a.user_id for a in view._visible_follow_authors()]
            for handler in _click_handlers(direction):
                handler(None)
            assert view.follow_descending is True
            assert direction.text == ""
            assert direction.props.get("icon") == "arrow_downward"
            assert direction.props.get("aria-label") == "降順"
            assert _tooltip_texts(direction) == ["降順"]
            assert [a.user_id for a in view._visible_follow_authors()] == list(reversed(before_order))

            for handler in _click_handlers(direction):
                handler(None)
            assert view.follow_descending is False
            assert direction.props.get("icon") == "arrow_upward"
            assert direction.props.get("aria-label") == "昇順"
            assert _tooltip_texts(direction) == ["昇順"]

            stars = _by_testid(view.follow_list, "managed-download-follow-star")
            assert len(stars) == 2
            assert stars[0].text == ""
            assert stars[0].props.get("icon") == "star_border"
            assert stars[0].props.get("aria-label") == "☆自動監視の切り替え"
            assert stars[0].props.get("aria-pressed") == "false"
            assert _tooltip_texts(stars[0]) == ["☆自動監視の切り替え"]
            assert stars[1].text == ""
            assert stars[1].props.get("icon") == "star"
            assert stars[1].props.get("aria-pressed") == "true"
            await _click_handlers(stars[0])[0](None)
            assert toggled == [("10", False, True)]
            stars = _by_testid(view.follow_list, "managed-download-follow-star")
            assert stars[0].props.get("aria-pressed") == "true"
            await _click_handlers(stars[0])[0](None)
            stars = _by_testid(view.follow_list, "managed-download-follow-star")
            assert stars[0].props.get("aria-pressed") == "false"

            view._follow_pick("10", view.epoch, view.follow_render_generation)
            author_removes = _by_testid(view.author_chips, "managed-download-author-remove")
            assert len(author_removes) == 1
            rm_btn = author_removes[0]
            assert rm_btn.text == ""
            assert rm_btn.props.get("icon") == "close"
            assert rm_btn.props.get("aria-label") == "取り消す"
            assert _tooltip_texts(rm_btn) == ["取り消す"]
            assert "pv-hit28" in rm_btn.classes
            for handler in _click_handlers(rm_btn):
                handler(None)
            assert not view.author_targets

            view.select("501", True)
            bm_removes = [el for el in view.targets.descendants() if isinstance(el, ui.button)]
            assert len(bm_removes) == 1
            assert bm_removes[0].text == ""
            assert bm_removes[0].props.get("icon") == "close"
            assert bm_removes[0].props.get("aria-label") == "取り消す"
            assert _tooltip_texts(bm_removes[0]) == ["取り消す"]
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_failed_job_row_matches_original(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "loop", asyncio.get_running_loop())
    def fail(job, controls):
        raise RuntimeError("fixture failure")
    service = JobService(fail, storage=tmp_path / "failed-row.sqlite")
    client = Client(ui.page("/_d2_failed_row"))
    view = None
    try:
        service.enqueue("demo", "101", title="fixture")
        async with asyncio.timeout(10):
            while any(item.state in ("queued", "running") for item in service.snapshot()):
                await asyncio.sleep(0.02)
        with client:
            view = QueueView(SimpleNamespace(jobs=service, artworks=(), queue_log=None), failed_only=True)
            retry = _by_testid(view.root, "job-retry")[0]
            remove = _by_testid(view.root, "job-delete")[0]
            assert (retry.text, retry.props.get("icon")) == ("再試行", "refresh")
            assert (remove.text, remove.props.get("icon")) == ("", "close")
            assert remove.props.get("aria-label") == "キューから削除"
            assert _tooltip_texts(remove) == ["キューから削除"]
    finally:
        if view is not None:
            view.close()
        client.delete()
        service.close()


@pytest.mark.asyncio
async def test_queue_paging_select_mode_and_bulk_icons_match_original(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "loop", asyncio.get_running_loop())
    service = JobService(lambda job, controls: "ok", storage=tmp_path / "queue-icons.sqlite")
    client = Client(ui.page("/_d2_queue_toolbar_icons"))
    view = None
    failed_view = None
    try:
        total = QueueView.PAGE_SIZE + 1
        for i in range(total):
            service.enqueue("demo", str(1000 + i), title=f"作品{i}")
        async with asyncio.timeout(10):
            while any(item.state in ("queued", "running") for item in service.snapshot()):
                await asyncio.sleep(0.02)

        with client:
            view = QueueView(SimpleNamespace(jobs=service, artworks=(), queue_log=None))
            assert view.previous.props.get("data-testid") == "queue-previous"
            assert view.previous.text == ""
            assert view.previous.props.get("icon") == "chevron_left"
            assert view.previous.props.get("aria-label") == "前のページ"
            assert _tooltip_texts(view.previous) == ["前のページ"]
            assert "pv-hit28" in view.previous.classes

            assert view.next.props.get("data-testid") == "queue-next"
            assert view.next.text == ""
            assert view.next.props.get("icon") == "chevron_right"
            assert view.next.props.get("aria-label") == "次のページ"
            assert _tooltip_texts(view.next) == ["次のページ"]
            assert "pv-hit28" in view.next.classes

            assert view.select_mode_button.props.get("data-testid") == "queue-select-mode"
            assert view.select_mode_button.text == "選ぶ"
            assert view.select_mode_button.props.get("icon") == "checklist"
            assert view.select_mode_button.props.get("aria-label") == "選ぶ"
            assert _tooltip_texts(view.select_mode_button) == ["選ぶ"]
            assert "outline" in view.select_mode_button.props

            assert view.select_clear_button.props.get("data-testid") == "queue-select-clear"
            assert view.select_clear_button.text == ""
            assert view.select_clear_button.props.get("icon") == "close"
            assert view.select_clear_button.props.get("aria-label") == "選択モードを終了"
            assert _tooltip_texts(view.select_clear_button) == ["選択モードを終了"]
            assert "pv-hit28" in view.select_clear_button.classes

            for action, expected_icon in (("pause", "pause"), ("resume", "play_arrow"), ("stop", "stop")):
                btn = view.bulk_buttons[action]
                assert btn.props.get("data-testid") == f"queue-bulk-{action}"
                assert btn.props.get("icon") == expected_icon
            assert view.bulk_delete_button.props.get("icon") == "delete_outline"

            # Real path: paging next -> previous
            assert view.page == 0
            view._page_event(SimpleNamespace(args={"epoch": str(view.epoch)}), 1)
            assert view.page == 1
            view._page_event(SimpleNamespace(args={"epoch": str(view.epoch)}), -1)
            assert view.page == 0

            # Real path: enter and exit selection mode
            sel_args = lambda: {
                "epoch": str(view.epoch),
                "selectionRevision": str(view.selection_revision),
                "viewGeneration": str(view.view_generation),
            }
            view._selection_event(SimpleNamespace(args=sel_args()), view.enter_selection)
            assert view.selection_mode is True
            view._selection_event(SimpleNamespace(args=sel_args()), view.exit_selection)
            assert view.selection_mode is False

            failed_view = QueueView(SimpleNamespace(jobs=service, artworks=(), queue_log=None), failed_only=True)
            assert failed_view.previous.props.get("data-testid") == "failed-previous"
            assert failed_view.previous.props.get("icon") == "chevron_left"
            assert failed_view.previous.props.get("aria-label") == "前のページ"
            assert _tooltip_texts(failed_view.previous) == ["前のページ"]
            assert failed_view.next.props.get("data-testid") == "failed-next"
            assert failed_view.next.props.get("icon") == "chevron_right"
            assert failed_view.next.props.get("aria-label") == "次のページ"
            assert _tooltip_texts(failed_view.next) == ["次のページ"]
    finally:
        if failed_view is not None:
            failed_view.close()
        if view is not None:
            view.close()
        client.delete()
        service.close()


@pytest.mark.asyncio
async def test_recommend_shelf_controls_and_management_close_use_original_icons(tmp_path, monkeypatch):
    from test_x_ctx_recommend_20261118 import make, open_view

    monkeypatch.setattr(core, "loop", asyncio.get_running_loop())
    services = make(tmp_path)
    services.recommendations.source.load = lambda: RecommendationSnapshot(
        sections=(
            ("certain", (RecommendationGroup("cat", "猫", (RecommendationWork("101"),)),)),
            ("superlike", (RecommendationGroup("superlike", "SuperLike", (RecommendationWork("102"),)),)),
        ),
        unavailable=(),
    )
    client = Client(ui.page("/_d2_recommend_icons"))
    try:
        with client:
            view = await open_view(services)
            # Intentional design decision kept: primary update button retains its text label.
            assert view.update_button.props.get("data-testid") == "recommend-update"
            assert view.update_button.text == "おすすめを更新"

            mgmt_close = _by_testid(client.layout, "recommend-management-close")[0]
            assert mgmt_close.text == ""
            assert mgmt_close.props.get("icon") == "close"
            assert mgmt_close.props.get("aria-label") == "閉じる"
            assert _tooltip_texts(mgmt_close) == ["閉じる"]

            certain_box = view._shelf_boxes["certain"]
            header = next(
                el for el in certain_box.descendants()
                if "pv-recommend-shelf-header" in el.classes
            )
            header_buttons = [el for el in header.descendants() if isinstance(el, ui.button)]
            assert len(header_buttons) == 3
            toggle_btn, up_btn, down_btn = header_buttons
            assert toggle_btn.text == ""
            assert toggle_btn.props.get("icon") == "expand_less"
            assert toggle_btn.props.get("aria-label") == "この節を閉じる"
            assert _tooltip_texts(toggle_btn) == ["この節を閉じる"]

            assert up_btn.text == ""
            assert up_btn.props.get("icon") == "arrow_upward"
            assert up_btn.props.get("aria-label") == "上へ"
            assert _tooltip_texts(up_btn) == ["上へ"]

            assert down_btn.text == ""
            assert down_btn.props.get("icon") == "arrow_downward"
            assert down_btn.props.get("aria-label") == "下へ"
            assert _tooltip_texts(down_btn) == ["下へ"]

            certain_tag_btn = view._certain_buttons["cat"]
            assert certain_tag_btn.text == ""
            assert certain_tag_btn.props.get("icon") == "expand_less"
            assert certain_tag_btn.props.get("aria-label") == "このタグを閉じる"
            assert _tooltip_texts(certain_tag_btn) == ["このタグを閉じる"]

            # Real path: collapse certain tag group -> icon flips to expand_more
            await view.collapse_certain_group("cat")
            collapsed_tag_btn = view._certain_buttons["cat"]
            assert collapsed_tag_btn.props.get("icon") == "expand_more"
            assert collapsed_tag_btn.props.get("aria-label") == "このタグを開く"
            assert _tooltip_texts(collapsed_tag_btn) == ["このタグを開く"]

            # Real path: collapse shelf -> icon flips to expand_more
            await view.collapse("certain")
            header_after = next(
                el for el in view._shelf_boxes["certain"].descendants()
                if "pv-recommend-shelf-header" in el.classes
            )
            toggle_after = [el for el in header_after.descendants() if isinstance(el, ui.button)][0]
            assert toggle_after.props.get("icon") == "expand_more"
            assert toggle_after.props.get("aria-label") == "この節を開く"
            assert _tooltip_texts(toggle_after) == ["この節を開く"]

            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_author_browse_and_similar_close_buttons_use_original_close_icon(monkeypatch):
    monkeypatch.setattr(core, "loop", asyncio.get_running_loop())
    client = Client(ui.page("/_d2_overlay_close_icons"))
    author_view = None
    similar_view = None
    try:
        with client:
            services = SimpleNamespace(
                artworks=(),
                images=None,
                live_client=None,
                pixiv_actions=None,
                author_media=None,
            )
            author_view = AuthorBrowseView(services, None)
            author_close = _by_testid(author_view.root, "author-browse-close")[0]
            assert author_close.text == ""
            assert author_close.props.get("icon") == "close"
            assert author_close.props.get("aria-label") == "閉じる"
            assert _tooltip_texts(author_close) == ["閉じる"]
            assert "pv-hit28" in author_close.classes

            similar_view = SimilarView(lambda *_a, **_kw: (), lambda *_a: None)
            similar_close = _by_testid(similar_view.dialog, "similar-close")[0]
            assert similar_close.text == ""
            assert similar_close.props.get("icon") == "close"
            assert similar_close.props.get("aria-label") == "閉じる"
            assert _tooltip_texts(similar_close) == ["閉じる"]
            assert "pv-hit28" in similar_close.classes
    finally:
        if similar_view is not None:
            similar_view.close()
        if author_view is not None:
            author_view.close()
        client.delete()
