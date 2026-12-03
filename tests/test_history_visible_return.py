import asyncio
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import pytest
from test_library_view import library, event_for
from pixivvault_nicegui.library_state import LibraryState


async def settled(view):
    async with asyncio.timeout(5):
        while getattr(view, '_history_refresh_task', None) is not None:
            await asyncio.sleep(.001)


@pytest.mark.asyncio
async def test_history_return_keeps_page_usable_while_projection_waits(library, monkeypatch):
    view, services, _ = library
    view.open_author('demo-author-01')
    view.open_page('demo-0060', 2)
    view._image_loaded(event_for(view))
    services.library = replace(services.library, works=tuple(
        replace(w, view_count=w.view_count + 1) if w.work_id == 'demo-0060' else w
        for w in services.library.works))
    entered, release = Event(), Event()
    original = LibraryState._refresh_matches
    def blocked(state):
        entered.set()
        assert release.wait(3)
        original(state)
    monkeypatch.setattr(LibraryState, '_refresh_matches', blocked)
    try:
        view.refresh_view_history()
        view.close_viewer()
        assert not entered.is_set(), 'close must return before projection starts'
        assert await asyncio.to_thread(entered.wait, 2)
        view.open_page('demo-0060', 2)
        assert view._viewer_state.viewer_open
        release.set()
        await settled(view)
        assert view._viewer_state.viewer_open
        view.close_viewer()
        await settled(view)
        assert view.state.selected_author.view_count == sum(w.view_count for w in services.library.works
                                                           if w.author_id == 'demo-author-01')
        assert view.state.selected_author_id == 'demo-author-01'
        view.open_page('demo-0060', 2)
        assert view._viewer_state.selected_page == 2
    finally:
        release.set()
        await settled(view)

@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['clear', 'burst', 'filter', 'sort', 'navigate', 'retire'])
async def test_pending_projection_keeps_latest_navigation_and_history(library, monkeypatch, action):
    from pixivvault_nicegui.library_filters import LibraryFilters
    view, services, _ = library
    view.open_author('demo-author-01')
    view.more()
    limit = view.state.shown_page_count
    before = services.library
    services.library = replace(before, works=tuple(
        replace(w, view_count=100, artwork=replace(w.artwork, viewed=True))
        if w.author_id == 'demo-author-01' else w for w in before.works))
    entered, release = Event(), Event()
    original = LibraryState._refresh_matches
    def blocked(state):
        entered.set()
        assert release.wait(4)
        original(state)
    monkeypatch.setattr(LibraryState, '_refresh_matches', blocked)
    try:
        view.refresh_view_history()
        assert await asyncio.to_thread(entered.wait, 2)
        monkeypatch.setattr(LibraryState, '_refresh_matches', original)
        if action == 'clear':
            services.library = before
            view.refresh_view_history()
        elif action == 'burst':
            for count in range(101, 105):
                services.library = replace(before, works=tuple(
                    replace(w, view_count=count) if w.author_id == 'demo-author-01' else w
                    for w in before.works))
                view.refresh_view_history()
        elif action == 'filter':
            view.apply_filters(LibraryFilters(unread_only=True))
        elif action == 'sort':
            view.state.select_sort('last_backup')
        elif action == 'navigate':
            view.state.close_author()
            view.state.set_query('demo')
        else:
            view.close()
        release.set()
        await settled(view)
        if action == 'retire':
            assert view.closed
        elif action == 'clear':
            assert view.state.snapshot is before
            assert view.state.shown_page_count == limit
        else:
            assert view.state.snapshot is services.library_snapshot()
            if action == 'burst':
                assert view.state.selected_author.view_count == 104 * len(view.state.selected_author.works)
                assert view.state.shown_page_count == limit
            if action == 'filter':
                assert 'demo-author-01' not in [a.author_id for a in view.state.visible_authors]
            if action == 'sort':
                assert view.state.sort_key == 'last_backup'
            if action == 'navigate':
                assert view.state.query == 'demo' and view.state.selected_author_id is None
    finally:
        release.set()
        await settled(view)
