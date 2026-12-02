"""Real browser coverage for the personal-ranking deferred result grid."""

import json
import os
from pathlib import Path
import secrets
import socket
import sys

import pytest

from tools import p5_design_evidence as p5, uiux_audit as audit


@pytest.fixture(scope='module')
def pageable_browser(tmp_path_factory):
    if audit.QUIET.is_file():
        pytest.skip('D6 quiet window')
    playwright = pytest.importorskip('playwright.sync_api')
    tmp_path = tmp_path_factory.mktemp('personal-pageable')
    original = tmp_path / 'original'
    original.mkdir()
    profile = tmp_path / 'profile'
    p5.seed_profile(profile, original, 'normal', tone_mode=True)
    script = tmp_path / 'pageable_server.py'
    log = tmp_path / 'synthetic-calls.jsonl'
    script.write_text('''import json, os, sys\nfrom pathlib import Path\n'''
        '''assert all(Path(os.environ[key]).resolve().drive.upper() == 'S:' for key in ('TEMP','TMP'))\n'''
        '''from tools import uiux_fixture\nfrom test_ui_common_browser import serve\n'''
        '''original=uiux_fixture.AuditFixture.personal_search\n'''
        '''def search(self,*args,**kwargs):\n'''
        '''    offset=kwargs.get('offset',0)\n'''
        '''    with Path(os.environ['PV_PAGING_LOG']).open('a',encoding='utf-8') as out:\n'''
        '''        out.write(json.dumps({'offset':offset})+'\\n')\n'''
        '''    result=original(self,*args,**kwargs)\n'''
        '''    if offset:\n'''
        '''        row=dict(result['illusts'][0],id=102,title='synthetic second',\n'''
        '''                 tags=[{'name':'合成タグ'},{'name':'keep-second'}])\n'''
        '''        return {'illusts':[row],'next_url':None}\n'''
        '''    result['next_url']='synthetic-next'\n'''
        '''    return result\n'''
        '''uiux_fixture.AuditFixture.personal_search=search\n'''
        '''serve(int(sys.argv[2]),sys.argv[3].split('=',1)[1])\n''', encoding='utf-8')
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    nonce = secrets.token_urlsafe(24)
    with p5.running_app('port', sys.executable, profile, port, nonce, tone_mode=True,
                        personal_fixture=True, server_script=script,
                        extra_env={'PV_UIUX_STATE': 'normal', 'PV_PAGING_LOG': str(log),
                                   'PYTHONPATH': os.pathsep.join(str(path) for path in (
                                       Path(__file__).resolve().parents[1],
                                       Path(__file__).resolve().parents[1] / 'src',
                                       Path(__file__).resolve().parent))}):
        origin = f'http://127.0.0.1:{port}'
        with playwright.sync_playwright() as runner:
            context = runner.chromium.launch_persistent_context(
                str(tmp_path / 'browser'), channel='msedge', headless=True,
                viewport={'width': 1280, 'height': 800}, service_workers='block',
                env=os.environ | {'LOCALAPPDATA': str(tmp_path / 'local'), 'APPDATA': str(tmp_path / 'roaming')},
                args=['--disable-gpu', '--disable-background-networking', '--no-proxy-server',
                      '--disable-crash-reporter', '--no-first-run',
                      '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'],
            )
            try:
                context.route('**/*', lambda route: route.continue_()
                              if route.request.url.startswith(origin + '/') else route.abort())
                context.route_web_socket('**/*', lambda route: route.connect_to_server()
                                         if route.url.startswith('ws' + origin[4:] + '/') else route.close())
                yield context.pages[0], origin, log, playwright.expect
            finally:
                context.close()


def test_empty_filtered_page_keeps_keyboard_more_after_reconnect(pageable_browser):
    page, origin, log, expect = pageable_browser
    page.goto(origin + '/', wait_until='load')
    page.wait_for_function('window.socket?.connected && window.did_handshake')
    page.get_by_test_id('tab-personal').click()
    root = page.get_by_test_id('personal-ranking-view')
    expect(root.locator('.pv-grid')).to_have_count(0)
    root.get_by_test_id('personal-filter-toggle').click()
    include = root.get_by_role('textbox', name='含むタグ（1 件ずつ改行）', exact=True)
    include.fill('keep-second')
    include.blur()
    root.get_by_test_id('personal-fetch').click()
    expect(root.get_by_text('条件に一致する作品は0件です。条件を変更してください。')).to_be_visible()
    more = root.get_by_role('button', name='もっと見る', exact=True)
    expect(more).to_be_visible()
    page.evaluate('socket.disconnect()')
    page.wait_for_function('!socket.connected')
    page.evaluate('socket.connect()')
    page.wait_for_function('socket.connected && window.did_handshake')
    expect(more).to_be_enabled()
    more.focus()
    page.keyboard.press('Enter')
    expect(root.get_by_text('synthetic second', exact=True)).to_be_visible()
    expect(root.locator('.pv-grid .pv-card')).to_have_count(1)
    assert [json.loads(line)['offset'] for line in log.read_text(encoding='utf-8').splitlines()] == [0, 1]
