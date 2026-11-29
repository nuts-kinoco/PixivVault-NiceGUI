"""Regressions from the fd20b58d viewer review, using only synthetic inputs."""
import asyncio
from threading import Event
from types import SimpleNamespace

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.local_media_adapter import MediaMissing
from pixivvault_nicegui.recommendation_media import RecommendationMediaSnapshot
from pixivvault_nicegui.recommendation_state import RecommendationWork
from pixivvault_nicegui.remote_media import RemoteBookmarkImages
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.shared_image_cache import SharedImageCache
from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView
from pixivvault_nicegui.ui.library_view import LibraryView
from pixivvault_nicegui.ui.view_history_view import ViewHistoryView
from test_viewer_speed_cache_20261128 import CountingClient, _jpeg, _record


def _history(services, discovery=None):
    parent = SimpleNamespace(services=services, root=ui.column(), _images=services.images,
                             state=SimpleNamespace(generation=0), discovery=discovery,
                             status=ui.label(), active=True, _can_open_learning_work=lambda: True)
    return ViewHistoryView(parent, storage=None)


@pytest.mark.asyncio
async def test_author_detail_does_not_move_to_the_next_author():
    services = ApplicationServices(count=62)
    client = Client(ui.page('/_audit_library_navigation'))
    try:
        with client:
            view = LibraryView(services)
            last = next(art for art in services.artworks if art.work_id == 'demo-0060')
            view.open_author('demo-author-01')
            view.open_page(last.work_id, 0)
            assert view._viewer_state.selected_id == last.work_id
            view._on_key(SimpleNamespace(args='pagedown'))
            assert view._viewer_state.selected_id == 'demo-0059'
            view._on_key(SimpleNamespace(args='pageup'))
            assert view._viewer_state.selected_id == last.work_id
            assert not view.viewer.previous_work.enabled
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('entry', ['history', 'recommendation'])
async def test_closed_viewer_releases_its_pin_for_other_tabs(entry):
    services = ApplicationServices(count=1)
    reader = CountingClient(_jpeg())
    services.live_client = reader
    reader.close = lambda: None
    client = Client(ui.page('/_audit_pin_lifetime'))
    history = snapshot = None
    try:
        with client:
            records = [_record(str(800001 + n)) for n in range(17)]
            if entry == 'history':
                candidates = {record.work_id: record for record in records}
                history = _history(services, SimpleNamespace(_candidates=candidates, _record_for=lambda r: r))
            else:
                works = [RecommendationWork(r.work_id, r.title, r.author_id, r.author_name,
                                             thumbnail_url=r.thumbnail, page_count=1, illust_type=0)
                         for r in records]
                snapshot = RecommendationMediaSnapshot(services, works)
            for index, record in enumerate(records):
                if history is not None:
                    await history.open_work(record.work_id)
                    assert history.viewer._viewer_state.selected_id == record.work_id
                    history.viewer.close_viewer()
                else:
                    selection = snapshot.select(record.work_id, resolved=works[index])
                    selection.close()
                # Ranking must be able to allocate from the same registry.
                services.acquire_ranking_images((record,)).close()
    finally:
        if history is not None:
            history.close()
        if snapshot is not None:
            snapshot.close()
        client.delete()
        services.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('wait_at', ['verify', 'dispatch'])
async def test_author_card_write_cannot_resume_after_author_switch(wait_at):
    from test_ranking_ui import setup

    services, reader, _ = setup()
    reader.require_identity = lambda: '99'
    reader.get_user_works = lambda uid, lane='interactive': [
        dict(id=f'{uid}01', user_id=uid, user_name=uid, title=uid, tags=[],
             page_count=1, illust_type=0, x_restrict=0,
             thumbnail_url=f'https://i.pximg.net/c/250x250/img/{uid}01_p0.jpg')]
    entered, release = asyncio.Event(), asyncio.Event()
    sent = []

    async def verify(*, cancelled):
        if wait_at == 'verify':
            entered.set()
            await release.wait()
        services.pixiv_actions.cached_verified_account_id = '99'
        return '99'

    async def execute(intent, *, author_name, cancelled):
        if wait_at == 'dispatch':
            entered.set()
            await release.wait()
        if not cancelled():
            sent.append(intent)
        return SimpleNamespace(status='cancelled' if cancelled() else 'confirmed')

    services.pixiv_actions = SimpleNamespace(cached_verified_account_id=None, verify_account=verify,
                                              execute=execute, state=lambda *_: None, close=lambda: None)
    client = Client(ui.page('/_audit_author_write'))
    pending = None
    try:
        with client:
            browser = AuthorBrowseView(services, reader)
            await browser.show('777', 'A')
            pending = asyncio.create_task(browser.gallery.dispatch_card_event(dict(
                work_id='77701', action='bookmark', epoch=browser.gallery.grid.render_epoch)))
            await asyncio.wait_for(entered.wait(), timeout=3)
            browser.hide()
            await browser.show('778', 'B')
            release.set()
            await pending
            assert sent == []
            browser.close()
    finally:
        release.set()
        if pending is not None:
            await pending
        client.delete()
        services.pixiv_actions = None
        services.close()


