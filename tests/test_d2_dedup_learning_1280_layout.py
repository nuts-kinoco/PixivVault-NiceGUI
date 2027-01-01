"""Regression tests for 1280x800 bottom-edge visibility/scrolling on dedup and learning."""
from __future__ import annotations

from base64 import b64encode
from io import BytesIO
import os
from pathlib import Path
import re
import secrets
import socket
import sys
from unittest.mock import patch

from PIL import Image
import pytest

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import p5_design_evidence as p5, uiux_audit as audit, uiux_fixture


@pytest.fixture(scope='module')
def d2_app(tmp_path_factory):
    if audit.QUIET.is_file():
        pytest.skip('D6 quiet window')
    playwright = pytest.importorskip('playwright.sync_api')
    work = tmp_path_factory.mktemp('d2-layout-1280')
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
            yield browser, f'http://127.0.0.1:{port}'


@pytest.fixture(params=('dark', 'light'))
def page_1280(d2_app, request):
    from playwright.sync_api import expect

    browser, origin = d2_app
    context = browser.new_context(viewport={'width': 1280, 'height': 800},
                                  reduced_motion='reduce', service_workers='block')
    context.route('**/*', lambda route: route.continue_()
                  if route.request.url.startswith(origin + '/') else route.abort())
    context.route_web_socket('**/*', lambda route: route.connect_to_server()
                             if route.url.startswith('ws' + origin[4:] + '/') else route.close())
    try:
        page = context.new_page()
        page.set_default_timeout(8000)
        cell = audit.Cell('ranking', 'long', request.param, 1280, 800, 100, None)
        audit.load_page(page, origin, cell)
        # Match D2 conditions: production DB banner + rate-stop header banner + cookie banner.
        page.get_by_test_id('tab-ranking').click()
        expect(page.get_by_test_id('request-retry-status')).to_be_visible()
        yield page, expect, request.param
    finally:
        context.close()


def test_dedup_bottom_bar_visible_and_list_scrollable_at_1280x800(page_1280):
    page, expect, _ = page_1280
    page.get_by_test_id('tab-dedup').click()
    toggle = page.get_by_test_id('toolbar-toggle-dedup')
    if toggle.get_attribute('aria-expanded') != 'true':
        toggle.click()
    page.get_by_test_id('duplicate-scan').click()
    expect(page.get_by_test_id('duplicate-status')).to_have_text(re.compile('枚を確認'))
    page.get_by_test_id('duplicate-mode-near').click()
    expect(page.get_by_test_id('duplicate-near-panel')).to_be_visible()
    assert page.get_by_test_id('duplicate-quality').evaluate_all(
        'badges => badges.length > 0 && badges.every(badge => !badge.classList.contains("bg-primary"))')

    # Check both 1280x800 and 1280x755 (equivalent content height to D2 1280x800 when
    # request-retry-progress adds a second header line, making content_top ~338px).
    for width, height in ((1280, 800), (1280, 755), (1024, 640)):
        page.set_viewport_size({'width': width, 'height': height})
        page.wait_for_timeout(150)
        page.get_by_test_id('duplicate-move').scroll_into_view_if_needed()
        metrics = page.evaluate("""() => {
            const view = document.querySelector('[data-testid=duplicate-view]');
            const panel = document.querySelector('[data-testid=duplicate-near-panel]');
            const list = panel.querySelector('.pv-dedup-list');
            const bar = panel.querySelector('.pv-dedup-selection');
            const plan = document.querySelector('[data-testid=duplicate-plan]');
            const move = document.querySelector('[data-testid=duplicate-move]');
            const groups = [...panel.querySelectorAll('[data-testid=duplicate-near-group]')];
            const rect = el => el.getBoundingClientRect().toJSON();
            list.scrollTop = list.scrollHeight;
            const lastGroupAfterScroll = groups.length ? rect(groups[groups.length - 1]) : null;
            return {
                viewportHeight: window.innerHeight,
                viewClientHeight: view.clientHeight,
                viewScrollHeight: view.scrollHeight,
                listRect: rect(list),
                listOverflowY: getComputedStyle(list).overflowY,
                listScrollHeight: list.scrollHeight,
                listClientHeight: list.clientHeight,
                listScrollTop: list.scrollTop,
                groupCount: groups.length,
                lastGroupAfterScroll,
                barRect: rect(bar),
                planRect: rect(plan),
                moveRect: rect(move),
            };
        }""")
        assert metrics['groupCount'] == 5, metrics
        assert metrics['listClientHeight'] >= 80, metrics
        assert min(metrics['listRect']['bottom'], metrics['viewportHeight']) - max(metrics['listRect']['top'], 0) >= 80, metrics
        assert metrics['barRect']['bottom'] <= metrics['viewportHeight'] + 1, metrics
        assert metrics['planRect']['bottom'] <= metrics['viewportHeight'] + 1, metrics
        assert metrics['moveRect']['bottom'] <= metrics['viewportHeight'] + 1, metrics
        assert metrics['listOverflowY'] in ('auto', 'scroll'), metrics
        assert metrics['listScrollHeight'] > metrics['listClientHeight'], metrics
        assert metrics['listScrollTop'] > 0, metrics
        assert metrics['lastGroupAfterScroll']['bottom'] <= metrics['listRect']['bottom'] + 2, metrics


