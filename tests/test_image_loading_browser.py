"""Browser coverage for image presentation with intercepted loopback requests."""

import os
from pathlib import Path
import time

import nicegui
import pytest
from nicegui import Client, ui

from pixivvault_nicegui.ui import theme
from pixivvault_nicegui.ui.image_failure import loading_image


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


def take_request(page, pending, name):
    deadline = time.monotonic() + 3
    while name not in pending and time.monotonic() < deadline:
        page.wait_for_timeout(20)
    assert name in pending, f'Browser did not request the fake image {name}'
    return pending.pop(name)


def resolve(page, pending, name, status=200):
    take_request(page, pending, name).fulfill(
        status=status, content_type='image/svg+xml', headers={'Cache-Control': 'no-store'},
        body=PICTURE if status == 200 else '',
    )


def mount_cards(page, paths):
    page.evaluate("""paths => {
        window.path_prefix = '';
        window.props = Vue.reactive({
            cards: paths.map((src, i) => ({work_id:String(i), src, rank:'#' + (i + 1),
                                         title:'作品 ' + (i + 1), author:'合成データ'})),
            grid_active:true, render_epoch:1, retry_epoch:0, progress_slot:'progress-slot',
        });
        const app = Vue.createApp({render:() => Vue.h('div', {style:'height:480px; display:flex; flex-direction:column'}, [
            Vue.h('div', {class:'pv-gallery-scroll', style:'flex:1 1 0; min-height:0; position:relative'}, [
                Vue.h(CardGrid, {...props, class:'pv-grid', style:'grid-template-columns:repeat(4,1fr)'})
            ]),
            Vue.h('div', {id:'progress-slot', class:'pv-image-progress-anchor pv-image-progress-footer'})
        ])});
        app.use(Quasar);
        app.mount('#app');
    }""", paths)


def mount_saved_authors(page):
    page.evaluate("""() => {
        window.path_prefix = '';
        window.props = Vue.reactive({
            layout:'library-author', grid_active:true, render_epoch:1, retry_epoch:0,
            cards:['a','b','c'].map(id => ({work_id:id, title:id, saved_thumb:true,
                representative_id:'work-' + id, src:'/media/' + id})),
        });
        Vue.createApp({render:() => Vue.h(CardGrid, {...props, class:'pv-grid'})})
            .use(Quasar).mount('#app');
    }""")


@pytest.mark.parametrize('status', [200, 404])
def test_saved_author_cover_starts_before_siblings_and_releases_them(image_page, status):
    page, pending, expect = image_page
    # Keep the timeout fallback from masking a missing load/error handler.
    page.clock.install(time=1_700_000_000)
    page.clock.pause_at(1_700_000_010)
    mount_saved_authors(page)
    cards = page.locator('.pv-library-author-card')
    assert cards.evaluate_all('nodes => nodes.map(n => n.dataset.authorId)') == ['a', 'b', 'c']
    assert cards.locator('img').evaluate_all('nodes => nodes.map(n => n.getAttribute("src"))') == [
        '/media/a', None, None]
    resolve(page, pending, 'a', status)
    for name in ('b', 'c'):
        resolve(page, pending, name)
    expect(cards.locator('img').nth(2)).to_have_attribute('src', '/media/c')
    expect(cards.locator('[data-testid=thumbnail-unavailable]')).to_have_count(int(status != 200))


def test_saved_cover_priority_does_not_bypass_a_foreground_viewer(image_page):
    page, pending, _ = image_page
    page.clock.install(time=1_700_000_000)
    page.evaluate("""() => {
        const viewer = document.createElement('div');
        viewer.dataset.testid = 'library-viewer';
        viewer.dataset.viewerPending = 'true';
        document.body.append(viewer);
    }""")
    mount_saved_authors(page)
    page.clock.fast_forward(300)
    assert not page.locator('.pv-library-author-card img[src]').count()
    assert not pending
    page.evaluate("document.querySelector('[data-testid=library-viewer]').remove()")
    for name in ('a', 'b', 'c'):
        resolve(page, pending, name)


def test_stalled_saved_cover_cannot_block_other_authors_or_a_new_search(image_page):
    page, pending, expect = image_page
    mount_saved_authors(page)
    first = take_request(page, pending, 'a')
    page.evaluate('props.cards = props.cards.slice(1); props.render_epoch++')
    # The first remaining card starts even while the previous request is outstanding.
    second = take_request(page, pending, 'b')
    resolve(page, pending, 'c')
    first.abort()
    second.abort()
    expect(page.locator('.pv-library-author-card')).to_have_count(2)


