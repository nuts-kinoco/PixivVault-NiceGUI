"""1. サムネール→画像表示の速度: 各入口の直列待ち解消と即時可視化のテスト。"""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import nicegui
import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui.models import Artwork
from pixivvault_nicegui.recommendation_state import RecommendationGroup, RecommendationWork
from pixivvault_nicegui.ui import verified_image
from pixivvault_nicegui.ui.recommend_view import RecommendView
from pixivvault_nicegui.ui.view_history_view import ViewHistoryView
from test_library_view import event_for, library  # noqa: F401


@pytest.mark.asyncio
async def test_learning_open_work_does_not_wait_for_view_history_write(monkeypatch):
    """学習タブの画像クリック時、閲覧履歴のDB書込完了を待たずにビューアを開く。"""
    monkeypatch.setattr(core, "loop", asyncio.get_running_loop())
    write_started = asyncio.Event()
    release_write = asyncio.Event()
    shown = []

    class SlowHistoryStorage:
        async def view_history(self):
            return []

        async def record_view(self, wid, *, is_current=None):
            write_started.set()
            await release_write.wait()

    class StubDiscovery:
        def __init__(self):
            self._candidates = {"750001": {"work_id": "750001"}}

        async def resolve_history_candidate(self, wid, *, is_current=None):
            return None

        def _record_for(self, cand):
            return RemoteBookmark(
                "750001", "illustration", "show", "HistWork", "75", "HistAuthor", ("t",),
                "https://i.pximg.net/c/250x250_80_a2/750001.jpg", "2026-11-01",
                1, 0, 0, page_count_known=True,
            )

        def _submit(self, fn):
            return fn()

        async def _wait(self, value):
            return value

    class FakePin:
        closed = False
        def url(self, wid, page=0, variant="view"):
            return f"/media/{wid}/{page}/{variant}.png"
        def close(self):
            self.closed = True

    services = SimpleNamespace(
        images=FakePin(), artworks=(), closing=False, managed_downloads=None,
        recommendations=None, desktop=None, pixiv_actions=None, live_client=None,
        ranking_source=None, acquire_ranking_images=lambda records: FakePin(),
    )
    client = Client(ui.page("/_speed_history_nonblocking"))
    pending = None
    try:
        with client:
            root = ui.column()
            parent = SimpleNamespace(
                services=services, root=root, _images=services.images, active=True,
                state=SimpleNamespace(generation=1), discovery=StubDiscovery(),
                status=SimpleNamespace(set_text=lambda *_: None),
                _can_open_learning_work=lambda: True,
                close_dialog_on_open=True,
            )
            vh = ViewHistoryView(parent, SlowHistoryStorage())
            vh.timer.cancel()
            vh.initial.cancel()
            monkeypatch.setattr(vh.viewer, "show", lambda sel, **kw: shown.append(sel.artwork.work_id))

            pending = asyncio.create_task(vh.open_work("750001", record=True))
            # DB書込がブロックされたままでも、短時間で viewer.show が呼ばれること
            async with asyncio.timeout(1.0):
                while not shown:
                    await asyncio.sleep(0.01)
            assert shown == ["750001"]
            assert not release_write.is_set()
        release_write.set()
        await asyncio.wait_for(pending, timeout=2.0)
        vh.close()
    finally:
        release_write.set()
        if pending is not None and not pending.done():
            pending.cancel()
        client.delete()


