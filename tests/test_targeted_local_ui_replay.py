"""Offline tests: local controls, DOM focus tokens and author-menu identities only."""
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