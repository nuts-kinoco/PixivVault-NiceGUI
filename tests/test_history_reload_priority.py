"""History projection must preserve a disk refresh accepted during another open."""
import asyncio
from dataclasses import replace
from threading import Event

import pytest

from pixivvault_nicegui.library_models import LibraryWork
from pixivvault_nicegui.library_state import LibraryState
from test_history_visible_return import settled
from test_library_view import event_for
import pytest_asyncio
from nicegui import Client, ui
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.library_view import LibraryView


@pytest_asyncio.fixture
async def library():
    services = ApplicationServices(120)
    services.library = replace(services.library, works=tuple(w for w in services.library.works
                                                            if w.work_id != 'demo-0059'))
    client = Client(ui.page('/_history_disk_priority'))
    with client:
        view = LibraryView(services, navigation_view='downloaded')
    try:
        yield view, services, client
    finally:
        with client:
            view.close()
        client.delete()
        services.close()



@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['queued', 'computing'])
@pytest.mark.parametrize('change', ['add', 'remove', 'pages'])
async def test_disk_reload_survives_history_task_and_reopened_viewer(library, monkeypatch, phase, change):
    view, services, _ = library
    view.open_author('demo-author-01')
    view.more()
    page_limit = ((view.state.shown_page_count + view.state.page_size - 1)
                  // view.state.page_size) * view.state.page_size
    view.open_page('demo-0060', 2)
    view._image_loaded(event_for(view))
    original_snapshot = services.library
    history_snapshot = replace(original_snapshot, works=tuple(
        replace(w, view_count=w.view_count + 1) if w.work_id == 'demo-0060' else w
        for w in original_snapshot.works))
    services.library = history_snapshot
    target = next(w for w in original_snapshot.works if w.work_id == 'demo-0060')
    if change == 'add':
        # Reintroduce a synthetic work absent from the last visible library.
        art = replace(target.artwork, work_id='demo-0059', title='Newly saved', page_count=2)
        latest = replace(history_snapshot, works=history_snapshot.works + (LibraryWork(art, target.author_id),))
    elif change == 'remove':
        latest = replace(history_snapshot, works=tuple(w for w in history_snapshot.works
                                                      if w.work_id != target.work_id))
    else:
        latest = replace(history_snapshot, works=tuple(
            replace(w, artwork=replace(w.artwork, page_count=w.artwork.page_count + 1))
            if w.work_id == target.work_id else w for w in history_snapshot.works))
    entered, release = Event(), Event()
    original = LibraryState._refresh_matches
    def block(state):
        entered.set()
        assert release.wait(5)
        original(state)
    monkeypatch.setattr(LibraryState, '_refresh_matches', block)

    async def disk_snapshot():
        services.library = latest
        return latest
    monkeypatch.setattr(type(services), 'library_refresh_available', property(lambda _: True))
    monkeypatch.setattr(services, 'refresh_library_snapshot', disk_snapshot)
    try:
        view.refresh_view_history()
        view.close_viewer()
        if phase == 'computing':
            assert await asyncio.to_thread(entered.wait, 2)
        view.open_page('demo-0030', 0)
        assert view._viewer_state.selected_id == 'demo-0030'
        assert view._viewer_state.viewer_open
        # The product disk refresh entry point receives changed library content.
        await view.refresh_from_disk()
        assert view._reload_after_viewer and not view._history_only_after_viewer
        view.refresh_view_history()
        monkeypatch.setattr(LibraryState, '_refresh_matches', original)
        release.set()
        await settled(view)
        assert view._viewer_state.viewer_open
        # Closing consumes the full refresh, including the viewer's artwork set.
        view.close_viewer()
        await settled(view)
        assert view.state.snapshot is latest
        assert view.state.selected_author_id == target.author_id
        assert view.state.shown_page_count == min(page_limit, view.state.total_page_count)
        displayed = {a.work_id: a for a in view._viewer_state.artworks}
        expected = {w.work_id: w.artwork for w in latest.works}
        assert set(displayed) == set(expected)
        assert all(displayed[wid] == art for wid, art in expected.items())
        if change == 'add':
            assert displayed['demo-0059'].title == 'Newly saved'
            view.open_page('demo-0059', 0)
            assert view._viewer_state.selected_id == 'demo-0059'
        elif change == 'remove':
            assert target.work_id not in displayed
            view.open_page(target.work_id, 0)
            assert not view._viewer_state.viewer_open
        else:
            assert displayed[target.work_id].page_count == target.artwork.page_count + 1
            view.open_page(target.work_id, target.artwork.page_count)
            assert view._viewer_state.selected_page == target.artwork.page_count
        assert not view._reload_after_viewer
    finally:
        release.set()
        await settled(view)