@pytest.mark.asyncio
async def test_recommend_open_work_caches_resolved_detail_on_second_open(monkeypatch):
    """おすすめカードで詳細解決した作品は2回目クリックで read_detail を再実行しない。"""
    monkeypatch.setattr(core, "loop", asyncio.get_running_loop())
    detail_calls = []

    class FakeReader:
        def get_discovery_work(self, wid):
            detail_calls.append(wid)
            return {
                "id": str(wid), "title": f"Rec {wid}", "user_id": "88", "user_name": "Author",
                "tags": ["art"], "thumbnail_url": f"https://i.pximg.net/c/250x250_80_a2/{wid}.jpg",
                "create_date": "2026-11-01", "page_count": 1, "illust_type": 0, "x_restrict": 0,
            }

    class FakePin:
        def __init__(self):
            self.closed = False
            self.token = "a" * 32
        def can_open(self, wid): return True
        def needs_metadata(self, wid): return False
        def artwork_for(self, wid):
            return Artwork(wid, f"Rec {wid}", "Author", page_count=1, author_id="88")
        def url(self, wid, page=0, variant="view"): return f"/media/{wid}/{page}/{variant}.png"
        def close(self): self.closed = True

    def make_rec_pin(_records):
        p = FakePin()
        return p

    services = SimpleNamespace(
        images=SimpleNamespace(library=SimpleNamespace(works={}, source_pages={})),
        live_client=FakeReader(), ranking_source=None, managed_downloads=None,
        recommendations=None, desktop=None, pixiv_actions=None, closing=False,
        acquire_library_images=lambda: FakePin(),
        acquire_recommendation_images=make_rec_pin,
    )
    client = Client(ui.page("/_speed_recommend_cache"))
    try:
        with client:
            rv = RecommendView(services, card_size="large")
            rv.active = True
            work = RecommendationWork(
                work_id="720002", title="NeedDetail", author_id="", author_name="Author",
                thumbnail_url="https://i.pximg.net/c/250x250_80_a2/720002.jpg",
                page_count=None, illust_type=None, tags=("art",), create_date="2026-11-01", x_restrict=0,
            )
            rv.data = {
                "writable": False, "can_acquire": False, "unavailable": (),
                "collapsed": frozenset(), "certain_group_collapsed": frozenset(),
                "hidden_authors": frozenset(), "hidden_works": frozenset(),
                "revision": 1, "order": ("certain",), "trends": (), "added_tags": (),
                "boosted": (), "registered_authors": (),
                "sections": {"certain": (RecommendationGroup("certain", "棚", (work,)),)},
            }
            rv.render()
            viewer = rv._recommend_viewer
            gen = rv._render_generation
            await rv.open_work("720002", generation=gen)
            first = viewer.selection
            assert first.artwork.work_id == "720002"
            await rv.open_work("720002", generation=gen)
            assert viewer.selection is first
            viewer.close_viewer()
            assert first.images.closed
            await rv.open_work("720002", generation=gen)
            second = viewer.selection
            assert second.artwork.work_id == "720002"
            assert second.images is not first.images
            assert detail_calls == ["720002"]
            rv.close()
            assert second.images.closed
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_recommend_and_history_reuse_pin_and_close_on_teardown(monkeypatch):
    """おすすめ解決済み作品・学習閲覧履歴で2回目クリック時に同一ピン(URL)を再利用し終了時に閉じる。"""
    monkeypatch.setattr(core, "loop", asyncio.get_running_loop())
    created_pins = []

    class FakePin:
        def __init__(self, idx):
            self.idx = idx
            self.closed = False
            self.token = f"{idx:032x}"
        def can_open(self, wid): return True
        def needs_metadata(self, wid): return False
        def artwork_for(self, wid):
            return Artwork(wid, f"Work {wid}", "Author", page_count=1, author_id="88")
        def url(self, wid, page=0, variant="view"):
            return f"/media/{wid}/{page}/{variant}.png?catalog={self.token}"
        def close(self):
            self.closed = True

    def make_pin(*_args):
        pin = FakePin(len(created_pins) + 1)
        created_pins.append(pin)
        return pin

    class StubDiscovery:
        def __init__(self):
            self._candidates = {"750001": {"work_id": "750001"}}
        async def resolve_history_candidate(self, wid, *, is_current=None): return None
        def _record_for(self, cand):
            return RemoteBookmark(
                "750001", "illustration", "show", "HistWork", "75", "HistAuthor", ("t",),
                "https://i.pximg.net/c/250x250_80_a2/750001.jpg", "2026-11-01",
                1, 0, 0, page_count_known=True,
            )
        def _submit(self, fn): return fn()
        async def _wait(self, value): return value

    class StubStorage:
        async def view_history(self): return []
        async def record_view(self, wid, *, is_current=None): return None

    services = SimpleNamespace(
        images=FakePin(0), artworks=(), closing=False, managed_downloads=None,
        recommendations=None, desktop=None, pixiv_actions=None, live_client=object(),
        ranking_source=None, acquire_ranking_images=make_pin,
    )
    client = Client(ui.page("/_speed_pin_reuse"))
    try:
        with client:
            root = ui.column()
            parent = SimpleNamespace(
                services=services, root=root, _images=services.images, active=True,
                state=SimpleNamespace(generation=1), discovery=StubDiscovery(),
                status=SimpleNamespace(set_text=lambda *_: None),
                _can_open_learning_work=lambda: True,
                close_dialog_on_open=True,
            )
            vh = ViewHistoryView(parent, StubStorage())
            vh.timer.cancel()
            vh.initial.cancel()
            await vh.open_work("750001", record=False)
            first = vh.viewer.selection
            assert first.artwork.work_id == "750001"
            await vh.open_work("750001", record=False)
            assert vh.viewer.selection is first
            assert created_pins == [first.images]
            assert not first.images.closed
            vh.viewer.close_viewer()
            assert first.images.closed
            await vh.open_work("750001", record=False)
            second = vh.viewer.selection
            assert second.artwork.work_id == "750001"
            assert created_pins == [first.images, second.images]
            assert second.images is not first.images
            vh.close()
            assert second.images.closed
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_viewer_display_path_never_waits_for_detail_fetch(library, monkeypatch):
    """表示経路（open→request_image→_image_loaded）が詳細取得を呼ばず待たないこと。"""
    from pixivvault_nicegui import viewer_metadata
    view, services, _ = library
    detail_calls = []

    def fail_if_called(*args, **kwargs):
        detail_calls.append(args)
        raise AssertionError("detail fetch must not run on image open path")

    monkeypatch.setattr(viewer_metadata, "read_details", fail_if_called)
    view.open_author("demo-author-01")
    view.open_page("demo-0060", 0)
    view._image_loaded(event_for(view))
    assert view.viewer.is_open
    assert detail_calls == []


