"""Saved shelf preloads must not admit a changed source generation."""

import pytest
from pathlib import Path

from test_author_shelf_rollout_20261201 import _fixture_shelf


@pytest.mark.asyncio
async def test_normal_local_viewer_admits_two_verified_pages(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.gallery import GalleryView

    services, _, cache = _fixture_shelf(tmp_path, third_page=True)
    registry = services.images
    services.images = pin = registry.acquire()
    services.artworks = tuple(work.artwork for work in services.library_snapshot().works)
    client = Client(ui.page('/_d1_normal_local'))
    try:
        with client:
            view = GalleryView(services)
            monkeypatch.setattr(Client, 'has_socket_connection', property(lambda _: True))
            view.open('101')
            view._image_loaded(SimpleNamespace(args=view._image_url))
            assert view.viewer_image.props.get('local_preload') is True
            await view._local_warm_task
            sources = view.viewer_image.props['local_preload_sources']
            assert len(sources) == 2 and all('shelf_media=' in url for url in sources)
            view.move_page(1)
            assert view.viewer_image.props['use_preload'] is True
            assert 'shelf_media=' in view._image_url
    finally:
        client.delete()
        pin.close()
        registry.close()
        services.preferences.close()
        cache.close()


@pytest.mark.parametrize('sizes,expected,viewers', [([19, 19], 2, 1), ([32, 32], 1, 1),
                                                   ([49, 49], 0, 1), ([40, 40], 1, 2)])
def test_local_renderer_admits_only_budgeted_frames(tmp_path, sizes, expected, viewers):
    import nicegui
    from playwright.sync_api import sync_playwright
    from pixivvault_nicegui.ui import verified_image

    vue = Path(nicegui.__file__).with_name('static') / 'vue.esm-browser.prod.js'
    component = Path(verified_image.__file__).with_suffix('.js')
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch_persistent_context(str(tmp_path / 'chromium'), headless=True, args=[
            '--proxy-server=http://127.0.0.1:1', '--disable-background-networking', '--disable-gpu'])
        try:
            page = browser.pages[0]
            requests = []

            def route(handler):
                request = handler.request
                if request.url == 'http://127.0.0.1/':
                    handler.fulfill(content_type='text/html', body='<div id="mount"></div>')
                elif request.method == 'HEAD':
                    i = int(request.url.split('/')[5]) - 1
                    handler.fulfill(headers={'X-PV-Image-Size': f'1024x{sizes[i] * 256}'})
                elif '/media/' in request.url:
                    requests.append(request.url)
                    handler.fulfill(content_type='image/svg+xml', body=(
                        '<svg xmlns="http://www.w3.org/2000/svg" width="2" height="2"/>'))
                else:
                    handler.abort()

            page.route('**/*', route)
            page.goto('http://127.0.0.1/')
            page.evaluate('''async source => {
                const url = URL.createObjectURL(new Blob([source], {type:'text/javascript'}));
                window.Vue = await import(url); URL.revokeObjectURL(url);
            }''', vue.read_text(encoding='utf8'))
            page.add_script_tag(content=component.read_text(encoding='utf8').replace(
                'export default {', 'window.component = {', 1))
            page.evaluate('''viewers => {
                const path = n => `/media/work/${n}/view.png?catalog=a&shelf_media=b`;
                const local = n => path(n) + '&verified_view=1';
                const settings = (n, sources) => Vue.reactive({src:path(n), request_id:1, local_preload:true,
                    preload_src:local(sources[0]), local_preload_sources:sources.map(local)});
                window.props = settings(0, viewers === 1 ? [1, 2] : [1]);
                const instances = viewers === 1 ? [props] : [props, settings(3, [2])];
                window.loads = [];
                window.checked = 0;
                const fetchLocal = window.fetch;
                window.fetch = async (...args) => {
                    const response = await fetchLocal(...args);
                    if (args[1]?.method === 'HEAD') checked++;
                    return response;
                };
                Vue.createApp({render: () => instances.map(options => Vue.h(component, {...options,
                    onLoad: source => loads.push(source)}))}).mount('#mount');
            }''', viewers)
            page.wait_for_function('checked === 2')
            page.wait_for_function('count => loads.length === count', arg=viewers)
            page.wait_for_timeout(100)
            assert len([url for url in requests if 'verified_view=1' in url]) == expected
            if expected == 2:
                page.evaluate('''() => Object.assign(props, {src:props.local_preload_sources[1].replace(
                    '&verified_view=1', '') + '#request-2', request_id:2, use_preload:true,
                    preload_src:'', local_preload_sources:[]})''')
                page.wait_for_function('loads.length === 2')
                assert len(requests) == 3
        finally:
            browser.close()


@pytest.mark.parametrize('allow_promotion', [False, True])
def test_shelf_preload_is_rechecked_before_browser_promotion(tmp_path, allow_promotion):
    import nicegui
    from playwright.sync_api import sync_playwright
    from pixivvault_nicegui.ui import verified_image

    vue = Path(nicegui.__file__).with_name('static') / 'vue.esm-browser.prod.js'
    component = Path(verified_image.__file__).with_suffix('.js')
    requests = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch_persistent_context(str(tmp_path / 'chromium'), headless=True, args=[
            '--proxy-server=http://127.0.0.1:1', '--disable-background-networking'])
        page = browser.pages[0]
        def route(handler):
            request = handler.request
            requests.append((request.method, request.url))
            if request.url == 'http://127.0.0.1/':
                handler.fulfill(content_type='text/html', body='<div id="mount"></div>')
            elif request.method == 'HEAD':
                handler.fulfill(status=200 if allow_promotion else 404)
            elif request.url.endswith('&verified_view=1'):
                handler.fulfill(content_type='image/svg+xml', body=(
                    '<svg xmlns="http://www.w3.org/2000/svg" width="2" height="2"/>'))
            else:
                handler.fulfill(status=404)
        page.route('**/*', route)
        try:
            page.goto('http://127.0.0.1/')
            page.evaluate('''async source => {
                const url = URL.createObjectURL(new Blob([source], {type:'text/javascript'}));
                window.Vue = await import(url); URL.revokeObjectURL(url);
            }''', vue.read_text(encoding='utf8'))
            page.add_script_tag(content=component.read_text(encoding='utf8').replace(
                'export default {', 'window.component = {', 1))
            page.evaluate('''() => {
                window.events = [];
                window.props = Vue.reactive({src:'', request_id:0,
                    preload_src:'/media/x?catalog=a&shelf_media=b&verified_view=1'});
                Vue.createApp({render: () => Vue.h(component, {...props,
                    onLoad: () => events.push('load'), onError: () => events.push('error')})}).mount('#mount');
            }''')
            page.wait_for_function("document.querySelector('img')?.complete")
            page.evaluate('''() => Object.assign(props, {src:'/media/x?catalog=a&shelf_media=b#request-1',
                preload_src:'', use_preload:true, request_id:1})''')
            page.wait_for_function('events.length > 0')
            assert page.evaluate('events') == (['load'] if allow_promotion else ['error'])
            assert any(method == 'HEAD' for method, _ in requests)
        finally:
            browser.close()


@pytest.mark.parametrize('operation', ['admission', 'serve'])
def test_changed_archive_is_not_admitted_or_served_as_verified_preload(tmp_path, operation):
    services, catalog, cache = _fixture_shelf(tmp_path)
    pin = services.images.acquire()
    try:
        assert pin.warm_shelf_page('101', 1, lambda: True)
        assert catalog.peek('101', 1, 'view', promote=False) is not None
        archive = tmp_path / 'Archive(92).zip'
        with archive.open('ab') as stream:
            stream.write(b'changed generation')
        if operation == 'admission':
            assert not pin.warm_shelf_page('101', 1, lambda: True, cached_only=True)
        else:
            with pytest.raises(ValueError):
                services.images.get_versioned(pin.token, '101', 1, 'view', verified_view=True)
    finally:
        pin.close()
        services.images.close()
        services.preferences.close()
        cache.close()


@pytest.mark.parametrize('operation', ['admission', 'serve'])
def test_managed_pending_generation_is_not_used_for_preload(tmp_path, operation):
    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
    from pixivvault_nicegui.managed_download_catalog import build_managed_library
    from pixivvault_nicegui.media import DemoImageCatalog
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState, PENDING, VERIFIED
    from pixivvault_nicegui.shared_image_cache import SharedImageCache
    from test_managed_downloads import create, Job, Context

    writer, _ = create(tmp_path)
    relative = writer.run(Job(), Context())
    digest = writer.saved_receipts()[0][2]
    _, catalog, _ = build_managed_library(writer)
    writer._media_verification = MediaVerificationState()
    writer._media_verification.mark('image', '123', VERIFIED, generation=(relative, digest))
    cache = SharedImageCache(max_bytes=1024 * 1024)
    registry = LibraryImageRegistry(DemoImageCatalog(()), shared_cache=cache)
    registry.publish(catalog, None)
    pin = registry.acquire()
    try:
        assert pin.warm_shelf_page('123', 0, lambda: True)
        writer._media_verification.mark('image', '123', PENDING)
        if operation == 'admission':
            assert not pin.warm_shelf_page('123', 0, lambda: True, cached_only=True)
        else:
            with pytest.raises((ValueError, RuntimeError)):
                registry.get_versioned(pin.token, '123', 0, 'view', verified_view=True)
        assert writer._media_verification.status('image', '123') == PENDING
    finally:
        pin.close()
        registry.close()
        cache.close()
        writer.close()


@pytest.mark.parametrize('operation', ['admission', 'serve'])
def test_managed_requested_page_corruption_blocks_cached_preload(tmp_path, operation):
    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
    from pixivvault_nicegui.managed_download_catalog import build_managed_library
    from pixivvault_nicegui.media import DemoImageCatalog
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState, VERIFIED
    from pixivvault_nicegui.shared_image_cache import SharedImageCache
    from test_managed_downloads import create, Job, Context

    writer, _ = create(tmp_path)
    relative = writer.run(Job(), Context())
    row = writer.saved_receipts()[0]
    _, catalog, _ = build_managed_library(writer)
    writer._media_verification = MediaVerificationState()
    writer._media_verification.mark('image', '123', VERIFIED, generation=(relative, row[2]))
    cache = SharedImageCache(max_bytes=1024 * 1024)
    registry = LibraryImageRegistry(DemoImageCatalog(()), shared_cache=cache)
    registry.publish(catalog, None)
    pin = registry.acquire()
    try:
        assert pin.warm_shelf_page('123', 0, lambda: True)
        requested = writer.root / relative.rsplit('/', 1)[0] / row[1]['files'][0]['name']
        requested.write_bytes(b'corrupt')
        try:
            if operation == 'admission':
                assert not pin.warm_shelf_page('123', 0, lambda: True, cached_only=True)
            else:
                with pytest.raises((ValueError, RuntimeError)):
                    registry.get_versioned(pin.token, '123', 0, 'view', verified_view=True)
        except (ValueError, RuntimeError):
            pass  # The saved-media boundary may reject by exception.
    finally:
        pin.close()
        registry.close()
        cache.close()
        writer.close()


def test_untracked_managed_page_is_not_speculatively_read(tmp_path, monkeypatch):
    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
    from pixivvault_nicegui.managed_download_catalog import build_managed_library
    from pixivvault_nicegui.media import DemoImageCatalog
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState, UNTRACKED
    from pixivvault_nicegui.shared_image_cache import SharedImageCache
    from test_managed_downloads import create, Job, Context

    writer, _ = create(tmp_path)
    writer.run(Job(), Context())
    _, catalog, _ = build_managed_library(writer)
    writer._media_verification = MediaVerificationState()
    cache = SharedImageCache(max_bytes=1024 * 1024)
    registry = LibraryImageRegistry(DemoImageCatalog(()), shared_cache=cache)
    registry.publish(catalog, None)
    pin = registry.acquire()
    try:
        monkeypatch.setattr(writer, 'read_saved_page', lambda *args: pytest.fail('unexpected speculative read'))
        assert not pin.warm_shelf_page('123', 0, lambda: True)
        assert writer._media_verification.status('image', '123') == UNTRACKED
    finally:
        pin.close()
        registry.close()
        cache.close()
        writer.close()


@pytest.mark.asyncio
async def test_managed_shelf_head_rechecks_requested_page(tmp_path):
    import httpx
    from fastapi import FastAPI
    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
    from pixivvault_nicegui.managed_download_catalog import build_managed_library
    from pixivvault_nicegui.media import DemoImageCatalog
    from pixivvault_nicegui.media_routes import register_media_routes
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState, VERIFIED
    from pixivvault_nicegui.shared_image_cache import SharedImageCache
    from test_managed_downloads import create, Job, Context

    writer, _ = create(tmp_path)
    relative = writer.run(Job(), Context())
    row = writer.saved_receipts()[0]
    _, catalog, _ = build_managed_library(writer)
    writer._media_verification = MediaVerificationState()
    writer._media_verification.mark('image', '123', VERIFIED, generation=(relative, row[2]))
    cache = SharedImageCache(max_bytes=1024 * 1024)
    registry = LibraryImageRegistry(DemoImageCatalog(()), shared_cache=cache)
    registry.publish(catalog, None)
    pin = registry.acquire()
    try:
        assert pin.warm_shelf_page('123', 0, lambda: True)
        _, identity = pin.shelf_source_page('123', 0)
        url = pin.url('123', 0, 'view') + '&shelf_media=' + identity + '&verified_view=1'
        app = FastAPI()
        register_media_routes(app, registry)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url='http://127.0.0.1') as client:
            assert (await client.head(url)).status_code == 200
            requested = writer.root / relative.rsplit('/', 1)[0] / row[1]['files'][0]['name']
            requested.write_bytes(b'corrupt')
            assert (await client.head(url)).status_code in (404, 503)
    finally:
        pin.close()
        registry.close()
        cache.close()
        writer.close()
