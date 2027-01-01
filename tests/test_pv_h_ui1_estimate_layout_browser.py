"""PV-H-UI1: actual estimate component and footer must not overlap.

No artwork fixtures, user profile, remote requests or real application process.
"""
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from types import SimpleNamespace
from urllib.error import URLError
from urllib.request import urlopen

import pytest


def serve(port):
    from nicegui import app, ui
    from pixivvault_nicegui.ui.action_controls import primary_button
    from pixivvault_nicegui.ui.download_estimate import DownloadEstimatePanel
    from pixivvault_nicegui.ui.managed_download_view import ManagedDownloadView
    from pixivvault_nicegui.ui.theme import CSS
    from pixivvault_nicegui.ui.unified_download_view import CSS as UNIFIED_CSS

    if os.environ.get('PV_UI1_BASELINE') == '1':
        CSS = CSS.replace('.pv-download-targets > .pv-ud-card { flex:0 0 auto; min-height:max-content; }', '')

    @app.get('/ready')
    def ready():
        return 'ready'

    @ui.page('/')
    def page(selected: int = 0, theme: str = 'dark'):
        ui.add_css(CSS)
        ui.add_css(UNIFIED_CSS)
        ui.dark_mode().enable() if theme == 'dark' else ui.dark_mode().disable()
        with ui.row().classes('pv-download-body w-full'):
            ui.column().classes('pv-download-candidates')
            with ui.column().classes('pv-download-targets'):
                ui.label('選択 1 件' if selected else '選択 0 件')
                ui.column().classes('w-full gap-1')
                estimate = DownloadEstimatePanel(SimpleNamespace())
                if selected:
                    estimate.status.set_text('')
                    for row in estimate.rows:
                        row.set_text('選択した対象の見積もり情報')
                        row.set_visibility(True)
                button = primary_button('キューへ追加', testid='managed-download-submit')
                button.set_enabled(bool(selected))

    @ui.page('/managed')
    def managed(theme: str = 'dark'):
        ui.add_css(CSS)
        ui.add_css(UNIFIED_CSS)
        ui.dark_mode().enable() if theme == 'dark' else ui.dark_mode().disable()
        services = SimpleNamespace(download_candidates=lambda: (), managed_downloads=object(), jobs=object())
        view = ManagedDownloadView(services)
        view.set_target_mode('bookmark')

    ui.run(host='127.0.0.1', port=port, show=False, reload=False, favicon='data:,')


@pytest.fixture(scope='module')
def browser(tmp_path_factory):
    playwright = pytest.importorskip('playwright.sync_api')
    root = Path(__file__).resolve().parents[1]
    tmp = tmp_path_factory.mktemp('pv-h-ui1')
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    origin = f'http://127.0.0.1:{port}'
    env = dict(os.environ, PYTHONPATH=str(root / 'src'), PYTHONDONTWRITEBYTECODE='1',
               NICEGUI_SCREEN_TEST_PORT=str(port),
               NICEGUI_STORAGE_PATH=str(tmp / 'nicegui'), USERPROFILE=str(tmp),
               APPDATA=str(tmp / 'roaming'), LOCALAPPDATA=str(tmp / 'local'),
               TEMP=str(tmp), TMP=str(tmp))
    with (tmp / 'server.log').open('w+', encoding='utf-8') as log:
        proc = subprocess.Popen([sys.executable, '-B', str(Path(__file__).resolve()), str(port)],
                                cwd=tmp, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            end = time.monotonic() + 20
            while time.monotonic() < end and proc.poll() is None:
                try:
                    with urlopen(origin + '/ready', timeout=.25) as res:
                        if res.status == 200:
                            break
                except (TimeoutError, URLError):
                    time.sleep(.1)
            else:
                log.seek(0)
                pytest.fail(log.read())
            with playwright.sync_playwright() as p, p.chromium.launch(
                    headless=True, env=env,
                    args=['--disable-background-networking', '--no-proxy-server',
                          '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1']) as b:
                yield b, origin
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)


@pytest.mark.parametrize('size', [(1034, 1073), (1080, 1920)])
@pytest.mark.parametrize('theme', ['dark', 'light'])
@pytest.mark.parametrize('selected', [0, 1])
def test_estimate_and_button_have_non_overlapping_rectangles(browser, size, theme, selected):
    b, origin = browser
    context = b.new_context(viewport={'width': size[0], 'height': size[1]}, service_workers='block')
    context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(origin + '/') else route.abort())
    context.route_web_socket('**/*', lambda route: route.connect_to_server() if route.url.startswith('ws' + origin[4:] + '/') else route.close())
    try:
        page = context.new_page()
        page.goto(f'{origin}/?selected={selected}&theme={theme}')
        estimate = page.get_by_test_id('download-estimate')
        button = page.get_by_test_id('managed-download-submit')
        estimate.wait_for(state='visible')
        button.wait_for(state='visible')
        assert button.is_enabled() == bool(selected)
        assert estimate.locator('div').last.bounding_box()['y'] + estimate.locator('div').last.bounding_box()['height'] <= button.bounding_box()['y'] + .5, 'estimate text overlaps button'
        assert estimate.evaluate("e => {const r=e.getBoundingClientRect(); return [...e.querySelectorAll('*')].filter(c=>getComputedStyle(c).display!=='none' && c.getBoundingClientRect().height>0).every(c=>c.getBoundingClientRect().bottom <= r.bottom+0.5)}"), 'estimate children overflow its box'
        a, c = estimate.bounding_box(), button.bounding_box()
        assert a and c
        assert a['y'] + a['height'] <= c['y'] + .5, f'estimate={a}, button={c}'
        button.scroll_into_view_if_needed()
        assert button.is_visible() and button.is_enabled() == bool(selected)
    finally:
        context.close()


@pytest.mark.parametrize('theme', ['dark', 'light'])
def test_actual_empty_managed_detail_does_not_overlap(browser, theme):
    b, origin = browser
    context = b.new_context(viewport={'width': 1034, 'height': 1073}, service_workers='block')
    context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(origin + '/') else route.abort())
    context.route_web_socket('**/*', lambda route: route.connect_to_server() if route.url.startswith('ws' + origin[4:] + '/') else route.close())
    try:
        page = context.new_page()
        page.goto(f'{origin}/managed?theme={theme}')
        estimate = page.get_by_test_id('download-estimate')
        button = page.get_by_test_id('managed-download-submit')
        estimate.wait_for(state='visible')
        assert not button.is_enabled()
        end = estimate.locator('div').last.bounding_box()
        footer = button.bounding_box()
        assert end and footer and end['y'] + end['height'] <= footer['y'] + .5
    finally:
        context.close()


if __name__ == '__main__':
    serve(int(sys.argv[1]))