def test_learning_bottom_controls_visible_and_scrollable_at_1280x800(page_1280):
    page, expect, _ = page_1280
    page.get_by_test_id('tab-learning').click()
    learning = page.locator('.pv-learning[data-active=true]')
    expect(learning).to_be_visible()
    page.wait_for_function(
        """() => [...document.querySelectorAll('.pv-learning img')]
            .some(img => img.complete && img.naturalWidth > 0 && img.src.includes('/media/'))""",
        timeout=8000,
    )
    expect(page.get_by_test_id('discovery-settings-open')).to_be_visible()
    expect(page.get_by_test_id('discovery-fetch')).to_be_visible()
    expect(page.get_by_test_id('discovery-save')).to_be_visible()

    for height in (800, 755):
        page.set_viewport_size({'width': 1280, 'height': height})
        page.wait_for_timeout(300)
        metrics = page.evaluate("""() => {
            const root = document.querySelector('.pv-learning[data-active=true]');
            const bookmark = document.querySelector('[data-testid=learning-bookmark]');
            const bookmarkLabel = bookmark.querySelector('.block')?.textContent?.trim() ?? bookmark.textContent.trim();
            const settings = document.querySelector('[data-testid=discovery-settings-open]');
            const fetchBtn = document.querySelector('[data-testid=discovery-fetch]');
            const saveBtn = document.querySelector('[data-testid=discovery-save]');
            const stage = root.querySelector('.pv-learning-art-stage');
            const trendItems = root.querySelectorAll('.pv-trend-item').length;
            const rect = el => el.getBoundingClientRect().toJSON();
            return {
                viewportHeight: window.innerHeight,
                rootOverflowY: getComputedStyle(root).overflowY,
                rootClientHeight: root.clientHeight,
                rootScrollHeight: root.scrollHeight,
                bookmarkLabel,
                bookmarkRect: rect(bookmark),
                settingsRect: rect(settings),
                fetchRect: rect(fetchBtn),
                saveRect: rect(saveBtn),
                stageRect: rect(stage),
                trendItems,
            };
        }""")
        assert metrics['bookmarkLabel'] == 'pixiv', metrics
        assert metrics['trendItems'] >= 1, metrics
        assert metrics['settingsRect']['bottom'] <= metrics['viewportHeight'] + 1, metrics
        assert metrics['fetchRect']['bottom'] <= metrics['viewportHeight'] + 1, metrics
        assert metrics['saveRect']['bottom'] <= metrics['viewportHeight'] + 1, metrics
        assert metrics['stageRect']['bottom'] <= metrics['viewportHeight'] + 1, metrics
        assert metrics['rootOverflowY'] in ('auto', 'scroll'), metrics

    # When viewport shrinks vertically, .pv-learning must scroll cleanly to the bottom actions.
    page.set_viewport_size({'width': 1280, 'height': 620})
    page.wait_for_timeout(200)
    scrolled = page.evaluate("""() => {
        const root = document.querySelector('.pv-learning[data-active=true]');
        const saveBtn = document.querySelector('[data-testid=discovery-save]');
        root.scrollTop = root.scrollHeight;
        return {
            viewportHeight: window.innerHeight,
            scrollTop: root.scrollTop,
            scrollHeight: root.scrollHeight,
            clientHeight: root.clientHeight,
            saveRect: saveBtn.getBoundingClientRect().toJSON(),
        };
    }""")
    assert scrolled['saveRect']['bottom'] <= scrolled['viewportHeight'] + 1, scrolled