def test_verified_image_auto_reveals_pending_overlay_before_load_roundtrip(tmp_path):
    """VerifiedImage(auto_reveal=true) は decode 完了直後に WS 往復を待たず親オーバーレイを可視化する。"""
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    vue = Path(nicegui.__file__).with_name("static") / "vue.esm-browser.prod.js"
    component = Path(verified_image.__file__).with_suffix(".js")
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium is unavailable")
        context = playwright.chromium.launch_persistent_context(
            str(tmp_path / "chromium"), headless=True,
            args=["--proxy-server=http://127.0.0.1:1", "--disable-background-networking"],
        )
        try:
            context.route("**/*", lambda route: route.abort())
            page = context.pages[0]
            page.set_content(
                '<div class="pv-viewer-overlay hidden" aria-hidden="true" data-viewer-pending="true">'
                '<div id="mount"></div></div>'
            )
            page.evaluate("""async source => {
                const url = URL.createObjectURL(new Blob([source], {type: 'text/javascript'}));
                try { window.pvMountVue = await import(url); }
                finally { URL.revokeObjectURL(url); }
            }""", vue.read_text(encoding="utf8"))
            page.add_script_tag(content=component.read_text(encoding="utf8").replace(
                "export default {", "window.pvVerifiedImage = {", 1,
            ))
            result = page.evaluate("""async () => {
                const Vue = window.pvMountVue;
                const overlay = document.querySelector('.pv-viewer-overlay');
                const svg = 'data:image/svg+xml,' + encodeURIComponent(
                    '<svg xmlns="http://www.w3.org/2000/svg" width="4" height="4"><rect width="4" height="4" fill="red"/></svg>');
                let visibleAtLoadEmit = null;
                let ariaHiddenAtLoadEmit = null;
                const props = Vue.reactive({src: svg, request_id: 1, auto_reveal: true});
                await new Promise((resolve, reject) => {
                    const timer = setTimeout(() => reject(new Error('load emit timeout')), 3000);
                    Vue.createApp({render: () => Vue.h(window.pvVerifiedImage, {
                        ...props,
                        onLoad: () => {
                            visibleAtLoadEmit = !overlay.classList.contains('hidden');
                            ariaHiddenAtLoadEmit = overlay.getAttribute('aria-hidden');
                            clearTimeout(timer);
                            resolve();
                        },
                    })}).mount('#mount');
                });
                return {visibleAtLoadEmit, ariaHiddenAtLoadEmit};
            }""")
            assert result == {"visibleAtLoadEmit": True, "ariaHiddenAtLoadEmit": "false"}
        finally:
            context.close()


