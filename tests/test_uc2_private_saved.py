"""Acceptance: local scalar DTOs, policy doubles and non-artwork markers; no server or media."""

import asyncio
from contextlib import nullcontext
from types import SimpleNamespace as NS

import pytest
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.models import Artwork
from pixivvault_nicegui.library_models import LibrarySnapshot, LibraryWork
from pixivvault_nicegui.library_state import LibraryState
from pixivvault_nicegui.ui.library_view import LibraryView


def scalar(wid, author, count=0):
    # No sample images or generated production content.
    return LibraryWork(Artwork(wid, "", "", author_id=author), author, view_count=count)


def history_view():
    svc = ApplicationServices.__new__(ApplicationServices)
    svc.closing = False
    svc.library = LibrarySnapshot((scalar("101", "1", 3),))
    svc.learning = NS(view_history_counts={}, view_history_includes_legacy=False)
    mixed = LibrarySnapshot((svc.library.works[0], scalar("202", "2")))
    view = LibraryView.__new__(LibraryView)
    view.services = svc
    view.closed = False
    view.active = True
    view.subview = "downloaded"
    view.search_scope = "library"
    view.load_error = False
    view.refresh_error = False
    view._history_refresh_task = None
    view._viewer_state = NS(viewer_open=False)
    view._image_provider = NS(token="private")
    view.state = LibraryState(mixed)
    view.state.open_author("2")
    view._pixiv_records = ()
    view._clear_pages = lambda: None
    view.render_authors = lambda **k: None
    view.render_pages = lambda: None
    view._sync_panels = lambda: None
    view.client = nullcontext()
    view.error_row = NS(set_visibility=lambda flag: None)
    try:
        from pixivvault_nicegui.ui.partial_library_scope import PartialLibraryScope

        scope = PartialLibraryScope(view)
    except ImportError:
        scope = NS()
    scope.enabled = True
    scope.adopted = True
    scope.raw_snapshot = mixed
    scope.history_cache = []
    view._partial_scope = scope
    return view, svc


@pytest.mark.asyncio
@pytest.mark.parametrize("includes_legacy", [False, True])
async def test_history_notification_keeps_private_author_and_counts_exactly_once(includes_legacy):
    view, svc = history_view()
    svc.learning.view_history_includes_legacy = includes_legacy
    original_pin = view._image_provider
    for counts in ({"202": 1}, {"202": 1, "101": 1}, {"202": 1, "101": 1}):
        svc.learning.view_history_counts = counts
        view.refresh_view_history()
        await view._history_refresh_task
        assert view.state.selected_author_id == "2"
        assert view.state.snapshot.work_for_id("202").view_count == 1
        assert view.state.snapshot.work_for_id("101").view_count == (
            0 if includes_legacy else 3
        ) + counts.get("101", 0)
        assert view._image_provider is original_pin
    assert svc.library_snapshot().work_for_id("202") is None


def test_rate_stop_does_not_revoke_local_listing():
    from pixivvault_nicegui.ui.partial_library_scope import PartialLibraryScope

    services = NS(closing=False, process_rate_stopped=True, read_partial_library=lambda: None)
    view = NS(
        active=True, closed=False, subview="downloaded", search_scope="library", services=services
    )
    scope = PartialLibraryScope(view)
    scope.enabled = True
    assert scope.available()
    assert services.process_rate_stopped is True


