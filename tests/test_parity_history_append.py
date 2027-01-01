"""Exercise pagination on real server-side NiceGUI elements, with no browser or media."""
import asyncio
import json
from statistics import median, quantiles
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from nicegui import Client, core, ui
import pytest

from pixivvault_nicegui.ui.view_history_view import ViewHistoryView


@pytest.fixture
def view(monkeypatch):
    client = Client(ui.page('/_test_parity_history_list'))
    with client:
        parent = SimpleNamespace(services=SimpleNamespace(), root=ui.column(), active=True)
        history = ViewHistoryView(parent, SimpleNamespace())
        history.mode = 'list'
        history.opened = True
        history.rows = [dict(work_id=str(800001 + i), title=f'row-{i}', open_count=i + 1,
                             author_name=f'author-{i}', last_opened_at=None)
                        for i in range(500)]
        try:
            yield history
        finally:
            history.close()
            client.delete()


def rendered(view):
    return list(view.list_body.default_slot.children)


def child(row, testid):
    return next(e for e in row.descendants() if e.props.get('data-testid') == testid)


def test_page_50_to_500_builds_each_row_once(view):
    increments, milliseconds = [], []
    seen = set()
    for limit in range(50, 501, 50):
        start = perf_counter()
        (view.render if limit == 50 else view.load_more)()
        milliseconds.append(round((perf_counter() - start) * 1000, 3))
        rows = rendered(view)
        assert [e.props['data-work-id'] for e in rows] == [r['work_id'] for r in view.rows[:limit]]
        ids = {e.id for e in rows}
        increments.append(len(ids - seen))
        seen.update(ids)
        assert view.more.visible == (limit < 500)
    print('PAGINATION=' + json.dumps(dict(generated=increments, total=len(seen),
          server_render_ms=milliseconds, more_p50_ms=median(milliseconds[1:]),
          more_p95_ms=round(quantiles(milliseconds[1:], n=100, method='inclusive')[94], 3))))
    assert increments == [50] * 10


def test_existing_opener_focus_node_and_actions_are_preserved(view, monkeypatch):
    # Keep the actual bound button/click handlers; mock their destinations only.
    view.render()
    opener = child(rendered(view)[42], 'view-history-row-open')
    dropdown = child(view.dialog, 'toolbar-toggle-view-history')
    menu = child(view.dialog, 'toolbar-view-history')
    menu.props['open'] = True
    view.open_work = Mock()
    nav = Mock()
    monkeypatch.setattr(ui.navigate, 'to', nav)
    view.load_more()
    assert opener is child(rendered(view)[42], 'view-history-row-open')
    assert menu is child(view.dialog, 'toolbar-view-history') and menu.props['open']
    assert dropdown.props['aria-controls'] == child(view.dialog, 'toolbar-controls-view-history').html_id
    for index in (42, 85):
        row = rendered(view)[index]
        button = child(row, 'view-history-row-open')
        wid = view.rows[index]['work_id']
        assert button.props['data-work-id'] == wid
        click = next(e for e in button._event_listeners.values() if e.type == 'click')
        click.handler(SimpleNamespace())
        view.open_work.assert_called_with(wid)
        external = next(e for e in row.descendants() if 'pv-tone-b-history-external' in e.classes)
        click = next(e for e in external._event_listeners.values() if e.type == 'click')
        click.handler(SimpleNamespace())
        nav.assert_called_with(f'https://www.pixiv.net/artworks/{wid}', new_tab=True)


def test_refresh_return_and_append_keep_order_and_fresh_values(view):
    view.render()
    original = tuple(r['work_id'] for r in view.rows[:50])
    focused = child(rendered(view)[12], 'view-history-row-open')
    view._history_return_order = original
    revised = dict(view.rows.pop(12), open_count=777, title='revised', author_name='other',
                   discovery_verdict='superLike')
    view.rows.insert(0, revised)
    view.render()
    view.load_more()
    ids = [e.props['data-work-id'] for e in rendered(view)]
    assert ids == list(original) + [r['work_id'] for r in view.rows[50:100]]
    assert child(rendered(view)[12], 'view-history-row-open') is focused
    title, author, facts, badge = view._list_labels[original[12]]
    assert title.text == title.props['title'] == 'revised'
    assert author.text == 'other' and '777' in facts.text and badge.text == 'SuperLike'


