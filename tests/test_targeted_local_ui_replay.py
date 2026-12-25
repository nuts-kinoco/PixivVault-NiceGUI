"""Offline tests: local controls, DOM focus tokens and author-menu identities only."""
import asyncio
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace as NS

import pytest

from pixivvault_nicegui.ui.artwork_viewer import ArtworkViewer
from pixivvault_nicegui.ui.library_view import LibraryView
from pixivvault_nicegui.ui.recommend_view import RecommendView
from pixivvault_nicegui.ui.viewer_controller import ViewerController


def _local_view():
    view = LibraryView.__new__(LibraryView)
    view.closed = False
    view.active = True
    view.load_error = False
    view.subview = 'downloaded'
    view.search_scope = 'library'
    view.navigation_view = 'downloaded'
    view.search_input = NS(value='previous')
    view.state = NS(query='previous')
    def set_query(value):
        changed = view.state.query != value
        view.state.query = value
        return changed
    view.state.set_query = set_query
    view._invalidate_capacity = lambda: None
    view._request_serial = 0
    view._viewer_state = NS(viewer_open=False)
    view._bookmark_projection_pending = False
    view._clear_pages = lambda: None
    view._sync_panels = lambda: None
    view._restore_scroll = lambda *a, **kw: None
    view.authors_scroll = None
    view.services = NS()
    view.rendered_queries = []
    view.render_authors = lambda: view.rendered_queries.append(view.state.query)
    view._search_event_serial = 0
    return view


def test_enter_uses_current_input_and_rejects_late_older_input():
    view = _local_view()
    # The actual debounced server-side ui.input value has not caught up yet.
    view._submit_search(NS(args={'value': 'current', 'serial': 2}))
    assert view.state.query == 'current'
    assert view.rendered_queries == ['current']
    view._search_input_changed(NS(args={'value': 'previous', 'serial': 1}))
    view._search_input_changed(NS(args={'value': 'current', 'serial': 3}))
    assert view.state.query == 'current' and view.rendered_queries == ['current']
    view._search_input_changed(NS(args={'value': '', 'serial': 4}))
    assert view.state.query == '' and view.rendered_queries == ['current', '']


def _viewer_close_scripts(monkeypatch, *, unread):
    view = _local_view()
    view._bookmark_open_epoch = 0
    view._unread_tour = ('control-pass',) if unread else None
    view._unread_tour_owner = view._viewer_focus_page = None
    view._unread_tour_epoch = 0
    view._viewer_state.viewer_open = True
    view._viewer_state.selected_artwork = None
    view.state.selected_author_id = None
    view._remote_retired = view._reload_after_viewer = False
    view.new_unread_button = NS(html_id='library-new-unread-tour')
    scripts = []
    api = NS(root=NS(props=Props({'data-viewer-pending': 'false'}), html_id='viewer', classes=lambda **kw: None),
             has_opened=True, _is_open=True, reset_zoom=lambda: None,
             client=NS(_response_built=False), page=NS(after_state=scripts.append))
    api.focus_after_close = lambda target, **kw: ArtworkViewer.focus_after_close(api, target, **kw)
    view.viewer = api
    def parent_close(self, *, restore_focus=True):
        self._viewer_state.viewer_open = False
        ArtworkViewer.close(self.viewer, restore_focus=restore_focus)
    monkeypatch.setattr(ViewerController, 'close_viewer', parent_close)
    view.close_viewer()
    return scripts


class Props(dict):
    def __call__(self, _):
        pass


@pytest.mark.parametrize('unread,claimed,expected', [
    (True, False, 'library-new-unread-tour'),
    (True, True, 'other-control'),
    (False, False, 'generic-opener'),
])
def test_viewer_restores_exact_unread_tour_control_without_stealing_focus(monkeypatch, unread, claimed, expected):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node is unavailable for the offline DOM harness.')
    harness = Path(__file__).with_name('automation_free_focus_harness.cjs')
    focus_js = Path(__file__).parents[1] / 'src' / 'pixivvault_nicegui' / 'ui' / 'focus_recovery.js'
    proc = subprocess.run([node, str(harness), str(focus_js)], check=True, capture_output=True,
                          input=json.dumps(dict(scripts=_viewer_close_scripts(monkeypatch, unread=unread),
                                                claimed=claimed)), text=True, encoding='utf-8', timeout=8)
    assert json.loads(proc.stdout)['focus'] == expected



