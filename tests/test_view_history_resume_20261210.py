"""UC-58: 履歴から開いたビューアを閉じると、元(Flet)と同じく同じ表示数・スクロール位置の履歴へ戻る。"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.models import Artwork
from pixivvault_nicegui.ui.view_history_view import ViewHistoryView


class _Pin:
    closed = False

    def url(self, wid, page=0, variant="view"):
        return f"/media/{wid}/{page}/{variant}.png"

    def close(self):
        self.closed = True


class _Storage:
    def __init__(self):
        self.rows = [dict(work_id=str(100 + i), title=f"T{i}", author_name="A", open_count=1,
                          last_opened_at="2026-12-01T00:00:00", discovery_verdict=None,
                          thumbnail_url=None) for i in range(80)]

    async def view_history(self):
        return list(self.rows)


async def _settle(view):
    for _ in range(50):
        await asyncio.sleep(0.01)
        if view.opened:
            return


def _make(monkeypatch, name):
    monkeypatch.setattr(core, "loop", asyncio.get_running_loop())
    services = SimpleNamespace(
        images=_Pin(), artworks=[Artwork("101", "T1", "A", page_count=1)], closing=False,
        managed_downloads=None, recommendations=None, desktop=None, pixiv_actions=None,
        live_client=None, ranking_source=None)
    parent = SimpleNamespace(
        services=services, root=None, _images=services.images, active=True,
        state=SimpleNamespace(generation=1), discovery=None,
        status=SimpleNamespace(set_text=lambda *_: None),
        _can_open_learning_work=lambda: True, close_dialog_on_open=True)
    client = Client(ui.page(name))
    return client, parent


@pytest.mark.asyncio
async def test_closing_viewer_returns_to_history_with_shown_count_layout_and_scroll(monkeypatch):
    client, parent = _make(monkeypatch, "/_uc58_resume")
    try:
        with client:
            parent.root = ui.column()
            view = ViewHistoryView(parent, _Storage())
            view.timer.cancel()
            view.initial.cancel()
            restored = []
            monkeypatch.setattr(view, "_restore_scroll", lambda tops: restored.append(list(tops)))

            async def fake_capture():
                return [0, 78, 0]
            monkeypatch.setattr(view, "_capture_scroll", fake_capture)
            view.mode = "list"
            await view.open()
            view.load_more()
            assert view.shown == 100 and view.opened

            await view.open_work("101")
            assert not view.dialog.value                           # 作品表示中は履歴を閉じる
            view.hide()                                            # ブラウザーの hide イベント相当
            view.viewer.close_viewer()                             # 利用者がビューアを閉じる
            await _settle(view)
            assert view.opened and view.dialog.value               # 履歴が戻る
            assert view.shown == 100 and view.mode == "list"
            assert restored == [[0, 78, 0]]
            view.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_tab_switch_close_does_not_reopen_history(monkeypatch):
    client, parent = _make(monkeypatch, "/_uc58_noresume")
    try:
        with client:
            parent.root = ui.column()
            view = ViewHistoryView(parent, _Storage())
            view.timer.cancel()
            view.initial.cancel()
            await view.open()
            await view.open_work("101")
            view.forget_resume()                                   # shell.show() の経路
            view.viewer.close_viewer(restore_focus=False)
            await asyncio.sleep(0.2)
            assert not view.dialog.value
            view.close()
    finally:
        client.delete()
