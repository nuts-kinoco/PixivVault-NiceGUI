import asyncio
from types import SimpleNamespace

import pytest

from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui.learning_service import LearningService
from pixivvault_nicegui.models import Artwork
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView
from pixivvault_nicegui.ui.card_actions import CardActions
from pixivvault_nicegui.ui.gallery import GalleryView
from pixivvault_nicegui.ui.recommend_view import RecommendView


WORK = '800001'
AUTHOR = '800002'
THUMB = 'https://i.pximg.net/synthetic/thumb.jpg'


@pytest.mark.asyncio
@pytest.mark.parametrize('fail_first', [False, True])
async def test_decoded_view_is_recorded_once_per_open(fail_first):
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.recommendation_viewer import RecommendationViewer
    from pixivvault_nicegui.recommendation_media import RecommendationSelection

    attempts = []
    calls = []

    async def record(work_id, *, artwork):
        attempts.append(work_id)
        if fail_first and len(attempts) == 1:
            raise OSError('synthetic write failure')
        calls.append(work_id)

    client = Client(ui.page('/_test_history_decoded'))
    provider = SimpleNamespace(url=lambda work, page, variant: '/test.png')
    services = SimpleNamespace(images=provider, learning=SimpleNamespace(record_view=record))
    first = Artwork(WORK, 'First', '', page_count=2)
    second = Artwork(AUTHOR, 'Second', '')
    try:
        with client:
            viewer = RecommendationViewer(services, ui.column(), on_close=lambda: None)

            def show(wid):
                art = first if wid == WORK else second
                viewer.show(RecommendationSelection(art, provider), card_size='large',
                            work_ids=(WORK, AUTHOR), on_select_work=show)

            def decode():
                viewer._image_loaded(SimpleNamespace(args=viewer._image_url))

            show(WORK)
            assert not calls
            decode()
            decode()
            viewer.move_page(1)
            decode()
            for _ in range(3):
                await asyncio.sleep(0)
            assert calls == [WORK]
            viewer.move_work(1)
            await asyncio.sleep(0)
            decode()
            await asyncio.sleep(0)
            assert calls == [WORK, AUTHOR]
            assert attempts == ([WORK, WORK, AUTHOR] if fail_first else calls)
            viewer.close()
    finally:
        client.delete()


def test_history_thumbnail_pin_uses_only_cookie_free_image_client():
    from io import BytesIO
    from PIL import Image
    from pixivvault_nicegui.pixiv_read_client import PublicImageReadClient

    png = BytesIO()
    Image.new('RGB', (16, 12)).save(png, format='PNG')
    calls = []

    def transport(request, *_):
        calls.append((request.full_url, {key.lower() for key in request.headers}))
        return png.getvalue()

    services = ApplicationServices(1)
    services._public_images = PublicImageReadClient(transport=transport)
    try:
        assert services.images.local_url(WORK) is None
        with pytest.raises(ValueError):
            services.acquire_history_thumbnails([dict(work_id=WORK, thumbnail_url='https://example.invalid/a')])
        pin = services.acquire_history_thumbnails([dict(work_id=WORK, thumbnail_url=THUMB)])
        try:
            assert not calls
            assert pin.get(WORK, 0, 'thumb').media_type == 'image/png'
            pin.get(WORK, 0, 'thumb')
            assert len(calls) == 1 and calls[0][0] == THUMB
            assert not {'cookie', 'authorization'} & calls[0][1]
        finally:
            pin.close()
    finally:
        services.close()


@pytest.mark.asyncio
async def test_history_records_remote_metadata_and_preserves_it_on_subsequent_open(tmp_path):
    storage = LearningService(tmp_path, ())
    try:
        art = RemoteBookmark(WORK, 'illustration', 'show', 'Sample', AUTHOR, 'Artist',
                             (), THUMB, '', 1, 0, 0).as_artwork()
        await storage.record_view(WORK, artwork=art)
        await storage.record_view(WORK, artwork=Artwork(WORK, '', ''))
        row, = await storage.view_history()
        assert (row['open_count'], row['title'], row['author_name'], row['thumbnail_url']) == (
            2, 'Sample', 'Artist', THUMB)
    finally:
        storage.close()


@pytest.mark.asyncio
async def test_gallery_opens_and_dispatches_menu_for_a_card_without_thumbnail():
    from pixivvault_nicegui.ui.card_context_menu import MenuEntry

    art = Artwork(WORK, 'Sample', 'Artist')
    called = []
    gallery = GalleryView.__new__(GalleryView)
    gallery._card_source = lambda _: None
    gallery._card_menu = lambda _: ('menu', (MenuEntry('bookmark', 'Bookmark',
                                                       on_click=lambda: called.append('bookmark')),))
    gallery.open = called.append
    gallery._viewer_active = True
    gallery.state = SimpleNamespace(closed=False)
    gallery.grid = SimpleNamespace(render_epoch=1)
    card = gallery._card_data(art, 1)
    assert card['src'] is None and card['menu'][0]['key'] == 'bookmark'
    gallery.cards = {WORK: SimpleNamespace(data=card)}
    gallery._card_artworks = {WORK: art}
    for action in ('open', 'bookmark'):
        await gallery.dispatch_card_event(dict(epoch=1, work_id=WORK, action=action))
    assert called == [WORK, 'bookmark']


