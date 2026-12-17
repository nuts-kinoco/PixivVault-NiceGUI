import asyncio
import hashlib
import json
import time
from base64 import b64decode
from functools import partial
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from nicegui import Client, ui

from pixivvault_nicegui.discovery_learning import DiscoveryLearningService
from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopGate
from pixivvault_nicegui.managed_network_stop_reader import create_exact_managed_read_client
from pixivvault_nicegui.media import DemoImageCatalog
from pixivvault_nicegui.media_routes import register_media_routes
from pixivvault_nicegui.models import Artwork
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected, TransportFailed
from pixivvault_nicegui.recommendation_state import (
    RecommendationController, RecommendationGroup, RecommendationSnapshot, RecommendationWork,
)
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.artwork_status import DETAIL_UNCONFIRMED
from pixivvault_nicegui.ui.network_stop_message import FORBIDDEN_NOTICE, stop_message
from pixivvault_nicegui.ui.recommend_view import RecommendView
from pixivvault_nicegui.ui.view_history_view import HeaderHistoryHost, ViewHistoryView
from test_d6_viewer_gif_http import GIF


WORK_ID = '152888875'
AUTHOR_ID = '77'
THUMB = 'https://i.pximg.net/history-thumb.jpg'
REGULAR = 'https://i.pximg.net/history-page.jpg'
DETAIL = f'https://www.pixiv.net/ajax/illust/{WORK_ID}'
ZIP = f'https://i.pximg.net/img-zip-ugoira/{WORK_ID}_ugoira.zip'
PNG = b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=')
COMMUNICATION_FAILURE = '作品を開けませんでした。画面に取得停止の表示がないか、通信状態を確認してください。'


@pytest.fixture
def history(tmp_path):
    cookie = tmp_path / 'test-cookie.txt'
    cookie.write_text(
        '# Netscape HTTP Cookie File\n'
        f'.pixiv.net\tTRUE\t/\tTRUE\t{int(time.time()) + 3600}\tPHPSESSID\t55_fixture\n',
        encoding='utf-8',
    )
    wire = SimpleNamespace(calls=[], error=None, changes={}, before_detail=lambda: None)

    def transport(request, *_):
        url = request.full_url
        wire.calls.append(url)
        if url == 'https://www.pixiv.net/':
            return b'<meta id="meta-global-data" content=\'{"userData":{"id":"55"}}\'>'
        if url == 'https://www.pixiv.net/ajax/user/extra':
            body = {'userId': '55'}
        elif url == DETAIL:
            wire.before_detail()
            if wire.error is not None:
                raise wire.error
            body = dict(id=WORK_ID, userId=AUTHOR_ID, title='Remote work', userName='Remote author',
                        illustType=0, pageCount=1, urls={'small': THUMB, 'regular': REGULAR})
            body.update(wire.changes)
        elif url == DETAIL + '/pages':
            body = [{'urls': {'regular': f'{REGULAR}?page={page}'}}
                    for page in range(wire.changes.get('pageCount', 1))]
        elif url == DETAIL + '/ugoira_meta':
            body = {'originalSrc': ZIP, 'frames': [{'file': '000000.jpg', 'delay': 100}]}
        elif url == ZIP:
            assert not request.has_header('Cookie')
            return b'codec boundary fixture'
        elif url == REGULAR or url.startswith(REGULAR + '?page='):
            assert not request.has_header('Cookie')
            return PNG
        else:
            pytest.fail('Unexpected transport request')
        return json.dumps({'error': False, 'body': body}).encode()

    gate = ManagedNetworkStopGate(tmp_path / 'stop.sqlite')
    reader = create_exact_managed_read_client(cookie, gate, transport=transport)
    source = DiscoveryLearningService(tmp_path / 'learning', reader)
    images = LibraryImageRegistry(DemoImageCatalog(()))
    services = SimpleNamespace(images=images, live_client=reader, discovery=source,
                               closing=False, _display_image_concurrency=None, _public_images=reader)
    services.acquire_ranking_images = partial(ApplicationServices.acquire_ranking_images, services)
    services.acquire_history_thumbnails = partial(ApplicationServices.acquire_history_thumbnails, services)
    try:
        assert reader.verify_identity() == '55'
        wire.calls.clear()
        yield services, wire, gate
    finally:
        source.close()
        images.close()
        reader.close()


