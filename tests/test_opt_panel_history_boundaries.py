"""PV-OPT: close/reopen state and history append boundaries; synthetic inputs only."""
import pytest
from nicegui import Client, ui

from pixivvault_nicegui.recommendation_state import ORDER
from pixivvault_nicegui.ui.recommend_view import RecommendView
from test_parity_history_append import view, rendered


@pytest.mark.parametrize('close_while_busy', [False, True])
def test_closed_shelf_panel_does_not_keep_hidden_mutation_targets(close_while_busy):
    client = Client(ui.page('/_opt_closed_shelves'))
    try:
        with client:
            v = RecommendView.__new__(RecommendView)
            v.body, v._management_body = ui.column(), ui.column()
            with v.body:
                visible = ui.button('visible')
            v.settings_panel = ui.column()
            with v.settings_panel:
                v.order_rows = ui.column()
            v.settings_toggle = ui.button('settings')
            v.settings_panel.set_visibility(False)
            v.data = {'order': ORDER, 'writable':True, 'boosted': (('42', 'fixture'),)}
            v.busy = False
            v._busy_buttons = []
            v._order_controls_key = None
            v._toggle_settings()
            original = [b for b in v.order_rows.descendants() if isinstance(b, ui.button)]
            assert len(original) == 2 * len(ORDER)
            if close_while_busy:
                v.busy = True
                v._lock_rendered_buttons()
            v._toggle_settings()
            v.busy = True
            v._lock_rendered_buttons()
            hidden_touched = set(original).intersection(dict(v._busy_buttons))
            assert not hidden_touched, f'busy pass targeted {len(hidden_touched)} hidden reorder buttons'
            assert not list(v.order_rows.descendants()) and visible in dict(v._busy_buttons)
            assert not visible.enabled
            v.data = dict(v.data,order=tuple(reversed(ORDER)),writable=True)
            v._toggle_settings()
            fresh = [b for b in v.order_rows.descendants() if isinstance(b, ui.button)]
            assert fresh[0].props['data-testid'] == f'recommend-order-{ORDER[-1]}-up'
            assert all(not b.enabled for b in fresh)
            for b, enabled in v._busy_buttons:
                b.set_enabled(enabled)
            assert [b.enabled for b in fresh] == [False,True] + [True]*6 + [True,False]
            assert visible.enabled
    finally:
        client.delete()


@pytest.mark.parametrize('count',[0,1,49,50,51,99,100,101])
def test_history_page_boundaries_do_not_retain_ghosts_or_lose_rows(view,count):
    view.rows = view.rows[:count]
    view.render()
    first = rendered(view)
    assert len(first) == min(50,count)
    assert view.more.visible == (count>50)
    view.load_more()
    assert [r.props['data-work-id'] for r in rendered(view)] == [r['work_id'] for r in view.rows[:100]]
    if count>50:
        assert first == rendered(view)[:len(first)]
    assert view.more.visible == (count>100)
    view.load_more()
    assert len(rendered(view)) == count and len(view._list_labels) == count and not view.more.visible
