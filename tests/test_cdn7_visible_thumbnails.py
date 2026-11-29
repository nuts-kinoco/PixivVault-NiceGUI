"""Use the real list views, catalog and STOP-scoped reader with an offline CDN."""
import asyncio
from io import BytesIO
from threading import Event, Lock

from nicegui import Client, core, ui
from PIL import Image
import pytest

from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui.bookmark_state import BookmarkState
from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
from pixivvault_nicegui.library_models import LibrarySnapshot
from pixivvault_nicegui.recommendation_state import RecommendationGroup, RecommendationSnapshot, RecommendationWork
from pixivvault_nicegui.remote_media import RemoteBookmarkImages
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.shared_image_cache import SharedImageCache
from pixivvault_nicegui.ui.bookmark_view import BookmarkView
from pixivvault_nicegui.ui.gallery import GalleryView
from pixivvault_nicegui.ui.library_view import LibraryView
from test_ac_library_search_20261119 import until
from test_fix_notice_round7_20261122 import linked_owners
from test_fix_notice_round9_20261122 import guarded_reader
from test_p3_viewer_author import services
from test_x_ctx_recommend_20261118 import make, open_view


async def drain_prefetch(registry):
    queue = registry._thumbnail_prefetch
    async def wait_for_idle():
        while True:
            with queue.lock:
                work = tuple(queue.workers)
            if not work:
                return
            await asyncio.gather(*(asyncio.wrap_future(f) for f in work))

    await asyncio.wait_for(wait_for_idle(), 15)


def png():
    image = BytesIO()
    Image.new('RGB', (16, 16)).save(image, format='PNG')
    return image.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize('screen', ('bookmarks', 'gallery'))
async def test_cdn_fetches_only_the_original_fifty_card_slices(tmp_path, screen):
    payload = png()
    sent = []
    lock = Lock()
    leave_started, release_leave = Event(), Event()
    records = tuple(
        RemoteBookmark(str(wid), 'illustration', 'show', 'match' if wid > 1000 else 'unfiltered',
                       '55', 'Author', (), f'https://i.pximg.net/generated/{wid}.png', '', 1, 0, 0)
        for wid in range(1, 2201))
    artworks = tuple(record.as_artwork() for record in records)

    def wire(request, *_):
        wid = int(request.full_url.rsplit('/', 1)[-1].split('.')[0])
        with lock:
            sent.append(wid)
            if wid >= 1051:
                leave_started.set()
        if wid >= 1051:
            assert release_leave.wait(8)
        return payload

    local, shared, credential = linked_owners(tmp_path)
    with guarded_reader(local, shared, credential, wire) as reader:
        cache = SharedImageCache(max_bytes=1024 * 1024)
        registry = LibraryImageRegistry(RemoteBookmarkImages(reader, ()), shared_cache=cache)
        pin = registry.acquire_catalog(RemoteBookmarkImages(reader, records))
        client = Client(ui.page(f'/_visible_cdn_{screen}'))
        service = services(reader)
        service.images, service.artworks = pin, artworks
        entered_ids = []

        def prefetch(ids):
            if ids is None:
                registry.cancel_thumbnail_prefetch(view)
            else:
                snapshot = tuple(ids)
                entered_ids.append(snapshot)
                pin.prefetch_thumbnails(view, snapshot, bookmark=True)

        def check(queue_start, network_start, shown_first, shown_last, new_first):
            expected = tuple(range(shown_first, shown_last + 1))
            assert tuple(map(int, view.cards)) == expected
            if screen == 'bookmarks':
                assert tuple(map(int, entered_ids[queue_start])) == expected
            assert sorted(sent[network_start:]) == list(range(new_first, shown_last + 1))

        try:
            with client:
                if screen == 'bookmarks':
                    view = BookmarkView(BookmarkState(cached_remote=artworks),
                                        prefetch_images=prefetch, image_url=pin.bookmark_url)
                    activate = view.set_active
                    view.render()
                else:
                    view = GalleryView(service)
                    activate = view.set_viewer_active
                    activate(True)
                # Use the original shown_count and append_from slices as the
                # oracle: Flet library_tab.py starts at 50 and adds 50.
                if screen == 'bookmarks':
                    assert len(entered_ids[0]) == 50
                else:
                    with registry._thumbnail_prefetch.lock:
                        assert len(registry._thumbnail_prefetch.lists[view].pending) <= 50
                await drain_prefetch(registry)
                check(0, 0, 1, 50, 1)
                view.more()
                await drain_prefetch(registry)
                check(1, 50, 1, 100, 51)
                view.search('match')
                await drain_prefetch(registry)
                check(2, 100, 1001, 1050, 1001)
                view.more()
                assert await asyncio.to_thread(leave_started.wait, 5)
                activate(False)
                with lock:
                    at_leave = len(sent)
                release_leave.set()
                await drain_prefetch(registry)
                assert at_leave <= 158
                assert len(sent) == at_leave
                assert set(sent[150:]).issubset(range(1051, 1101))
                activate(True)
                await drain_prefetch(registry)
                assert sorted(sent) == [*range(1, 101), *range(1001, 1101)]
                view.close()
        finally:
            release_leave.set()
            await drain_prefetch(registry)
            client.delete()
            pin.close()
            registry.close()
            cache.close()
        assert shared.preview_uncertain_get_recovery() is None


