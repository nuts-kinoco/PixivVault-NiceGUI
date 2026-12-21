"""MENU-2: independent headless reproduction with real menu widgets, no account/image."""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from types import SimpleNamespace
from urllib.request import Request, ProxyHandler, build_opener
from urllib.error import URLError

import pytest

PORT = int(os.environ.get('PV_MENU_BROWSER_PORT', '22492'))
ORIGIN = f'http://127.0.0.1:{PORT}'
HTTP = build_opener(ProxyHandler({}))


def at():
    return datetime.now().astimezone().isoformat(timespec='microseconds')


def _serve():
    from nicegui import app, ui
    from pixivvault_nicegui.ui.artwork_viewer import ArtworkViewer
    from pixivvault_nicegui.ui.card_actions import CardActions
    from pixivvault_nicegui.ui.failed_records_view import FailedRecordsView
    from pixivvault_nicegui.ui.management_dialog import install_focus_recovery
    from pixivvault_nicegui.ui.ranking_card_menus import RankingCardMenus
    from pixivvault_nicegui.ui.recommend_view import RecommendView
    from pixivvault_nicegui.ui.saved_folder_button import SavedFolderButton
    from pixivvault_nicegui.ui.theme import CSS
    from pixivvault_nicegui.ui.unified_download_view import UnifiedDownloadView, U

    def noop():
        pass

    @app.get('/ready')
    def ready():
        return 'menu-2-local'

    @app.post('/__test_end')
    def end():
        app.shutdown()
        return 'menu-2-closed'

    @ui.page('/')
    def page(surface: str = 'management'):
        install_focus_recovery(ui.context.client)
        ui.add_css(CSS)
        with ui.element('main').classes('pv-shell').style('position:relative; margin:40px 80px; min-height:420px'):
            if surface == 'management':
                recommend = RecommendView(SimpleNamespace())
                recommend.set_active(True)
            elif surface == 'card':
                recommend = RecommendView.__new__(RecommendView)
                recommend.services = SimpleNamespace()
                recommend.active, recommend.closed, recommend.busy, recommend.epoch = True, False, False, 0
                recommend._card_generation_current = lambda g: g == 0
                recommend._action_bindings = {'trend_added': []}
                recommend._card_actions = CardActions(recommend.services, lambda _: None, lambda: True)
                recommend.on_enqueue, recommend.on_open, recommend._on_search_tag = None, None, None
                recommend.hide_dialog = ui.dialog()
                with ui.element('div').classes('pv-card').props('tabindex=0').style(
                        'position:relative;width:175px;height:72px;margin-top:230px') as card:
                    ui.label('画像なしカード')
                    work = SimpleNamespace(work_id='820021', title='試験用作品', author_id='2', author_name='著者', tags=())
                    recommend._card_menu('trend_added', work, 0, card, {'writable': True})
            elif surface == 'ranking':
                rank = RankingCardMenus()
                rank.active, rank.closed, rank.services = True, False, SimpleNamespace()
                rank._build_hide_manager()
            elif surface == 'saved':
                SavedFolderButton(SimpleNamespace(
                    closing=False, closed=False, saved_folder_choices=lambda: (
                        SimpleNamespace(key='one', label='試験保存先1'),
                        SimpleNamespace(key='two', label='試験保存先2'),
                    )))
            elif surface == 'failed':
                FailedRecordsView(SimpleNamespace(data_mode='synthetic', failed_records_available=False, jobs=None))
            elif surface == 'sort':
                download = UnifiedDownloadView.__new__(UnifiedDownloadView)
                download.sort_key = next(iter(U.SORT_LABELS))
                download._build_tools()
            elif surface in ('viewer_header', 'viewer_context'):
                viewer = ArtworkViewer(noop, noop, noop, noop, noop)
                if surface == 'viewer_header':
                    viewer.pixiv_link.set_text('リンクを開く（試験では未選択）')
                    viewer.pixiv_link.props('data-testid=viewer-pixiv-link')
                else:
                    viewer.context_items['hide'].set_enabled(True)
                ui.button('ビューアだけを表示', on_click=viewer.open).props('data-testid=menu-viewer-show')
            else:
                raise ValueError('Unknown fixture surface')
            ui.button('次の要素').props('data-testid=menu-fixture-neighbor')

    ui.run(host='127.0.0.1', port=PORT, reload=False, show=False, favicon='data:,')