def test_learning_settings_never_covers_judgment_buttons(page_1280):
    page, expect, _ = page_1280
    page.get_by_test_id('tab-learning').click()
    expect(page.locator('.pv-learning[data-active=true]')).to_be_visible()
    # 1024x640 clips the judgment controls (also with stop + progress).
    # That reduced window is outside acceptance; check both scenarios at 1280x720.
    for width, height in ((1280, 800), (1280, 755), (1280, 720)):
        page.set_viewport_size({'width': width, 'height': height})
        page.wait_for_timeout(300)
        toggle = page.get_by_test_id('discovery-settings-open')
        expect(toggle).to_be_visible()
        if toggle.get_attribute('aria-expanded') != 'true':
            toggle.click()
        expect(page.get_by_test_id('discovery-settings-panel')).to_be_visible()
        # Dismiss the unrelated persistent migration notice as a user can.
        migration_notice = page.locator('.q-notification').filter(
            has_text='定期チェックとメタデータ補完は「自動処理」に移りました')
        if migration_notice.is_visible():
            migration_notice.get_by_role('button', name='閉じる').click()
            expect(migration_notice).to_have_count(0)
        mode = page.get_by_test_id('discovery-settings-mode')
        expect(mode).to_be_visible()
        mode.click(trial=True)
        for choice in ('skip', 'hate', 'like', 'superLike'):
            button = page.get_by_test_id(f'learning-judgment-{choice}')
            expect(button).to_be_in_viewport()
            hit = button.evaluate("""el => {
                const r = el.getBoundingClientRect();
                const target = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
                return {inside: el.contains(target), target: target?.tagName,
                        targetClass: target?.className, targetId: target?.getAttribute('data-testid'),
                        button: r.toJSON(), targetRect: target?.getBoundingClientRect().toJSON()};
            }""")
            if not hit['inside']:
                pytest.fail(f'{width}x{height} {choice}: {hit}', pytrace=False)
        toggle.click()


