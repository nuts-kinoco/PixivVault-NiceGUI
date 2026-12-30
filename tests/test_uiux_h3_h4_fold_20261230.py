"""Regression tests for H-3, H-4, and 640x400 folded learning portrait image."""
from __future__ import annotations

import asyncio
from pathlib import Path
from threading import Event, Lock, RLock
from types import SimpleNamespace

import nicegui
import pytest
from nicegui import Client, ui

from pixivvault_nicegui.metadata_auto import MetadataStatus
from pixivvault_nicegui.metadata_runner import MetadataRunSummary
from pixivvault_nicegui.queue_log import QueueLog
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui import theme
from pixivvault_nicegui.ui.automation_dialog import AutomationDialog, summaries

ORIGIN = 'http://127.0.0.1:22776'
STATIC = Path(nicegui.__file__).with_name('static')
UI = Path(theme.__file__).parent
SQUARE_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160">'
    '<rect width="160" height="160" fill="#30658b"/>'
    '<circle cx="80" cy="80" r="45" fill="#ffc56d"/></svg>'
)
PORTRAIT_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="849" height="1200">'
    '<rect width="849" height="1200" fill="#2c4a6e"/>'
    '<rect x="60" y="60" width="729" height="1080" fill="#d9a05b"/></svg>'
)


@pytest.fixture
def ui_page(tmp_path):
    playwright = pytest.importorskip('playwright.sync_api')
    with playwright.sync_playwright() as runner:
        if not Path(runner.chromium.executable_path).is_file():
            pytest.skip('Playwright Chromium is unavailable')
        context = runner.chromium.launch_persistent_context(
            str(tmp_path / 'profile'),
            viewport={'width': 1280, 'height': 800},
            headless=True,
            service_workers='block',
            args=['--proxy-server=http://127.0.0.1:1', '--disable-background-networking'],
        )
        pending: dict[str, object] = {}

        def hold(route):
            name = route.request.url.removeprefix(ORIGIN + '/media/')
            if name.startswith('ok'):
                route.fulfill(
                    status=200,
                    content_type='image/svg+xml',
                    headers={'Cache-Control': 'no-store'},
                    body=SQUARE_SVG,
                )
            elif name == 'portrait':
                route.fulfill(
                    status=200,
                    content_type='image/svg+xml',
                    headers={'Cache-Control': 'no-store'},
                    body=PORTRAIT_SVG,
                )
            else:
                pending[name] = route

        try:
            context.route('**/*', lambda route: route.abort())
            context.route(ORIGIN + '/fonts/*', lambda route: route.fulfill(
                path=STATIC / 'fonts' / route.request.url.rsplit('/', 1)[1]))
            context.route(ORIGIN + '/', lambda route: route.fulfill(
                content_type='text/html', body='<main id="app" style="position:relative"></main>'))
            context.route(ORIGIN + '/media/**', hold)
            page = context.pages[0]
            page.goto(ORIGIN + '/')
            page.add_style_tag(path=STATIC / 'quasar.unimportant.prod.css')
            page.add_style_tag(path=STATIC / 'quasar.important.prod.css')
            page.add_style_tag(path=STATIC / 'fonts.css')
            page.add_style_tag(content=theme.CSS)
            page.evaluate('''async source => {
                const url = URL.createObjectURL(new Blob([source], {type:'text/javascript'}));
                try { window.Vue = await import(url); }
                finally { URL.revokeObjectURL(url); }
            }''', (STATIC / 'vue.esm-browser.prod.js').read_text(encoding='utf-8'))
            page.add_script_tag(path=STATIC / 'quasar.umd.prod.js')
            for filename, name in [('card_grid.js', 'CardGrid'), ('verified_image.js', 'VerifiedImage')]:
                page.add_script_tag(content=(UI / filename).read_text(encoding='utf-8').replace(
                    'export default {', f'window.{name} = {{', 1))
            yield page, pending, playwright.expect
        finally:
            for route in pending.values():
                route.abort()
            context.close()


def _wait_route(page, pending, name):
    import time
    deadline = time.monotonic() + 5
    while name not in pending and time.monotonic() < deadline:
        page.wait_for_timeout(20)
    assert name in pending, f'Browser did not request /media/{name}'
    return pending.pop(name)


def _resolve(page, pending, name, status=200):
    _wait_route(page, pending, name).fulfill(
        status=status,
        content_type='image/svg+xml',
        headers={'Cache-Control': 'no-store'},
        body=SQUARE_SVG if status == 200 else '',
    )


