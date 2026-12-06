"""The click-driven image route uses the mounted card and the normal pinned reader."""
import asyncio
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from nicegui import Client, core, ui

from pixivvault_nicegui.media_routes import register_media_routes
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected
from pixivvault_nicegui.recommendation_state import (
    RecommendationController, RecommendationGroup, RecommendationPreferences,
    RecommendationSnapshot, RecommendationWork,
)
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui import verified_image
from pixivvault_nicegui.ui.recommend_view import RecommendView
from test_recommend_first_image import WORK, reader_with_clock
from test_request52_render_budget import run_js
from test_x_ctx_ranking_20261118 import click


@pytest_asyncio.fixture
async def first_image(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    reader, calls = reader_with_clock(monkeypatch, count=1)
    services = ApplicationServices(count=0)
    services.live_client = reader
    owner = SimpleNamespace(connected=True, images=services.images)
    monkeypatch.setattr(Client, 'has_socket_connection', property(lambda _: owner.connected))
    work = RecommendationWork(WORK, 'Work', '7201')
    group = RecommendationGroup('tag', 'Tag', (work,))
    source = SimpleNamespace(load=lambda: RecommendationSnapshot(sections=(('certain', (group,)),)))
    services.recommendations = RecommendationController(source, RecommendationPreferences(tmp_path / 'shelf'))
    media_app = FastAPI()
    register_media_routes(media_app, services.images, current_catalog=lambda: owner.images)
    monkeypatch.setattr(core.app.state, 'recommendation_open', True, raising=False)
    client = Client(ui.page('/_request57_recommend'))
    try:
        with client:
            view = RecommendView(services)
            view.active = True
            await view.refresh()
        card = next(el for el in client.elements.values()
                    if el.props.get('data-testid') == f'recommend-open-certain-{WORK}')
        path = f'/media/recommend-open/{client.id}/{card.id}/{view.epoch}/'
        headers = {'Sec-Fetch-Site': 'same-origin', 'Sec-Fetch-Dest': 'image'}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=media_app),
                                     base_url='http://localhost') as browser:
            yield view, browser, path, headers, calls, owner
    finally:
        client.delete()
        services.close()


async def test_click_request_uses_existing_detail_and_image_once(first_image):
    view, browser, path, headers, calls, _ = first_image
    rejected = await browser.get(path + '1.png', headers={**headers, 'Sec-Fetch-Site': 'cross-site'})
    assert rejected.status_code == 404
    assert not calls

    response = await browser.get(path + '1.png', headers=headers)
    viewer = view._recommend_viewer
    assert response.status_code == 200
    assert response.headers['content-type'] == 'image/png'
    assert response.headers['cache-control'] == 'private, no-store'
    assert viewer._image_url.split('#')[0] == path + '1.png'
    assert viewer._decoded_identity is None
    assert calls == [('detail', 0), ('image-0', 0)]
    viewer.close_viewer(restore_focus=False)
    assert (await browser.get(path + '1.png', headers=headers)).status_code == 404
    view.set_active(False)
    view.set_active(True)
    assert (await browser.get(path + '2.png', headers=headers)).status_code == 404
    assert calls == [('detail', 0), ('image-0', 0)]


async def test_late_http_click_cannot_follow_a_newer_socket_click(first_image):
    view, browser, path, headers, calls, _ = first_image
    card = next(el for el in view.client.elements.values()
                if el.props.get('data-testid') == f'recommend-open-certain-{WORK}')
    with view.client:
        await click(card, args={'epoch': str(view.epoch), 'sequence': 2})
        assert view._recommend_viewer.selection is not None
        view._recommend_viewer.close_viewer(restore_focus=False)
    assert (await browser.get(path + '1.png', headers=headers)).status_code == 404
    assert view._recommend_viewer.selection is None
    assert calls == [('detail', 0)]