@pytest.mark.asyncio
@pytest.mark.parametrize('saved', [False, True])
async def test_preferred_save_waits_for_durable_completion_even_after_navigation(saved):
    accepted = SimpleNamespace(job_id='job', state='queued')
    release = asyncio.Event()
    waiting = asyncio.Event()
    calls = []

    async def enqueue(*args, **kwargs):
        return accepted

    async def wait(job):
        assert job is accepted
        waiting.set()
        await release.wait()
        return saved

    view = RecommendView.__new__(RecommendView)
    view.services = SimpleNamespace(wait_for_explicit_save=wait)
    view.on_enqueue = enqueue
    view.active, view.closed, view.epoch = True, False, 1
    view._saving, view._save_operations = set(), {}
    view._render_generation = 1
    view.notice = SimpleNamespace(set_text=lambda _: None)
    view.data = {'sections': {'superlike': (SimpleNamespace(works=(SimpleNamespace(work_id=WORK),)),)}}
    view.dismiss_superlike = lambda *a, **k: asyncio.sleep(0, result=calls.append(WORK))
    view._dismiss_saved_superlike = lambda wid: asyncio.sleep(0, result=calls.append(wid))
    task = asyncio.create_task(view.save_preferred(WORK, 'superlike'))
    await asyncio.sleep(0)
    try:
        assert waiting.is_set() and not calls
        view.active = False
        release.set()
        await task
        assert calls == ([WORK] if saved else [])
    finally:
        release.set()
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize('saved', [False, True])
@pytest.mark.parametrize('origin_changed', [False, True])
async def test_author_card_save_reports_result_after_acceptance(saved, origin_changed):
    accepted = object()
    messages = []
    current = True

    async def enqueue(work_id, operation, *, is_current):
        assert work_id == WORK and operation and is_current()
        return accepted

    async def wait(job):
        assert job is accepted and messages == ['作品を保存しています…']
        nonlocal current
        current = not origin_changed
        return saved

    services = SimpleNamespace(managed_downloads=object(), save_explicit_work=enqueue,
                               wait_for_explicit_save=wait)
    actions = CardActions(services, messages.append, lambda: True)
    assert await actions.enqueue(WORK, is_current=lambda: current, wait_for_save=True) is saved
    expected = ['作品を保存しています…']
    if not origin_changed:
        expected.append('作品を保存しました。' if saved else '作品を保存できませんでした。')
    assert messages == expected


@pytest.mark.asyncio
async def test_author_placeholder_has_bookmark_and_save_actions():
    from nicegui import Client, ui
    from pixivvault_nicegui.viewer_metadata import AuthorWork

    saved = []

    async def queue(work_id, operation, *, is_current):
        assert is_current()
        saved.append(work_id)
        return SimpleNamespace()

    async def receipt(_):
        return True

    services = ApplicationServices(1)
    services.live_client = SimpleNamespace(close=lambda: None)
    services.managed_downloads = SimpleNamespace()
    services.save_explicit_work = queue
    services.wait_for_explicit_save = receipt
    client = Client(ui.page('/_test_author_history'))
    try:
        with client:
            browser = AuthorBrowseView(services, services.live_client)
            record = RemoteBookmark(WORK, 'illustration', 'show', 'Sample', AUTHOR, 'Artist',
                                    (), '', '', 1, 0, 0)
            unavailable = AuthorWork('800004', 'illustration', 'show', 'Unavailable', AUTHOR,
                                     'Artist', (), '', '', 1, 0, 0, unavailable=True)
            browser.cache[AUTHOR] = (record, unavailable)
            await browser.show(AUTHOR, 'Artist')
            card = browser.gallery.cards[WORK].data
            assert card['src'] is None
            assert [item['key'] for item in card['actions']] == ['quick-bookmark', 'save']
            assert [item['icon'] for item in card['actions']] == ['favorite_border', 'download']
            browser.gallery.open(unavailable.work_id)
            assert not browser.gallery.state.viewer_open
            assert not browser.gallery.cards[unavailable.work_id].data['open_without_image']
            browser.gallery.open(WORK)
            assert browser.gallery.state.selected_id == WORK
            assert browser.gallery._viewer_work_ids() == (WORK,)
            await browser.gallery.dispatch_card_event(dict(epoch=browser.gallery.grid.render_epoch,
                                                           action='save', work_id=WORK))
            assert saved == [WORK]
            browser.close()
    finally:
        client.delete()
        services.live_client = None
        services.managed_downloads = None
        services.close()