def test_actual_library_js_drops_debounced_old_value_and_ignores_ime_enter():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node is unavailable for the offline event harness.')
    events = {}
    view = _local_view()
    view.search_input = NS(html_id='lookup',
                           on=lambda event, _callback, *, js_handler: events.update({event: js_handler}))
    view._bind_search_input()
    js = """
    const {readFileSync}=require('node:fs'); const {createContext,runInContext}=require('node:vm');
    const code=JSON.parse(readFileSync(0,'utf8')); const log=[],frames=[];
    const field={value:'previous'};
    const host={matches:()=>false,querySelector:()=>field};
    const context=createContext({document:{getElementById:()=>host},emit:x=>log.push(x),
                                  requestAnimationFrame:cb=>frames.push(cb)});
    const change=runInContext('(' + code['update:model-value'] + ')',context);
    const send=runInContext('(' + code['keydown.enter'] + ')',context);
    const fire=()=>{while(frames.length)frames.shift()();};
    change('previous');
    field.value='current'; send({target:field, isComposing:true});
    send({target:field, keyCode:229}); send({target:field}); fire();
    change('current'); fire();
    field.value=''; change(null); fire();
    console.log(JSON.stringify(log));
    """
    proc = subprocess.run([node, '-e', js], check=True, capture_output=True,
                          input=json.dumps(events), text=True, encoding='utf-8', timeout=8)
    assert json.loads(proc.stdout) == [
        {'value': 'current', 'serial': 1},
        {'value': 'current', 'serial': 2},
        {'value': '', 'serial': 3},
    ]

def test_boost_updates_prior_author_menu_and_preserves_neighbor_shelf():
    # Bare routing labels for menus, not pages, assets, authors or works on disk.
    selected = NS(work_id='', author_id='selected-route', author_name='selected-route', tags=())
    neighbor = NS(work_id='', author_id='neighbor-route', author_name='neighbor-route', tags=())
    view = RecommendView.__new__(RecommendView)
    base = dict(order=('certain', 'latest', 'boosted'), writable=True, can_acquire=False,
                hidden_works=(), hidden_authors=(), collapsed=(), unavailable=(), errors={},
                trends=('material-marker',), boosted=(), sections={})
    view.data = base
    view._media = NS(projection_source_current=lambda: True)
    view._action_bindings = {'certain': (NS(records={'target': (selected, {})}),),
                             'latest': (NS(records={'neighbor': (neighbor, {})}),)}
    view._card_actions = NS(can_write=lambda: False)
    view.services = NS()
    view.epoch = 1
    view.closed = False
    view.active = True
    view._acquisition_refusal = None
    view._visual_display = None
    view._visual_binding = lambda: None
    view._sync_undo = lambda *_: None
    view._shelf_generations = {'certain': 1, 'latest': 1, 'boosted': 1}
    view.on_open = view.on_enqueue = view._on_search_tag = None
    action_calls = []
    view.boost = lambda aid, _name, enable, **_kw: action_calls.append((aid, enable))
    menu = {}
    redraws = []
    def label(kind, identity):
        _, entries = view._card_menu_entries(kind, identity, (kind, 1), view.data)
        return next(e for e in entries if e.key == 'boost')
    menu['certain'] = label('certain', selected)
    menu['latest'] = label('latest', neighbor)
    def render(*, shelves=(), **_):
        redraws.append(shelves)
        if 'certain' in shelves:
            menu['certain'] = label('certain', selected)
        if 'latest' in shelves:
            menu['latest'] = label('latest', neighbor)
    view.render = render
    assert menu['certain'].label == 'この作者をもっと見る'
    menu['certain'].on_click()
    assert action_calls == [('selected-route', True)]
    assert view._publish(dict(base, boosted=(('selected-route', ''),)), 1, None)
    assert menu['certain'].label == 'もっと見る登録を解除'
    assert menu['latest'].label == 'この作者をもっと見る'
    assert redraws == [('certain', 'boosted')]
    menu['certain'].on_click()
    assert action_calls == [('selected-route', True), ('selected-route', False)]
    assert view._publish(base, 1, None)
    assert menu['certain'].label == 'この作者をもっと見る'
    assert menu['latest'].label == 'この作者をもっと見る'
    assert redraws == [('certain', 'boosted'), ('certain', 'boosted')]


