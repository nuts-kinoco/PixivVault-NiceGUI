"""Real CardGrid with anonymous, image-free slots on an isolated loopback page."""
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import urlopen

import pytest


ORIGIN = 'http://127.0.0.1:22468'


def _serve():
    from nicegui import app, ui
    from pixivvault_nicegui.ui.card_grid import CardGrid
    from pixivvault_nicegui.ui.theme import CSS

    @app.get('/ready')
    def ready():
        return 'ready'

    @ui.page('/')
    def page():
        ui.add_css(CSS)
        result = ui.label('').props('data-testid=slot-event')
        def action(event):
            args = event.args
            if args['action'] == 'menu-open':
                grid.props['recommend_menu_state'] = dict(work_id=args['work_id'], epoch=args['epoch'],
                    sequence=args['value'], bookmark=dict(enabled=True, label='状態を確認', token='slot-token'))
            else:
                result.set_text(args['action'] + (':' + args['value']['token']
                    if args['action'] == 'bookmark' else ''))
        grid = CardGrid(action).classes('pv-grid')
        grid.props['layout'] = 'recommend'
        grid.publish([dict(work_id='slot-a', title='A', author='', src=None,
                           open_without_image=True, disabled=False,
                           menu_id='recommend-pixiv-context-test-slot-a',
                           menu=[dict(key='inspect', label='確認', enabled=True, testid='slot-inspect'),
                                 dict(key='bookmark', label='未準備', enabled=True, testid='slot-bookmark')], kind='test')])

    ui.run(host='127.0.0.1', port=22468, reload=False, show=False, favicon='data:,')


@pytest.fixture
def page(tmp_path):
    playwright = pytest.importorskip('playwright.sync_api')
    src = Path(__file__).resolve().parents[1] / 'src'
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, (os.environ.get('PV_OFFLINE_GUARD'), str(src)))),
               PYTHONDONTWRITEBYTECODE='1', NICEGUI_STORAGE_PATH=str(tmp_path / 'nicegui'),
               NICEGUI_SCREEN_TEST_PORT='22468',
               USERPROFILE=str(tmp_path), APPDATA=str(tmp_path / 'roaming'), LOCALAPPDATA=str(tmp_path / 'local'),
               TEMP=str(tmp_path), TMP=str(tmp_path))
    env.pop('HOME', None)
    with playwright.sync_playwright() as runner:
        with (tmp_path / 'server.log').open('w+', encoding='utf-8') as log:
            server = subprocess.Popen([sys.executable, '-B', str(Path(__file__).resolve())],
                                      cwd=tmp_path, env=env, stdout=log, stderr=subprocess.STDOUT)
            try:
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline and server.poll() is None:
                    try:
                        with urlopen(ORIGIN + '/ready', timeout=0.25) as response:
                            if response.status == 200:
                                break
                    except (TimeoutError, URLError):
                        time.sleep(.1)
                else:
                    log.seek(0)
                    pytest.fail('loopback harness failed: ' + log.read())
                with runner.chromium.launch(headless=True, env=env,
                        args=['--disable-background-networking', '--no-proxy-server',
                              '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1']) as browser:
                    with browser.new_context(viewport={'width': 1280, 'height': 800}, service_workers='block') as context:
                        context.route('**/*', lambda route: route.continue_()
                                      if route.request.url.startswith(ORIGIN + '/') else route.abort())
                        context.route_web_socket('**/*', lambda route: route.connect_to_server()
                                                 if route.url.startswith('ws' + ORIGIN[4:] + '/') else route.close())
                        page = context.new_page()
                        page.goto(ORIGIN + '/')
                        yield page, playwright.expect
            finally:
                if server.poll() is None:
                    server.terminate()
                    server.wait(timeout=10)


def test_anonymous_recommend_slot_keyboard_menu_and_focus(page):
    page, expect = page
    card = page.get_by_test_id('recommend-open-test-slot-a')
    expect(card).to_be_visible()
    card.focus()
    card.press('Enter')
    expect(page.get_by_test_id('slot-event')).to_have_text('open')
    trigger = page.get_by_test_id('recommend-pixiv-context-test-slot-a-open')
    trigger.focus()
    trigger.press('Enter')
    expect(page.get_by_test_id('slot-inspect')).to_be_visible()
    page.keyboard.press('Escape')
    expect(trigger).to_have_attribute('aria-expanded', 'false')
    expect(trigger).to_be_focused()
    card.click(button='right')
    expect(page.get_by_test_id('slot-inspect')).to_be_visible()
    page.keyboard.press('Escape')
    expect(card).to_be_focused()
    card.press('Shift+F10')
    expect(page.get_by_test_id('slot-inspect')).to_be_visible()
    page.get_by_test_id('slot-inspect').click()
    expect(page.get_by_test_id('slot-event')).to_have_text('inspect')
    trigger.click()
    expect(page.get_by_test_id('slot-bookmark')).to_have_text('状態を確認')
    page.get_by_test_id('slot-bookmark').click()
    expect(page.get_by_test_id('slot-event')).to_have_text('bookmark:slot-token')


if __name__ == '__main__':
    _serve()