def test_retired_loading_animation_stays_stopped_after_screenshot_cleanup(image_page):
    page, pending, expect = image_page
    page.evaluate("""() => {
        window.path_prefix = '';
        window.props = Vue.reactive({src:'/media/slow', request_id:1});
        Vue.createApp({render:() => Vue.h(VerifiedImage, props)}).mount('#app');
    }""")
    ring = page.locator('.pv-image-ring')
    expect(ring).to_be_visible()
    page.wait_for_function("""() => {
        window.retiredRing = document.querySelector('.pv-image-ring')?.getAnimations()[0];
        return !!window.retiredRing;
    }""")
    # Screenshot cleanup may resume the animation after its image completed.
    page.evaluate('retiredRing.cancel()')
    resolve(page, pending, 'slow')
    expect(page.locator('[data-pv-displayed=true]')).to_be_visible()
    page.evaluate('retiredRing.play()')
    page.wait_for_timeout(50)
    assert page.evaluate("""() => retiredRing.playState !== 'running' ||
        retiredRing.effect.target.checkVisibility()""")
    page.evaluate("props.src='/media/next'; props.request_id++")
    expect(page.locator('.pv-image-ring')).to_be_visible()
    assert page.evaluate("""() => {
        const current = document.querySelector('.pv-image-ring').getAnimations()[0];
        return current && current !== retiredRing && current.playState === 'running';
    }""")
    resolve(page, pending, 'next')
    expect(page.locator('[data-pv-displayed=true]')).to_have_attribute('src', '/media/next')


def test_loading_animation_tracks_visibility_and_motion_preferences(image_page):
    page, pending, expect = image_page
    page.evaluate("""() => {
        window.path_prefix = '';
        window.props = Vue.reactive({src:'/media/slow', request_id:1});
        window.loadingApp = Vue.createApp({render:() => Vue.h(VerifiedImage, props)});
        loadingApp.mount('#app');
    }""")
    expect(page.locator('.pv-image-ring')).to_be_visible()
    page.wait_for_function("""() => {
        window.firstRing = document.querySelector('.pv-image-ring').getAnimations()[0];
        return firstRing?.playState === 'running';
    }""")
    page.evaluate("document.querySelector('#app').style.display='none'")
    page.wait_for_function("firstRing.playState === 'idle'")
    page.evaluate('firstRing.play()')
    page.wait_for_function("firstRing.playState === 'finished'")
    page.evaluate("document.querySelector('#app').style.display=''")
    page.wait_for_function("""() => {
        window.secondRing = document.querySelector('.pv-image-ring').getAnimations()[0];
        return secondRing && secondRing !== firstRing && secondRing.playState === 'running';
    }""")
    page.emulate_media(reduced_motion='reduce')
    page.wait_for_function("secondRing.playState === 'idle'")
    assert page.locator('.pv-image-ring').evaluate('node => node.getAnimations().length') == 0
    page.emulate_media(reduced_motion='no-preference')
    page.wait_for_function("""() => {
        window.thirdRing = document.querySelector('.pv-image-ring').getAnimations()[0];
        return thirdRing && thirdRing !== secondRing && thirdRing.playState === 'running';
    }""")
    page.evaluate('thirdRing.cancel(); loadingApp.unmount(); thirdRing.play()')
    page.wait_for_function("thirdRing.playState === 'finished'")


