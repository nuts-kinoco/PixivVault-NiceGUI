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
        return '99'

    async def execute(intent, *, author_name, cancelled):
        if wait_at == 'dispatch':
            entered.set()
            await release.wait()
        if not cancelled():
            sent.append(intent)
        return SimpleNamespace(status='cancelled' if cancelled() else 'confirmed')

    services.pixiv_actions = SimpleNamespace(cached_verified_account_id=None, verify_account=verify,
                                              execute=execute, close=lambda: None)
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