def test_h3_thumbnail_failure_banner_normal_flow_without_overlapping_cards(ui_page):
    page, pending, expect = ui_page
    paths = ['/media/slow', '/media/fail', *[f'/media/ok{i}' for i in range(10)]]
    page.evaluate("""paths => {
        window.path_prefix = '';
        window.props = Vue.reactive({
            cards: paths.map((src, i) => ({
                work_id: String(i), src, rank: '#' + (i + 1),
                title: '作品 ' + (i + 1), author: '合成データ',
            })),
            grid_active: true, render_epoch: 1, retry_epoch: 0, progress_slot: 'progress-slot',
        });
        const app = Vue.createApp({
            render: () => Vue.h('div', {
                class: 'pv-gallery-scroll',
                style: 'height:480px; width:900px; position:relative',
            }, [
                Vue.h('div', {id: 'progress-slot', class: 'pv-image-progress-anchor'}),
                Vue.h(CardGrid, {
                    ...props, class: 'pv-grid',
                    style: 'grid-template-columns:repeat(4,1fr)',
                }),
            ]),
        });
        app.use(Quasar);
        app.mount('#app');
    }""", paths)

    progress_bar = page.get_by_role('progressbar', name='一覧の画像読み込み')
    failure_text = '1 件失敗。画面に取得停止の表示がないか、通信状態を確認してください。'
    slot = page.locator('#progress-slot')
    first_card = page.locator('[data-work-id="0"]')

    row1_top_initial = first_card.bounding_box()['y']

    # While loading (before failure), progress anchor stays sticky with zero height.
    expect(progress_bar).to_be_visible()
    loading_style = slot.evaluate("""el => {
        const cs = getComputedStyle(el);
        return {position: cs.position, height: cs.height, zIndex: cs.zIndex};
    }""")
    assert loading_style == {'position': 'sticky', 'height': '0px', 'zIndex': '5'}, loading_style
    assert first_card.bounding_box()['y'] == pytest.approx(row1_top_initial, abs=0.5)

    # While still loading after a failure, progress anchor still stays sticky with zero height.
    _resolve(page, pending, 'fail', 503)
    expect(page.get_by_text(failure_text)).to_be_visible()
    expect(progress_bar).to_be_visible()
    mixed_style = slot.evaluate("""el => {
        const cs = getComputedStyle(el);
        return {position: cs.position, height: cs.height, zIndex: cs.zIndex};
    }""")
    assert mixed_style == {'position': 'sticky', 'height': '0px', 'zIndex': '5'}, mixed_style
    assert first_card.bounding_box()['y'] == pytest.approx(row1_top_initial, abs=0.5)

    # After loading finishes with a remaining failure, the failure notice uses normal flow.
    _resolve(page, pending, 'slow', 200)
    expect(progress_bar).to_be_hidden()
    expect(page.get_by_text(failure_text)).to_be_visible()
    assert page.locator('.pv-image-progress button').count() == 0

    done_metrics = page.evaluate("""() => {
        const scroll = document.querySelector('.pv-gallery-scroll');
        const slot = document.querySelector('#progress-slot');
        const banner = document.querySelector('.pv-image-progress');
        const row1Tops = ['0', '1', '2', '3'].map(
            id => document.querySelector(`[data-work-id="${id}"]`).getBoundingClientRect().top
        );
        const cs = getComputedStyle(slot);
        return {
            position: cs.position,
            slotHeight: slot.getBoundingClientRect().height,
            bannerBottom: banner.getBoundingClientRect().bottom,
            row1MinTop: Math.min(...row1Tops),
            scrollTopBefore: scroll.scrollTop,
        };
    }""")
    assert done_metrics['position'] == 'static', done_metrics
    assert done_metrics['slotHeight'] > 0, done_metrics
    assert done_metrics['bannerBottom'] <= done_metrics['row1MinTop'] + 0.5, done_metrics

    # Scrolling down scrolls the failure notice out instead of keeping it pinned over cards.
    after_scroll = page.evaluate("""() => {
        const scroll = document.querySelector('.pv-gallery-scroll');
        scroll.scrollTop = 120;
        const sr = scroll.getBoundingClientRect();
        const br = document.querySelector('.pv-image-progress').getBoundingClientRect();
        return {scrollTop: sr.top, bannerTop: br.top};
    }""")
    assert after_scroll['bannerTop'] < after_scroll['scrollTop'], after_scroll


