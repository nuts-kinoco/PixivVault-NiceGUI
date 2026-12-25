"""Cross-candidate contracts using existing demo metadata and receipt proofs only."""

import asyncio
from threading import Event, RLock
from types import SimpleNamespace

from nicegui import Client
import pytest

from pixivvault_nicegui.discovery_similarity import VerifiedSimilaritySearch
from pixivvault_nicegui.library_filters import LibraryFilters
from pixivvault_nicegui.managed_download_catalog import ManagedDownloadCatalog
from pixivvault_nicegui.native_profile_activation import NativeMediaStartup
from pixivvault_nicegui.native_saved_artworks import _PinnedArtworkRoutes
from pixivvault_nicegui.saved_media_guard import CORRUPT, PENDING, VERIFIED
from pixivvault_nicegui.similar_saved import SimilaritySourceError

from test_library_view import library  # noqa: F401


@pytest.mark.asyncio
async def test_spread_preload_cannot_publish_after_viewer_closes(library, monkeypatch):
    view, _, _ = library
    view.open_author('demo-author-01')
    view.open_page('demo-0060', 1)
    view._change_spread('viewer_layout', 'spread')
    view._spread_resize(SimpleNamespace(args=True))
    provider = view._image_provider
    entered, release = Event(), Event()
    candidates = []

    def warm(work, page, current):
        assert current()
        candidates.append((work, page))
        entered.set()
        assert release.wait(3)
        return True

    monkeypatch.setattr(provider, 'shelf_can_open', lambda _: True)
    monkeypatch.setattr(provider, 'shelf_is_current', lambda: True)
    monkeypatch.setattr(provider, 'warm_shelf_page', warm)
    monkeypatch.setattr(provider, 'shelf_view_url', lambda work, page, **_: f'/media/{work}/{page}/view.png')
    monkeypatch.setattr(Client, 'has_socket_connection', property(lambda _: True))

    view._image_loaded(SimpleNamespace(args=view._image_url))
    task = view._local_warm_task
    assert task is not None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        assert candidates == [('demo-0059', 0)]
        view.close_viewer(restore_focus=False)
    finally:
        release.set()
        await asyncio.wait_for(task, 3)
    assert view.viewer_image.props['local_preload_sources'] == []


@pytest.mark.asyncio
async def test_unread_tour_uses_foreground_view_and_retires_spread_events(library, monkeypatch):
    view, services, _ = library
    snapshot = services.library_snapshot()
    first, second = [work.work_id for work in snapshot.works if work.page_count >= 3][:2]
    displayed = []
    monkeypatch.setattr(services, '_unread_account', lambda: 'account')
    monkeypatch.setattr(services, 'new_unread_snapshot', lambda: (first, second))
    monkeypatch.setattr(services, 'verified_saved_first_page', lambda _: 1)
    monkeypatch.setattr(services, 'record_saved_display', displayed.append)
    monkeypatch.setattr(view, '_saved_display_identity', lambda work, page: (work, page))
    monkeypatch.setattr(view, '_load_displayed_ai_tags', lambda _: None)
    await view.start_new_unread_tour()
    assert view._viewer_state.selected_id == first
    assert view in services._foreground_viewers
    assert displayed == []
    view._change_spread('viewer_layout', 'spread')
    view._spread_resize(SimpleNamespace(args=True))
    first_image = SimpleNamespace(args=view._image_url)
    first_peer = SimpleNamespace(args=dict(owner=view.viewer_image.props['request_id'],
                                           source=view.viewer_image.props['pair_src'], status='ready'))
    view._spread_result(first_peer)
    assert displayed == []
    view._image_loaded(first_image)
    assert displayed == [(first, 1)]
    view._select_spread_page()
    assert view._spread_choice == 2
    view._spread_result(SimpleNamespace(args=dict(first_peer.args, status='wide', size=[120, 80])))
    assert view._spread_wide_pages == {2}

    view.move_work(1)
    async with asyncio.timeout(2):
        while view._viewer_state.selected_id != second:
            await asyncio.sleep(0)
    view._image_loaded(first_image)
    view._spread_result(first_peer)
    assert view._spread_wide_pages == set()
    assert view._spread_choice is None
    assert view._spread_sizes == {}
    assert view._spread_peer_result is None
    assert view in services._foreground_viewers
    assert displayed == [(first, 1)]
    view._image_loaded(SimpleNamespace(args=view._image_url))
    assert displayed == [(first, 1), (second, 1)]
    view.close_viewer(restore_focus=False)
    assert view not in services._foreground_viewers
    assert view._unread_tour is None