def test_learning_settings_with_simultaneous_stop_and_progress(page_1280):
    page, expect, _ = page_1280
    page.goto(page.url + '&_d2_retry=simultaneous', wait_until='domcontentloaded')
    page.wait_for_function('window.did_handshake === true', timeout=10000)
    status = page.get_by_test_id('request-retry-status')
    progress = page.get_by_test_id('request-retry-progress')
    expect(status).to_be_visible()
    expect(progress).to_be_visible()
    page.set_viewport_size({'width': 1280, 'height': 720})
    assert status.get_attribute('title') == status.inner_text()
    assert progress.get_attribute('title') == progress.inner_text()
    confirm = page.get_by_test_id('request-gate-confirm')
    expect(confirm).to_be_visible()
    assert not page.get_by_test_id('request-retry-stop-details-toggle').evaluate('el => el.parentElement.open')
    for name in ('request-gate-confirm', 'request-retry-dismiss'):
        control = page.get_by_test_id(name)
        expect(control).to_be_visible()
        assert control.evaluate('''el => {
            const r = el.getBoundingClientRect();
            return el.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2));
        }'''), name
    page.get_by_test_id('tab-learning').click()
    expect(page.locator('.pv-learning[data-active=true]')).to_be_visible()
    page.wait_for_function('''() => [...document.querySelectorAll('.pv-learning img')]
        .some(img => img.complete && img.naturalWidth > 0 && img.src.includes('/media/'))''', timeout=8000)
    toggle = page.get_by_test_id('discovery-settings-open')
    expect(toggle).to_be_visible()
    if toggle.get_attribute('aria-expanded') != 'true':
        toggle.click()
    expect(page.get_by_test_id('discovery-settings-panel')).to_be_visible()
    mode = page.get_by_test_id('discovery-settings-mode')
    expect(mode).to_be_visible()
    mode.click(trial=True)
    for choice in ('skip', 'hate', 'like', 'superLike'):
        button = page.get_by_test_id(f'learning-judgment-{choice}')
        hit = button.evaluate('''el => {
            const r = el.getBoundingClientRect();
            const target = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
            return {inside: el.contains(target), rect: r.toJSON()};
        }''')
        assert hit['inside'], (choice, hit, page.evaluate("""() => Object.fromEntries(
            ['.pv-header', '.pv-header-request-status', '.pv-cookie-banner', '.pv-content',
             '.pv-learning', '.pv-trend-layout', '.pv-trend-side'].map(s => {
                const el = document.querySelector(s), r = el.getBoundingClientRect();
                return [s, [r.y, r.height, r.width, el.scrollTop, el.scrollHeight]];
            }))"""))
        expect(button).to_be_in_viewport()
    expect(status).to_be_visible()
    expect(progress).to_be_visible()


def test_learning_judgments_fully_visible_with_stop_and_progress(page_1280):
    page, expect, _ = page_1280
    page.goto(page.url + '&_d2_retry=simultaneous', wait_until='domcontentloaded')
    page.wait_for_function('window.did_handshake === true', timeout=10000)
    page.get_by_test_id('tab-learning').click()
    expect(page.locator('.pv-learning[data-active=true]')).to_be_visible()
    page.wait_for_function('''() => [...document.querySelectorAll('.pv-learning img')]
        .some(img => img.complete && img.naturalWidth > 0 && img.src.includes('/media/'))''', timeout=8000)
    for width, height in ((1280, 720), (1920, 1080), (1080, 1920)):
        page.set_viewport_size({'width': width, 'height': height})
        toggle = page.get_by_test_id('discovery-settings-open')
        if toggle.get_attribute('aria-expanded') != 'true':
            toggle.click()
        page.get_by_test_id('discovery-settings-mode').click(trial=True)
        for key in ('request-retry-status', 'request-retry-progress', 'discovery-refill-status'):
            expect(page.get_by_test_id(key)).to_be_visible()
        for choice in ('skip', 'hate', 'like', 'superLike'):
            button = page.get_by_test_id(f'learning-judgment-{choice}')
            # Intersect the scroll container too. A clickable center can hide clipped labels.
            expect(button).to_be_in_viewport(ratio=1)
            assert button.evaluate('''el => {
                const r = el.getBoundingClientRect();
                return el.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
            }'''), (width, height, choice)
        # Exercise the actionability checks without consuming the shared artwork.
        page.get_by_test_id('learning-judgment-skip').click(trial=True)
        toggle.click()
        # Wait for the NiceGUI round trip before deciding whether to reopen at the next size.
        expect(toggle).to_have_attribute('aria-expanded', 'false')
        expect(page.get_by_test_id('discovery-settings-mode')).to_be_hidden()


