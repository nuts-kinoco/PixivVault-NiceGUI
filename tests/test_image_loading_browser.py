"""Browser coverage for image presentation with intercepted loopback requests."""

import os
from pathlib import Path

import nicegui
import pytest

from pixivvault_nicegui.ui import theme


ORIGIN = 'http://127.0.0.1:22766'
STATIC = Path(nicegui.__file__).with_name('static')
UI = Path(theme.__file__).parent
PICTURE = ('<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160">'
           '<rect width="160" height="160" fill="#30658b"/>'
           '<circle cx="80" cy="80" r="45" fill="#ffc56d"/></svg>')


@pytest.fixture
def image_page(tmp_path):
    playwright = pytest.importorskip('playwright.sync_api')
    with playwright.sync_playwright() as runner:
        if not Path(runner.chromium.executable_path).is_file():
            pytest.skip('Playwright Chromium is unavailable')
        context = runner.chromium.launch_persistent_context(
            str(tmp_path / 'profile'), viewport={'width': 900, 'height': 690},
            headless=True, service_workers='block',
            args=['--proxy-server=http://127.0.0.1:1', '--disable-background-networking'],
        )
        pending = {}
        def hold(route):
            name = route.request.url.removeprefix(ORIGIN + '/media/')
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


def capture(page, name):
    if directory := os.environ.get('PV_IMAGE_LOADING_SHOTS'):
        for mode in ('dark', 'light'):
            page.evaluate("mode => document.body.classList.toggle('body--light', mode === 'light')", mode)
            page.screenshot(path=Path(directory) / f'{name}-{mode}.png')
        page.evaluate("document.body.classList.remove('body--light')")


def resolve(pending, name, status=200):
    pending.pop(name).fulfill(status=status, content_type='image/svg+xml',
                              body=PICTURE if status == 200 else '')


def mount_cards(page, paths):
    page.evaluate("""paths => {
        window.path_prefix = '';
        window.props = Vue.reactive({
            cards: paths.map((src, i) => ({work_id:String(i), src, rank:'#' + (i + 1),
                                         title:'作品 ' + (i + 1), author:'合成データ'})),
            grid_active:true, render_epoch:1, retry_epoch:0,
        });
        const app = Vue.createApp({render:() => Vue.h('div', {class:'pv-gallery-scroll',
            style:'height:480px; position:relative'}, [
                Vue.h(CardGrid, {...props, class:'pv-grid', style:'grid-template-columns:repeat(4,1fr)'})
            ])});
        app.use(Quasar);
        app.mount('#app');
    }""", paths)


def test_card_loading_delay_success_failure_and_missing(image_page):
    page, pending, expect = image_page
    # Satisfy this request immediately, inside the browser route handler.
    page.context.route(ORIGIN + '/media/instant', lambda route: route.fulfill(
        content_type='image/svg+xml', body=PICTURE))
    mount_cards(page, ['/media/slow', '/media/instant', '/media/fail', None])
    slow = page.locator('[data-work-id="0"] .pv-grid-image')
    instant = page.locator('[data-work-id="1"] .pv-grid-image')
    error = page.locator('[data-work-id="2"]')
    empty = page.locator('[data-work-id="3"]')
    before = slow.bounding_box()
    expect(slow.get_by_test_id('thumbnail-loading')).to_be_hidden()
    expect(instant.locator('img')).to_have_js_property('complete', True)
    expect(slow.get_by_test_id('thumbnail-loading')).to_be_visible()
    expect(slow).to_have_attribute('aria-busy', 'true')
    expect(instant.get_by_test_id('thumbnail-loading')).to_be_hidden()
    resolve(pending, 'fail', 503)
    expect(error.get_by_text('画像を取得できませんでした')).to_be_visible()
    expect(empty.get_by_text('画像なし')).to_be_visible()
    capture(page, 'cards-loading-failed-empty')
    resolve(pending, 'slow')
    expect(slow.get_by_test_id('thumbnail-loading')).to_be_hidden()
    expect(slow.locator('img')).to_have_js_property('naturalWidth', 160)
    assert slow.bounding_box() == before
    page.evaluate("props.retry_epoch++")
    expect(error.get_by_test_id('thumbnail-loading')).to_be_visible()
    resolve(pending, 'fail')
    expect(error.get_by_test_id('thumbnail-loading')).to_be_hidden()


def test_viewer_pending_slow_retained_cancelled_failed_and_empty(image_page):
    page, pending, expect = image_page
    page.clock.install()
    page.evaluate("""() => {
        window.props = Vue.reactive({src:'', request_id:0, retain_previous:true, auto_reveal:true});
        window.overlay = Vue.reactive({hidden:true, pending:true});
        window.change = (source, keep=true) => {
            props.src = source ? '/media/' + source : '';
            props.retain_previous = keep;
            props.request_id++;
        };
        const app = Vue.createApp({render:() => Vue.h('div', {style:'position:relative;height:510px'}, [
            Vue.h('div', {class:['pv-viewer-overlay', {hidden:overlay.hidden}],
                'data-viewer-pending':String(overlay.pending)}, [
                    Vue.h(VerifiedImage, {...props, style:'height:100%'})
                ])
        ])});
        app.mount('#app');
        change('front');
    }""")
    expect(page.get_by_text('画像を読み込んでいます', exact=True).filter(visible=True)).to_be_visible()
    expect(page.get_by_test_id('viewer-image-placeholder')).to_have_count(0)
    capture(page, 'viewer-initial-loading')
    page.clock.fast_forward(8250)
    expect(page.get_by_text('時間がかかっています（8 秒）').filter(visible=True)).to_be_visible()
    capture(page, 'viewer-slow')
    resolve(pending, 'front')
    front = page.locator('[data-pv-displayed=true]')
    expect(front).to_have_attribute('src', '/media/front')
    page.evaluate("""() => {
        overlay.hidden = false;
        overlay.pending = false;
        delete document.querySelector('.pv-viewer-overlay').dataset.pvAutoRevealed;
        change('next');
    }""")
    expect(page.locator('.pv-image-loading-retained')).to_be_visible()
    expect(front).to_have_attribute('src', '/media/front')
    capture(page, 'viewer-retained-loading')
    page.evaluate("change('new')")
    pending.pop('next').abort()
    expect(page.locator('.pv-image-loading-retained')).to_be_visible()
    expect(page.locator('img[src="/media/new"]')).to_be_attached()
    resolve(pending, 'new', 503)
    expect(page.get_by_text('画像を取得できませんでした')).to_be_visible()
    expect(front).to_have_attribute('src', '/media/front')
    capture(page, 'viewer-failed')
    page.evaluate("change('')")
    expect(page.get_by_test_id('viewer-image-placeholder')).to_be_visible()
    expect(page.get_by_text('画像を取得できませんでした')).to_have_count(0)
    capture(page, 'viewer-empty')
