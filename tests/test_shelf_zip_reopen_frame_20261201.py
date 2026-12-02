from pathlib import Path

import nicegui
import pytest
from pixivvault_nicegui.ui import verified_image


@pytest.mark.parametrize('timing, speculation_succeeds', [
    ('ready', True), ('ready', False), ('before_urls', True), ('while_loading', True),
    ('switch_author', True),
])
def test_shelf_direction_change_uses_one_inflight_slot(tmp_path, timing, speculation_succeeds):
    sync = pytest.importorskip('playwright.sync_api').sync_playwright
    vue = Path(nicegui.__file__).with_name('static') / 'vue.esm-browser.prod.js'
    component = Path(verified_image.__file__).with_suffix('.js')
    with sync() as runner:
        if not Path(runner.chromium.executable_path).is_file():
            pytest.skip('Local test Chromium missing')
        browser = runner.chromium.launch(
            headless=True, args=['--disable-gpu', '--disable-webgl', '--disable-software-rasterizer',
                                 '--proxy-server=http://127.0.0.1:1', '--disable-background-networking'])
        page = browser.new_page()
        requests = []

        def media(route):
            url = route.request.url
            if not url.startswith('http://127.0.0.1/media/'):
                route.abort()
                return
            requests.append(url.removeprefix('http://127.0.0.1'))
            route.fulfill(content_type='image/svg+xml', headers={'Cache-Control': 'no-store'},
                          body='<svg xmlns="http://www.w3.org/2000/svg" width="2" height="2"/>')

        page.route('**/*', media)
        try:
            page.set_content('<base href="http://127.0.0.1/"><div class="pv-viewer-overlay">'
                             '<button class="pv-viewer-page-prev">Previous</button>'
                             '<button class="pv-viewer-page-next">Next</button><div id="mount"></div></div>')
            page.evaluate("""async source => {
              const obj = URL.createObjectURL(new Blob([source], {type:'text/javascript'}));
              try { window.Vue = await import(obj); } finally { URL.revokeObjectURL(obj); }
            }""", vue.read_text(encoding='utf8'))
            page.add_script_tag(content=component.read_text(encoding='utf8').replace(
                'export default {', 'window.PvImage = {', 1))
            page.evaluate("""timing => {
              window.events = [];
              window.args = Vue.reactive({src:'/media/101/1/view.png?catalog=local#request-1', request_id:1,
                  preload_src:'/media/101/2/view.png?catalog=local&verified_view=1',
                  alternate_preload_src:'/media/101/0/view.png?catalog=local&verified_view=1',
                  alternate_preload_step:-1});
              const neighbors = {...args};
              if (timing === 'before_urls') Object.assign(args,{preload_src:'',alternate_preload_src:'',alternate_preload_step:0});
              window.publishNeighbor = () => Object.assign(args, neighbors);
              const decode = HTMLImageElement.prototype.decode;
              HTMLImageElement.prototype.decode = function () {
                const result = decode.call(this);
                if (timing === 'while_loading' && this.src.includes('#request-1')) {
                  return result.then(() => new Promise(resolve => { window.finishFront = resolve; }));
                }
                if (!this.src.includes('/0/view.png?catalog=local&verified_view=1')) return result;
                window.speculativeNode = this;
                return result.then(() => new Promise((resolve, reject) => {
                  window.finishDecode = success => success ? resolve() : reject(new Error('retired'));
                }));
              };
              Vue.createApp({render:() => Vue.h(window.PvImage, {...args,
                  onLoad: e => events.push(e), onError: () => events.push('ERROR')})}).mount('#mount');
            }""", timing)
            if timing == 'while_loading':
                page.wait_for_function('typeof finishFront === "function"')
            else:
                page.wait_for_function('events.length === 1')
            page.get_by_role('button', name='Previous').hover()
            if timing == 'before_urls':
                page.evaluate('publishNeighbor()')
            if timing == 'while_loading':
                page.evaluate('finishFront()')
                page.wait_for_function('events.length === 1')
            page.wait_for_function('typeof finishDecode === "function"', timeout=2000)
            assert page.locator('img').count() == 2
            page.evaluate("""() => Object.assign(args,{src:'/media/101/0/view.png?catalog=local#request-2',
                request_id:2,use_preload:true,preload_src:'',alternate_preload_src:''})""")
            page.wait_for_function('document.querySelector("img[src*=verified_view]") === speculativeNode')
            if timing == 'switch_author':
                peer = '/media/202/0/view.png?catalog=peer#request-3'
                page.evaluate("""src => Object.assign(args,{src,request_id:3,use_preload:false})""", peer)
                page.wait_for_function('events.length === 2')
                page.evaluate('finishDecode(true)')
                page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
                assert page.evaluate('events') == ['/media/101/1/view.png?catalog=local#request-1', peer]
                assert page.locator('img[data-pv-displayed=true]').get_attribute('src') == peer
                assert page.locator('img').count() == 1
                return
            page.evaluate('success => finishDecode(success)', speculation_succeeds)
            page.wait_for_function('events.length === 2')
            assert page.evaluate('events[1]') == '/media/101/0/view.png?catalog=local#request-2'
            assert page.evaluate('(speculativeNode === document.querySelector("img[data-pv-displayed=true]"))'
                                 ) is speculation_succeeds
            assert page.locator('img').count() == 1
            assert requests.count('/media/101/0/view.png?catalog=local&verified_view=1') == 1
            assert requests.count('/media/101/0/view.png?catalog=local') == int(not speculation_succeeds)
        finally:
            browser.close()