def test_compact_shared_stop_leaves_navigation_and_recovery_reachable(page_1280):
    page, expect, _ = page_1280
    page.set_viewport_size({'width': 628, 'height': 394})
    page.goto(page.url + '&_d2_retry=shared', wait_until='domcontentloaded')
    page.wait_for_function('window.did_handshake === true', timeout=10000)
    heading = page.get_by_test_id('request-retry-status')
    expect(heading).to_have_text('前の通信結果が不明。詳細を確認')
    assert heading.evaluate('el => el.clientWidth >= el.scrollWidth && el.clientHeight >= el.scrollHeight')
    toggle = page.get_by_test_id('nav-toggle')
    expect(toggle).to_contain_text('画面一覧を開く')
    toggle.press('Enter')
    expect(toggle).to_contain_text('画面一覧を閉じる')
    assert page.get_by_test_id('tab-download').evaluate("""first => {
        const top = name => document.querySelector('[data-testid=tab-' + name + ']').getBoundingClientRect().top;
        return top('queue') === first.getBoundingClientRect().top && top('failed') > top('queue');
    }""")
    # Short windows scroll the chrome. Follow the same Tab order as a keyboard user.
    for key in ('tab-bookmarks', 'tab-recommend'):
        tab = page.get_by_test_id(key)
        for _ in range(10):
            if tab.evaluate('el => document.activeElement === el'):
                break
            page.keyboard.press('Tab')
        expect(tab).to_be_focused()
        expect(tab).to_be_in_viewport()
        tab.click(trial=True)
    page.keyboard.press('Escape')
    expect(toggle).to_be_focused()
    expect(toggle).to_contain_text('画面一覧を開く')
    expect(page.locator('.pv-content')).to_be_in_viewport()
    details = page.get_by_test_id('request-retry-stop-details-toggle')
    details.press('Enter')
    expect(page.get_by_test_id('request-retry-stop-reason')).to_contain_text('前の通信結果が不明（共有側）')
    recovery = page.get_by_test_id('shared-get-recovery-open')
    if recovery.is_enabled():
        recovery.click()
        expect(page.get_by_test_id('shared-get-recovery-dialog')).to_be_visible()
    else:
        expect(recovery).to_be_disabled()
        expect(page.get_by_test_id('shared-get-recovery-unavailable')).to_be_visible()



def test_compact_focused_navigation_stays_visible_on_resize(page_1280):
    page, expect, _ = page_1280
    page.set_viewport_size({'width': 628, 'height': 620})
    page.goto(page.url + '&_d2_retry=shared', wait_until='domcontentloaded')
    page.wait_for_function('window.did_handshake === true', timeout=10000)
    expect(page.get_by_test_id('request-retry-status')).to_have_text('前の通信結果が不明。詳細を確認')
    toggle = page.get_by_test_id('nav-toggle')
    toggle.press('Enter')
    expect(toggle).to_contain_text('画面一覧を閉じる')
    target = page.get_by_test_id('tab-bookmarks')
    for _ in range(14):
        if target.evaluate('el => document.activeElement === el'):
            break
        page.keyboard.press('Tab')
    expect(target).to_be_focused()
    expect(target).to_be_in_viewport()
    page.set_viewport_size({'width': 628, 'height': 394})
    # Existing focus should be visible and usable without pressing Tab again.
    expect(target).to_be_focused()
    expect(target).to_be_in_viewport()
    assert target.evaluate('''el => {
        const b=el.getBoundingClientRect();
        return b.top >= 0 && b.bottom <= innerHeight &&
            el.contains(document.elementFromPoint((b.left+b.right)/2, (b.top+b.bottom)/2));
    }''')
    target.click(trial=True)
    page.keyboard.press('Escape')
    expect(toggle).to_be_focused()