@pytest.mark.parametrize('format', ['truncated-jpeg', 'bmp'])
def test_remote_normal_view_rejects_unsafe_image(format):
    if format == 'truncated-jpeg':
        raw = _jpeg()[:-2]
    else:
        from io import BytesIO
        from PIL import Image

        buffer = BytesIO()
        Image.new('RGB', (20, 20)).save(buffer, 'BMP')
        raw = buffer.getvalue()
    pin = RemoteBookmarkImages(CountingClient(raw), (_record(),))
    try:
        with pytest.raises(RuntimeError, match='remote image unavailable'):
            pin.get('800001', 0, 'view')
    finally:
        pin.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('variant', ['view', 'thumb'])
async def test_cache_clear_rejects_publication_from_older_fetch(tmp_path, variant):
    from pixivvault_nicegui.shared_image_cache import DiskThumbnailCache

    entered, release = Event(), Event()
    old_raw, new_raw = _jpeg(), _jpeg((10, 30, 90))

    class DeferredReader(CountingClient):
        def get_image_bytes(self, url):
            raw = super().get_image_bytes(url)
            if self.image_calls == 1:
                entered.set()
                assert release.wait(5)
            return raw

    reader = DeferredReader(old_raw)
    cache = SharedImageCache(max_bytes=1024**2, disk=DiskThumbnailCache(tmp_path / 'thumbs', max_bytes=1024**2))
    pin = RemoteBookmarkImages(reader, (_record(),))
    pin.configure_cache(cache)
    pending = asyncio.create_task(asyncio.to_thread(pin.get, '800001', 0, variant))
    fresh = None
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        cache.clear()
        reader.raw = new_raw
        release.set()
        old = await pending
        pin.close()
        assert cache.stats()['entries'] == 0
        fresh = RemoteBookmarkImages(reader, (_record(),))
        fresh.configure_cache(cache)
        new = fresh.get('800001', 0, variant)
        assert new.data != old.data
        assert reader.image_calls == 2
        assert reader.page_calls == (2 if variant == 'view' else 0)
    finally:
        release.set()
        await pending
        pin.close()
        if fresh is not None:
            fresh.close()
        cache.close()


@pytest.mark.asyncio
async def test_history_navigation_cannot_reopen_after_escape():
    services = ApplicationServices(count=1)
    services.live_client = CountingClient(_jpeg())
    services.live_client.close = lambda: None
    first, second = _record('800001'), _record('800002')
    entered, release = asyncio.Event(), asyncio.Event()
    candidates = {first.work_id: first}

    async def resolve(work_id, *, is_current=None):
        entered.set()
        await release.wait()
        candidates[work_id] = second

    async def wait(result):
        return result

    discovery = SimpleNamespace(_candidates=candidates, _record_for=lambda r: r,
                                resolve_history_candidate=resolve, _wait=wait,
                                _submit=lambda fn: fn())
    client = Client(ui.page('/_audit_history_close'))
    try:
        with client:
            history = _history(services, discovery)
            history.rows = [{'work_id': r.work_id} for r in (first, second)]
            await history.open_work(first.work_id)
            history.viewer._on_key(SimpleNamespace(args='pagedown'))
            await asyncio.wait_for(entered.wait(), timeout=3)
            history.viewer._on_key(SimpleNamespace(args='escape'))
            release.set()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert not history.viewer._viewer_state.viewer_open
            assert history.viewer.selection is None
            history.close()
    finally:
        release.set()
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_saved_label_checks_exact_page_and_keeps_work_folder(tmp_path, monkeypatch):
    from pixivvault_nicegui.ui.gallery import GalleryView

    services = ApplicationServices(count=4)
    art = next(art for art in services.artworks if art.page_count >= 2)
    folder = tmp_path / 'saved'
    folder.mkdir()
    first = folder / 'page1.jpg'
    first.touch()
    checked = []

    def external_target(work_id, page):
        checked.append((work_id, page))
        if page != 0:
            raise MediaMissing('test page missing')
        return first

    pin = SimpleNamespace(can_open_external=lambda wid: True, external_target=external_target,
                          close=lambda: None)
    monkeypatch.setattr(services, 'acquire_library_images', lambda: pin)
    monkeypatch.setattr(services, 'managed_downloads', SimpleNamespace(root=tmp_path))
    client = Client(ui.page('/_audit_saved_page'))
    try:
        with client:
            view = GalleryView(services)
            complete = asyncio.Event()
            set_saved = view._set_page_saved

            def observe(saved):
                set_saved(saved)
                if checked:
                    complete.set()

            view._set_page_saved = observe
            view.open(art.work_id, 1)
            await asyncio.wait_for(complete.wait(), timeout=3)
            assert view._page_saved is False
            from pixivvault_nicegui.viewer_folders import viewer_work_folder

            assert viewer_work_folder(services, art, 1) == folder
            view.close()
    finally:
        client.delete()
        monkeypatch.setattr(services, 'managed_downloads', None)
        services.close()


