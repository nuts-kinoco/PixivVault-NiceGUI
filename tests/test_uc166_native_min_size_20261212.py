"""UC-166/B-5: native window minimum is logical 1024x640 and the layout works at it."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import secrets
import socket
import sys

import pytest

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pixivvault_nicegui import bootstrap
from pixivvault_nicegui.native_layout import StartupLayout, fit_startup_window

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / 'src' / 'pixivvault_nicegui' / 'ui'


def _layout(width: int, height: int) -> StartupLayout:
    return StartupLayout(width, height, 0, 0, 168, (0, 0, 3840, 2160))


def test_minimum_is_logical_1024_by_640_and_not_the_old_1280_by_720():
    assert bootstrap.NATIVE_MIN_WIDTH == 1024
    assert bootstrap.NATIVE_MIN_HEIGHT == 640
    options = bootstrap.native_window_options(_layout(1920, 1080))
    assert options['min_size'] == (1024, 640)


@pytest.mark.parametrize('size', [(1920, 1080), (1760, 990), (1280, 720), (1024, 640)])
def test_minimum_never_exceeds_the_initial_size_and_initial_size_is_untouched(size):
    layout = _layout(*size)
    options = bootstrap.native_window_options(layout)
    assert options['min_size'][0] <= layout.width and options['min_size'][1] <= layout.height
    assert (layout.width, layout.height) == size


@pytest.mark.parametrize('size', [(900, 600), (1000, 500)])
def test_small_work_area_keeps_a_minimum_not_larger_than_the_window(size):
    assert bootstrap.native_window_options(_layout(*size))['min_size'] == (
        min(1024, size[0]), min(640, size[1]))


def test_requested_1024x640_is_accepted_at_175_percent_dpi():
    # 1792x1120 physical at DPI 168 is logical 1024x640 (pywebview scales min_size once).
    scale = 168 / 96
    width, height = bootstrap.native_window_options(_layout(1920, 1080))['min_size']
    assert (int(width * scale), int(height * scale)) <= (1792, 1120)


def test_initial_size_on_a_large_screen_is_still_1920x1080_logical():
    # 3840x2160 physical work area at 175% leaves 1920x1080 logical or more room.
    layout = fit_startup_window((0, 0, 3840 + 400, 2160 + 250), 168)
    assert (layout.width, layout.height) == (1920, 1080)


def test_native_window_options_keeps_the_other_options_and_has_no_side_effects():
    layout = _layout(1920, 1080)
    before = (layout.x, layout.y, layout.width, layout.height)
    first, second = bootstrap.native_window_options(layout), bootstrap.native_window_options(layout)
    assert first == second
    assert first['x'] == layout.x and first['y'] == layout.y and first['confirm_close'] is True
    assert {'global.quitConfirmation', 'global.quit', 'global.cancel'} == set(first['localization'])
    assert before == (layout.x, layout.y, layout.width, layout.height)


# ---- static check: no layout depends on a width wider than the 1024 minimum ----

def _blocks(css: str):
    """Yield (media_condition_or_None, selector, body) for flat and one-level @media rules."""
    pos, stack = 0, []
    token = re.compile(r'([^{}]*)\{|\}')
    start = 0
    for match in token.finditer(css):
        if match.group(0) == '}':
            if stack:
                stack.pop()
            start = match.end()
            continue
        head = match.group(1).strip()
        if head.startswith('@media'):
            stack.append(('media', head))
        elif head.startswith('@'):
            stack.append(('at', head))
        else:
            media = next((h for kind, h in reversed(stack) if kind == 'media'), None)
            close = css.find('}', match.end())
            yield media, head, css[match.end():close]
            stack.append(('rule', head))
            # The body has no nested braces; the generic '}' handler pops it.
        start = match.end()


def _theme_css() -> str:
    from pixivvault_nicegui.ui import theme
    for name in ('CSS', 'THEME_CSS', 'APP_CSS'):
        if isinstance(getattr(theme, name, None), str):
            return getattr(theme, name)
    return (UI / 'theme.py').read_text(encoding='utf-8')


def _px(body: str, prop: str):
    return [int(v) for v in re.findall(rf'(?<![-\w]){prop}\s*:\s*(\d+)px', body)]


def test_theme_has_no_unconditional_min_width_above_the_native_minimum():
    offenders = []
    for media, selector, body in _blocks(_theme_css()):
        widths = [w for w in _px(body, 'min-width') if w > 1024]
        if widths and not (media and 'min-width' in media):
            offenders.append((selector, widths))
    assert not offenders, offenders


def test_theme_wide_fixed_widths_always_shrink_with_the_window():
    offenders = []
    for media, selector, body in _blocks(_theme_css()):
        wide = [w for w in _px(body, 'width') if w > 1024]
        if wide and not re.search(r'max-width\s*:\s*100(%|vw)', body) and not (media and 'min-width' in media):
            offenders.append((selector, wide))
    assert not offenders, offenders


def test_views_have_no_fixed_width_wider_than_1024_without_a_shrink_limit():
    offenders = []
    pattern = re.compile(r'(?<![-\w])(min-width|width)\s*:\s*(\d+)px([^\'"\n]*)')
    for path in sorted(UI.glob('*.py')):
        if path.name == 'theme.py':
            continue
        for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            for prop, value, rest in pattern.findall(line):
                if int(value) <= 1024:
                    continue
                shrinks = prop == 'width' and re.search(r'max-width\s*:\s*(100%|\d+vw)', line)
                if not shrinks:
                    offenders.append((path.name, number, prop, value))
    assert not offenders, offenders


def test_shell_scrolls_vertically_by_itself_and_never_horizontally():
    shell = next(body for media, selector, body in _blocks(_theme_css())
                 if media is None and selector == '.pv-shell')
    assert re.search(r'overflow\s*:\s*hidden\s+auto', shell)
    assert re.search(r'width\s*:\s*100%', shell) and 'min-width' not in shell
    nav = next(body for media, selector, body in _blocks(_theme_css())
               if media is None and selector == '.pv-nav')
    assert 'flex-wrap:wrap' in nav.replace(' ', '')


# ---- real browser at the new minimum (headless, isolated fixture, no network) ----

@pytest.fixture(scope='module')
def native_min_app(tmp_path_factory):
    from tools import p5_design_evidence as p5, uiux_audit as audit
    if audit.QUIET.is_file():
        pytest.skip('D6 quiet window')
    playwright = pytest.importorskip('playwright.sync_api')
    work = tmp_path_factory.mktemp('uc166-min')
    original = work / 'original'
    original.mkdir()
    profile = work / 'port'
    p5.seed_profile(profile, original, 'long', tone_mode=False)
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    with p5.running_app('port', sys.executable, profile, port, secrets.token_urlsafe(24),
                        tone_mode=False, personal_fixture=True,
                        server_script=Path(__file__).resolve(),
                        extra_env={'PV_UIUX_STATE': 'long'}):
        with playwright.sync_playwright() as runner, runner.chromium.launch(
            headless=True,
            env=os.environ | {'LOCALAPPDATA': str(work / 'local'), 'APPDATA': str(work / 'roaming')},
            args=['--disable-gpu', '--disable-background-networking', '--no-proxy-server',
                  '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'],
        ) as browser:
            yield browser, f'http://127.0.0.1:{port}', original, profile


def _tree_digest(root: Path) -> dict[str, str]:
    return {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(root.rglob('*')) if path.is_file()}


@pytest.mark.parametrize('theme', ('dark', 'light'))
def test_main_controls_are_reachable_at_1024x640(native_min_app, theme):
    from playwright.sync_api import expect
    from tools import uiux_audit as audit

    browser, origin, original, _profile = native_min_app
    before = _tree_digest(original)
    context = browser.new_context(viewport={'width': 1024, 'height': 640},
                                  reduced_motion='reduce', service_workers='block')
    context.route('**/*', lambda route: route.continue_()
                  if route.request.url.startswith(origin + '/') else route.abort())
    context.route_web_socket('**/*', lambda route: route.connect_to_server()
                             if route.url.startswith('ws' + origin[4:] + '/') else route.close())
    try:
        page = context.new_page()
        page.set_default_timeout(8000)
        audit.load_page(page, origin, audit.Cell('ranking', 'long', theme, 1024, 640, 100, None))
        tabs = page.evaluate("[...document.querySelectorAll('.pv-nav [data-testid^=tab-]')].map(e => e.dataset.testid)")
        assert len(tabs) >= 5, tabs
        for tab in tabs:
            page.get_by_test_id(tab).click()
            page.wait_for_timeout(150)
            metrics = page.evaluate("""() => {
                const doc = document.documentElement, shell = document.querySelector('.pv-shell');
                const header = document.querySelector('.pv-header').getBoundingClientRect();
                const nav = document.querySelector('.pv-nav').getBoundingClientRect();
                const tabs = [...document.querySelectorAll('.pv-nav .pv-tab')].map(e => e.getBoundingClientRect());
                const buttons = [...document.querySelectorAll('.pv-header .pv-hbtn')].map(e => e.getBoundingClientRect());
                shell.scrollTop = shell.scrollHeight;
                return {
                    innerWidth: window.innerWidth, innerHeight: window.innerHeight,
                    pageScrollWidth: doc.scrollWidth, shellScrollWidth: shell.scrollWidth,
                    shellClientWidth: shell.clientWidth,
                    shellOverflowY: getComputedStyle(shell).overflowY,
                    headerTop: header.top, headerRight: header.right,
                    navTop: nav.top, navRight: nav.right,
                    tabRights: tabs.map(r => r.right), tabCount: tabs.length,
                    buttonRights: buttons.map(r => r.right), buttonCount: buttons.length,
                    clipped: [...document.querySelectorAll('.pv-shell button:not([disabled]), .pv-shell .q-btn')]
                        .filter(e => e.offsetParent !== null && !e.closest('[hidden], .hidden'))
                        .map(e => [e.dataset.testid || e.className.toString().slice(0, 40), e.getBoundingClientRect()])
                        .filter(([, r]) => r.width > 0 && (r.right > window.innerWidth + 1 || r.left < -1))
                        .map(([name, r]) => [name, Math.round(r.left), Math.round(r.right)]),
                };
            }""")
            assert metrics['pageScrollWidth'] <= metrics['innerWidth'], (tab, metrics)
            assert metrics['shellScrollWidth'] <= metrics['shellClientWidth'] + 1, (tab, metrics)
            assert metrics['shellOverflowY'] in ('auto', 'scroll'), (tab, metrics)
            assert metrics['tabCount'] >= 4 and metrics['buttonCount'] >= 5, (tab, metrics)
            assert metrics['headerTop'] >= 0 and metrics['navTop'] >= 0, (tab, metrics)
            assert not metrics['clipped'], (tab, metrics['clipped'])
            assert max(metrics['tabRights']) <= metrics['innerWidth'] + 1, (tab, metrics)
            assert max(metrics['buttonRights']) <= metrics['innerWidth'] + 1, (tab, metrics)
            page.evaluate("document.querySelector('.pv-shell').scrollTop = 0")
        # After growing the window the UI keeps working (UC-167).
        page.set_viewport_size({'width': 1280, 'height': 800})
        page.wait_for_timeout(150)
        page.get_by_test_id('tab-ranking').click()
        expect(page.get_by_test_id('tab-library')).to_be_visible()
        page.get_by_test_id('tab-library').click()
        expect(page.get_by_test_id('tab-library')).to_be_visible()
    finally:
        context.close()
    assert _tree_digest(original) == before


if __name__ == '__main__':
    assert len(sys.argv) == 4 and sys.argv[1] == '--serve-port'
    from tools import uiux_fixture
    uiux_fixture.serve_port(int(sys.argv[2]), sys.argv[3].split('=', 1)[1])