@pytest.mark.parametrize("bound", [False, True])
def test_payload_changes_invalidate_listing_and_media_responses_without_500(
    tmp_path, monkeypatch, bound
):
    import hashlib, os
    from fastapi import HTTPException
    from pixivvault_nicegui import viewer_page_catalog as vc
    from pixivvault_nicegui.local_media_adapter import MediaUnavailable
    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
    from pixivvault_nicegui.media_routes import register_media_routes

    # Files below are non-artwork scalar test metadata, never an image/extension.
    proof_dir = tmp_path / "records"
    folder = proof_dir / "work-101-page-1"
    folder.mkdir(parents=True)
    (folder / "receipt.json").write_text("{}")
    place = tmp_path if bound else folder
    physical = place / "state.txt"
    physical.write_bytes(b"one")
    fields = dict(
        work_id="101",
        author_id="1",
        title="",
        author_name="",
        page_count=2,
        tags=[],
        created_at="",
        x_restrict=0,
        illustration_type=0,
    )
    row = dict(
        record=fields,
        file=dict(
            name="state.txt",
            bytes=3,
            width=1,
            height=1,
            format="scalar",
            sha256=hashlib.sha256(b"one").hexdigest(),
        ),
        saved_at="2026-12-25T00:00:00+00:00",
    )
    binding = ("marked-container", ("state.txt",))
    store = NS(binding=lambda a, b: binding, checked_location=lambda b, i: physical) if bound else None
    owner = NS(root=tmp_path, closed=False, author_storage=store, assert_page_visible=lambda *a: None)
    monkeypatch.setattr(vc, "_checked_root", lambda o: proof_dir)
    monkeypatch.setattr(vc, "_manifest", lambda *a: (row, "a" * 64, binding if bound else None))

    def verified(*unused, **kwargs):
        if physical.read_bytes() != b"one":
            raise ValueError("changed scalar witness")
        return row, "a" * 64, b"one"

    monkeypatch.setattr(vc, "_verified_page", verified)
    index = vc.ViewerPageIndex()

    def scan():
        return vc.discover([owner], set(), index=index)

    first = scan()
    assert set(first) == {"101"}
    reg = LibraryImageRegistry(NS(close=lambda: None))
    cat = vc.ViewerPageCatalog(first)
    reg.publish(cat, None)
    pin = reg.acquire()
    app = NS(state=NS())
    endpoints = {}
    app.add_api_route = lambda path, f, **kw: endpoints.__setitem__(path, f)
    register_media_routes(app, reg, current_catalog=lambda: reg)
    serve = endpoints["/media/{work_id}/{page_no}/{variant}.png"]
    try:
        assert pin.url("101", 0, "thumb")
        physical.write_bytes(b"two")
        st = physical.stat()
        os.utime(physical, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
        assert pin.url("101", 0, "thumb") == ""
        for _ in range(2):
            assert scan() == {}
        for method in ("GET", "HEAD"):
            req = NS(
                method=method, query_params={"catalog": pin.token, "shelf_media": "0" * 64}, headers={}
            )
            with pytest.raises(HTTPException) as ex:
                serve("101", "0", "view", req)
            assert ex.value.status_code in (404, 503)
        physical.rename(place / "offline.txt")
        assert scan() == {} and pin.url("101", 0, "thumb") == ""
        with pytest.raises(MediaUnavailable):
            cat.image_token("101", 0)
    finally:
        pin.close()
        reg.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["history_and_stop", "save_only", "tab_return", "tab_missing", "tab_fails"])