def test_finishing_one_image_keeps_another_loading_ring_running(image_page):
    page, pending, expect = image_page
    page.evaluate("""() => {
        window.path_prefix = '';
        Vue.createApp({render:() => Vue.h('div', [
            Vue.h(VerifiedImage, {src:'/media/first', request_id:1, 'data-testid':'first-image'}),
            Vue.h(VerifiedImage, {src:'/media/second', request_id:1, 'data-testid':'second-image'})
        ])}).mount('#app');
    }""")
    first = page.get_by_test_id('first-image')
    second = page.get_by_test_id('second-image')
    expect(first.locator('.pv-image-ring')).to_be_visible()
    expect(second.locator('.pv-image-ring')).to_be_visible()
    page.wait_for_function("""() => {
        const rings = [...document.querySelectorAll('.pv-image-ring')];
        [window.firstRing, window.secondRing] = rings.map(ring => ring.getAnimations()[0]);
        return firstRing?.playState === 'running' && secondRing?.playState === 'running';
    }""")
    page.evaluate('firstRing.cancel()')
    resolve(page, pending, 'first')
    expect(first.locator('[data-pv-displayed=true]')).to_be_visible()
    page.evaluate('firstRing.play()')
    page.wait_for_function("firstRing.playState === 'finished'")
    assert page.evaluate("secondRing.playState === 'running'")
    expect(second.locator('.pv-image-ring')).to_be_visible()
    resolve(page, pending, 'second')
    expect(second.locator('[data-pv-displayed=true]')).to_be_visible()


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
    resolve(page, pending, 'fail', 503)
    expect(error.get_by_text('画像を取得できませんでした')).to_be_visible()
    expect(empty.get_by_text('画像なし')).to_be_visible()
    capture(page, 'cards-loading-failed-empty')
    resolve(page, pending, 'slow')
    expect(slow.get_by_test_id('thumbnail-loading')).to_be_hidden()
    expect(slow.locator('img')).to_have_js_property('naturalWidth', 160)
    after = slow.bounding_box()
    assert {k: after[k] for k in ('x', 'width', 'height')} == {k: before[k] for k in ('x', 'width', 'height')}
    banner_box = page.locator('.pv-image-progress').bounding_box()
    scroll_box = page.locator('.pv-gallery-scroll').bounding_box()
    assert banner_box['y'] >= scroll_box['y'] + scroll_box['height'] - 0.5
    assert banner_box['y'] + banner_box['height'] <= 480.5
    page.evaluate("props.retry_epoch++")
    expect(error.get_by_test_id('thumbnail-loading')).to_be_visible()
    resolve(page, pending, 'fail')
    expect(error.get_by_test_id('thumbnail-loading')).to_be_hidden()
    expect(error.locator('img')).to_have_js_property('naturalWidth', 160)
    assert slow.bounding_box() == before
    capture(page, 'cards-ready')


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
    assert page.locator('.pv-image-loading-float').evaluate("""el => {
        const rect = el.getBoundingClientRect();
        return rect.left === 0 && rect.top === 0 && rect.right === innerWidth && rect.bottom === innerHeight;
    }""")
    expect(page.get_by_test_id('viewer-image-placeholder')).to_have_count(0)
    capture(page, 'viewer-initial-loading')
    page.clock.fast_forward(8250)
    expect(page.get_by_text('時間がかかっています（8 秒）').filter(visible=True)).to_be_visible()
    capture(page, 'viewer-slow')
    resolve(page, pending, 'front')
    front = page.locator('[data-pv-displayed=true]')
    expect(front).to_have_attribute('src', '/media/front')
    capture(page, 'viewer-ready')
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
    take_request(page, pending, 'next').abort()
    expect(page.locator('.pv-image-loading-retained')).to_be_visible()
    expect(page.locator('img[src="/media/new"]')).to_be_attached()
    resolve(page, pending, 'new', 503)
    expect(page.get_by_text('画像を取得できませんでした')).to_be_visible()
    expect(front).to_have_attribute('src', '/media/front')
    capture(page, 'viewer-failed')
    page.evaluate("change('')")
    expect(page.get_by_test_id('viewer-image-placeholder')).to_be_visible()
    expect(page.get_by_text('画像を取得できませんでした')).to_have_count(0)
    capture(page, 'viewer-empty')
    page.evaluate("props.awaiting_source = true; props.event_source = 'animation'; props.request_id++")
    expect(page.get_by_text('画像を読み込んでいます', exact=True).filter(visible=True)).to_be_visible()
    page.clock.fast_forward(8250)
    elapsed = page.get_by_text('時間がかかっています（8 秒）').filter(visible=True)
    expect(elapsed).to_be_visible()
    page.evaluate("props.awaiting_source = false; change('animation-frame')")
    expect(elapsed).to_be_visible()
    resolve(page, pending, 'animation-frame')
    expect(front).to_have_attribute('src', '/media/animation-frame')
    expect(elapsed).to_be_hidden()


@pytest.mark.parametrize('viewer_id', ['recommend-viewer', 'gallery-viewer',
                                       'view-history-viewer', 'library-viewer'])