@pytest.mark.parametrize('change', ['remove', 'swap', 'thumbnail', 'shrink', 'layout'])
def test_nonappend_changes_never_keep_stale_rows(view, change):
    view.render()
    old = rendered(view)[0]
    if change == 'remove':
        view.rows.pop(0)
    elif change == 'swap':
        view.rows[:2] = reversed(view.rows[:2])
    elif change == 'thumbnail':
        # Use only a local, never requested URL; this is a socketless client.
        view._thumbnail_sources = lambda rows: {rows[0]['work_id']: '/local-fixture.jpg'}
    elif change == 'shrink':
        view.shown = 10
    elif change == 'layout':
        view.toggle_layout()
        assert view.mode == 'grid' and not rendered(view)
        view.toggle_layout()
        assert view.mode == 'list'
    view.render()
    assert [e.props['data-work-id'] for e in rendered(view)] == [
        r['work_id'] for r in view.rows[:view.shown]]
    assert old is not rendered(view)[0]
    assert len(view._list_labels) == len(rendered(view))


@pytest.mark.asyncio
async def test_clear_still_requires_total_not_visible_and_clears_only_history(view, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    view.render()
    view.load_more()
    snapshot = view.rows
    view.storage.clear_view_history = AsyncMock()
    view.storage.view_history = AsyncMock(return_value=[])
    view.confirm.set_value('100')
    view.sync()
    assert not view.clear_button.enabled
    await view.clear()
    view.storage.clear_view_history.assert_not_awaited()
    view.confirm.set_value('500')
    view.sync()
    assert view.clear_button.enabled
    await view.clear()
    view.storage.clear_view_history.assert_awaited_once_with(snapshot)
    assert not rendered(view) and view.empty.visible and not view.more.visible

@pytest.mark.asyncio
async def test_local_viewer_and_return_keep_new_page_and_selected_work(view, monkeypatch):
    """Drive the real open_work/resume lifecycle; replace only media and the dialog client."""
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    view.timer.cancel()
    view.initial.cancel()
    rows = list(view.rows)
    view.storage.view_history = AsyncMock(side_effect=lambda: list(rows))
    view.parent.close_dialog_on_open = True
    view.parent.state = SimpleNamespace(generation=0)
    view.parent.discovery = None
    wid = rows[87]['work_id']
    fixture = SimpleNamespace(work_id=wid)
    view.parent.services.images = SimpleNamespace(local_url=lambda w, variant=None:
        '/fixture' if variant == 'view' and w == wid else None)
    view.parent.services.library_snapshot = lambda: SimpleNamespace(
        work_for_id=lambda w: SimpleNamespace(artwork=fixture) if w == wid else None)
    pin = Mock()
    view.parent.services.acquire_library_images = lambda: pin
    view._capture_scroll = AsyncMock(return_value=[1708])
    view.viewer.show = Mock()
    await view.open()
    view.load_more()
    ordered = tuple(r.props['data-work-id'] for r in rendered(view))
    await view.open_work(wid)
    shown = view.viewer.show.call_args
    assert shown.args[0].artwork is fixture and shown.kwargs['work_ids'] == ordered
    shown.args[0].close()
    pin.close.assert_called_once()
    resume = view._resume
    assert (resume['shown'], resume['mode'], resume['work_id'], resume['scroll']) == (100, 'list', wid, [1708])
    assert resume['return_order'] == ordered
    view.hide()
    # Simulate a successful local view increment moving the selected row to the top.
    revised = dict(rows.pop(87), title='returned', open_count=888)
    rows.insert(0, revised)
    await view._resume_history(resume)
    view._history_shown()
    assert view.dialog.value and view.opened and view.shown == 100
    assert tuple(r.props['data-work-id'] for r in rendered(view)) == ordered
    assert view._list_labels[wid][0].text == 'returned'
    view.load_more()
    assert [r.props['data-work-id'] for r in rendered(view)] == list(ordered) + [r['work_id'] for r in rows[100:150]]
