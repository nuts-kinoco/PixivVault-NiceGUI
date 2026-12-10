"""実経路ブラウザ試験: 1280/1440/1920pxでトップ10タブが1行・アイコン左/文字右・内容幅・見切れなしであること。"""
from __future__ import annotations

import os
from pathlib import Path
import secrets
import socket
import sys

import pytest

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pixivvault_nicegui.ui.shell import NAVIGATION
from tools import p5_design_evidence as p5, uiux_audit as audit, uiux_fixture

TAB_KEYS = tuple(key for key, _ in NAVIGATION)


@pytest.fixture(scope='module')
def real_shell_browser(tmp_path_factory):
    if audit.QUIET.is_file():
        pytest.skip('D6 quiet window')
    playwright = pytest.importorskip('playwright.sync_api')
    work = tmp_path_factory.mktemp('d2-tab-horizontal')
    original = work / 'original'
    original.mkdir()
    profile = work / 'port'
    p5.seed_profile(profile, original, 'normal', tone_mode=True)
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    nonce = secrets.token_urlsafe(24)
    with p5.running_app('port', sys.executable, profile, port, nonce,
                        tone_mode=True, personal_fixture=True,
                        server_script=Path(__file__).resolve(),
                        extra_env={'PV_UIUX_STATE': 'normal'}):
        with playwright.sync_playwright() as runner, runner.chromium.launch(
            headless=True,
            env=os.environ | {'LOCALAPPDATA': str(work / 'local'), 'APPDATA': str(work / 'roaming')},
            args=['--disable-gpu', '--disable-background-networking', '--no-proxy-server',
                  '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'],
        ) as browser:
            yield browser, f'http://127.0.0.1:{port}'


def _measure_tabs(page):
    return page.evaluate('''() => {
        const nav = document.querySelector('.pv-nav');
        const navRect = nav.getBoundingClientRect();
        const tabs = [...nav.querySelectorAll('.pv-tab')].map(btn => {
            const rect = btn.getBoundingClientRect();
            const content = btn.querySelector('.q-btn__content');
            const contentRect = content.getBoundingClientRect();
            const icon = btn.querySelector('.q-icon');
            const iconRect = icon.getBoundingClientRect();
            const label = btn.querySelector('.q-btn__content .block') ||
                [...content.children].find(node => node !== icon);
            const labelRect = label.getBoundingClientRect();
            const range = document.createRange();
            range.selectNodeContents(label);
            const btnStyle = getComputedStyle(btn);
            const contentStyle = getComputedStyle(content);
            return {
                testid: btn.dataset.testid,
                text: label.textContent.trim(),
                left: rect.left,
                right: rect.right,
                top: rect.top,
                bottom: rect.bottom,
                width: rect.width,
                height: rect.height,
                scrollWidth: btn.scrollWidth,
                clientWidth: btn.clientWidth,
                contentLeft: contentRect.left,
                contentRight: contentRect.right,
                contentScrollWidth: content.scrollWidth,
                contentClientWidth: content.clientWidth,
                flexDirection: contentStyle.flexDirection,
                btnFontSize: parseFloat(btnStyle.fontSize),
                contentFontSize: parseFloat(contentStyle.fontSize),
                iconLeft: iconRect.left,
                iconRight: iconRect.right,
                iconTop: iconRect.top,
                iconBottom: iconRect.bottom,
                iconWidth: iconRect.width,
                iconHeight: iconRect.height,
                labelLeft: labelRect.left,
                labelRight: labelRect.right,
                labelTop: labelRect.top,
                labelBottom: labelRect.bottom,
                labelHeight: labelRect.height,
                labelLineCount: range.getClientRects().length,
            };
        });
        return {
            innerWidth: window.innerWidth,
            docScrollWidth: document.documentElement.scrollWidth,
            navLeft: navRect.left,
            navRight: navRect.right,
            navWidth: navRect.width,
            navScrollWidth: nav.scrollWidth,
            navClientWidth: nav.clientWidth,
            toggleVisible: document.querySelector('[data-testid=nav-toggle]').getClientRects().length > 0,
            tabs,
        };
    }''')