async def test_image_error_uses_the_existing_manual_retry(first_image, monkeypatch):
    view, browser, path, headers, calls, _ = first_image
    reader = view.services.live_client
    transport = reader._transport
    failures = []

    def reject_image(request, *args):
        if request.full_url.endswith('.png'):
            failures.append(request.full_url)
            raise HTTPStatusRejected(403)
        return transport(request, *args)

    monkeypatch.setattr(reader, '_transport', reject_image)
    assert (await browser.get(path + '1.png', headers=headers)).status_code == 404
    assert len(failures) == 1
    assert calls == [('detail', 0)]
    viewer = view._recommend_viewer
    assert viewer._decoded_identity is None
    original_source = viewer._image_url
    monkeypatch.setattr(reader, '_transport', transport)
    with view.client:
        viewer.request_image()
    assert viewer._image_url != original_source
    response = await browser.get(viewer._image_url.split('#')[0])
    assert response.status_code == 200
    assert calls == [('detail', 0), ('image-0', 0)]


@pytest.mark.parametrize('retire', ['deactivate', 'disconnect', 'catalog-change'])
async def test_retired_click_cannot_continue_to_the_image(first_image, monkeypatch, retire):
    view, browser, path, headers, calls, owner = first_image
    entered, release = Event(), Event()
    original = view._media.read_detail

    def held_detail(work_id):
        result = original(work_id)
        entered.set()
        assert release.wait(5)
        return result

    monkeypatch.setattr(view._media, 'read_detail', held_detail)
    opening = asyncio.create_task(browser.get(path + '1.png', headers=headers))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        duplicate = await browser.get(path + '1.png', headers=headers)
        assert duplicate.status_code == 404
        if retire == 'deactivate':
            view.set_active(False)
        elif retire == 'disconnect':
            owner.connected = False
        else:
            owner.images = object()
    finally:
        release.set()
    assert (await opening).status_code == 404
    assert view._recommend_viewer.selection is None
    assert calls == [('detail', 0)]


def test_recommendation_reuses_the_early_decode_and_discards_a_superseded_click():
    source = Path(verified_image.__file__).with_suffix('.js').read_text(encoding='utf-8')
    run_js(source.replace('export default {', 'const component = {', 1) + """
const assert = require('node:assert/strict');
global.document = {baseURI: 'http://localhost/'};
global.window = {};
const overlay = {
    classList: new Set(['hidden']), dataset: {viewerPending: 'true'},
    setAttribute() {},
};
overlay.classList.contains = overlay.classList.has;
overlay.classList.remove = overlay.classList.delete;
const finish = new Map(), ready = [];
const renderer = {
    ...component.methods, ...component.data(),
    src: '', auto_reveal: true,
    $el: {closest: () => overlay},
    $nextTick: async () => {},
    startLoading() {},
    decodeFrame(frame) {
        const image = {
            complete: false, naturalWidth: 0, naturalHeight: 0,
            getAttribute: () => frame.url,
            currentSrc: new URL(frame.url, document.baseURI).href,
        };
        this.imageNodes.set(frame.id, image);
        return new Promise(resolve => finish.set(frame.id, () => {
            image.complete = true;
            image.naturalWidth = image.naturalHeight = 64;
            resolve(image);
        }));
    },
    $emit: (event, source) => ready.push([event, source]),
};
(async () => {
    const first = '/media/recommend-open/client/1/0/';
    const second = '/media/recommend-open/client/2/0/';
    renderer.startRecommendation(first);
    const old = renderer.firstFrame;
    renderer.startRecommendation(first);
    assert.equal(finish.size, 1);
    renderer.src = old.url + '#request-1';
    const oldSelection = renderer.verify();
    renderer.startRecommendation(second);
    const current = renderer.firstFrame;
    finish.get(old.id)();
    await oldSelection;
    assert.deepEqual(ready, []);
    assert.equal(overlay.classList.has('hidden'), true);
    finish.get(current.id)();
    assert.deepEqual(ready, [], 'decoded pixels must wait for server selection');
    renderer.src = current.url + '#request-2';
    await renderer.verify();
    assert.deepEqual(ready, [['load', renderer.src]]);
    assert.equal(renderer.displayVersion, current.id);
    assert.equal(finish.size, 2, 'selection must reuse the node and its existing decode');
    assert.equal(overlay.classList.has('hidden'), false);
})().catch(error => { console.error(error); process.exitCode = 1; });
""")