# Minimal comparison: isolated metadata, selection state and focus only.
@pytest.mark.parametrize("selector", ["posting_date", "age_restriction"])
def test_min_managed_receipt_filters_survive_catalog_reopen(selector):
    from pixivvault_nicegui.managed_download_catalog import build_managed_library
    from pixivvault_nicegui.library_filters import LibraryFilters

    def row(wid, date, limit):
        return (
            f"outputs/work-{wid}-" + "1" * 32 + "/receipt.json",
            dict(
                version=1,
                source="pixiv-original",
                work_id=wid,
                author_id="901",
                author_name="Test",
                title="Catalog test",
                tags=[],
                created_at=date,
                saved_at="2026-12-25T10:00:00+00:00",
                illustration_type=0,
                x_restrict=limit,
                page_count=1,
                files=[
                    dict(
                        name="page-1.png",
                        bytes=1,
                        sha256="0" * 64,
                        format="png",
                        width=1,
                        height=1,
                    )
                ],
            ),
            "a" * 64,
        )

    rows = (
        row("901", "2025-12-01", 0),
        row("902", "2025-12-02", 1),
        row("903", "", 0),
        row("904", "2025-12-03", 2),
    )
    for _ in range(2):
        snap, cat, _ = build_managed_library(NS(saved_receipts=lambda: rows))
        try:

            def ids(f):
                return {w.work_id for w in snap.works if f.matches_artwork(w.artwork)}

            if selector == "posting_date":
                assert ids(LibraryFilters(date_from="2025-12-01", date_to="2025-12-31")) == {
                    "901",
                    "902",
                    "904",
                }
            else:
                assert ids(LibraryFilters(include_r18=False)) == {"901", "903"}
        finally:
            cat.close()


@pytest.mark.parametrize(
    "state,reason,label,changed",
    [
        (True, "post_state_verified", "フォロー中", True),
        (False, "post_state_verified", "未フォロー", True),
        (True, "remote_state_observed", "フォロー中", False),
    ],
)
def test_min_follow_result_reports_verified_state_without_guessing_direction(state, reason, label, changed):
    from pixivvault_nicegui.ui.pixiv_action_request import observed_state_message

    result = NS(status="observed", remote_state=state, reason=reason)
    text = observed_state_message("follow", result)
    assert label in text
    assert ("操作後" in text) == changed
    assert "変更しました" not in text
    assert (
        observed_state_message(
            "follow",
            NS(status="observed", remote_state=None, reason="post_state_verified"),
        )
        == "Pixivの現在の状態を確認しました。"
    )


@pytest.mark.asyncio
async def test_min_changed_duplicate_selection_during_planning_never_publishes_stale_count(
    monkeypatch,
):
    from pixivvault_nicegui.ui import duplicate_view as mod

    view = mod.DuplicateView.__new__(mod.DuplicateView)
    view.closed = False
    view.active = True
    view.busy = False
    view.generation = 1
    view.selection_revision = 2
    view._updating_selection_boxes = False
    view.scan_result = object()
    view.selections = {"g": {"first", "second"}}
    view.query = ""
    view.sync = lambda: None
    view.source = NS(plan=lambda *args: None)
    labels = []
    view.update_summary = lambda: labels.append(len(view.selections["g"]))
    view.summary = NS(set_text=labels.append)
    view.notice = NS(set_text=lambda text: None)
    monkeypatch.setattr(mod, "validate_selection", lambda *args: None)

    async def slow(*args):
        view.toggle("g", "first", False, 2)
        return NS(remaining=["g"], items=["first", "second"], bytes_count=2)

    monkeypatch.setattr(asyncio, "to_thread", slow)
    await view.plan()
    assert view._selected() == {"g": frozenset({"second"})}
    assert labels == [1]


@pytest.mark.asyncio
async def test_min_unread_tour_last_item_retains_origin_until_blur():
    from pixivvault_nicegui.ui.library_view import LibraryView

    view = LibraryView.__new__(LibraryView)
    view._new_unread_request = 0
    view.closed = False
    view.active = True
    view._save_generation_retired = lambda: False
    view.services = NS(_unread_account=lambda: "a", new_unread_snapshot=lambda: ())
    view._unread_tour = ("11", "12")
    view._unread_tour_owner = "a"
    view._new_unread_enabled = False
    view.new_unread_filter = NS(set_text=lambda v: None, enable=lambda: None)
    view.new_unread_tooltip = NS(set_visibility=lambda b: None)
    states = []
    view.new_unread_button = NS(set_enabled=states.append, disable=lambda: states.append(False))
    await view._refresh_new_unread()
    assert states[-1] is True  # must be focusable when Esc returns to the tour launcher
    view._unread_tour = None
    view._unread_tour_owner = None
    view._release_unread_tour_focus()
    assert states[-1] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [True, False])
