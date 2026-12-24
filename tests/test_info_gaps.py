"""Information shown in the original Flet screens, using only synthetic data."""
from types import SimpleNamespace

import pytest
from nicegui import Client, ui


@pytest.mark.asyncio
async def test_missing_author_page_thumbnail_route(tmp_path):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from PIL import Image

    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
    from pixivvault_nicegui.library_models import LibrarySnapshot, LibraryWork, PageRef
    from pixivvault_nicegui.local_media_adapter import ReadonlyLocalMediaCatalog
    from pixivvault_nicegui.media import DemoImageCatalog
    from pixivvault_nicegui.media_routes import register_media_routes
    from pixivvault_nicegui.models import Artwork
    from pixivvault_nicegui.ui.library_view import LibraryView

    folder = tmp_path / "media" / "Author(12)"
    folder.mkdir(parents=True)
    Image.new("RGB", (24, 24)).save(folder / "Art(101)_1.jpg")
    work = LibraryWork(Artwork("101", "Art", "Author", page_count=2), "12", work_type="manga")
    registry = LibraryImageRegistry(DemoImageCatalog(()))
    registry.publish(ReadonlyLocalMediaCatalog(folder.parent, LibrarySnapshot((work,))), None)
    app = FastAPI()
    register_media_routes(app, registry)
    view = LibraryView.__new__(LibraryView)
    view.services = SimpleNamespace()
    view.similarity = None
    view._image_provider = registry.acquire()
    try:
        first, second = [view._make_page_card(PageRef(work, i)) for i in range(2)]
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.get(first["src"])).status_code == 200
            assert (await client.get(second["src"])).status_code == 404
        assert second["saved_thumb"] and not second["disabled"]
        assert not first.get("missing_label")
        assert second.get("missing_label") == "この枚の画像は見つかりませんでした"
    finally:
        view._image_provider.close()
        registry.close()


async def test_second_author_band_tracks_dispatched_title_and_position(tmp_path):
    from test_w_dl_screen_20261118 import finish, make

    services, client, view = make(tmp_path)
    try:
        await view.reload()
        events = []
        services.subscribe_batch_events(events.append)
        # Finish the second job first. The title must follow the remaining job.
        def out_of_order(refs):
            return {ref.job_id: ("queued" if len(refs) > 1 and i == 0 else "done", "")
                    for i, ref in enumerate(refs)}

        services.port.job_states = out_of_order
        services.engine.run(("41", "42"))
        view.band_state = "running"
        rows = []
        for event in events:
            view.progress.apply(event)
            if event.get("author_id") == "42":
                view._render_band()
                rows.append(view.band_status.text)
                if event["event"] == "work_progress" and event["done"] == 1:
                    assert "作品 1/2: t422" in rows[-1]
        assert "2 / 2 人目 n42 を処理しています…（作品 1/2: t422）" in rows
        assert "2 / 2 人目 n42 を処理しています…（作品 2/2: t421）" in rows
        assert all("t41" not in row and "3/2" not in row for row in rows)
        assert "作品" not in rows[-1]
    finally:
        finish(services, client)


async def test_settings_inference_progress_and_auto_off(tmp_path):
    from pixivvault_nicegui.preferences import PreferencesStore
    from pixivvault_nicegui.ui.preferences_view import PreferencesView

    client = Client(ui.page("/_info_inference"))
    status = dict(auto=True, started=False, phase="idle", indexed=0, errors=0, examined=0)
    try:
        with client:
            view = PreferencesView(PreferencesStore(tmp_path / "prefs.sqlite3"),
                                   similarity_status=lambda: status)
            view.open()
            label = view.similarity_status_label
            assert "まだ推論していません（ダウンロードすると自動で始まります）" in label.text
            status.update(auto=False)
            view._refresh_similarity_status()
            assert "自動実行は OFF です。『いま推論する』で手動実行できます" in label.text
            assert "自動で始まります" not in label.text
            status.update(started=True, phase="running", indexed=7, errors=2, examined=11)
            view._refresh_similarity_status()
            assert "手動で推論を実行中です" in label.text
            assert "解析済み 7" in label.text and "エラー 2" in label.text
            assert "全 11" not in label.text and "3回" not in label.text
            status.update(phase="failed", last_stopped_reason="model_error")
            view._refresh_similarity_status()
            assert "解析モデル" in label.text and "手動で推論を実行中" not in label.text
            view.close()
    finally:
        client.delete()