async def test_standard_illustration_view_history_then_other_save_reloads_atomically_under_rate_stop(
    monkeypatch, scenario
):
    import threading
    from nicegui import Client, core, ui
    from pixivvault_nicegui import services as smod
    from pixivvault_nicegui.ui import media_views as mv
    from pixivvault_nicegui.media import ImageBlob
    from pixivvault_nicegui.local_media_adapter import MediaUnavailable
    from pixivvault_nicegui.library_filters import LibraryFilters

    monkeypatch.setattr(core, "loop", asyncio.get_running_loop())
    monkeypatch.setattr(smod, "generate_demo_artworks", lambda n: ())
    svc = smod.ApplicationServices(0)
    original_learning = svc.learning
    svc.learning = NS(view_history_counts={}, view_history_includes_legacy=False)
    svc.managed_downloads = NS(closed=False)
    svc._managed_library_revision = 0
    svc.saved_library_media = lambda: ("illustration", "novel")

    class ScalarSource:
        def __init__(self, snapshot, base=None):
            self.works = {w.work_id: w for w in snapshot.works}
            self.source_pages = {w: (0,) for w in self.works}
            self.complete_catalog = base
            self.closed = False

        def configure_cache(self, c):
            pass

        def close(self):
            self.closed = True

        def url(self, w, p=0, v="view"):
            return "/media/" + w + "/0/" + v + ".png"

        def get(self, w, p=0, v="view"):
            if self.closed:
                raise MediaUnavailable("retired")
            return ImageBlob(b"local-scalar", "application/octet-stream", '"local-proof"')

        def supports_original(self, *a):
            return True

        def preload_permitted(self, *a):
            return False

        def peek(self, *a, **kw):
            return None

        def artwork_for(self, w):
            return self.works[w].artwork

    def publish(n):
        full = LibrarySnapshot(tuple(scalar(str(101 + i), "1", 3 if i == 0 else 0) for i in range(n)))
        svc.library = full
        svc.images.publish(ScalarSource(full), None)
        svc._managed_library_revision += 1

    publish(1)
    scans = []
    started = threading.Event()
    release = threading.Event()

    def scan(base, pin, idx, cancelled):
        scans.append(pin.token)
        if len(scans) == 2:
            started.set()
            assert release.wait(9)
        if cancelled():
            raise MediaUnavailable("old result")
        if len(scans) == 2 and scenario == "tab_missing":
            return None
        if len(scans) == 2 and scenario == "tab_fails":
            raise MediaUnavailable("retired local source")
        joined = LibrarySnapshot(base.works + tuple(scalar(str(200 + i), "2") for i in range(27)))
        source = ScalarSource(joined, svc.images.projection_base(pin))
        source.source_active = lambda: not svc.closing and svc.managed_downloads is not None
        return joined, svc.images.acquire_local_projection(pin, source)

    svc.read_partial_library = scan

    class NoNovelIO:
        def __init__(self, s):
            self.root = ui.element("div")

        def set_active(self, b):
            pass

        def close(self):
            pass

    monkeypatch.setattr(mv, "NovelLibraryView", NoNovelIO)
    client = Client(ui.page("/_uc2_local_scalar_no_server"))
    media = None
    try:
        with client:
            media = mv.MediaLibraryView(svc, navigation_view="downloaded")
            v = media.views["illustration"]
            shared = svc.images._current
            media.select("novel")
            media.set_active(True)
            assert not scans
            media.select("illustration")
            await asyncio.wait_for(v._partial_scope.task, 7)
            assert len(v.state.snapshot.works) == 28 and len(scans) == 1
            v.apply_filters(LibraryFilters(exclude_ai=True))
            v.open_author("2")
            assert v.state.selected_author_id == "2"
            # A published empty page grid would detach the focused card and
            # lose scroll before the replacement arrived.
            cleared = []
            clk = v._clear_pages
            v._clear_pages = lambda: (cleared.append(True), clk())[-1]
            restored = []
            scroll = v._restore_scroll
            v._restore_scroll = lambda target: (restored.append(target), scroll(target))[-1]
            pin = v._image_provider
            assert pin.token != shared
            if scenario.startswith("tab_"):
                # The inactive view must release its private pin immediately;
                # never reuse a stale tab's media to restore its selection.
                media.select("novel")
                assert pin.closed and pin.token not in svc.images._versions
                media.select("illustration")
                assert await asyncio.to_thread(started.wait, 5)
                assert v.state.selected_author_id == "2" and not cleared
                assert v._partial_scope.return_busy and "inert" in v.root.props
                # Even the ordinary shared/history refresh cannot erase the
                # pending author while this generation has no private pin.
                media.refresh_view_history()
                v.reload(preserve=True)
                assert v.state.selected_author_id == "2" and not cleared
                release.set()
                await asyncio.wait_for(v._partial_scope.task, 6)
                assert not v._partial_scope.return_busy and "inert" not in v.root.props
                if scenario == "tab_return":
                    assert v.state.selected_author_id == "2" and not cleared
                    assert len(v.state.visible_pages) == 27 and v.filters.exclude_ai
                    assert not v._image_provider.closed and v._image_provider.token != pin.token
                else:
                    assert v.state.selected_author_id is None and not v.state.snapshot.work_for_id("200")
                    assert v._image_provider.token == shared
                return
            # A signal of a pre-existing stop, not an operation on a STOP gate.
            from pixivvault_nicegui.request_policy import RequestRetryPolicy
            from pixivvault_nicegui.pixiv_read_client import _PeerRateStopped

            original_policy = svc._request_retry
            svc._request_retry = NS(
                _rate_stopped=scenario == "history_and_stop",
                _status_lock=threading.RLock(),
                _admission_wait_remaining=lambda: 0,
            )
            if scenario == "history_and_stop":
                dispatched = []
                with pytest.raises(_PeerRateStopped):
                    RequestRetryPolicy.require_new_send_open(svc._request_retry)
                    dispatched.append(True)  # no transport is installed
                assert not dispatched
            assert v._partial_scope.available() and pin.get("200", 0, "view").data == b"local-scalar"
            for counts in (
                ({"200": 1}, {"200": 1, "101": 1}, {"200": 1, "101": 1})
                if scenario == "history_and_stop"
                else ()
            ):
                svc.learning.view_history_counts = counts
                media.refresh_view_history()
                if v._history_refresh_task:
                    await v._history_refresh_task
                assert v.state.selected_author_id == "2" and len(v.state.visible_pages) == 27
                assert v.state.snapshot.work_for_id("200").view_count == 1
                assert v.state.snapshot.work_for_id("101").view_count == 3 + counts.get("101", 0)
                assert v._image_provider is pin and svc.images._current == shared and len(scans) == 1
            v.reload(preserve=True, refresh_bookmark_view=False)
            assert v.state.selected_author_id == "2" and v._image_provider is pin
            publish(2)
            v.reload(preserve=True, refresh_bookmark_view=False)
            assert await asyncio.to_thread(started.wait, 5)
            assert v.state.selected_author_id == "2" and v._image_provider is pin and not pin.closed
            publish(3)
            v.reload(preserve=True, refresh_bookmark_view=False)
            publish(4)
            v.reload(preserve=True, refresh_bookmark_view=False)
            v._viewer_state.open_artwork("200", 0)
            svc.learning.view_history_counts = {"200": 2, "101": 1}
            release.set()
            for _ in range(150):
                if v._partial_scope.pending:
                    break
                await asyncio.sleep(0.01)
            assert v._partial_scope.pending and len(scans) == 3 and not pin.closed
            assert pin.get("200", 0, "view").data == b"local-scalar"
            assert v.state.selected_author_id == "2"
            v.close_viewer(restore_focus=False)
            await asyncio.sleep(0)
            assert v.state.selected_author_id == "2" and v.filters.exclude_ai and pin.closed
            assert (
                len(v.state.snapshot.works) == 31
                and v.state.snapshot.work_for_id("200").view_count == 2
            )
            assert not cleared and restored and restored[-1] is v.pages_scroll
            assert svc.library.work_for_id("200") is None
            last = v._image_provider
            media.select("novel")
            assert last.closed and last.token not in svc.images._versions
            svc._request_retry = original_policy
    finally:
        release.set()
        if media:
            media.close()
        client.delete()
        svc.managed_downloads = None
        svc.learning = original_learning
        if "original_policy" in locals():
            svc._request_retry = original_policy
        svc.close()