def _build_metadata_automation_fixture(monkeypatch):
    monkeypatch.setattr('pixivvault_nicegui.request_policy.metadata_auto_rate_stopped', lambda: False)
    reader = SimpleNamespace(_verified_identity='55', _auth_epoch=1, _closed=False)
    owner = (reader, '55')
    services = SimpleNamespace(
        closing=False,
        live_client=reader,
        native_profile=None,
        _request_retry=None,
        managed_scheduler=None,
        managed_schedule_runner=None,
        managed_downloads=object(),
        following_sync=None,
        preferences=None,
        shared_log=QueueLog(),
        _metadata_auto_seen=True,
        _metadata_run_lock=Lock(),
        _metadata_stop_lock=RLock(),
        _metadata_cancel_event=Event(),
        _metadata_auto=SimpleNamespace(next_run_display='2026-12-30 18:40'),
        _automation_metadata_result=None,
        managed_metadata_status=lambda: MetadataStatus(10, 20, 10, 0, 0),
        run_managed_metadata_all=lambda: MetadataRunSummary(target=3, filled=3),
    )
    services.stop_managed_metadata = ApplicationServices.stop_managed_metadata.__get__(services)
    return services, owner


def _build_dialog(client, services):
    shell = SimpleNamespace(
        services=services,
        client=client,
        closed=False,
        _tab_available=lambda key: key == 'metadata',
        get_recovery_view=None,
        request_status_view=None,
    )
    entrance = ui.button('自動処理').props('data-testid=automation-open')
    settings = ui.button('設定').props('data-testid=preferences-open')
    dialog = AutomationDialog(shell, entrance, settings)
    dialog.build_status()
    return dialog


def test_h4_metadata_tab_syncs_running_stopping_and_stopped_with_summary(monkeypatch):
    services, owner = _build_metadata_automation_fixture(monkeypatch)
    assert services._metadata_run_lock.acquire(blocking=False)
    client = Client(ui.page('/_h4_metadata_running'))
    automation = None
    try:
        with client:
            automation = _build_dialog(client, services)
            automation.open('metadata')
            view = automation.views['metadata']

            assert summaries(services)['metadata'].state == '実行中'
            assert 'メタデータ補完：実行中' in automation.labels['metadata'].text
            assert view.run_status.text == '取得処理: 実行中'
            assert view.run_all_button.enabled is False
            assert view.stop_button.enabled is True

            # Pressing stop delegates to the existing stop_managed_metadata and updates controls immediately.
            view.stop_run()
            assert services._metadata_cancel_event.is_set() is True
            assert view.stop_button.enabled is False
            assert view.run_status.text == '取得処理: 停止要求中（通信完了待ち）'
            automation.refresh_summary()
            assert summaries(services)['metadata'].state == '停止要求中（通信完了待ち）'
            assert 'メタデータ補完：停止要求中（通信完了待ち）' in automation.labels['metadata'].text

            # After the background run finishes as cancelled, controls return to stopped/idle.
            services._metadata_cancel_event.clear()
            services._automation_metadata_result = (owner, 'cancelled', None, '2026-12-30 18:30')
            services._metadata_run_lock.release()
            automation.refresh_summary()
            assert summaries(services)['metadata'].state == '停止しました'
            assert view.run_status.text == '取得処理: 停止しました'
            assert view.run_all_button.enabled is True
            assert view.stop_button.enabled is False
    finally:
        if services._metadata_run_lock.locked():
            services._metadata_run_lock.release()
        if automation is not None:
            automation.close()
        client.delete()


@pytest.mark.asyncio
async def test_h4_metadata_tab_syncs_transition_from_idle_to_background_run_and_preserves_manual_result(monkeypatch):
    services, owner = _build_metadata_automation_fixture(monkeypatch)
    client = Client(ui.page('/_h4_metadata_transition'))
    automation = None
    try:
        with client:
            automation = _build_dialog(client, services)
            automation.open('metadata')
            view = automation.views['metadata']

            assert view.run_status.text == '取得処理: 予定待ち'
            assert view.run_all_button.enabled is True
            assert view.stop_button.enabled is False

            # Transition from idle to background run updates text and button enablement.
            assert services._metadata_run_lock.acquire(blocking=False)
            automation.refresh_summary()
            assert view.run_status.text == '取得処理: 実行中'
            assert view.run_all_button.enabled is False
            assert view.stop_button.enabled is True

            # Returning to idle unlocks run button and clears stop button.
            services._automation_metadata_result = (owner, None, None, '2026-12-30 18:31')
            services._metadata_run_lock.release()
            automation.refresh_summary()
            assert view.run_status.text == '取得処理: 予定待ち'
            assert view.run_all_button.enabled is True
            assert view.stop_button.enabled is False

            # A manual run result is preserved across idle summary syncs.
            await view.run_all()
            assert view.run_status.text.startswith('取得結果: ')
            manual_text = view.run_status.text
            view.update_automation_controls('予定待ち', False)
            assert view.run_status.text == manual_text

            # The next background run switches back to running state.
            assert services._metadata_run_lock.acquire(blocking=False)
            automation.refresh_summary()
            assert view.run_status.text == '取得処理: 実行中'
            assert view.run_all_button.enabled is False
            assert view.stop_button.enabled is True
    finally:
        if services._metadata_run_lock.locked():
            services._metadata_run_lock.release()
        if automation is not None:
            automation.close()
        client.delete()