@pytest.mark.asyncio
async def test_failed_learning_viewer_preparation_still_records_the_click():
    services = ApplicationServices(count=1)
    recorded = []

    async def resolve(_, *, is_current=None):
        raise RuntimeError('synthetic metadata failure')

    async def record(work_id, *, is_current):
        assert is_current()
        recorded.append(work_id)

    client = Client(ui.page('/_audit_learning_record'))
    try:
        with client:
            history = _history(services, SimpleNamespace(resolve_history_candidate=resolve))
            history.record_open = record
            await history.open_work('800001', record=True)
            assert recorded == ['800001']
            assert not history.viewer._viewer_state.viewer_open
            history.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_recommendation_navigation_keeps_escape_available_during_read():
    from pixivvault_nicegui.recommendation_media import RecommendationSelection
    from pixivvault_nicegui.ui.recommend_view import RecommendView

    services = ApplicationServices(count=2)
    first, second = services.artworks
    entered, release = Event(), Event()

    def read_detail(work_id):
        entered.set()
        assert release.wait(5)
        return work_id

    media = SimpleNamespace(
        needs_detail=lambda work_id: work_id == second.work_id,
        read_detail=read_detail,
        select=lambda work_id, _: RecommendationSelection(
            first if work_id == first.work_id else second, images),
        ensure_source=lambda _: None, close=lambda: None,
    )
    images = SimpleNamespace(url=services.images.url, needs_metadata=lambda _: False)
    ids = (first.work_id, second.work_id)
    client = Client(ui.page('/_audit_recommend_close'))
    tasks = ()
    try:
        with client:
            view = RecommendView(services)
            view.active = True
            view._media = media
            view._viewer_lists = {('certain', 'fixture'): ids}
            await view.open_work(first.work_id, generation=view._render_generation)
            viewer = view._recommend_viewer
            before = asyncio.all_tasks()
            viewer._on_key(SimpleNamespace(args='pagedown'))
            tasks = tuple(asyncio.all_tasks() - before)
            assert await asyncio.to_thread(entered.wait, 3)
            assert viewer._viewer_state.selected_id == first.work_id
            viewer._on_key(SimpleNamespace(args='escape'))
            release.set()
            await asyncio.gather(*tasks)
            assert viewer.selection is None
            assert view._opening is None
            view.close()
    finally:
        release.set()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_viewer_save_does_not_enter_writer_after_viewer_closes_in_lock_wait():
    entered, release = Event(), Event()
    saves = []
    visible = True

    class HeldBarrier:
        def __enter__(self):
            entered.set()
            assert release.wait(5)

        def __exit__(self, *args):
            pass

    services = SimpleNamespace(
        closing=False, live_client=object(), _viewer_page_lock=HeldBarrier(),
        managed_downloads=SimpleNamespace(save_viewer_page=lambda *args: saves.append(args)),
        _export_viewer_saved=lambda result: result,
    )
    pending = asyncio.create_task(ApplicationServices.save_viewer_page(
        services, '800001', 0, 1, '10', is_current=lambda: visible))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        visible = False
        release.set()
        assert await pending is None
        assert saves == []
    finally:
        release.set()
        await pending
