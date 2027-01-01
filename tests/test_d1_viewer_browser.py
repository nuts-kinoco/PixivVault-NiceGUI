"""Exercise D1 through the real viewer on an isolated loopback page."""
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time

import pytest

OPENER = '.pv-library-page-card[data-work-id="demo-0060"][data-page-no="1"]'


def serve(port):
    from nicegui import ui
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ui.library_view import LibraryView
    from pixivvault_nicegui.ui.theme import CSS

    services = ApplicationServices(120)

    @ui.page('/')
    def index(entry: str = ''):
        ui.add_head_html('<style>' + CSS + '</style>')
        with ui.column().classes('pv-content').style('height:90vh'):
            if entry == 'b23':
                from pixivvault_nicegui.ui.artwork_viewer import ArtworkViewer
                viewer = ArtworkViewer(*([lambda: None] * 5))
                viewer.stage.style('background:white')
                viewer.set_status('Save failed', error=True)
                viewer.open()
                return
            if entry:
                from test_parity_a_similarity import similarity_view
                with pytest.MonkeyPatch.context() as patch:
                    similarity_view(services, entry, patch)
                return
            view = LibraryView(services, navigation_view='downloaded')
            view.open_author('demo-author-01')

    ui.run(host='127.0.0.1', port=port, show=False, reload=False, storage_secret=None, favicon='data:,')


