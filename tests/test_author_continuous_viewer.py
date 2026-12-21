from types import SimpleNamespace
from dataclasses import replace
import asyncio
from threading import Event

import pytest

from test_library_view import library  # noqa: F401


@pytest.mark.asyncio
async def test_author_boundary_moves_forward_and_back_and_rejects_stale_load(library):
    view, _, _ = library
    view.open_author('demo-author-01')
    pages = view.state._pages
    first = pages[0].key
    boundary = next(i for i, page in enumerate(pages) if page.work.work_id != first[0])
    last_first = pages[boundary - 1].key
    next_first = pages[boundary].key
    view.open_page(*last_first)
    stale = SimpleNamespace(args=view._image_url)
    assert view.next_page.enabled
    view.move_page(1)
    assert (view._viewer_state.selected_id, view._viewer_state.selected_page) == next_first
    current = view._image_url
    view._image_loaded(stale)
    assert view._image_url == current and view._decoded_identity is None
    view.move_page(-1)
    assert (view._viewer_state.selected_id, view._viewer_state.selected_page) == last_first


@pytest.mark.asyncio
async def test_author_sequence_reaches_unrendered_pages_and_stops_at_ends(library):
    view, _, _ = library
    view.open_author('demo-author-01')
    pages = view.state._pages
    view.open_page(*pages[0].key)
    assert not view.previous_page.enabled
    view.move_page(-1)
    assert (view._viewer_state.selected_id, view._viewer_state.selected_page) == pages[0].key
    for expected in pages[1:]:
        view.move_page(1)
        assert (view._viewer_state.selected_id, view._viewer_state.selected_page) == expected.key
    assert not view.next_page.enabled
    view.move_page(1)
    assert (view._viewer_state.selected_id, view._viewer_state.selected_page) == pages[-1].key


@pytest.mark.asyncio
async def test_non_author_viewer_keeps_work_boundary(library):
    view, _, _ = library
    view.open_saved_work('demo-0060', 3)
    selected = view._viewer_state.selected_id
    view.move_page(1)
    assert (view._viewer_state.selected_id, view._viewer_state.selected_page) == (selected, 2)


@pytest.mark.asyncio
async def test_unavailable_neighbor_stops_with_recovery_message(library, monkeypatch):
    view, _, _ = library
    view.open_author('demo-author-01')
    pages = view.state._pages
    boundary = next(i for i, page in enumerate(pages) if page.work.work_id != pages[0].work.work_id)
    view.open_page(*pages[boundary - 1].key)
    blocked = pages[boundary].work.work_id
    original = view._image_provider.can_open
    monkeypatch.setattr(view._image_provider, 'can_open', lambda wid: False if wid == blocked else original(wid))
    stale = SimpleNamespace(args=view._image_url)
    view.move_page(1)
    assert (view._viewer_state.selected_id, view._viewer_state.selected_page) == pages[boundary - 1].key
    assert '再読込' in view.image_status.text
    view._image_loaded(stale)
    assert '再読込' in view.image_status.text


@pytest.mark.asyncio
async def test_animation_counts_as_one_screen(library):
    view, _, _ = library
    view.open_author('demo-author-01')
    pages = view.state._pages
    first = pages[0].work
    assert first.page_count > 1
    animation = replace(first, work_type='ugoira')
    view.state._pages = tuple(replace(page, work=animation) if page.work.work_id == first.work_id else page
                              for page in pages)
    view.open_page(*pages[0].key)
    view.move_page(1)
    following = next(page for page in pages if page.work.work_id != first.work_id)
    assert (view._viewer_state.selected_id, view._viewer_state.selected_page) == following.key
    view.move_page(-1)
    assert (view._viewer_state.selected_id, view._viewer_state.selected_page) == (first.work_id, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize('empty', [False, True])
async def test_unknown_pages_resolve_or_stop_without_skipping(library, monkeypatch, empty):
    view, _, _ = library
    view.open_author('demo-author-01')
    pages = view.state._pages
    boundary = next(i for i, page in enumerate(pages) if page.work.work_id != pages[0].work.work_id)
    view.open_page(*pages[boundary - 1].key)
    target = pages[boundary].work.artwork
    original = view._image_provider.needs_metadata
    monkeypatch.setattr(view._image_provider, 'needs_metadata', lambda wid: wid == target.work_id or original(wid))
    def prepare(wid):
        assert wid == target.work_id
        if empty:
            raise RuntimeError('invalid page count')
        return replace(target, page_count=2)
    monkeypatch.setattr(view._image_provider, 'prepare_artwork', prepare)
    view.move_page(1)
    await view._author_transition
    if empty:
        assert view._viewer_state.selected_id == pages[boundary - 1].work.work_id
        assert '再試行' in view.image_status.text
    else:
        assert (view._viewer_state.selected_id, view._viewer_state.selected_page) == (target.work_id, 0)
        view.move_page(1)
        assert view._viewer_state.selected_page == 1


@pytest.mark.asyncio
async def test_late_unknown_result_cannot_replace_new_selection(library, monkeypatch):
    view, _, _ = library
    view.open_author('demo-author-01')
    pages = view.state._pages
    boundary = next(i for i, page in enumerate(pages) if page.work.work_id != pages[0].work.work_id)
    view.open_page(*pages[boundary - 1].key)
    target = pages[boundary].work.artwork
    entered, release = Event(), Event()
    monkeypatch.setattr(view._image_provider, 'needs_metadata', lambda wid: wid == target.work_id)
    def prepare(_):
        entered.set()
        release.wait(5)
        return replace(target, page_count=2)
    monkeypatch.setattr(view._image_provider, 'prepare_artwork', prepare)
    view.move_page(1)
    task = view._author_transition
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        view.open_page(*pages[0].key)
        selected = (view._viewer_state.selected_id, view._viewer_state.selected_page)
    finally:
        release.set()
        await task
    assert (view._viewer_state.selected_id, view._viewer_state.selected_page) == selected


@pytest.mark.asyncio
async def test_borrowed_page_resolution_uses_last_page_on_backward_crossing(library):
    view, _, _ = library
    view.open_author('demo-author-01')
    pages = view.state._pages
    boundary = next(i for i, page in enumerate(pages) if page.work.work_id != pages[0].work.work_id)
    view.open_page(*pages[boundary].key)
    view.move_page(-1)
    previous = view._viewer_state.selected_artwork
    view._author_backward_open = (previous.work_id, view._open_serial)
    resolved = replace(previous, page_count=4)
    view._viewer_state.resolve_selected_artwork(resolved)
    view._stage2_author_pages_resolved(resolved)
    assert view._viewer_state.selected_page == 3
    ordered, index = view._author_viewer_position()
    assert ordered[index].key == (previous.work_id, 3)