@pytest.mark.asyncio
async def test_history_sort_behind_first_page_is_not_a_reason_to_eject_open_author():
    v, s = history_view()
    # Open first, then rank another author ahead. The selected author still
    # matches, even when only the first author is shown in the overview.
    v.state._author_limit = 1
    v.state.sort_key = "view_count"
    s.learning.view_history_counts = {"101": 8, "202": 1}
    v.refresh_view_history()
    await v._history_refresh_task
    assert v.state.visible_authors[0].author_id == "1"
    assert v.state.selected_author_id == "2" and len(v.state.visible_pages) == 1


def test_archive_member_stamp_observes_selected_path_and_missing_member(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from pixivvault_nicegui import viewer_page_catalog as vc, author_storage as ast
    from pixivvault_nicegui.local_media_adapter import MediaUnavailable

    backing = tmp_path / "archive-metadata.txt"
    backing.write_text("scalar")
    binding = ("example.zip", ("scalar-member",))
    store = NS(binding=lambda *args: binding, checked_location=lambda *a: backing)
    owner = NS(author_storage=store)
    row = {"record": {"author_id": "1"}, "file": {"bytes": 3}}
    members = {"scalar-member": NS(filename="scalar-member", file_size=3, CRC=7, header_offset=0)}

    @contextmanager
    def archive(path):
        yield NS(getinfo=members.__getitem__, infolist=lambda: tuple(members.values()))

    monkeypatch.setattr(ast, "_open_archive", archive)
    first = vc._payload_stamp(owner, tmp_path, row, "a" * 64)
    members["scalar-member"].CRC = 9
    assert first != vc._payload_stamp(owner, tmp_path, row, "a" * 64)
    members.clear()
    with pytest.raises(MediaUnavailable):
        vc._payload_stamp(owner, tmp_path, row, "a" * 64)
    backing.rename(tmp_path / "offline.txt")
    with pytest.raises(FileNotFoundError):
        vc._payload_stamp(owner, tmp_path, row, "a" * 64)


def test_private_pin_denies_a_retired_owner_but_not_unrelated_publications(tmp_path, monkeypatch):
    from pixivvault_nicegui import viewer_page_catalog as vc
    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
    from pixivvault_nicegui.managed_download_catalog import ManagedDownloadCatalog
    from pixivvault_nicegui.local_media_adapter import MediaUnavailable

    svc = ApplicationServices.__new__(ApplicationServices)
    svc.closing = False
    owner = NS(root=tmp_path, closed=False, assert_page_visible=lambda *a: None)
    svc.managed_downloads = owner
    svc._native_saved_artworks = None
    svc.library = LibrarySnapshot(())
    reg = LibraryImageRegistry(NS(close=lambda: None))
    svc.images = reg
    base = ManagedDownloadCatalog(owner, ())
    tok = reg.publish(base, None)
    p = reg.acquire()
    part = None
    row = {
        "record": dict(
            author_id="8",
            page_count=3,
            title="",
            author_name="",
            created_at="",
            tags=[],
            illustration_type=0,
            x_restrict=0,
        ),
        "file": dict(bytes=1, width=1, height=1),
        "saved_at": "2026-12-25T00:00:00+00:00",
    }
    proof = vc.ViewerPagePin(owner, "101", "8", 2, 3, "a" * 64)
    monkeypatch.setattr(vc, "discover", lambda *a, **k: {"101": ((proof, row),)})
    monkeypatch.setattr(vc, "_checked_root", lambda o: tmp_path)
    monkeypatch.setattr(vc, "_manifest", lambda *args: (row, "a" * 64, None))
    try:
        snap, part = svc.read_partial_library(svc.library, p, vc.ViewerPageIndex(), lambda: False)
        assert snap.work_for_id("101").page_count == 1 and reg._current == tok
        assert part.url("101", 0, "thumb")
        reg.publish(ManagedDownloadCatalog(owner, ()), None)
        assert reg.shelf_is_current(part.token)
        svc.managed_downloads = None
        assert not reg.shelf_is_current(part.token)
        assert part.url("101", 0, "thumb") == ""
        with pytest.raises(MediaUnavailable):
            part.get("101", 0, "view")
    finally:
        if part:
            part.close()
        p.close()
        reg.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["leave", "close", "retire", "reenter", "cancel_task"])