async def test_min_viewer_follow_receipt_renders_result_of_readback(monkeypatch, state):
    from nicegui import Client, ui
    from pixivvault_nicegui.ui import pixiv_action_buttons as module

    class Actions:
        cached_verified_account_id = "900"

        def state(self, *args):
            return NS(pending=False, unknown=False, observed=self.following)

    actions = Actions()
    actions.following = not state

    class Request:
        def __init__(self, services, current):
            self.actions = actions
            self.account = "900"
            self.cancelled = lambda: not current()

        async def verify_account(self):
            return self.account

        async def submit(self, intent, **unused):
            assert intent.action == ("follow" if state else "unfollow")
            actions.following = state
            return NS(
                status="observed",
                remote_state=state,
                reason="post_state_verified",
                local_warning=False,
            )

    monkeypatch.setattr(module, "PixivActionRequest", Request)
    client = Client(ui.page("/_uc_fix1_follow_result"))
    try:
        with client:
            controls = module.PixivActionButtons(NS(closing=False, pixiv_actions=actions))
            controls.bind("901", "905")
            token = controls.follow.props["data-action-token"]
            assert await controls.click("follow", token)
            assert ("フォロー中" if state else "未フォロー") in controls.notice.text
            assert "操作後" in controls.notice.text
            controls.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_min_card_follow_receipt_reports_result_without_second_write(monkeypatch):
    from pixivvault_nicegui.ui import card_actions as module

    messages = []
    calls = []

    class Request:
        def __init__(self, services, current):
            self.actions = NS(state=lambda *a: None)
            self.account = "900"
            self.cancelled = lambda: False

        async def verify_account(self):
            return self.account

        async def submit(self, intent, **unused):
            calls.append(intent.action)
            return NS(status="observed", remote_state=True, reason="post_state_verified")

    monkeypatch.setattr(module, "PixivActionRequest", Request)
    cards = module.CardActions(NS(), messages.append, lambda: True)
    assert await cards.follow("905")
    assert calls == ["follow"] and "フォロー中" in messages[-1]