def test_initial_viewer_loading_has_one_status_and_blocks_background(image_page, viewer_id):
    page, pending, expect = image_page
    page.evaluate("""viewerId => {
        window.props = Vue.reactive({src:'/media/slow', request_id:1, auto_reveal:true});
        const app = Vue.createApp({render:() => Vue.h('div', [
            Vue.h('button', {id:'behind', style:'position:fixed;inset:0'}, 'behind'),
            Vue.h('div', {class:'pv-viewer-overlay hidden', 'data-testid':viewerId,
                'data-viewer-pending':'true', style:'position:fixed;inset:0'}, [
                Vue.h('header', [Vue.h('button', {'data-testid':'viewer-close'}, 'close')]),
                Vue.h(VerifiedImage, props)
            ])
        ])});
        app.use(Quasar);
        app.mount('#app');
    }""", viewer_id)
    expect(page.get_by_text('画像を読み込んでいます', exact=True).filter(visible=True)).to_have_count(1)
    expect(page.get_by_test_id('viewer-close')).to_be_hidden()
    expect(page.get_by_test_id('viewer-loading-close')).to_be_visible()
    assert page.evaluate("document.elementFromPoint(10, innerHeight - 10).id !== 'behind'")
    resolve(page, pending, 'slow')


def test_list_progress_counts_started_requests_and_preserves_scroll(image_page):
    page, pending, expect = image_page
    mount_cards(page, ['/media/slow', '/media/ready', '/media/fail', *[None]*98, '/media/far'])
    scroll = page.locator('.pv-gallery-scroll')
    progress = page.get_by_role('progressbar', name='一覧の画像読み込み')
    expect(page.locator('img[src="/media/ready"]')).to_be_attached()
    resolve(page, pending, 'ready')
    expect(progress).to_be_hidden()
    scroll.evaluate('node => { node.scrollTop = 30; }')
    expect(progress).to_have_attribute('aria-valuemax', '3')
    expect(progress).to_have_attribute('aria-valuenow', '1')
    expect(page.get_by_test_id('thumbnail-progress-count')).to_have_text('（1 / 3）')
    assert 'far' not in pending
    assert scroll.evaluate('node => node.scrollTop') == 30
    capture(page, 'list-progress')
    resolve(page, pending, 'fail', 503)
    expect(progress).to_have_attribute('aria-valuenow', '2')
    expect(page.get_by_text('1 件失敗。画面に取得停止の表示がないか、通信状態を確認してください。')).to_be_visible()
    resolve(page, pending, 'slow')
    expect(progress).to_be_hidden()
    expect(page.get_by_text('1 件失敗。画面に取得停止の表示がないか、通信状態を確認してください。')).to_be_visible()
    assert scroll.evaluate('node => node.scrollTop') == 30
    capture(page, 'list-failure')
    assert 'far' not in pending

    scroll.evaluate('node => { node.scrollTop = node.scrollHeight; }')
    expect(progress).to_have_attribute('aria-valuemax', '1')
    assert 'far' in pending
    # O1: progress remains visible below the viewport, even at the last row, without overlapping cards.
    box = page.locator('.pv-image-progress').bounding_box()
    sbox = scroll.bounding_box()
    assert box['y'] >= sbox['y'] + sbox['height'] - 0.5
    assert box['y'] + box['height'] <= 480.5
    page.evaluate('props.cards = props.cards.slice(0, -1)')
    take_request(page, pending, 'far').abort()
    expect(progress).to_be_hidden()
    capture(page, 'list-cancelled')