@pytest.mark.asyncio
async def test_standalone_bookmarks_do_not_prefetch_the_entire_initial_cache(tmp_path):
    local, shared, credential = linked_owners(tmp_path)
    payload, sent = png(), []
    records = tuple(
        RemoteBookmark(str(wid), 'illustration', 'show', str(wid), '55', 'Author', (),
                       f'https://i.pximg.net/generated/{wid}.png', '', 1, 0, 0)
        for wid in range(1, 2201))

    def wire(request, *_):
        sent.append(int(request.full_url.rsplit('/', 1)[1].split('.')[0]))
        return payload

    client = Client(ui.page('/_cdn_standalone_bookmarks'))
    with guarded_reader(local, shared, credential, wire) as reader:
        service = ApplicationServices(live_client=reader, managed_network_stop_scope=local,
                                      shared_network_stop_scope=shared)
        try:
            service.library = LibrarySnapshot(())
            service._cached_remote_bookmarks = tuple(record.as_artwork() for record in records)
            service._remote_records = records
            service._publish_images(service.library, records)
            with client:
                host = LibraryView(service, navigation_view='bookmarks', opening_bookmarks=True)
                host.set_active(True)
                queue = service.images._thumbnail_prefetch
                with queue.lock:
                    visible = queue.lists[host, 'bookmarks'].visible
                assert set(map(int, visible)) == set(range(1, 51))
                assert tuple(map(int, host.bookmarks.cards)) == tuple(range(1, 51))
                await drain_prefetch(service.images)
                assert sorted(sent) == list(range(1, 51))
                host.close()
        finally:
            client.delete()
            service.close()
        assert shared.preview_uncertain_get_recovery() is None