@pytest.mark.asyncio
@pytest.mark.parametrize('retained_routes', [False, True])
async def test_replacement_startup_pins_similarity_and_preload_to_its_own_receipt(library, retained_routes):
    _, services, _ = library
    library_snapshot = services.library_snapshot()
    work = library_snapshot.works[0].work_id
    old_proof = ('old-receipt', 'old-digest')
    new_proof = ('new-receipt', 'new-digest')

    async def start(generation):
        startup = NativeMediaStartup()
        proof = SimpleNamespace(receipts=((generation[0], {'work_id': work}, generation[1]),),
                                source_pages={work: (0,)}, revision=1)
        writer = SimpleNamespace(catalog_snapshot_tolerant=lambda **_: proof)
        owner = SimpleNamespace(closing=False, media_startup=startup, managed_downloads=writer)

        async def priority_refresh(*, priority_limit):
            writer._media_verification.mark('image', work, PENDING, generation=generation)
            return (), ()

        owner.refresh_library_snapshot_startup = priority_refresh
        await startup._recover(owner)
        return startup, owner

    old, retired = await start(old_proof)
    old.media_verification.finish_pending('image', work, old_proof, VERIFIED)
    assert old.settings_generation(retired) is old.media_verification

    startup, active = await start(new_proof)
    writer = active.managed_downloads
    checked_pages = []

    def rank(*_args, allowed_page_keys, **_kwargs):
        checked_pages.append(allowed_page_keys)
        return {'status': 'ok', 'results': []}

    search = VerifiedSimilaritySearch(SimpleNamespace(search=rank), writer, lambda: library_snapshot)
    catalog = ManagedDownloadCatalog.__new__(ManagedDownloadCatalog)
    catalog._lock = RLock()
    catalog._writer = (_PinnedArtworkRoutes({work: writer}, {old_proof: retired.managed_downloads,
                                                           new_proof: writer}, {})
                       if retained_routes else writer)
    catalog._entry = lambda *_: ((new_proof[0], {}, new_proof[1]), 0)

    assert old.settings_generation(active) is None
    assert startup.settings_generation(active) is None
    assert not catalog.preload_permitted(work, 0)
    assert not search.search(work, 1, LibraryFilters())['query_verified']
    startup.media_verification.finish_pending('image', work, old_proof, VERIFIED)
    assert not search.page_available(work, 1)
    startup.media_verification.mark('image', work, VERIFIED)
    assert not search.page_available(work, 1)
    assert not catalog.preload_permitted(work, 0)
    startup.media_verification.mark('image', work, PENDING, generation=new_proof)
    startup.media_verification.finish_pending('image', work, new_proof, VERIFIED)
    assert startup.settings_generation(active) is startup.media_verification
    assert catalog.preload_permitted(work, 0)
    assert search.search(work, 1, LibraryFilters())['query_verified']
    assert checked_pages == [set(), {(work, 1)}]

    def corrupt_during_ranking(*args, **kwargs):
        answer = rank(*args, **kwargs)
        startup.media_verification.mark('image', work, CORRUPT, generation=new_proof)
        return answer

    search.source.search = corrupt_during_ranking
    # A work damaged mid-search is dropped on retry, never admitted again.
    assert not search.search(work, 1, LibraryFilters())['query_verified']
    assert checked_pages[-1] == set()
    assert not catalog.preload_permitted(work, 0)
    assert not search.page_available(work, 1)
    assert startup.settings_generation(active) is startup.media_verification