@pytest.mark.asyncio
async def test_min_duplicate_confirmation_drops_changed_selection_before_open(monkeypatch):
    from pixivvault_nicegui.ui import duplicate_view as mod

    view = mod.DuplicateView.__new__(mod.DuplicateView)
    view.closed = False
    view.active = True
    view.busy = False
    view.mode = "near"
    view.generation = 1
    view.selection_revision = 2
    view._updating_selection_boxes = False
    view.scan_result = object()
    view.selections = {"g": {"first", "second"}}
    view.query = ""
    view.sync = lambda: None
    view.source = NS(plan=lambda *args: None)
    view._confirmation = None
    view.update_summary = lambda: None
    notices = []
    view.notice = NS(set_text=notices.append)
    view.move_button = object()
    monkeypatch.setattr(mod, "validate_selection", lambda *args: None)

    async def planning(*args):
        view.toggle("g", "first", False, 2)
        return NS(mutation_allowed=True)

    monkeypatch.setattr(asyncio, "to_thread", planning)
    await view.confirm()
    assert view._selected() == {"g": frozenset({"second"})}
    assert view._confirmation is None and not view.busy
    assert len(notices) == 1 and "もう一度確認" in notices[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("claimed", [False, True])
async def test_min_unread_navigation_close_and_late_empty_count_restore_focus(monkeypatch, claimed):
    # Exercise the page switch, close and delayed final read notification
    # together; the prior smoke harness never modelled a disabled opener.
    import json
    import shutil
    import subprocess
    from pathlib import Path
    from pixivvault_nicegui.ui.artwork_viewer import ArtworkViewer
    from pixivvault_nicegui.ui.viewer_controller import ViewerController

    node = shutil.which("node")
    if node is None:
        pytest.skip("offline DOM replay needs Node")
    view = _local_view()
    view._bookmark_open_epoch = 0
    view._unread_tour = ("11", "12")
    view._unread_tour_owner = "owner"
    view._unread_tour_epoch = 0
    view._new_unread_request = 0
    view._new_unread_enabled = False
    view._save_generation_retired = lambda: False
    view._viewer_focus_page = None
    view._remote_retired = view._reload_after_viewer = False
    view.services = NS(_unread_account=lambda: "owner", new_unread_snapshot=lambda: ())
    view.new_unread_filter = NS(set_text=lambda x: None, enable=lambda: None)
    view.new_unread_tooltip = NS(set_visibility=lambda x: None)

    class Button:
        html_id = "library-new-unread-tour"
        enabled = True

        def set_enabled(self, x):
            self.enabled = x

        def disable(self):
            self.enabled = False

    view.new_unread_button = Button()
    view._viewer_state.viewer_open = True
    view._viewer_state.selected_artwork = None
    view.state.selected_author_id = None
    visited = []

    async def opened(wid, epoch):
        visited.append(wid)

    view._open_unread_tour_work = opened
    view._open_viewer_work("12")
    await asyncio.sleep(0)
    assert visited == ["12"]
    scripts = []
    api = NS(
        root=NS(
            props=Props({"data-viewer-pending": "false"}),
            html_id="viewer",
            classes=lambda **kw: None,
        ),
        has_opened=True,
        _is_open=True,
        reset_zoom=lambda: None,
        client=NS(_response_built=False),
        page=NS(after_state=scripts.append),
    )
    api.focus_after_close = lambda target, **kw: ArtworkViewer.focus_after_close(api, target, **kw)
    view.viewer = api

    def parent_close(self, *, restore_focus=True):
        self._viewer_state.viewer_open = False
        ArtworkViewer.close(self.viewer, restore_focus=restore_focus)

    monkeypatch.setattr(ViewerController, "close_viewer", parent_close)
    view.close_viewer()
    await view._refresh_new_unread()  # final mark-read arrives after Esc
    harness = Path(__file__).with_name("automation_free_focus_harness.cjs")
    js = Path(__file__).parents[1] / "src" / "pixivvault_nicegui" / "ui" / "focus_recovery.js"
    proc = subprocess.run(
        [node, str(harness), str(js)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf8",
        timeout=8,
        input=json.dumps(
            dict(
                scripts=scripts,
                claimed=claimed,
                tourDisabled=not view.new_unread_button.enabled,
                observeFocus=True,
            )
        ),
    )
    outcome=json.loads(proc.stdout)
    assert outcome["events"] == ([[view.new_unread_button.html_id, "pv-return-missed"]] if claimed else [])
    if claimed:
        view._release_unread_tour_focus()
        assert not view.new_unread_button.enabled
    assert outcome["focus"] == (
        "other-control" if claimed else "library-new-unread-tour"
    )


def test_min_b25_hierarchy_button_updates_layout_used_by_single_work():
    from pixivvault_nicegui.services import ApplicationServices

    p = {}
    svc = ApplicationServices.__new__(ApplicationServices)
    svc.preferences = NS(get_setting=p.get, set_setting=p.__setitem__)
    for val in (True, False):
        svc.set_bookmark_layout(hierarchical=val)
        assert p.get("use_work_folder", "0") == ("1" if val else "0")
        # Use the already-existing member-name builder, not a real save or image.
        from pixivvault_nicegui.author_storage import artwork_sources
        receipt = dict(work_id="900", title="Scalar", page_count=1, files=[
            dict(name="page-1.png", bytes=1, format="png", sha256="0"*64)])
        member = artwork_sources(Path("."), receipt, ("https://i.pximg.net/inert.png",) if val else ())
        assert ("/" in member[0].name) is val


def test_min_c18_single_page_author_navigation_names_works_without_changing_edges():
    from pixivvault_nicegui.models import Artwork
    from pixivvault_nicegui.ui.library_view import LibraryView

    view = LibraryView.__new__(LibraryView)
    art = Artwork("900", "Scalar", "Test", page_count=1)
    view._viewer_state = NS(viewer_open=True, selected_artwork=art)
    view.subview = "downloaded"
    view._author_viewer_position = lambda: ((0, 1), 0)
    view._shown_spread = lambda: (0,)
    view._page_navigation_edges = lambda group: (True, False, True)

    def btn():
        return NS(
            props={"aria-label": "次のページ"},
            set_enabled=lambda v: None,
            set_visibility=lambda v: None,
        )

    view.previous_page, view.next_page = btn(), btn()
    view.viewer = NS(
        previous_page=view.previous_page,
        next_page=view.next_page,
        set_navigation_labels=lambda a, b: (
            view.previous_page.props.update({"aria-label": a}),
            view.next_page.props.update({"aria-label": b}),
        ),
    )
    view._sync_page_navigation()
    assert [b.props["aria-label"] for b in (view.previous_page, view.next_page)] == [
        "前の作品",
        "次の作品",
    ]