@pytest.mark.asyncio
async def test_filter_revokes_removed_thumbnail_already_waiting_on_admission(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from time import monotonic

    local, shared, credential = linked_owners(tmp_path)
    api_sent, release, thumbnail_queued = Event(), Event(), Event()
    sent = []
    payload = png()

    def wire(request, *_):
        sent.append(request.full_url)
        if request.full_url == 'https://www.pixiv.net/':
            api_sent.set()
            assert release.wait(8)
        return payload

    with guarded_reader(local, shared, credential, wire) as reader, ThreadPoolExecutor(1) as executor:
        records = tuple(RemoteBookmark(str(wid), 'illustration', 'show', str(wid), '55', '', (),
                                      f'https://i.pximg.net/generated/{wid}.png', '', 1, 0, 0)
                        for wid in range(1, 3))
        registry = LibraryImageRegistry(RemoteBookmarkImages(reader, ()))
        pin = registry.acquire_catalog(RemoteBookmarkImages(reader, records))
        owner = object()
        join = reader._transport.cdn._join

        def joined(deadline):
            result = join(deadline)
            thumbnail_queued.set()
            return result

        monkeypatch.setattr(reader._transport.cdn, '_join', joined)
        read = executor.submit(reader._get, 'home', 'https://www.pixiv.net/', deadline=monotonic() + 15)
        try:
            assert await asyncio.to_thread(api_sent.wait, 4)
            pin.prefetch_thumbnails(owner, ('1',))
            assert await asyncio.to_thread(thumbnail_queued.wait, 4)
            pin.prefetch_thumbnails(owner, ('2',))
            release.set()
            assert read.result(5) == payload
            await drain_prefetch(registry)
            assert sent == ['https://www.pixiv.net/', records[1].thumbnail]
        finally:
            release.set()
            pin.close()
            registry.close()
        assert shared.preview_uncertain_get_recovery() is None


@pytest.mark.asyncio
async def test_library_pixiv_results_warm_the_displayed_author_covers_only(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    payload = png()
    sent = []

    class Search:
        def status(self):
            return {'open': True, 'mode': 'nana7mi', 'transport_available': True}

        def search(self, query, *_args, **_kwargs):
            start = 1101 if query == 'filtered' else 1
            return {'illusts': [
                {'id': str(wid), 'title': query, 'user': {'id': str(3000 + wid), 'name': f'Author {wid:04}'},
                 'tags': [{'name': query}], 'type': 'illust', 'x_restrict': 0, 'page_count': 1,
                 'image_urls': {'medium': f'https://i.pximg.net/generated/{wid}.png'}}
                for wid in range(start, 2201)]}

    def wire(request, *_):
        sent.append(request.full_url.rsplit('/', 1)[1].split('.')[0])
        return payload

    local, shared, credential = linked_owners(tmp_path)
    client = Client(ui.page('/_cdn_visible_library'))
    with guarded_reader(local, shared, credential, wire) as reader:
        service = ApplicationServices(live_client=reader, managed_network_stop_scope=local,
                                      shared_network_stop_scope=shared)
        service.external_vault = Search()
        service.library = LibrarySnapshot(())
        registry = service.images
        try:
            with client:
                view = LibraryView(service, navigation_view='downloaded')
                view.set_search_scope('pixiv')
                view.search('initial')
                view.retry_pixiv_search()
                await until(lambda: view.pixiv_query == 'initial' and not view.pixiv_loading)
                await drain_prefetch(registry)

                def shown():
                    return {card['representative_id'] for card in view.author_cards.values()}

                first = shown()
                assert len(first) == 50 and sorted(sent) == sorted(first)
                view.more_authors()
                await drain_prefetch(registry)
                expanded = shown()
                assert len(expanded) == 100 and first < expanded
                assert sorted(sent) == sorted(expanded)
                view.search('filtered')
                view.retry_pixiv_search()
                await until(lambda: view.pixiv_query == 'filtered' and not view.pixiv_loading)
                await drain_prefetch(registry)
                filtered = shown()
                assert len(filtered) == 50 and all(int(wid) > 1100 for wid in filtered)
                assert sorted(sent) == sorted(expanded | filtered)
                view.set_active(False)
                await drain_prefetch(registry)
                assert view not in registry._thumbnail_prefetch.lists
                assert sorted(sent) == sorted(expanded | filtered)
                view.close()
        finally:
            client.delete()
            service.external_vault = None
            service.close()
        assert shared.preview_uncertain_get_recovery() is None


@pytest.mark.asyncio
@pytest.mark.parametrize(('size', 'expected'), (('large', 12), ('medium', 16), ('small', 24)))
async def test_recommendation_shelf_starts_with_two_rows_for_original_columns(tmp_path, monkeypatch, size, expected):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    svc = make(tmp_path)
    works = tuple(RecommendationWork(str(i), f'Work {i}', '91', 'Author') for i in range(100, 149))
    svc.recommendations.source.load = lambda: RecommendationSnapshot(
        sections=(('superlike', (RecommendationGroup('shelf', 'Shelf', works),)),), unavailable=())
    client = Client(ui.page(f'/_cdn_shelf_{size}'))
    try:
        with client:
            view = await open_view(svc, card_size=size)
            assert view._visible_works() == works[:expected]
            view.more(('superlike', 'shelf'))
            assert view._visible_works() == works[:expected * 2]
            view.fold(('superlike', 'shelf'))
            assert view._visible_works() == works[:expected]
            view.apply_card_size('medium')
            assert view._visible_works() == works[:16]
            view.close()
    finally:
        client.delete()
        svc.close()
