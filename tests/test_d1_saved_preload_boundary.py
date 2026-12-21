"""Saved shelf preloads must not admit a changed source generation."""

import pytest
from pathlib import Path

from test_author_shelf_rollout_20261201 import _fixture_shelf


@pytest.mark.parametrize('allow_promotion', [False, True])
def test_shelf_preload_is_rechecked_before_browser_promotion(tmp_path, allow_promotion):
    import nicegui
    from playwright.sync_api import sync_playwright
    from pixivvault_nicegui.ui import verified_image

    vue = Path(nicegui.__file__).with_name('static') / 'vue.esm-browser.prod.js'
    component = Path(verified_image.__file__).with_suffix('.js')
    requests = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, args=[
            '--proxy-server=http://127.0.0.1:1', '--disable-background-networking'])
        page = browser.new_page()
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
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState, PENDING
    from pixivvault_nicegui.shared_image_cache import SharedImageCache
    from test_managed_downloads import create, Job, Context

    writer, _ = create(tmp_path)
    writer.run(Job(), Context())
    _, catalog, _ = build_managed_library(writer)
    cache = SharedImageCache(max_bytes=1024 * 1024)
    registry = LibraryImageRegistry(DemoImageCatalog(()), shared_cache=cache)
    registry.publish(catalog, None)
    pin = registry.acquire()
    try:
        assert pin.warm_shelf_page('123', 0, lambda: True)
        writer._media_verification = MediaVerificationState()
        writer._media_verification.mark('image', '123', PENDING)
        with pytest.raises((ValueError, RuntimeError)):
            if operation == 'admission':
                pin.warm_shelf_page('123', 0, lambda: True, cached_only=True)
            else:
                registry.get_versioned(pin.token, '123', 0, 'view', verified_view=True)
        assert writer._media_verification.status('image', '123') == PENDING
    finally:
        pin.close()
        registry.close()
        cache.close()
        writer.close()