@pytest.mark.parametrize("failure", ["fetch", "render"])
async def test_personal_fetch_time_stays_with_displayed_page(monkeypatch, failure):
    from datetime import datetime
    from test_y_ranking_personal_20261118 import build, open_view
    from pixivvault_nicegui.ui import personal_ranking_view

    services, vault, client = await build(monkeypatch, "info_time_" + failure)
    clock = SimpleNamespace(now=lambda: datetime(2026, 12, 24, 9, 8))
    monkeypatch.setattr(personal_ranking_view, "datetime", clock, raising=False)
    try:
        with client:
            view = await open_view(services, vault)
            view.open_with_tag("tag")
            await view.load()
            assert view.notice.text.startswith("取得時刻: 09:08 · 借用アカウント")
            clock.now = lambda: datetime(2026, 12, 24, 10, 15)
            view.render()
            assert "09:08" in view.notice.text and len(vault.calls) == 1
            await view.load()
            assert "10:15" in view.notice.text

            def fail(*args, **kwargs):
                raise RuntimeError("synthetic")

            previous = view.page
            if failure == "fetch":
                vault.search = fail
            else:
                render = view.render
                monkeypatch.setattr(view, "render", lambda: render() if view.page is previous else fail())
            clock.now = lambda: datetime(2026, 12, 24, 11, 45)
            await view.load()
            assert view.page is previous
            assert "直前の検索結果" in view.notice.text
            assert "10:15" in view.notice.text and "11:45" not in view.notice.text
            view.close()
    finally:
        client.delete()
        services.close()


def assert_tooltip(client, testid, text):
    controls = [e for e in client.elements.values() if e.props.get("data-testid") == testid]
    assert controls
    for control in controls:
        assert any(isinstance(child, ui.tooltip) and child.text == text
                   and (child.parent_slot.parent is control or child.props.get("target") == f"#{control.html_id}")
                   for child in client.elements.values()), testid


async def test_viewer_library_and_summary_tooltips():
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ui.artwork_viewer import ArtworkViewer
    from pixivvault_nicegui.ui.learning_view import LearningView
    from pixivvault_nicegui.ui.library_view import LibraryView

    services = ApplicationServices(3)
    client = Client(ui.page("/_info_tooltips"))
    try:
        with client:
            ArtworkViewer(*([lambda: None] * 5))
            LibraryView(services)
            LearningView(services)
            assert_tooltip(client, "viewer-close", "閉じる（Escでも可）")
            assert_tooltip(client, "library-detail-close", "作者一覧へ戻る")
            assert_tooltip(client, "learning-summary-prev", "前の頁")
            assert_tooltip(client, "learning-summary-next", "次の頁")
            assert_tooltip(client, "library-capacity-measure", "表示中の作者（先頭50人まで）の容量を計測し直します")
    finally:
        client.delete()
        services.close()


async def test_failed_record_tooltips(tmp_path):
    from test_q07_novel_retry import create
    from pixivvault_nicegui.ui.failed_records_view import FailedRecordsView

    services, _, _ = create(tmp_path, 2)
    client = Client(ui.page("/_info_failed"))
    try:
        with client:
            view = FailedRecordsView(services)
            await view._refresh(view.state.begin_refresh())
            assert_tooltip(client, "failed-menu", "その他の操作")
            assert_tooltip(client, "failed-row-delete", "キューから削除")
            view.close()
    finally:
        client.delete()
        services.close()


async def test_extension_registration_reads_current_state_after_action(tmp_path):
    from unittest.mock import Mock
    from pixivvault_nicegui.desktop_integration import DesktopIntegration
    from pixivvault_nicegui.preferences import PreferencesStore
    from pixivvault_nicegui.ui.preferences_view import PreferencesView

    client = Client(ui.page("/_info_protocol"))
    protocol = Mock()
    protocol.is_registered.return_value = False
    protocol.register.side_effect = lambda: setattr(protocol.is_registered, "return_value", True)
    protocol.unregister.side_effect = lambda: setattr(protocol.is_registered, "return_value", False)
    desktop = DesktopIntegration(protocol=protocol)
    try:
        with client:
            view = PreferencesView(PreferencesStore(tmp_path / "prefs.sqlite3"), desktop=desktop)
            view.open()
            assert view.uri_status.text == "無効 ─ 自動起動は未登録です"
            protocol.register.assert_not_called()
            protocol.unregister.assert_not_called()
            view._uri_prompt()

            def press(text):
                button = next(e for e in client.elements.values()
                              if isinstance(e, ui.button) and e.text == text)
                next(e.handler for e in button._event_listeners.values() if e.type == "click")(None)

            press("有効にする")
            assert view.uri_status.text == "有効 ─ 自動起動は登録済みです"
            press("無効にする")
            assert view.uri_status.text == "無効 ─ 自動起動は未登録です"
            protocol.is_registered.side_effect = OSError("synthetic")
            press("有効にする")
            assert "確認できません" in view.uri_status.text
            view.close()
    finally:
        client.delete()


async def test_duplicate_selection_and_preview_use_readable_units():
    from test_duplicate_inspection import group, page, scan_of
    from test_duplicate_view import StubSource, loaded
    from pixivvault_nicegui.ui.duplicate_view import DuplicateView

    client = Client(ui.page("/_info_duplicate"))
    source = StubSource()
    small = page("201", size=12904221)
    source.near = scan_of([group([small, page("202", width=40)])])
    source.plan = lambda *args: SimpleNamespace(items=[small], remaining=[("g", 1)], bytes_count=small.file_size)
    try:
        with client:
            view = DuplicateView(source)
            view.set_active(True)
            await loaded(view)
            await view.scan()
            view.set_mode("near")
            view.select_low()
            assert "1組・1枚" in view.summary.text and "12.3MB" in view.summary.text
            await view.plan()
            assert "12.3MB の隔離候補" in view.summary.text
            view.close()
    finally:
        client.delete()