def test_verified_frame_uses_existing_hidden_slot_when_shelf_closes(tmp_path):
    sync = pytest.importorskip('playwright.sync_api').sync_playwright
    vue = Path(nicegui.__file__).with_name('static') / 'vue.esm-browser.prod.js'
    component = Path(verified_image.__file__).with_suffix('.js')
    with sync() as runner:
        if not Path(runner.chromium.executable_path).is_file():
            pytest.skip('Local test Chromium missing')
        context = runner.chromium.launch_persistent_context(
            str(tmp_path / 'profile'), headless=True,
            args=['--proxy-server=http://127.0.0.1:1', '--disable-background-networking'])
        requested = []
        def media(route):
            if not route.request.url.startswith('http://127.0.0.1/media/'):
                route.abort()
                return
            requested.append(route.request.url)
            size = 2049 if '/oversize/' in route.request.url else 2
            route.fulfill(content_type='image/svg+xml',
                          headers={'Cache-Control': 'no-store'},
                          body=f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}"/>')
        context.route('**/*', media)
        try:
            page = context.pages[0]
            page.set_content('<base href="http://127.0.0.1/"><div id="mount"></div>')
            page.evaluate("""async source => {
              const obj = URL.createObjectURL(new Blob([source], {type:'text/javascript'}));
              try { window.Vue = await import(obj); } finally { URL.revokeObjectURL(obj); }
            }""", vue.read_text(encoding='utf8'))
            page.add_script_tag(content=component.read_text(encoding='utf8').replace(
                'export default {', 'window.PvImage = {', 1))
            page.evaluate("""() => {
              window.events = [];
              window.args = Vue.reactive({src:'/media/101/0/view.png?catalog=local#request-1', request_id:1});
              Vue.createApp({render:() => Vue.h(window.PvImage, {...window.args,
                  onLoad: e => events.push(e), onError: () => events.push('ERROR')})}).mount('#mount');
            }""")
            page.wait_for_function('events.length === 1')
            page.evaluate("""() => {
              window.originalNode = document.querySelector('img[data-pv-displayed="true"]');
              Object.assign(args,{src:'',request_id:2,park_decoded:true});
            }""")
            page.wait_for_function('!document.querySelector("img[data-pv-displayed=true]")')
            assert page.evaluate('originalNode.isConnected'), 'the already-decoded node was lost'
            assert page.locator('img').count() == 1
            page.evaluate("""() => Object.assign(args,{src:'/media/101/0/view.png?catalog=local#request-3',
                request_id:3,park_decoded:false,use_preload:true})""")
            page.wait_for_function('events.length === 2')
            assert page.evaluate('originalNode === document.querySelector("img[data-pv-displayed=true]")')
            assert page.evaluate('events[1]') == '/media/101/0/view.png?catalog=local#request-3'
            assert requested == ['http://127.0.0.1/media/101/0/view.png?catalog=local']
            page.evaluate("""() => Object.assign(args,{preload_src:'/media/101/1/view.png?catalog=local',
                request_id:3})""")
            page.wait_for_function('document.querySelectorAll("img").length === 2')
            page.evaluate("""() => Object.assign(args,{src:'',request_id:4,park_decoded:true,preload_src:''})""")
            page.wait_for_function('document.querySelectorAll("img").length === 1')
            page.evaluate("""() => Object.assign(args,{src:'/media/101/0/view.png?catalog=replaced#request-5',
                request_id:5,park_decoded:false,use_preload:true})""")
            page.wait_for_function('events.length === 3')
            assert page.evaluate('originalNode !== document.querySelector("img[data-pv-displayed=true]")')
            assert requested[-1].endswith('catalog=replaced')

            page.evaluate("""() => Object.assign(args,{src:'',request_id:6,park_decoded:true})""")
            page.wait_for_function('document.querySelector("img[data-pv-displayed=false]")')
            page.evaluate("""() => Object.assign(args,{src:'',request_id:7,park_decoded:false})""")
            page.wait_for_function('!document.querySelector("img")')

            page.evaluate("""() => Object.assign(args,{src:'/media/oversize/0/view.png?catalog=local',
                request_id:8,use_preload:false})""")
            page.wait_for_function('events.length === 4')
            page.evaluate("""() => Object.assign(args,{src:'',request_id:9,park_decoded:true})""")
            page.wait_for_function('!document.querySelector("img")')
        finally:
            context.close()