def test_compact_focused_navigation_stays_visible_after_header_growth(page_1280):
    page, expect, _ = page_1280
    page.set_viewport_size({'width': 628, 'height': 480})
    page.goto(page.url + '&_d2_retry=shared', wait_until='domcontentloaded')
    page.wait_for_function('window.did_handshake === true', timeout=10000)
    expect(page.get_by_test_id('request-retry-status')).to_have_text('前の通信結果が不明。詳細を確認')
    toggle = page.get_by_test_id('nav-toggle')
    toggle.press('Enter')
    expect(toggle).to_contain_text('画面一覧を閉じる')
    target = page.get_by_test_id('tab-bookmarks')
    for _ in range(14):
        if target.evaluate('el => document.activeElement === el'):
            break
        page.keyboard.press('Tab')
    expect(target).to_be_focused()
    expect(target).to_be_in_viewport()

    # A delayed status banner can grow the header without a window resize.
    page.locator('.pv-header').evaluate("""header => {
        header.style.minHeight = `${header.getBoundingClientRect().height + 120}px`;
    }""")
    expect(target).to_be_in_viewport(ratio=1)
    expect(target).to_be_focused()
    target.click(trial=True)


if __name__ == '__main__':
    assert len(sys.argv) == 4 and sys.argv[1] == '--serve-port'
    serve_port = p5.serve_port

    def with_d2_fixtures(port, nonce):
        from pixivvault_nicegui.duplicate_inspection import DuplicateGroup, DuplicatePage, DuplicateScan
        from pixivvault_nicegui.ui.request_status_view import RequestStatusView
        from types import SimpleNamespace
        from nicegui import ui

        original_status_init = RequestStatusView.__init__

        def status_with_simultaneous_records(view, policy, **kwargs):
            scenario = ui.context.client.request.query_params.get('_d2_retry')
            if scenario == 'simultaneous':
                records = [
                    dict(phase='stopped', attempt=1, limit=3, status=429,
                         stop_cause='durable_gate', notice_id=1),
                    dict(phase='waiting', attempt=1, limit=3, status=429,
                         remaining_seconds=5, wait_seconds=5),
                ]
                policy = SimpleNamespace(progress_snapshot=lambda: records,
                                         can_confirm_gate_notices=lambda: True)
            elif scenario == 'shared':
                records = [dict(phase='stopped', attempt=1, limit=3, status=None, notice_id=1,
                                stop_cause='gate_unverified', gate_problem='uncertain', gate_owners=('shared',))]
                policy = SimpleNamespace(progress_snapshot=lambda: records)
            original_status_init(view, policy, **kwargs)

        RequestStatusView.__init__ = status_with_simultaneous_records

        bitmap = BytesIO()
        Image.new('RGB', (160, 120), '#557ce3').save(bitmap, format='JPEG')
        b64 = b64encode(bitmap.getvalue()).decode()
        groups = []
        for g in range(5):
            pages = tuple(
                DuplicatePage(str(20100 + g * 10 + i), 0, str(2001 + g), f'Author {g}', '', '', '',
                              160 - i * 20, 120 - i * 15, 1600 - i * 200, b64,
                              filename=f'synthetic pair({20100 + g * 10 + i})_1.png')
                for i in range(2)
            )
            groups.append(DuplicateGroup(f'group-{g}', str(2001 + g), f'Author {g}', pages, ((0, 1, 0),)))
        scan = DuplicateScan('d2-layout-scan', '', tuple(groups), 10, (), ())

        def configure(services):
            services.duplicate_inspection.scan = lambda: scan
            rows = [
                dict(display=f'合成傾向タグ{i}', score=10 - i * 0.5, like_count=10 - i, shown_count=12, at_cap=i == 0)
                for i in range(10)
            ]
            async def trend_snapshot():
                return dict(judged=25, ready=True, rows=rows, local_seed_rows=())
            services.discovery.trend_snapshot = trend_snapshot
        serve_port(port, nonce, configure_services=configure)

    with patch.object(p5, 'serve_port', with_d2_fixtures):
        uiux_fixture.serve_port(int(sys.argv[2]), sys.argv[3].split('=', 1)[1])