@pytest.fixture
async def history_view(history):
    services, _, _ = history
    storage = services.discovery
    app = FastAPI()
    register_media_routes(app, services.images)
    client = Client(ui.page('/_history_remote_test'), request=Request(
        {'type': 'http', 'path': '/', 'headers': [], 'app': app}))
    try:
        with client, ui.column() as root:
            parent = HeaderHistoryHost(SimpleNamespace(services=services, content=root, closed=False), storage)
            notices = []
            parent.status = SimpleNamespace(set_text=notices.append)
            view = ViewHistoryView(parent, storage)
        try:
            yield view, notices, app
        finally:
            with client:
                view.close()
    finally:
        client.delete()


async def click_history_card(view):
    await view._open_grid_card(SimpleNamespace(args=dict(
        work_id=WORK_ID, action='open', epoch=view.grid.render_epoch)))


@pytest.mark.parametrize(('kind', 'count', 'author_id', 'thumb'), [
    pytest.param(0, 1, AUTHOR_ID, THUMB, id='illustration'),
    pytest.param(1, 3, None, None, id='manga-absent-history-fields'),
    pytest.param(2, 1, 'old-format', THUMB, id='ugoira'),
])
async def test_history_only_work_opens(history, history_view, monkeypatch, kind, count, author_id, thumb):
    services, wire, _ = history
    view, notices, app = history_view
    wire.changes.update(illustType=kind, pageCount=count)
    source = services.discovery
    await source.record_view(WORK_ID, artwork=Artwork(WORK_ID, 'Old title', 'Old author',
                                                      author_id=author_id, thumbnail_url=thumb))
    assert WORK_ID not in source._candidates and WORK_ID not in source._legacy_history
    if kind == 2:
        from pixivvault_nicegui import ugoira_gif

        def fixture_codec(archive, manifest):
            assert archive == b'codec boundary fixture' and manifest.work_id == WORK_ID
            return SimpleNamespace(data=GIF, sha256=hashlib.sha256(GIF).hexdigest())

        monkeypatch.setattr(ugoira_gif, 'render_ugoira_gif', fixture_codec)

    await view.open()
    assert view.rows[0]['work_id'] == WORK_ID
    await click_history_card(view)
    assert not notices, (notices, len(wire.calls))
    assert wire.calls == [DETAIL]
    assert view.viewer._viewer_state.selected_artwork.author_id == AUTHOR_ID
    assert view.viewer._viewer_state.selected_artwork.page_count == count
    assert not view.dialog.value
    assert WORK_ID not in source._candidates

    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://testserver') as http:
        if kind == 2:
            await view.viewer._animation_task
            response = await http.get(view.viewer.viewer_image.props['src'])
            assert response.status_code == 200 and response.content == GIF
            assert wire.calls == [DETAIL, DETAIL + '/ugoira_meta', ZIP]
        else:
            response = await http.get(view.viewer._image_url)
            assert response.status_code == 200 and response.content == PNG, wire.calls
            assert wire.calls == [DETAIL, REGULAR]
            if count > 1:
                view.viewer.move_page(1)
                assert view.viewer._image_url.startswith(f'/media/{WORK_ID}/1/view.png')
                response = await http.get(view.viewer._image_url)
                assert response.status_code == 200 and response.content == PNG
                assert wire.calls == [DETAIL, REGULAR, DETAIL + '/pages', REGULAR + '?page=1']