def test_learning_fold_portrait_image_fits_frame_without_changing_rail(ui_page):
    page, _, expect = ui_page
    page.set_viewport_size({'width': 640, 'height': 400})
    page.evaluate("""() => {
        window.path_prefix = '';
        window.learningState = Vue.reactive({mode: 'fold', stageHeight: ''});
        const app = Vue.createApp({
            render: () => Vue.h('div', {
                class: 'pv-learning pv-tone-learning',
                style: 'width:100%; height:271px; overflow-y:auto;',
            }, [
                Vue.h('div', {
                    class: 'pv-trend-layout',
                    'data-mode': learningState.mode,
                    'data-stage': 'art',
                    style: learningState.stageHeight
                        ? `--pv-learning-stage-height:${learningState.stageHeight}`
                        : undefined,
                }, [
                    Vue.h('div', {class: 'pv-trend-main'}, [
                        Vue.h('div', {class: 'pv-learning-intro'}, [Vue.h('div', '学習')]),
                        Vue.h('div', {class: 'pv-learning-candidate-heading'}, [Vue.h('div', '作品名')]),
                        Vue.h('div', {class: 'pv-learning-art-stage w-full relative'}, [
                            Vue.h('div', {class: 'pv-learning-art-frame w-full relative'}, [
                                Vue.h(VerifiedImage, {
                                    src: '/media/portrait',
                                    request_id: 1,
                                    alt: '縦長の合成画像',
                                    class: 'pv-view-art',
                                }),
                            ]),
                        ]),
                        Vue.h('div', {class: 'pv-learning-actions'}, [Vue.h('div', 'actions')]),
                        Vue.h('div', {class: 'pv-learning-judgment-controls'}, [Vue.h('div', 'judgments')]),
                    ]),
                    Vue.h('div', {class: 'pv-trend-side'}, [Vue.h('div', 'side')]),
                ]),
            ]),
        });
        app.use(Quasar);
        app.mount('#app');
    }""")

    img = page.locator('.pv-view-art img[data-pv-displayed="true"]')
    expect(img).to_be_visible()

    fold_metrics = page.evaluate("""() => {
        const frame = document.querySelector('.pv-view-art').getBoundingClientRect();
        const img = document.querySelector('.pv-view-art img[data-pv-displayed="true"]').getBoundingClientRect();
        return {
            frameTop: frame.top, frameBottom: frame.bottom,
            frameLeft: frame.left, frameRight: frame.right,
            frameHeight: frame.height,
            imgTop: img.top, imgBottom: img.bottom,
            imgLeft: img.left, imgRight: img.right,
            imgWidth: img.width, imgHeight: img.height,
        };
    }""")
    assert fold_metrics['frameHeight'] == pytest.approx(160.0, abs=1.0), fold_metrics
    assert fold_metrics['imgTop'] >= fold_metrics['frameTop'] - 0.5, fold_metrics
    assert fold_metrics['imgBottom'] <= fold_metrics['frameBottom'] + 0.5, fold_metrics
    assert fold_metrics['imgLeft'] >= fold_metrics['frameLeft'] - 0.5, fold_metrics
    assert fold_metrics['imgRight'] <= fold_metrics['frameRight'] + 0.5, fold_metrics
    assert fold_metrics['imgWidth'] / fold_metrics['imgHeight'] == pytest.approx(849 / 1200, abs=0.02), fold_metrics

    # Normal rail dimensions must remain unaffected by the fold-only rule.
    page.set_viewport_size({'width': 1280, 'height': 800})
    page.evaluate("() => { learningState.mode = 'rail'; learningState.stageHeight = '500px'; }")
    page.wait_for_timeout(100)
    rail_metrics = page.evaluate("""() => {
        const frame = document.querySelector('.pv-view-art').getBoundingClientRect();
        const img = document.querySelector('.pv-view-art img[data-pv-displayed="true"]').getBoundingClientRect();
        return {
            frameHeight: frame.height,
            imgTop: img.top, imgBottom: img.bottom,
            frameTop: frame.top, frameBottom: frame.bottom,
        };
    }""")
    assert rail_metrics['frameHeight'] == pytest.approx(500.0, abs=2.0), rail_metrics
    assert rail_metrics['imgTop'] >= rail_metrics['frameTop'] - 0.5, rail_metrics
    assert rail_metrics['imgBottom'] <= rail_metrics['frameBottom'] + 0.5, rail_metrics


