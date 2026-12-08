from pathlib import Path
import os, socket, subprocess, sys
import pytest
from test_round_buttons_geometry_20261128 import _wait_ready

SERVER = r"""
import sys
from nicegui import app, ui
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.personal_ranking_view import PersonalRankingView
from pixivvault_nicegui.ui.theme import CSS
app.on_startup(lambda: print('READY', flush=True))
@ui.page('/')
def page():
    ui.add_css(CSS)
    with ui.column().classes('pv-shell').style('height:100dvh; width:100%; padding:0'):
        ui.element('div').style('height:700px; flex:none')
        with ui.column().classes('pv-content'):
            view = PersonalRankingView(ApplicationServices(1), initially_active=True)
            view._toggle_filters()
ui.run(host='127.0.0.1', port=int(sys.argv[1]), reload=False, show=False, uvicorn_logging_level='warning')
"""

def test_personal_filter_scrolls_inside_viewport(tmp_path):
    playwright = pytest.importorskip('playwright.sync_api')
    script = tmp_path / 'server.py'
    script.write_text(SERVER, encoding='utf-8')
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0)); port = sock.getsockname()[1]
    env = os.environ.copy(); env.pop('PYTEST_CURRENT_TEST', None)
    proc = subprocess.Popen([sys.executable, '-B', str(script), str(port)], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    origin = f'http://127.0.0.1:{port}'
    try:
        _wait_ready(proc)
        with playwright.sync_playwright() as pw, pw.chromium.launch(headless=True, env=os.environ | {'LOCALAPPDATA': str(tmp_path / 'local'), 'APPDATA': str(tmp_path / 'roaming')}, args=['--disable-gpu', '--disable-background-networking', '--no-proxy-server', '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1']) as browser:
            ctx = browser.new_context(viewport={'width':1920,'height':1080}, service_workers='block')
            ctx.route('**/*', lambda route: route.continue_() if route.request.url.startswith(origin + '/') else route.abort())
            ctx.route_web_socket('**/*', lambda route: route.connect_to_server() if route.url.startswith('ws' + origin[4:] + '/') else route.close())
            page = ctx.new_page(); page.goto(origin, wait_until='networkidle')
            panel = page.get_by_test_id('personal-filter-panel')
            panel.wait_for()
            metrics = panel.evaluate("e => ({top:e.getBoundingClientRect().top,bottom:e.getBoundingClientRect().bottom,client:e.clientHeight,scroll:e.scrollHeight,overflow:getComputedStyle(e).overflowY})")
            assert metrics['bottom'] <= 1080, metrics
            assert metrics['overflow'] in ('auto','scroll') and metrics['scroll'] > metrics['client'], metrics
            panel.evaluate('(e) => e.scrollTop = e.scrollHeight')
            button = page.get_by_test_id('personal-save-filters')
            assert button.bounding_box()['y'] + button.bounding_box()['height'] <= 1080
            button.click()
            clear = page.get_by_test_id('personal-clear-filters')
            assert clear.bounding_box()['y'] + clear.bounding_box()['height'] <= 1080
            clear.click()
            ctx.close()
    finally:
        proc.terminate(); proc.wait(timeout=10)