@pytest.fixture(scope='module')
def browser(tmp_path_factory):
    from playwright.sync_api import sync_playwright

    with socket.socket() as local:
        local.bind(('127.0.0.1', PORT))
    scratch = tmp_path_factory.mktemp('menu-2-widget')
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / 'src'),
               PYTHONDONTWRITEBYTECODE='1', NICEGUI_SCREEN_TEST_PORT=str(PORT), NICEGUI_STORAGE_PATH=str(scratch / 'storage'),
               HOME=str(scratch), USERPROFILE=str(scratch), TMP=str(scratch), TEMP=str(scratch),
               APPDATA=str(scratch/'app'), LOCALAPPDATA=str(scratch/'local'))
    with (scratch/'server.log').open('w+', encoding='utf-8') as log, sync_playwright() as pw:
        proc = subprocess.Popen([sys.executable, '-B', str(Path(__file__).resolve())],
                                cwd=scratch, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic()+13
            while time.monotonic() < deadline and proc.poll() is None:
                try:
                    with HTTP.open(ORIGIN+'/ready', timeout=.5) as response:
                        if response.read().strip() == b'"menu-2-local"':
                            break
                except (URLError, TimeoutError):
                    time.sleep(.08)
            else:
                log.seek(0)
                pytest.fail('Owned widget harness unavailable:\n'+log.read())
            local_path = os.environ.get('PV_MENU_BROWSER_PATH')
            with pw.chromium.launch(executable_path=local_path, headless=True, ignore_default_args=['--hide-scrollbars'],
                args=['--disable-background-networking', '--proxy-server=http://127.0.0.1:1', '--disable-sync',
                      '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1']) as instance:
                yield instance
        finally:
            if proc.poll() is None:
                try:
                    with HTTP.open(Request(ORIGIN+'/__test_end', method='POST'), timeout=2):
                        pass
                except (URLError, TimeoutError, ConnectionResetError):
                    pass
                try:
                    proc.wait(timeout=7)
                except subprocess.TimeoutExpired:
                    # Only the exact unshared fixture Popen handle, never an existing product window.
                    proc.terminate()
                    proc.wait(timeout=4)


# Menus with an explicit unique id and those discoverable by their sole actual child.
SURFACES = {
    'management': ('[data-testid=recommend-management-open]', '[data-testid=recommend-management-menu]'),
    'card': ('[data-testid=recommend-pixiv-context-trend_added-820021-open]',
             '[data-testid=recommend-pixiv-context-trend_added-820021]'),
    'ranking': ('[data-testid=ranking-hide-manage]', '[data-testid=ranking-hide-manage-menu]'),
    'saved': ('[data-testid=saved-folder-open]', '[data-testid=saved-folder-menu]'),
    'failed': ('[data-testid=failed-menu]', '.q-menu:has([data-testid=failed-export])'),
    'sort': ('[data-testid=unified-sort]', '[data-testid=unified-sort-menu]'),
    'viewer_header': ('button[aria-label="作品メニュー"]', '.q-menu:has([data-testid=viewer-pixiv-link])'),
    'viewer_context': ('[data-testid=gallery-viewer]', '[data-testid=viewer-context-menu]'),
}


def exercise(browser, surface, opening, *, isolated_window_keys=False):
    from playwright.sync_api import expect

    errors, outside, images = [], [], []
    case = f'{surface}-{opening}'+('-no-window' if isolated_window_keys else '')
    opener_selector, menu_selector = SURFACES[surface]
    started = at()
    with browser.new_context(viewport={'width':1600,'height':900}, color_scheme='dark', service_workers='block') as session:
        def route_http(route):
            url=route.request.url
            if not url.startswith(ORIGIN+'/'):
                outside.append(route.request.resource_type)
                route.abort()
            elif route.request.resource_type in ('image','media'):
                images.append(route.request.resource_type)
                route.abort()
            else:
                route.continue_()
        session.route('**/*', route_http)
        session.route_web_socket('**/*', lambda r: r.connect_to_server()
                                 if r.url.startswith('ws'+ORIGIN[4:]+'/') else r.close())
        page = session.new_page()
        page.on('pageerror', lambda exc: errors.append(str(exc)))
        page.goto(ORIGIN+'/?surface='+surface)
        page.wait_for_function('window.did_handshake===true')
        if surface.startswith('viewer_'):
            page.get_by_test_id('menu-viewer-show').click()
            expect(page.get_by_test_id('gallery-viewer')).to_be_visible()
            # Opening the viewer schedules its own focus. Wait for that real
            # transition before establishing the menu's requested opener.
            expect(page.get_by_test_id('viewer-close')).to_be_focused()
        opener = page.locator(opener_selector)
        expect(opener).to_be_visible()
        opener.focus()
        expect(opener).to_be_focused()
        page.evaluate("""({opener, menu}) => {
          const origin=document.querySelector(opener), current=()=>document.querySelector(menu);
          const info=node=>({id:node?.id||null,tag:node?.tagName||null,testid:node?.dataset?.testid||null,role:node?.getAttribute?.('role')||null});
          window.menu2Trace=[];
          for(const node of [document,window]){
            for(const type of ['keydown','keyup','focusin','blur','pointerdown','click']){
              node.addEventListener(type, event=>window.menu2Trace.push({
                where:node===document?'document':'window', type, key:event.key||null, trusted:event.isTrusted,
                target:info(event.target), defaultPrevented:event.defaultPrevented, t:performance.now(),
              }),false);
            }
          }
          window.menu2State=()=>{const p=current(), active=document.activeElement; return {
            inMenu:!!p?.contains(active), visible:!!p?.checkVisibility({visibilityProperty:true}),
            originFocus:active===origin, activeWithinOrigin:!!origin?.contains(active), active:info(active), origin:info(origin), popup:info(p), activeClass:typeof active?.className==='string'?active.className:null,
            viewport:{width:innerWidth,height:innerHeight}, t:performance.now(),
          }};
        }""", dict(opener=opener_selector,menu=menu_selector))
        if opening == 'mouse':
            point=opener.bounding_box()
            page.mouse.click(point['x']+point['width']/2,point['y']+point['height']/2)
        else:
            page.keyboard.press({'enter':'Enter','context-key':'Shift+F10'}[opening])
        expect(page.locator(menu_selector)).to_be_visible()
        page.wait_for_timeout(900)
        after_open=page.evaluate('window.menu2State()')
        if isolated_window_keys:
            # A stated causal control, not an assertion about the original UC6.
            # Esc still reaches the portal root and document but no window
            # listener can dismiss an unrelated light-dismiss surface.
            page.evaluate("""() => {
              for(const type of ['keydown','keyup']) document.addEventListener(type, event => {
                if(event.isTrusted && event.key === 'Escape') event.stopPropagation();
              });
            }""")
        page.keyboard.press('Escape')
        page.wait_for_timeout(700)
        after_esc=page.evaluate('window.menu2State()')
        trace=page.evaluate('window.menu2Trace')
        data=dict(case=case,started=started,finished=at(),open=after_open,after_escape=after_esc,
                  trace=trace,page_errors=errors,outside_resources_blocked=outside,
                  image_resources_blocked=images, browser_version=browser.version)
        folder=os.environ.get('PV_MENU2_EVIDENCE')
        if folder:
            (Path(folder)/(case+'.json')).write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        return data


@pytest.mark.parametrize('opening',['mouse','enter'])
@pytest.mark.parametrize('isolated_window_keys',[False,True], ids=['normal','without_window_listener'])
def test_management_escape(browser, opening, isolated_window_keys):
    d=exercise(browser,'management',opening,isolated_window_keys=isolated_window_keys)
    assert not d['page_errors']
    assert d['open']['inMenu'] and d['open']['visible']
    assert not d['after_escape']['visible'] and d['after_escape']['originFocus'], d['after_escape']


@pytest.mark.parametrize('surface,opening',[
    (surface, opening) for surface in ('card','ranking','saved','failed','sort','viewer_header')
    for opening in ('mouse','enter')
] + [('viewer_context','context-key')])
def test_other_shared_menus_escape(browser,surface,opening):
    d=exercise(browser,surface,opening)
    assert not d['page_errors']
    assert d['open']['inMenu'] and d['open']['visible']
    assert not d['after_escape']['visible'] and d['after_escape']['originFocus'], d['after_escape']


if __name__=='__main__':
    _serve()