@pytest.mark.parametrize('case,expected', [('same', True), ('replaced_file', False),
    ('closed_pin', False), ('different_page', False), ('original', False),
    ('receipt_unavailable', False), ('next_existing', True)])
def test_shelf_reopen_checks_pin_and_frozen_local_page_identity(monkeypatch, case, expected):
    from types import SimpleNamespace
    from pixivvault_nicegui.ui.author_saved_gallery import SavedAuthorGallery
    from pixivvault_nicegui.ui.gallery import GalleryView

    def descriptor(work_id, page):
        if case == 'receipt_unavailable':
            raise OSError('unavailable')
        return (0, 'new-local-identity' if case == 'replaced_file' else 'old-local-identity')

    gallery = SavedAuthorGallery.__new__(SavedAuthorGallery)
    pin = SimpleNamespace(shelf_is_current=lambda: case != 'closed_pin', shelf_source_page=descriptor)
    state = SimpleNamespace(selected_artwork=SimpleNamespace(work_id='101'),
                            selected_page=1 if case == 'different_page' else 0)
    gallery.state = state
    gallery.local_pin = pin
    gallery._viewer_active = True
    gallery._page_step = 1
    gallery._quality = 'original' if case == 'original' else 'view'
    gallery._parked_media_receipt = (state, pin, ('101', 0), (0, 'old-local-identity'))
    calls = []
    monkeypatch.setattr(GalleryView, 'request_image', lambda self, *, use_preload: calls.append(use_preload))
    gallery.request_image(use_preload=case == 'next_existing')
    assert calls == [expected]
    assert gallery._parked_media_receipt is None


@pytest.mark.asyncio
async def test_shelf_cannot_reopen_an_old_frame_using_a_later_zip_identity(tmp_path):
    from types import SimpleNamespace
    from zipfile import ZipFile
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView
    from test_author_shelf_rollout_20261201 import _fixture_shelf
    from test_local_media_adapter import png

    svc, catalog, cache = _fixture_shelf(tmp_path)
    client = Client(ui.page('/_author_shelf_later_zip_identity'))
    try:
        with client:
            hub = AuthorBrowseView(svc, None)
            hub.show_saved('92', 'Archive')
            shelf = hub.saved_gallery
            shelf.open('101', 0)
            assert catalog.get('101', 0).data  # The original frame was served.
            with ZipFile(tmp_path / 'Archive(92).zip', 'w') as archive:
                archive.writestr('Art(101)/101_p0.png', png('white'))
                archive.writestr('Art(101)/101_p1.png', png('black'))
                archive.comment = b'replaced after the original frame was served'
            shelf._image_loaded(SimpleNamespace(args=shelf._image_url))
            shelf.close_viewer()
            shelf.open('101', 0)
            assert shelf.viewer_image.props['use_preload'] is False
            hub.close()
            if shelf._lookahead is not None:
                await shelf._lookahead
    finally:
        client.delete()
        svc.images.close()
        svc.preferences.close()
        cache.close()


@pytest.mark.asyncio
async def test_shelf_closing_already_marked_work_does_not_rebuild_cards(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView
    from test_author_shelf_rollout_20261201 import _fixture_shelf

    svc, catalog, cache = _fixture_shelf(tmp_path)
    client = Client(ui.page('/_author_shelf_close_existing'))
    try:
        with client:
            hub = AuthorBrowseView(svc, None)
            hub.show_saved('92', 'Archive')
            shelf = hub.saved_gallery
            shelf.open('101', 0)
            shelf._image_loaded(SimpleNamespace(args=shelf._image_url))
            if shelf._lookahead is not None:
                await shelf._lookahead
            shelf.close_viewer()
            assert shelf.cards['101'].data['actions'][0]['key'] == 'shelf-resume'
            shelf.open('101', 1)
            shelf._image_loaded(SimpleNamespace(args=shelf._image_url))
            if shelf._lookahead is not None:
                await shelf._lookahead
            rebuilds = []
            monkeypatch.setattr(shelf, 'render_gallery', lambda: rebuilds.append(True))
            shelf.close_viewer()
            assert rebuilds == []
            hub.close()
    finally:
        client.delete()
        svc.images.close()
        svc.preferences.close()
        cache.close()