@pytest.fixture
def viewer_page(tmp_path, request):
    from playwright.sync_api import sync_playwright

    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    origin = f'http://127.0.0.1:{port}'
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / 'src'), NICEGUI_SCREEN_TEST_PORT=str(port),
               NICEGUI_STORAGE_PATH=str(tmp_path / 'nicegui'), LOCALAPPDATA=str(tmp_path / 'local'),
               APPDATA=str(tmp_path / 'roaming'), TEMP=str(tmp_path), TMP=str(tmp_path))
    with (tmp_path / 'server.log').open('w+', encoding='utf-8') as log:
        server = subprocess.Popen([sys.executable, '-B', str(Path(__file__).resolve()), str(port)],
                                  cwd=tmp_path, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 15
            while True:
                try:
                    with socket.create_connection(('127.0.0.1', port), timeout=0.2):
                        break
                except OSError:
                    if server.poll() is not None or time.monotonic() >= deadline:
                        log.seek(0)
                        pytest.fail(log.read())
                    time.sleep(0.1)
            with sync_playwright() as runner, runner.chromium.launch(headless=True, env=env, args=[
                    '--disable-gpu', '--disable-background-networking', '--proxy-server=http://127.0.0.1:1',
                    '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1']) as browser:
                with browser.new_context(viewport={'width': 1280, 'height': 800}, service_workers='block') as context:
                    failures, landscape = set(), set()

                    def route(handler):
                        url = handler.request.url
                        if not url.startswith(origin + '/'):
                            handler.abort()
                        elif '/media/' in url:
                            path = url.split('?')[0].split(origin, 1)[1]
                            if path in failures:
                                handler.fulfill(status=404)
                            else:
                                width = 120 if path in landscape else 60
                                handler.fulfill(content_type='image/svg+xml', body=(
                                    f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="90">'
                                    f'<rect width="{width}" height="90" fill="black"/></svg>'))
                        else:
                            handler.continue_()

                    context.route('**/*', route)
                    context.route_web_socket('**/*', lambda route: route.connect_to_server()
                                             if route.url.startswith('ws' + origin[4:] + '/') else route.close())
                    page = context.new_page()
                    page.goto(origin + getattr(request, 'param', ''), wait_until='domcontentloaded')
                    yield page, failures, landscape
        finally:
            if server.poll() is None:
                server.terminate()
                server.wait(timeout=10)


@pytest.mark.parametrize('dark', [False, True])
def test_spread_binding_zoom_focus_and_navigation(viewer_page, dark):
    from playwright.sync_api import expect

    page, _, _ = viewer_page
    page.evaluate('''dark => {
        document.body.classList.toggle('body--dark', dark);
        document.body.classList.toggle('body--light', !dark);
    }''', dark)
    page.locator(OPENER).press('Enter')
    toggle = page.get_by_test_id('viewer-spread')
    toggle.click()
    frames = page.locator('[data-testid=library-viewer-image] img[data-pv-displayed=true]')
    expect(frames).to_have_count(2)
    expect(page.get_by_test_id('viewer-position-announcement')).to_have_text('ページ 2–3 / 3 · 作品 1 / 60')
    assert frames.evaluate_all('nodes => nodes.map(node => node.dataset.pvPage)') == ['2', '3']
    assert frames.nth(0).bounding_box()['x'] > frames.nth(1).bounding_box()['x']
    menu = page.get_by_test_id('viewer-work-menu')
    menu.click()
    page.get_by_text('綴じ方向：左綴じ', exact=True).click()
    expect(page.locator('[data-pv-spread=true]')).to_have_attribute('data-pv-binding', 'left')
    assert frames.nth(0).bounding_box()['x'] < frames.nth(1).bounding_box()['x']
    frames.nth(1).click()
    expect(frames.nth(1)).to_have_attribute('data-pv-selected', 'true')
    for _ in range(4):
        page.get_by_test_id('viewer-zoom-in').click()
    expect(page.get_by_test_id('viewer-zoom-value')).to_have_text('244%')
    page.keyboard.press('ArrowLeft')
    expect(frames).to_have_count(1)
    expect(frames.first).to_have_attribute('data-pv-page', '1')
    page.keyboard.press('ArrowRight')
    expect(frames).to_have_count(2)
    toggle.focus()
    page.set_viewport_size({'width': 700, 'height': 800})
    expect(frames).to_have_count(1)
    expect(menu).to_be_focused()
    expect(page.locator('.pv-viewer-work-position')).to_be_hidden()
    expect(page.get_by_test_id('viewer-position')).to_have_attribute('title', 'ページ 2 / 3 · 作品 1 / 60')
    menu.press('Enter')
    expect(page.get_by_test_id('viewer-spread-menu')).to_be_visible()
    page.keyboard.press('Escape')
    expect(menu).to_be_focused()
    page.set_viewport_size({'width': 1280, 'height': 800})
    expect(frames).to_have_count(2)
    page.keyboard.press('Escape')
    expect(page.locator(OPENER)).to_be_focused()


def test_failed_secondary_keeps_the_confirmed_page(viewer_page):
    from playwright.sync_api import expect

    page, failed, _ = viewer_page
    failed.add('/media/demo-0060/2/view.png')
    page.locator(OPENER).press('Enter')
    page.get_by_test_id('viewer-spread').click()
    expect(page.get_by_text('ページ 3 を表示できません', exact=True)).to_be_visible()
    frames = page.locator('img[data-pv-displayed=true]')
    expect(frames).to_have_count(1)
    expect(frames.first).to_have_attribute('data-pv-page', '2')


def test_spread_toggle_after_wide_page_load_keeps_navigation(viewer_page):
    from playwright.sync_api import expect

    page, _, landscape = viewer_page
    landscape.add('/media/demo-0060/1/view.png')
    page.locator(OPENER).press('Enter')
    frames = page.locator('img[data-pv-displayed=true]')
    expect(frames.first).to_have_attribute('data-pv-page', '2')
    page.get_by_test_id('viewer-spread').click()
    expect(page.get_by_text('この画像は単ページで表示しています')).to_be_visible()
    page.keyboard.press('ArrowRight')
    expect(frames.first).to_have_attribute('data-pv-page', '3')


@pytest.mark.parametrize('viewer_page,opener,action', [
    ('/?entry=page', OPENER, 'library-page-ctx-demo-0060-1-similar'),
    ('/?entry=author', '[data-author-id="demo-author-01"] [data-testid=library-author-open]',
     'library-author-similar-open'),
    ('/?entry=bookmarks', '[data-testid=bookmark-open]', 'bookmark-similar-open'),
    ('/?entry=combined_bookmarks', '[data-testid=bookmark-open]', 'bookmark-similar-open'),
], indirect=['viewer_page'], ids=['page', 'author', 'bookmarks', 'combined_bookmarks'])
def test_similarity_viewer_front_and_return(viewer_page, opener, action):
    from playwright.sync_api import expect

    page, _, _ = viewer_page
    page.locator(opener).first.click(button='right')
    page.get_by_test_id(action).click()
    results = page.get_by_test_id('similar-results')
    cards = results.locator('.pv-library-page-card')
    expect(cards).to_have_count(3)
    dialog = page.locator('.q-dialog').filter(has=results)
    dialog.get_by_text('絞り込み', exact=True).click()
    unread = dialog.get_by_role('checkbox', name='未読のみ（閲覧済み除外）')
    unread.click()
    expect(cards).to_have_count(2)
    viewer = page.locator('[data-testid=library-viewer], [data-testid=bookmark-viewer]')
    close = viewer.get_by_test_id('viewer-close')
    for index, work in enumerate(('demo-0059', 'demo-0058')):
        card = cards.nth(index)
        expect(card).to_have_attribute('data-work-id', work)
        card.click()
        expect(viewer).to_have_attribute('aria-hidden', 'false')
        expect(viewer.locator('img[data-pv-displayed=true]')).to_have_attribute(
            'src', re.compile(f'/media/{work}/0/view[.]png'))
        # Visibility alone also passes for a viewer underneath a modal backdrop.
        assert viewer.evaluate("""node => {
            const hit = document.elementFromPoint(innerWidth / 2, innerHeight / 2);
            return node.contains(hit) ? 'viewer' : hit.closest('.q-dialog') ? 'dialog' : hit.tagName;
        }""") == 'viewer'
        expect(close).to_be_focused()
        viewer.get_by_test_id('viewer-zoom-in').click()
        expect(viewer.get_by_test_id('viewer-zoom-value')).to_have_text('125%')
        if index == 0:
            page.keyboard.press('Escape')
        else:
            close.click()
        expect(viewer).to_have_attribute('aria-hidden', 'true')
        expect(card).to_be_focused()
        expect(unread).to_be_checked()
        expect(cards).to_have_count(2)
    page.keyboard.press('Escape')
    expect(results).to_be_hidden()


@pytest.mark.parametrize('viewer_page', ['/?entry=b23'], indirect=True)
def test_failed_save_message_covers_bright_artwork_in_both_themes(viewer_page):
    from playwright.sync_api import expect

    page, _, _ = viewer_page
    status = page.get_by_text('Save failed', exact=True)
    expect(status).to_be_visible()
    for dark in (False, True):
        page.evaluate("""dark => {
            document.body.classList.toggle('body--dark', dark);
            document.body.classList.toggle('body--light', !dark);
        }""", dark)
        bg, fg = status.evaluate("""node => {
            const style = getComputedStyle(node);
            return [style.backgroundColor, style.color];
        }""")
        assert bg.startswith('rgb('), f'Expected opaque background, got {bg!r}'

        def luminance(rgb):
            channels = [int(channel) / 255 for channel in re.findall(r'[0-9]+', rgb)]
            linear = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4
                      for v in channels]
            return sum(v * w for v, w in zip(linear, (0.2126, 0.7152, 0.0722)))

        low, high = sorted((luminance(bg), luminance(fg)))
        assert (high + 0.05) / (low + 0.05) >= 4.5, (bg, fg)


if __name__ == '__main__':
    serve(int(sys.argv[1]))
