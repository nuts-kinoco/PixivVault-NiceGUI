"""B2: measure opening focus on the actual image-free recommendation card menu."""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
import socket
import subprocess
import sys
import time
from types import SimpleNamespace
from urllib.error import URLError
from urllib.request import urlopen

import pytest


PORT = 22463
ORIGIN = f'http://127.0.0.1:{PORT}'
MENU = 'recommend-pixiv-context-trend_added-71002'
OPENER = f'{MENU}-open'
CARD = 'widget-card-71002'


def _serve():
    from nicegui import app, ui
    from pixivvault_nicegui.ui.card_actions import CardActions
    from pixivvault_nicegui.ui.management_dialog import install_focus_recovery
    from pixivvault_nicegui.ui.recommend_view import RecommendView
    from pixivvault_nicegui.ui.theme import CSS

    @app.get('/ready')
    def ready():
        return 'b2 recommendation focus only'

    @ui.page('/')
    def page():
        install_focus_recovery(ui.context.client)
        ui.add_css(CSS)
        recommendations = RecommendView.__new__(RecommendView)
        recommendations.services = SimpleNamespace()
        recommendations.active, recommendations.closed, recommendations.busy = True, False, False
        recommendations.epoch = 0
        recommendations._card_generation_current = lambda generation: generation == 0
        recommendations._action_bindings = {'trend_added': []}
        recommendations._card_actions = CardActions(recommendations.services, lambda _: None, lambda: True)
        recommendations.on_enqueue = None
        recommendations.on_open = None
        recommendations._on_search_tag = None
        recommendations.hide_dialog = ui.dialog()
        with ui.element('main').classes('pv-shell').style('margin-left: 12px; padding-top: 330px'):
            for work_id in ('71001', '71002'):
                with ui.element('div').classes('pv-card').props(
                        f'tabindex=0 data-testid=widget-card-{work_id}').style(
                        'position: relative; width: 175px; height: 72px') as card:
                    ui.label(f'画像なしカード {work_id}')
                    supplied = SimpleNamespace(work_id=work_id, title='作品', author_id='4',
                                               author_name='著者', tags=())
                    recommendations._card_menu('trend_added', supplied, 0, card, {'writable': True})

    ui.run(host='127.0.0.1', port=PORT, reload=False, show=False, favicon='data:,')