@pytest.mark.parametrize(('failure', 'message', 'requests'), [
    ('removed', '非公開または削除済みの作品', 1),
    ('masked', '非公開または削除済みの作品', 1),
    ('404', DETAIL_UNCONFIRMED, 1),
    ('403', FORBIDDEN_NOTICE, 1),
    ('stopped', stop_message('network_stopped', 429), 0),
    ('busy', stop_message('network_gate_busy'), 0),
    ('transport', COMMUNICATION_FAILURE, 1),
    ('wrong-work', COMMUNICATION_FAILURE, 1),
    ('wrong-author-format', COMMUNICATION_FAILURE, 1),
], ids=['removed', 'masked', '404', '403', 'stopped', 'busy', 'transport', 'wrong-work', 'invalid-author'])
async def test_history_open_refusal(history, history_view, failure, message, requests):
    services, wire, gate = history
    view, notices, _ = history_view
    await services.discovery.record_view(WORK_ID, artwork=Artwork(WORK_ID, 'History', 'Author'))
    await view.open()
    if failure == 'removed':
        wire.changes['isDeleted'] = True
    elif failure == 'masked':
        wire.changes['isMasked'] = True
    elif failure in ('404', '403'):
        wire.error = HTTPStatusRejected(int(failure))
    elif failure == 'stopped':
        gate.trip(429)
    elif failure == 'transport':
        wire.error = TransportFailed()
    elif failure == 'wrong-work':
        wire.changes['id'] = '2'
    elif failure == 'wrong-author-format':
        wire.changes['userId'] = 'unknown'

    if failure == 'busy':
        with gate.request():
            await click_history_card(view)
    else:
        await click_history_card(view)

    assert notices == [message]
    assert wire.calls == [DETAIL] * requests
    assert view.viewer.selection is None
    assert view.dialog.value
    if failure == '403':
        assert gate.snapshot().status_code == 403
        await click_history_card(view)
        assert notices == [message, message]
        assert wire.calls == [DETAIL]


async def test_history_close_while_detail_is_pending(history, history_view):
    services, wire, _ = history
    view, notices, _ = history_view
    await services.discovery.record_view(WORK_ID, artwork=Artwork(WORK_ID, 'History', 'Author'))
    await view.open()
    entered, release = Event(), Event()

    def hold_response():
        entered.set()
        assert release.wait(3)

    wire.before_detail = hold_response
    opening = asyncio.create_task(click_history_card(view))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        view.hide()
    finally:
        release.set()
        await opening
    assert view.viewer.selection is None
    assert not notices
    assert wire.calls == [DETAIL]


async def test_history_borrow_refusal_does_not_fall_back_to_own_reader(history, history_view):
    services, wire, _ = history
    view, notices, _ = history_view
    services.external_vault = SimpleNamespace(
        premium_authorization=SimpleNamespace(status=lambda: {'enabled': True}),
        status=lambda: {'open': False, 'mode': 'nana7mi'},
    )
    await services.discovery.record_view(WORK_ID, artwork=Artwork(WORK_ID, 'History', 'Author'))
    await view.open()
    await click_history_card(view)
    await view.viewer._stage2_task
    assert view.viewer._stage2_failure and view.viewer.viewer.is_open
    assert not wire.calls and not notices


@pytest.mark.parametrize('author_id', [AUTHOR_ID, '78'], ids=['known-author', 'different-author'])
async def test_recommendation_card_resolves_detail_against_its_list_author(history, author_id):
    services, wire, _ = history
    work = RecommendationWork(WORK_ID, 'Recommended work', author_id, 'Listed author', THUMB)
    data = RecommendationSnapshot(
        sections=(('superlike', (RecommendationGroup('shelf', 'SuperLike', (work,)),)),), unavailable=())
    services.recommendations = RecommendationController(SimpleNamespace(load=lambda: data))
    services.acquire_recommendation_images = partial(ApplicationServices.acquire_recommendation_images, services)
    client = Client(ui.page('/_recommend_remote_detail'))
    try:
        with client:
            view = RecommendView(services)
            try:
                view.active = True
                await view.refresh()
                assert view._viewer_lists.get(('superlike', 'shelf')) == (WORK_ID,), view.notice.text
                await view.open_work(WORK_ID, generation=view._render_generation)
                assert wire.calls == [DETAIL]
                if author_id == AUTHOR_ID:
                    assert view._recommend_viewer._viewer_state.selected_id == WORK_ID
                else:
                    assert view._recommend_viewer.selection is None
            finally:
                view.close()
    finally:
        client.delete()
        services.recommendations.close()