async def test_late_worker_result_never_claims_retired_scope_and_does_not_leak_pin(ending):
    import threading
    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
    from pixivvault_nicegui.ui.partial_library_scope import PartialLibraryScope

    svc = ApplicationServices.__new__(ApplicationServices)
    svc.closing = False
    svc.library = LibrarySnapshot(())
    svc.managed_downloads = NS(closed=False)
    svc._managed_library_revision = 1
    reg = LibraryImageRegistry(NS(close=lambda: None))
    svc.images = reg
    source = NS(close=lambda: None)
    shared = reg.publish(source, None)
    view = NS(
        services=svc,
        active=True,
        closed=False,
        subview="downloaded",
        search_scope="library",
        _viewer_state=NS(viewer_open=False),
        _image_provider=reg.acquire(),
    )
    scheduled = []
    accepted = []
    block = threading.Event()
    release = threading.Event()

    def read(snap, pin, index, cancelled):
        if not scheduled:
            block.set()
            assert release.wait(6)
        # Model the race in which the last read completed before cancellation.
        child = reg.acquire_local_projection(pin, NS(complete_catalog=source, close=lambda: None))
        scheduled.append(child)
        return snap, child

    def install(**kwargs):
        _, _, pin, _ = kwargs["_projection"]
        accepted.append(pin.token)
        view._image_provider.close()
        view._image_provider = pin

    view.reload = install
    svc.read_partial_library = read
    scope = PartialLibraryScope(view)
    try:
        scope.enable(True)
        task = scope.task
        assert await asyncio.to_thread(block.wait, 5)
        if ending in ("leave", "reenter"):
            view.active = False
            scope.enable(False)
        if ending == "reenter":
            view.active = True
            scope.enable(True)
        if ending == "close":
            view.closed = True
            scope.close()
        if ending == "retire":
            svc._save_drain_admission = object()
        if ending == "cancel_task":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        release.set()
        if ending != "cancel_task":
            await asyncio.wait_for(task, 6)
        for _ in range(150):
            if scheduled and scheduled[0].closed and (ending != "reenter" or accepted):
                break
            await asyncio.sleep(0.01)
        assert scheduled[0].closed and scheduled[0].token not in reg._versions
        if ending == "reenter":
            assert len(scheduled) == 2 and accepted == [scheduled[1].token]
        else:
            assert accepted == []
    finally:
        release.set()
        scope.close()
        view._image_provider.close()
        assert set(reg._versions) == {shared}
        reg.close()