@pytest.mark.parametrize('awaiting_source', [False, True])
def test_quasar_preview_uses_same_skeleton_and_respects_reduced_motion(image_page, awaiting_source):
    page, pending, expect = image_page
    client = Client(ui.page('/_image_loading_fixture'))
    try:
        with client:
            preview = loading_image('' if awaiting_source else '/media/preview',
                                    awaiting_source=awaiting_source)
        descriptor = preview._to_dict()
    finally:
        client.delete()
    image_js = STATIC.parent / 'elements' / 'image.js'
    page.add_script_tag(content=image_js.read_text(encoding='utf-8').replace(
        'export default {', 'window.NiceImage = {', 1))
    page.emulate_media(reduced_motion='reduce')
    page.evaluate("""([element, size]) => {
        window.path_prefix = '';
        window.previewProps = Vue.reactive(element.props);
        const slots = Object.fromEntries(Object.entries(element.slots || {})
            .filter(([, slot]) => slot.template)
            .map(([name, slot]) => [name, () => Vue.h({template:slot.template})]));
        const app = Vue.createApp({render:() => Vue.h(NiceImage, {
            ...previewProps, class:element.class, width:size, height:size
        }, slots)});
        app.use(Quasar);
        app.mount('#app');
    }""", [descriptor, '64px' if awaiting_source else '160px'])
    skeleton = page.locator('.pv-image-skeleton').filter(visible=True)
    expect(skeleton).to_be_visible()
    expect(skeleton).to_have_attribute('aria-busy', 'true')
    expect(skeleton.get_by_text('読込中')).to_be_visible()
    ring = skeleton.locator('.pv-image-ring')
    assert ring.evaluate('node => getComputedStyle(node).animationName') == 'none'
    assert skeleton.evaluate("node => getComputedStyle(node, '::before').content") == 'none'
    if awaiting_source:
        assert 'preview' not in pending
        capture(page, 'preview-waiting-for-source')
        page.evaluate("previewProps.src = '/media/preview'")
        expect(page.locator('img[src="/media/preview"]')).to_be_attached()
    else:
        assert skeleton.evaluate("node => getComputedStyle(node.closest('.q-img__loading')).opacity") == '1'
        capture(page, 'preview-reduced-motion')
    resolve(page, pending, 'preview')
    expect(skeleton).to_be_hidden()
    expect(page.locator('img')).to_have_js_property('naturalWidth', 160)

def test_sparse_library_context_menu_stays_local(image_page):
    """Use the product card payload and rendered menu; abort all external traffic."""
    from types import SimpleNamespace
    from pixivvault_nicegui.author_zip_catalog import Store, _pages
    from pixivvault_nicegui import sparse_display
    from pixivvault_nicegui.ui.library_view import LibraryView

    source = Store('author(456)', None, 'author', '2026-12-30T00:00:00+00:00')
    pages = _pages([('work(123)_1.png', 10, (1,)), ('work(123)_3.png', 10, (3,))],
                   source, ())
    work = sparse_display.rows('456', pages)['123'].library_work()
    view = LibraryView.__new__(LibraryView)
    view.services = SimpleNamespace(desktop=object())
    view.similarity = object()
    view._saved_thumbnail = lambda *_: False
    view._image_provider = SimpleNamespace(
        url=lambda *_: '/media/sparse', can_open=lambda *_: True,
        can_open_external=lambda *_: False)
    card = view._make_page_card(SimpleNamespace(work=work, page_no=1, legacy_page_no=2))
    assert work.display_only_pages == (0, 2)
    assert [(e['key'], e['enabled'], e['href']) for e in card['menu']] == [
        ('similar', False, None), ('external', False, None),
        ('pixiv', True, 'https://www.pixiv.net/artworks/123'),
    ]

    page, pending, expect = image_page
    page.add_script_tag(path=UI / 'focus_recovery.js')
    outbound = []
    popups = []
    page.context.on('request', lambda req: outbound.append(req.url)
                    if not req.url.startswith(('data:', 'blob:', ORIGIN + '/')) else None)
    page.on('popup', lambda popup: popups.append(popup.url))
    page.evaluate("""card => {
        window.path_prefix = '';
        window.cardEvents = [];
        Vue.createApp({render:() => Vue.h(CardGrid, {
            cards:[card], layout:'library-page', grid_active:true, render_epoch:1, retry_epoch:0,
            onCardAction:event => cardEvents.push(event),
        })}).use(Quasar).mount('#app');
    }""", card)
    resolve(page, pending, 'sparse')
    tile = page.locator('.pv-library-page-card')
    expect(tile).to_be_visible()
    assert outbound == [] and popups == [] and page.evaluate('cardEvents') == []
    tile.click(button='right')
    menu = page.get_by_role('menu')
    expect(menu).to_be_visible()
    expect(menu.get_by_test_id(card['menu'][2]['testid'])).to_have_attribute(
        'href', 'https://www.pixiv.net/artworks/123')
    for item in card['menu'][:2]:
        assert menu.get_by_test_id(item['testid']).get_attribute('href') is None
    assert outbound == [] and popups == [] and page.evaluate('cardEvents') == []
    page.keyboard.press('Escape')
    expect(menu).not_to_be_visible()
    assert outbound == [] and popups == [] and page.evaluate('cardEvents') == []