@pytest.fixture(scope='module')
def widget_browser(tmp_path_factory):
    playwright = pytest.importorskip('playwright.sync_api')

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as check:
        try:
            check.bind(('127.0.0.1', PORT))
        except OSError as exc:
            pytest.fail(f'B2 isolated port {PORT} is unavailable: {exc}')
    scratch = tmp_path_factory.mktemp('b2-component')
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / 'src'),
               PYTHONDONTWRITEBYTECODE='1', NICEGUI_STORAGE_PATH=str(scratch/'storage'),
               NICEGUI_SCREEN_TEST_PORT=str(PORT),
               HOME=str(scratch), TMP=str(scratch), TEMP=str(scratch),
               APPDATA=str(scratch/'roaming'), LOCALAPPDATA=str(scratch/'local'))
    with (scratch/'server.log').open('w+', encoding='utf-8') as log, playwright.sync_playwright() as pw:
        server = subprocess.Popen([sys.executable, '-B', str(Path(__file__).resolve())],
                                  cwd=scratch, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic()+15
            while time.monotonic() < deadline and server.poll() is None:
                try:
                    with urlopen(ORIGIN+'/ready', timeout=0.25) as response:
                        if response.read().rstrip() == b'"b2 recommendation focus only"':
                            break
                except (URLError, TimeoutError):
                    time.sleep(0.05)
            else:
                log.seek(0)
                pytest.fail('B2 test harness did not start:\n'+log.read())
            channel = os.environ.get('PV_FIX2_BROWSER_CHANNEL')
            if not channel and not Path(pw.chromium.executable_path).is_file():
                pytest.skip('Chromium unavailable: set PV_FIX2_BROWSER_CHANNEL for a local browser')
            with pw.chromium.launch(channel=channel, env=env, headless=True,
                args=['--disable-background-networking', '--no-proxy-server', '--disable-sync',
                      '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1']) as browser:
                yield browser
        finally:
            if server.poll() is None:
                server.terminate()
                server.wait(timeout=10)


def _time():
    return datetime.now().astimezone().isoformat()


@pytest.mark.parametrize('opening', ['pointer', 'enter', 'space', 'context-key'])
def test_recommend_card_menu_initial_focus_and_exact_escape(widget_browser, opening):
    from playwright.sync_api import expect

    start = _time()
    blocked, errors = [], []
    with widget_browser.new_context(viewport={'width': 1920, 'height': 1080},
                                   service_workers='block') as context:
        def request(route):
            url = route.request.url
            if url.startswith(ORIGIN+'/'):
                route.continue_()
            else:
                blocked.append(url)
                route.abort()
        context.route('**/*', request)
        context.route_web_socket('**/*', lambda route: route.connect_to_server()
                                 if route.url.startswith('ws'+ORIGIN[4:]+'/') else route.close())
        page = context.new_page()
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.goto(ORIGIN+'/')
        page.wait_for_function('window.did_handshake===true')
        trigger = page.get_by_test_id(OPENER)
        card = page.get_by_test_id(CARD)
        menu = page.get_by_test_id(MENU)
        origin = card if opening == 'context-key' else trigger
        origin.focus()
        expect(origin).to_be_focused()
        origin_id = origin.get_attribute('id')
        page.evaluate("""({opener, menuId}) => {
            const trigger = document.querySelector('[data-testid="' + opener + '"]');
            const info = el => ({id: el?.id || null, tag: el?.tagName || null,
                testid: el?.dataset?.testid || null, role: el?.getAttribute('role') || null,
                tab: el?.getAttribute('tabindex') || null});
            window.b2state = () => {
                const root = document.querySelector('[data-testid="' + menuId + '"]');
                const items = Array.from(root?.querySelectorAll('.q-item') || []);
                const enabled = items.filter(n => !n.classList.contains('disabled') &&
                    n.getAttribute('aria-disabled') !== 'true' && n.tabIndex >= 0);
                const current = document.activeElement;
                return {focus: info(current), root: info(root), first: info(enabled[0]),
                    focusedRoot: current === root, focusedFirst: current === enabled[0],
                    inMenu: !!root?.contains(current), near: enabled.slice(0,4).map(info),
                    css: root && {visibility:getComputedStyle(root).visibility, display:getComputedStyle(root).display},
                    rect: root && root.getBoundingClientRect().toJSON(),
                    time: performance.now(), expanded: trigger.getAttribute('aria-expanded')};
            };
            window.b2events = [];
            for(const type of ['pointerdown','click','focusin','focusout','keydown']){
                document.addEventListener(type, e=>window.b2events.push({type,key:e.key||null,
                    trusted:e.isTrusted, target:info(e.target), time:performance.now()}), true);
            }
            const observer = new MutationObserver(() => {
                if (trigger.getAttribute('aria-expanded') === 'true' && !window.b2atshow)
                    window.b2atshow = window.b2state();
            });
            observer.observe(trigger,{attributes: true, attributeFilter:['aria-expanded']});
        }""", {'opener': OPENER, 'menuId': MENU})
        before=page.evaluate('window.b2state()')
        if opening == 'pointer':
            xy = trigger.bounding_box()
            page.mouse.click(xy['x']+xy['width']/2, xy['y']+xy['height']/2)
        else:
            page.keyboard.press({'enter':'Enter', 'space':'Space', 'context-key':'Shift+F10'}[opening])
        expect(menu).to_be_visible()
        expect(trigger).to_have_attribute('aria-expanded','true')
        page.wait_for_function('!!window.b2atshow')
        at_show=page.evaluate('window.b2atshow')
        settled=page.evaluate("""() => new Promise(resolve=>requestAnimationFrame(
            ()=>requestAnimationFrame(()=>resolve(window.b2state()))))""")
        page.keyboard.press('Escape')
        expect(menu).to_be_hidden()
        expect(trigger).to_have_attribute('aria-expanded','false')
        expect(origin).to_be_focused()
        returned=page.evaluate('window.b2state()')
        evidence={'opening':opening,'started':start,'completed':_time(),
                  'before':before,'at_show':at_show,'settled':settled,'after_escape':returned,
                  'origin_id':origin_id,'events':page.evaluate('window.b2events'),
                  'blocked_requests':blocked,'page_errors':errors,
                  'browser_version':widget_browser.version}
        destination=os.environ.get('PV_FIX2_MENU_EVIDENCE')
        if destination:
            (Path(destination)/f'{opening}.json').write_text(
                json.dumps(evidence,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        assert not errors and not blocked
        assert returned['focus']['id'] == origin_id
        if opening == 'pointer':
            assert any(e['type']=='pointerdown' and e['trusted'] for e in evidence['events'])
        assert at_show['focusedFirst'] or at_show['focusedRoot'], evidence
        assert settled['focusedFirst'] or settled['focusedRoot'], evidence


if __name__=='__main__':
    _serve()