def test_verified_image_auto_reveal_reverts_when_source_cleared_before_load(tmp_path):
    """auto_reveal 直後に _image_loaded 到達前 close_viewer が来たら hidden へ戻る。"""
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    vue = Path(nicegui.__file__).with_name("static") / "vue.esm-browser.prod.js"
    component = Path(verified_image.__file__).with_suffix(".js")
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium is unavailable")
        context = playwright.chromium.launch_persistent_context(
            str(tmp_path / "chromium"), headless=True,
            args=["--proxy-server=http://127.0.0.1:1", "--disable-background-networking"],
        )
        try:
            context.route("**/*", lambda route: route.abort())
            page = context.pages[0]
            page.set_content(
                '<div class="pv-viewer-overlay hidden" aria-hidden="true" data-viewer-pending="true">'
                '<div id="mount"></div></div>'
            )
            page.evaluate("""async source => {
                const url = URL.createObjectURL(new Blob([source], {type: 'text/javascript'}));
                try { window.pvMountVue = await import(url); }
                finally { URL.revokeObjectURL(url); }
            }""", vue.read_text(encoding="utf8"))
            page.add_script_tag(content=component.read_text(encoding="utf8").replace(
                "export default {", "window.pvVerifiedImage = {", 1,
            ))
            result = page.evaluate("""async () => {
                const Vue = window.pvMountVue;
                const overlay = document.querySelector('.pv-viewer-overlay');
                const svg = 'data:image/svg+xml,' + encodeURIComponent(
                    '<svg xmlns="http://www.w3.org/2000/svg" width="4" height="4"><rect width="4" height="4" fill="blue"/></svg>');
                const props = Vue.reactive({src: svg, request_id: 1, auto_reveal: true});
                await new Promise((resolve, reject) => {
                    const timer = setTimeout(() => reject(new Error('load emit timeout')), 3000);
                    Vue.createApp({render: () => Vue.h(window.pvVerifiedImage, {
                        ...props,
                        onLoad: () => { clearTimeout(timer); resolve(); },
                    })}).mount('#mount');
                });
                const revealedBeforeClose = !overlay.classList.contains('hidden');
                overlay.dataset.viewerPending = 'false';
                props.src = '';
                props.request_id = 2;
                await Vue.nextTick();
                await Vue.nextTick();
                return {
                    revealedBeforeClose,
                    hiddenAfterClose: overlay.classList.contains('hidden'),
                    ariaHiddenAfterClose: overlay.getAttribute('aria-hidden'),
                };
            }""")
            assert result == {
                "revealedBeforeClose": True,
                "hiddenAfterClose": True,
                "ariaHiddenAfterClose": "true",
            }
        finally:
            context.close()


@pytest.mark.asyncio
async def test_learning_reload_closes_viewer_opened_before_history_write_finishes(tmp_path, monkeypatch):
    """履歴書込を待たずに開いたビューアも、直後の reload_storage 失敗時に確実に閉じる。"""
    from z_learning_support_20261118 import open_discovery_view

    view, _, service, cleanup = await open_discovery_view(tmp_path, monkeypatch)
    recorded, release = asyncio.Event(), asyncio.Event()
    pending = None
    try:
        original_record = view.view_history.record_open

        async def record(wid, *, is_current=None):
            await original_record(wid, is_current=is_current)
            recorded.set()
            await release.wait()

        async def broken_session():
            raise OSError("fixture reload failed")

        monkeypatch.setattr(view.view_history, "record_open", record)
        monkeypatch.setattr(service, "open_session", broken_session)
        event = SimpleNamespace(args=dict(
            work_id=view.state.current_artwork.work_id,
            generation=view.state.generation,
        ))
        with view.client:
            pending = asyncio.create_task(view._open_learning_picture(event))
            async with asyncio.timeout(3):
                await recorded.wait()
                assert view.view_history.viewer._viewer_state.viewer_open
                view.reload_storage()
                assert not view.view_history.viewer._viewer_state.viewer_open
                assert not view.view_history.viewer.viewer.is_open
                while view._storage_busy:
                    await asyncio.sleep(0.01)
                release.set()
                await pending
        assert not view.view_history.viewer._viewer_state.viewer_open
        assert (await service.view_history())[0]["open_count"] == 1
    finally:
        release.set()
        if pending is not None:
            await pending
        await cleanup()


@pytest.mark.asyncio
async def test_bookmark_open_reuses_viewer_state_when_unchanged(library):
    """マイブックマークで状態未変更なら2回目クリックで GalleryState を再構築しない。"""
    view, services, _ = library
    view.show_subview("bookmarks")
    art = services.artworks[0]
    view.bookmark_state.adopt_cache((art,), (art,), "2026-11-28T00:00:00Z")
    view.open_bookmark(art.work_id)
    first_state = view._viewer_state
    view.close_viewer(restore_focus=False)
    view.open_bookmark(art.work_id)
    assert view._viewer_state is first_state