@pytest.mark.asyncio
async def test_library_history_projection_counts_only_saved_works(tmp_path):
    from dataclasses import replace
    from pixivvault_nicegui.library_models import LibrarySnapshot, LibraryWork

    services = ApplicationServices(1, learning_sandbox=tmp_path)
    art = Artwork(WORK, 'Sample', 'Artist', author_id=AUTHOR, viewed=False)
    other = replace(art, work_id='800003')
    services.library = LibrarySnapshot((LibraryWork(art, AUTHOR, view_count=3),))
    try:
        await services.learning.record_view(art.work_id, artwork=art)
        await services.learning.record_view(other.work_id, artwork=other)
        work, = services.library_snapshot().works
        assert work.artwork.viewed is True
        assert services.library_snapshot().authors[0].view_count == 4
        services.learning.view_history_includes_legacy = True
        await services.learning.clear_view_history(await services.learning.view_history())
        work, = services.library_snapshot().works
        assert work.artwork.viewed is False
        assert services.library_snapshot().authors[0].view_count == 0
    finally:
        services.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('term', [WORK, f'https://www.pixiv.net/en/artworks/{WORK}?source=fixture'])
async def test_library_id_and_url_search_open_the_recorded_work(tmp_path, term):
    from nicegui import Client, ui
    from pixivvault_nicegui.library_models import LibrarySnapshot, LibraryWork
    from pixivvault_nicegui.remote_media import RemoteBookmarkImages
    from pixivvault_nicegui.ui.library_view import LibraryView

    record = RemoteBookmark(WORK, 'illustration', 'show', 'Sample', AUTHOR, 'Artist',
                            (), THUMB, '', 1, 0, 0)
    services = ApplicationServices(1, learning_sandbox=tmp_path)
    services.library = LibrarySnapshot((LibraryWork(record.as_artwork(), AUTHOR),))
    services.images.publish(None, RemoteBookmarkImages(object(), (record,)))
    client = Client(ui.page('/_test_history_id_search'))
    try:
        with client:
            view = LibraryView(services)
            view.search(term)
            assert view.state.query == WORK
            assert [item.author_id for item in view.state.visible_authors] == [AUTHOR]
            view.open_author(AUTHOR)
            view.open_page(WORK, 0)
            view._image_loaded(SimpleNamespace(args=view._image_url))
            await asyncio.sleep(0)
            rows = await services.learning.view_history()
            assert [(row['work_id'], row['open_count']) for row in rows] == [(WORK, 1)]
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_history_rows_with_saved_metadata_skip_catalog_projection(tmp_path):
    services = ApplicationServices(0, learning_sandbox=tmp_path)
    history = services.learning

    def seed():
        history._database().record_discovery_open(WORK, title='Saved title', author_name='Saved author')

    def unnecessary_projection():
        pytest.fail('complete history rows do not need the library projection')

    try:
        await asyncio.wrap_future(history._submit(seed))
        history.saved_works = unnecessary_projection
        row, = await history.view_history()
        assert (row['work_id'], row['title'], row['author_name'], row['open_count']) == (
            WORK, 'Saved title', 'Saved author', 1)
    finally:
        services.close()


def test_history_projection_keeps_unaffected_work_objects():
    from dataclasses import replace
    from pixivvault_nicegui.library_models import LibrarySnapshot, LibraryWork

    art = Artwork(WORK, 'Sample', 'Artist', author_id=AUTHOR, viewed=True)
    other = replace(art, work_id='800003', viewed=False)
    base = LibrarySnapshot((LibraryWork(art, AUTHOR, view_count=3), LibraryWork(other, AUTHOR)))
    services = ApplicationServices(0)
    services.library = base
    services.discovery = SimpleNamespace(view_history_counts={WORK: 3},
                                         view_history_includes_legacy=True, close=lambda: None)
    try:
        before = services.library_snapshot()
        services.discovery.view_history_counts = {WORK: 4}
        after = services.library_snapshot()
        assert [work.view_count for work in after.works] == [4, 0]
        assert after.works[1] is before.works[1] is base.works[1]
        assert before.works[0].view_count == 3
        assert services.library_snapshot() is after
        updated = replace(base.works[0], artwork=replace(art, title='Updated'))
        services.library = LibrarySnapshot((base.works[1], updated))
        refreshed = services.library_snapshot()
        assert refreshed.works[0] is base.works[1]
        assert refreshed.works[1].artwork.title == 'Updated'
        assert refreshed.works[1].view_count == 4
    finally:
        services.close()


def test_borrowed_viewer_does_not_use_own_animation_reader():
    from pixivvault_nicegui.pixiv_read_client import PublicImageReadClient

    class BorrowedManifestRead(Exception):
        pass

    def borrowed_manifest(work_id):
        assert work_id == WORK
        raise BorrowedManifestRead

    def own_manifest(_):
        pytest.fail('Borrowed animation fell back to the own-account reader')

    services = ApplicationServices(0)
    services._public_images = PublicImageReadClient()
    services.live_client = SimpleNamespace(get_ugoira_manifest=own_manifest)
    read = SimpleNamespace(kind=2, get_ugoira_manifest=borrowed_manifest)
    try:
        pin = services.acquire_viewer_images(Artwork(WORK, 'Sample', 'Artist'), read, None)
        try:
            assert pin.is_animation(WORK)
            with pytest.raises(BorrowedManifestRead):
                pin.display_animation(WORK)
        finally:
            pin.close()
    finally:
        services.live_client = None
        services.close()
