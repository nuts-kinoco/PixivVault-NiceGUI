import asyncio
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import pytest
from nicegui import background_tasks

from test_library_view import library  # noqa: F401
from pixivvault_nicegui.capacity_cache import CapacityCache
from pixivvault_nicegui.legacy_capacity import LegacyCapacityReader, LegacyCapacityService, MeasurementLease
from pixivvault_nicegui.library_models import LibrarySnapshot
from pixivvault_nicegui.library_state import LibraryState


@pytest.mark.asyncio
async def test_automatic_capacities_share_one_author_grid_publication(library, monkeypatch):
    view, services, _ = library
    expected = {author.author_id: 1024 for author in view.state.visible_authors}
    monkeypatch.setattr(services, 'legacy_capacity', SimpleNamespace(cached=lambda aid: (1, expected[aid])))
    monkeypatch.setattr(background_tasks, 'create', asyncio.create_task)
    view._legacy_restore_needed = False
    published = []
    publish = view.author_grid.publish

    def observe(cards, **kwargs):
        published.append({card['work_id']: card['capacity'] for card in cards})
        return publish(cards, **kwargs)

    async def without_thread(call, *args):
        return call(*args)

    monkeypatch.setattr(view.author_grid, 'publish', observe)
    monkeypatch.setattr(asyncio, 'to_thread', without_thread)
    view._schedule_unmeasured_capacity()
    await view._legacy_auto_task

    assert published == [{aid: '1.0 KiB' for aid in expected}]
    assert view.state.snapshot.author_capacities == expected


@pytest.mark.asyncio
async def test_search_reloads_concurrent_capacity_write_after_auto_measurement(library, tmp_path, monkeypatch):
    view, services, client = library
    monkeypatch.setattr(background_tasks, 'create', asyncio.create_task)
    author_id = '321'
    original = view.state.snapshot.works[0]
    work = replace(original, author_id=author_id,
                   artwork=replace(original.artwork, title='D6 capacity search', author_id=author_id))
    view.state = LibraryState(LibrarySnapshot((work,)))
    media = tmp_path / 'library'
    media.mkdir()
    author = media / f'Author({author_id})'
    author.mkdir()
    (author / 'disk.bin').write_bytes(b'X' * 1024)
    prefs = tmp_path / 'preferences'
    prefs.mkdir()
    cache = CapacityCache.open_owned(prefs)
    reader = LegacyCapacityReader(media)
    service = LegacyCapacityService(reader, cache)
    monkeypatch.setattr(services, 'legacy_capacity', service)
    started = Event()
    release = Event()
    scans = []
    measure = reader.measure
    notifications = []
    loop = asyncio.get_running_loop()
    call_later = loop.call_later

    def hold_notification(delay, callback, *args, context=None):
        if getattr(callback, '__qualname__', '').endswith('_measure_unmeasured_capacity.<locals>.show_progress'):
            assert delay == .09
            handle = asyncio.TimerHandle(loop.time() + delay, callback, args, loop, context)
            notifications.append((handle, callback))
            return handle
        return call_later(delay, callback, *args, context=context)

    def blocked_scan(aid):
        scans.append(aid)
        started.set()
        assert release.wait(5)
        return measure(aid)

    monkeypatch.setattr(reader, 'measure', blocked_scan)
    monkeypatch.setattr(loop, 'call_later', hold_notification)
    try:
        with client:
            view.render_authors()
            view._sync_panels()
            view._legacy_restore_needed = False
            view._schedule_unmeasured_capacity()
        worker = view._legacy_auto_task
        initial_enabled = view.capacity_button.enabled
        assert await asyncio.to_thread(started.wait, 5)
        # No progress or disk result has been published when search invalidates
        # the worker. A separate screen can commit during the search debounce.
        assert view.legacy_auto_capacity_status.text == ''
        with client:
            view.search('D6 capacity search')
        [(notice, show_progress)] = notifications
        show_progress()
        assert view.legacy_auto_capacity_status.text == ''
        after_search_enabled = view.capacity_button.enabled
        await view.measure_capacity()
        assert scans == [author_id]
        assert not initial_enabled
        assert not after_search_enabled
        assert MeasurementLease().publish(cache, {author_id: 2048}, {author_id: 0}) == {author_id: 2048}
        release.set()
        await worker
        assert notice.cancelled()
        assert service.cached(author_id) == (1, 2048)
        async with asyncio.timeout(3):
            while view._legacy_restore_needed:
                await asyncio.sleep(.01)
        assert view.author_cards[author_id]['capacity'] == '2.0 KiB'
        assert scans == [author_id]
        assert view.capacity_button.enabled

        with client:
            view.search('D6 capacity')
        assert view._search_capacity_delay is not None
        assert view.capacity_button.enabled
        await view.measure_capacity()
        assert service.cached(author_id) == (2, 1024)
        assert view.author_cards[author_id]['capacity'] == '1.0 KiB'
        assert scans == [author_id, author_id]

        with client:
            view.search('D6')
            view.close()
        assert view._search_capacity_delay is None
        async with asyncio.timeout(3):
            while view._legacy_restore_request is not None:
                await asyncio.sleep(.01)
        assert service.cached(author_id) == (2, 1024)
    finally:
        release.set()
        if view._legacy_auto_task is not None:
            await view._legacy_auto_task
        if view._search_capacity_delay is not None:
            view._search_capacity_delay.cancel()
        cache.close()