@pytest.mark.parametrize(('width', 'height'), [(1280, 800), (1440, 900), (1920, 1080)])
def test_top_tabs_stay_single_row_horizontal_content_width_at_desktop_widths(real_shell_browser, width, height):
    browser, origin = real_shell_browser
    context = browser.new_context(viewport={'width': width, 'height': height},
                                  reduced_motion='reduce', service_workers='block')
    context.route('**/*', lambda route: route.continue_()
                  if route.request.url.startswith(origin + '/') else route.abort())
    context.route_web_socket('**/*', lambda route: route.connect_to_server()
                             if route.url.startswith('ws' + origin[4:] + '/') else route.close())
    try:
        page = context.new_page()
        page.goto(origin + '/', wait_until='load')
        page.wait_for_function('window.socket?.connected && window.did_handshake')
        page.get_by_test_id('tab-download').wait_for(state='visible')
        page.evaluate('document.fonts.ready')

        data = _measure_tabs(page)
        tabs = data['tabs']
        assert [t['testid'] for t in tabs] == [f'tab-{k}' for k in TAB_KEYS]
        assert data['toggleVisible'] is False
        assert data['docScrollWidth'] <= width + 1, data
        assert data['navScrollWidth'] <= data['navClientWidth'] + 1, data

        # 全10タブが1行に収まる
        tops = [round(t['top']) for t in tabs]
        assert max(tops) - min(tops) <= 1, [(t['testid'], t['top']) for t in tabs]

        # 全幅が 1260px 以内に収まり、内容幅で配置される
        row_span = max(t['right'] for t in tabs) - min(t['left'] for t in tabs)
        assert row_span <= 1260, (width, row_span, [(t['testid'], round(t['width'], 1)) for t in tabs])
        widths = {t['testid']: t['width'] for t in tabs}
        assert widths['tab-personal'] > widths['tab-learning'] + 40, widths

        for t in tabs:
            assert t['flexDirection'] == 'row', t
            assert t['btnFontSize'] == pytest.approx(13.0, abs=0.2), t
            assert t['contentFontSize'] == pytest.approx(13.0, abs=0.2), t
            # アイコンが左、文字が右、同じ行に縦方向中心が揃う
            assert t['iconWidth'] > 0 and t['iconHeight'] > 0, t
            assert t['iconRight'] <= t['labelLeft'] + 1.0, t
            icon_mid_y = (t['iconTop'] + t['iconBottom']) / 2
            label_mid_y = (t['labelTop'] + t['labelBottom']) / 2
            assert abs(icon_mid_y - label_mid_y) <= 3.0, t
            assert t['iconBottom'] > t['labelTop'] and t['labelBottom'] > t['iconTop'], t
            # 見切れ・折り返しなし
            assert t['labelLineCount'] == 1, t
            assert t['left'] >= data['navLeft'] - 0.5, t
            assert t['right'] <= data['navRight'] + 0.5, t
            assert t['right'] <= width + 0.5, t
            assert t['iconLeft'] >= t['left'] - 0.5, t
            assert t['labelRight'] <= t['right'] + 0.5, t
            assert t['contentLeft'] >= t['left'] - 0.5, t
            assert t['contentRight'] <= t['right'] + 0.5, t
            assert t['scrollWidth'] <= t['clientWidth'] + 1, t
            assert t['contentScrollWidth'] <= t['contentClientWidth'] + 1, t
    finally:
        context.close()


def test_narrow_640_collapsible_navigation_is_unchanged(real_shell_browser):
    from playwright.sync_api import expect

    browser, origin = real_shell_browser
    context = browser.new_context(viewport={'width': 640, 'height': 400},
                                  reduced_motion='reduce', service_workers='block')
    context.route('**/*', lambda route: route.continue_()
                  if route.request.url.startswith(origin + '/') else route.abort())
    context.route_web_socket('**/*', lambda route: route.connect_to_server()
                             if route.url.startswith('ws' + origin[4:] + '/') else route.close())
    try:
        page = context.new_page()
        page.goto(origin + '/', wait_until='load')
        page.wait_for_function('window.socket?.connected && window.did_handshake')
        toggle = page.get_by_test_id('nav-toggle')
        expect(toggle).to_be_visible()
        expect(toggle).to_have_attribute('aria-expanded', 'false')
        expect(page.get_by_test_id('tab-download')).to_be_hidden()
        toggle.click()
        expect(toggle).to_have_attribute('aria-expanded', 'true')
        expect(page.get_by_test_id('tab-download')).to_be_visible()
        page.get_by_test_id('tab-ranking').click()
        expect(toggle).to_have_attribute('aria-expanded', 'false')
        expect(page.get_by_test_id('tab-download')).to_be_hidden()
    finally:
        context.close()


if __name__ == '__main__':
    assert len(sys.argv) == 4 and sys.argv[1] == '--serve-port'
    assert os.environ.get('PV_UIUX_STATE') == 'normal' and Path('fixture.json').is_file()
    uiux_fixture.serve_port(int(sys.argv[2]), sys.argv[3].removeprefix('--nonce='))
