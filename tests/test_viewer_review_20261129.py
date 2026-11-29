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
