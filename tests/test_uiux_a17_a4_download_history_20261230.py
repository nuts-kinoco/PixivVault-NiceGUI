"""A17（ダウンロード作者一覧面積）と A4（下端スクロール後の操作性）の回帰テスト。

オフライン・合成データのみでローカル NiceGUI サーバーを立ち上げ、
Playwright で寸法・重なり・最下部スクロール後のヒットテストを数値検証する。
"""
from __future__ import annotations

import os
from pathlib import Path
import socket
import subprocess
import sys
import time

import pytest

SRC_ROOT = Path(__file__).resolve().parents[1]
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))


def serve(port: int) -> None:
    from types import SimpleNamespace
    from nicegui import ui
    from pixivvault_nicegui.models import Artwork
    from pixivvault_nicegui.ui.request_status_view import RequestStatusView
    from pixivvault_nicegui.ui.theme import CSS
    from pixivvault_nicegui.ui.unified_download_view import UnifiedDownloadView
    from pixivvault_nicegui.ui.view_history_view import HeaderHistoryHost, ViewHistoryView

    @ui.page('/dl')
    def dl_page(db: int = 0, stop: int = 0, wrap_header: int = 0, band_mode: str = 'idle'):
        from pixivvault_nicegui import unified_download_state as U

        ui.add_css(CSS)
        ui.dark_mode(True)
        authors = [
            dict(user_id=str(10000 + i), name=f'テスト作者_{i:02d}', follow_order=i,
                 is_favorite=(i % 5 == 0), last_downloaded=None)
            for i in range(55)
        ]
        services = SimpleNamespace(
            unified_download_authors=lambda: tuple(authors),
            saved_author_counts=lambda: {a['user_id']: i for i, a in enumerate(authors)},
            managed_downloads=object(), jobs=None, closing=False,
        )
        auth_text = (
            'この起動で認証を確認済みです（有効期限の目安を確認してください・再確認不要）'
            if wrap_header else 'この起動で認証を確認済みです。'
        )
        with ui.column().classes('pv-shell'):
            if db:
                with ui.element('div').classes('pv-db-banner pv-db-isolated').props(
                        'data-testid=db-status-banner'):
                    with ui.element('div').classes('pv-db-compact'):
                        with ui.element('div').classes('min-w-0 flex items-center gap-1'):
                            ui.icon('science').classes('shrink-0').props('aria-hidden=true')
                            ui.label('隔離試験の保存先：C:\\synthetic\\isolated\\save').classes('truncate').props(
                                'role=status')
                        ui.button('詳細', color=None).classes('pv-hit28 pv-focus-ring').props(
                            'flat dense no-caps aria-haspopup=dialog data-testid=db-warning-details')
            with ui.element('div').classes('pv-shell-chrome'):
                with ui.element('div').classes('pv-header'):
                    with ui.column().classes('pv-header-main'):
                        ui.label('PixivVault').classes('pv-title').props('role=heading aria-level=1')
                        ui.label(auth_text).classes('pv-auth').props(
                            'role=status data-testid=auth-status data-tone=green')
                        with ui.row().classes('pv-conn-row items-center'):
                            ui.button('保存した解錠情報を削除').props('flat dense no-caps')
                            ui.switch('API切り替え', value=True).props('dense')
                            ui.button('取得停止の確認・回復').props('flat dense no-caps')
                        if stop:
                            records = [dict(phase='stopped', attempt=3, limit=3, status=429,
                                            stop_cause='own_limit', notice_id=1)]
                            policy = SimpleNamespace(progress_snapshot=lambda: list(records))
                            rsv = RequestStatusView(policy, compact=True, shared_recovery_available=True)
                            rsv.root.classes('pv-header-request-status')
                    with ui.element('div').classes('pv-header-actions'):
                        for ic in ('history', 'visibility', 'folder', 'light_mode', 'public', 'settings', 'autorenew'):
                            ui.button(icon=ic, color=None).classes('pv-hbtn').props('flat round')
                with ui.element('div').classes('pv-nav-region'):
                    with ui.element('button').classes('pv-nav-toggle pv-hit28 pv-focus-ring').props(
                            'type=button aria-expanded=false data-testid=nav-toggle'):
                        ui.label('ダウンロード')
                        ui.label('画面一覧を開く').props('data-nav-action')
                        ui.icon('expand_more')
                    with ui.element('nav').classes('pv-nav'):
                        tabs = (
                            ('download', 'ダウンロード'), ('queue', 'キュー'), ('failed', '失敗リスト'),
                            ('dedup', '重複整理'), ('learning', '学習'), ('ranking', 'ランキング'),
                            ('personal', 'カスタムランキング'), ('library', 'ライブラリ'),
                            ('bookmarks', 'マイブックマーク'), ('recommend', 'おすすめ'),
                        )
                        for k, lbl in tabs:
                            btn = ui.button(lbl, icon='download', color=None).classes(
                                'pv-tab pv-hit28' + (' pv-tab-active' if k == 'download' else '')
                            ).props('flat no-caps')
                            if k == 'download':
                                btn.props['aria-current'] = 'page'
            with ui.column().classes('pv-content w-full'):
                view = UnifiedDownloadView(services)
                view.apply_authors(authors)
                if band_mode == 'running':
                    view.progress = U.RunProgress(['10000', '10001', '10002'])
                    view.progress.state = 'running'
                    view.progress.done = 1
                    view.progress.current = '10001'
                    view.progress.work_idx = 2
                    view.progress.work_total = 10
                    view.progress.work_title = '合成作品タイトル'
                    view.run_state = 'running'
                    view.band_state = 'running'
                    view._render_band()
                elif band_mode == 'failed':
                    view.progress = U.RunProgress(['10000', '10001', '10002'])
                    view.progress.state = 'done'
                    view.progress.done = 3
                    view.progress.failed_authors = {'10001'}
                    view.progress.counts = {'n_failed': 2}
                    view.run_state = 'idle'
                    view.band_state = 'done'
                    view._render_band()
                elif band_mode == 'interrupted':
                    view.resumable = SimpleNamespace(
                        run_id='r-1', kind='authors', account_id='100', error_code='')
                    view.run_state = 'idle'
                    view.band_state = 'idle'
                    view._render_band()
                elif band_mode == 'open':
                    view.progress = U.RunProgress(['10000', '10001'])
                    view.progress.state = 'done'
                    view.progress.done = 2
                    view.band_state = 'done'
                    view.body_h = 400
                    view._set_band_open(True)

    @ui.page('/history')
    def history_page(mode: str = 'grid', count: int = 34, media: str = 'none', extra_error: int = 0):
        ui.add_css(CSS)
        ui.dark_mode(True)
        artworks = tuple(Artwork(str(900000001 + n), f'試験作品 {n + 1}', '試験作者') for n in range(count))
        rows = [
            dict(work_id=a.work_id, title=a.title, author_name=a.author,
                 open_count=1, last_opened_at='2026-12-30T10:00:00+00:00', thumbnail_url=None)
            for a in artworks
        ]

        class Storage:
            view_history_revision = 1

            async def view_history(self):
                return list(rows)

        class NoMedia:
            def url(self, wid, *_args):
                if media == 'route':
                    return f'/media/history-{wid}'
                raise KeyError('media intentionally unavailable')

        storage = Storage()
        services = SimpleNamespace(artworks=artworks, images=NoMedia())
        with ui.column().classes('pv-shell'), ui.column().classes('pv-content') as root:
            shell = SimpleNamespace(services=services, content=root, closed=False)
            view = ViewHistoryView(HeaderHistoryHost(shell, storage), storage)
            ui.button('閲覧履歴', on_click=view.open).props('data-testid=view-history-open')
            if media == 'route':
                ui.button('retry', on_click=view.grid.retry_failed_images).props('data-testid=test-retry-thumbs')
        view.mode = mode
        view._sync_layout_button()
        if extra_error:
            view.error = '作品を開けませんでした。画面に取得停止の表示がないか、通信状態を確認してください。'
            with view._open_actions:
                ui.button('再試行').props('outline data-testid=history-open-retry')
            view._open_actions.set_visibility(True)

    ui.run(host='127.0.0.1', port=port, show=False, reload=False, favicon='data:,')


@pytest.fixture(scope='module')
def ui_browser(tmp_path_factory):
    playwright = pytest.importorskip('playwright.sync_api')
    work = tmp_path_factory.mktemp('uiux-a17-a4')
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    env = os.environ | {
        'TEMP': str(work), 'TMP': str(work),
        'APPDATA': str(work / 'roaming'), 'LOCALAPPDATA': str(work / 'local'),
        'NICEGUI_STORAGE_PATH': str(work / 'nicegui'),
        'PYTHONDONTWRITEBYTECODE': '1',
        'PYTHONPATH': str(SRC_ROOT / 'src'),
    }
    env.pop('PYTEST_CURRENT_TEST', None)
    log_path = work / 'server.log'
    with log_path.open('w', encoding='utf-8') as log:
        proc = subprocess.Popen(
            [sys.executable, '-B', str(Path(__file__).resolve()), str(port)],
            env=env, cwd=work, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    pytest.fail(log_path.read_text(encoding='utf-8', errors='replace'))
                with socket.socket() as probe:
                    if probe.connect_ex(('127.0.0.1', port)) == 0:
                        break
                time.sleep(0.1)
            else:
                pytest.fail('local NiceGUI fixture did not start')
            with playwright.sync_playwright() as runner, runner.chromium.launch(
                headless=True, env=env,
                args=['--disable-gpu', '--disable-background-networking', '--no-proxy-server',
                      '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'],
            ) as browser:
                yield browser, f'http://127.0.0.1:{port}'
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


@pytest.mark.parametrize('wrap_header', (0, 1))
@pytest.mark.parametrize(('width', 'height', 'threshold'), (
    (1280, 800, 0.55),
    (1024, 768, 0.40),
    (1920, 1080, 0.60),
))
def test_download_a17_height_ratio_meets_thresholds(ui_browser, width, height, threshold, wrap_header):
    from tools import uiux_image_area as img_area

    browser, origin = ui_browser
    ctx = browser.new_context(viewport={'width': width, 'height': height},
                              reduced_motion='reduce', service_workers='block')
    ctx.route('**/*', lambda r: r.continue_() if r.request.url.startswith(origin + '/') else r.abort())
    ctx.route_web_socket('**/*', lambda r: r.connect_to_server() if r.url.startswith('ws' + origin[4:] + '/') else r.close())
    try:
        page = ctx.new_page()
        page.set_default_timeout(10000)
        page.goto(f'{origin}/dl?db=0&stop=0&wrap_header={wrap_header}')
        page.wait_for_selector('[data-testid=unified-author-row]')
        page.wait_for_timeout(150)

        header_h = page.evaluate("() => document.querySelector('.pv-header').getBoundingClientRect().height")
        if wrap_header and width == 1280:
            assert header_h >= 68.0, f'expected wrapped 2-line header at 1280, got {header_h:.1f}px'
        ia = img_area.measure_image_area(page, img_area.target_for('download'))
        assert ia['visible_rect'] is not None and ia['visible_rect'][3] > 0
        height_ratio = ia['visible_rect'][3] / height
        assert height_ratio >= threshold - 1e-4, (
            f'wrap={wrap_header} {width}x{height}: visible_h={ia["visible_rect"][3]:.1f} '
            f'header_h={header_h:.1f} ratio={height_ratio:.3f} < {threshold}'
        )
    finally:
        ctx.close()


@pytest.mark.parametrize('wrap_header', (0, 1))
def test_download_a17_1024x640_normal_and_warnings(ui_browser, wrap_header):
    from tools import uiux_image_area as img_area

    browser, origin = ui_browser
    ctx = browser.new_context(viewport={'width': 1024, 'height': 640},
                              reduced_motion='reduce', service_workers='block')
    ctx.route('**/*', lambda r: r.continue_() if r.request.url.startswith(origin + '/') else r.abort())
    ctx.route_web_socket('**/*', lambda r: r.connect_to_server() if r.url.startswith('ws' + origin[4:] + '/') else r.close())
    try:
        page = ctx.new_page()
        page.set_default_timeout(10000)
        page.goto(f'{origin}/dl?db=0&stop=0&wrap_header={wrap_header}')
        page.wait_for_selector('[data-testid=unified-author-row]')
        page.wait_for_timeout(150)
        ia = img_area.measure_image_area(page, img_area.target_for('download'))
        assert ia['visible_rect'][3] >= 111.0, f'1024x640 wrap={wrap_header}: visible_h={ia["visible_rect"][3]:.1f} < 111'

        page.goto(f'{origin}/dl?db=1&stop=1&wrap_header={wrap_header}')
        page.wait_for_selector('[data-testid=unified-author-row]')
        page.wait_for_timeout(150)
        check = page.evaluate("""() => {
            const list = document.querySelector('[data-testid=unified-author-list]');
            const lr = list.getBoundingClientRect();
            const rows = [...list.querySelectorAll('[data-testid=unified-author-row]')];
            const fully = rows.filter(el => {
                const r = el.getBoundingClientRect();
                return r.top >= lr.top - 0.5 && r.bottom <= lr.bottom + 0.5;
            });
            if (!fully.length) return {list_h: lr.height, full_rows: 0};
            const first = fully[0];
            const rr = first.getBoundingClientRect();
            const ck = first.querySelector('[data-testid=unified-row-check]').getBoundingClientRect();
            const st = first.querySelector('[data-testid=unified-row-star]').getBoundingClientRect();
            const hit = (r, host) => {
                const h = document.elementFromPoint((r.left + r.right) / 2, (r.top + r.bottom) / 2);
                return !!h && host.contains(h);
            };
            return {
                list_h: lr.height,
                full_rows: fully.length,
                row_hit: hit(rr, first),
                check_hit: hit(ck, first.querySelector('[data-testid=unified-row-check]')),
                star_hit: hit(st, first.querySelector('[data-testid=unified-row-star]')),
            };
        }""")
        assert check['full_rows'] >= 1, check
        assert check['row_hit'] and check['check_hit'] and check['star_hit'], check
    finally:
        ctx.close()


@pytest.mark.parametrize(('width', 'height'), ((1280, 800), (1024, 768)))
@pytest.mark.parametrize('band_mode', ('running', 'failed', 'interrupted', 'open'))
def test_download_band_states_no_overflow_or_overlap(ui_browser, width, height, band_mode):
    browser, origin = ui_browser
    ctx = browser.new_context(viewport={'width': width, 'height': height},
                              reduced_motion='reduce', service_workers='block')
    ctx.route('**/*', lambda r: r.continue_() if r.request.url.startswith(origin + '/') else r.abort())
    ctx.route_web_socket('**/*', lambda r: r.connect_to_server() if r.url.startswith('ws' + origin[4:] + '/') else r.close())
    try:
        page = ctx.new_page()
        page.set_default_timeout(10000)
        page.goto(f'{origin}/dl?db=0&stop=0&wrap_header=1&band_mode={band_mode}')
        page.wait_for_selector('[data-testid=unified-band]')
        page.wait_for_timeout(150)
        expected_h = 124.0 if band_mode == 'open' else 68.0
        res = page.evaluate("""() => {
            const band = document.querySelector('[data-testid=unified-band]');
            const main = band.querySelector('.pv-ud-band-main');
            const list = document.querySelector('[data-testid=unified-author-list]');
            const br = band.getBoundingClientRect();
            const lr = list.getBoundingClientRect();
            const items = [...main.children].filter(el => el.checkVisibility({visibilityProperty: true}))
                .map(el => ({cls: el.className, r: el.getBoundingClientRect()}));
            let overlap = false;
            for (let i = 0; i < items.length; i++) {
                for (let j = i + 1; j < items.length; j++) {
                    const a = items[i].r, b = items[j].r;
                    if (Math.max(a.top, b.top) < Math.min(a.bottom, b.bottom) - 0.5 &&
                        Math.max(a.left, b.left) < Math.min(a.right, b.right) - 0.5) overlap = true;
                }
            }
            const clipped = items.some(it => it.r.top < br.top - 0.5 || it.r.bottom > br.bottom + 0.5);
            const sum = band.querySelector('[data-testid=unified-sumband]');
            const sumClipped = sum && sum.checkVisibility({visibilityProperty: true})
                ? (sum.getBoundingClientRect().top < br.top - 0.5 ||
                   sum.getBoundingClientRect().bottom > main.getBoundingClientRect().top + 0.5)
                : false;
            return {
                band_h: Math.round(br.height * 10) / 10,
                band_scroll_overflow: band.scrollHeight > band.clientHeight + 1,
                main_scroll_overflow: main.scrollHeight > main.clientHeight + 1,
                clipped,
                sum_clipped: sumClipped,
                overlap,
                list_bottom: lr.bottom,
                band_top: br.top,
            };
        }""")
        assert abs(res['band_h'] - expected_h) <= 0.5, (band_mode, res)
        assert not res['band_scroll_overflow'] and not res['main_scroll_overflow'], (band_mode, res)
        assert not res['clipped'] and not res['sum_clipped'] and not res['overlap'], (band_mode, res)
        assert res['list_bottom'] <= res['band_top'] + 0.5, (band_mode, res)
    finally:
        ctx.close()


def test_download_controls_size_search_label_and_narrow_overflow(ui_browser):
    browser, origin = ui_browser
    ctx = browser.new_context(viewport={'width': 1280, 'height': 800},
                              reduced_motion='reduce', service_workers='block')
    ctx.route('**/*', lambda r: r.continue_() if r.request.url.startswith(origin + '/') else r.abort())
    ctx.route_web_socket('**/*', lambda r: r.connect_to_server() if r.url.startswith('ws' + origin[4:] + '/') else r.close())
    try:
        page = ctx.new_page()
        page.set_default_timeout(10000)
        page.goto(f'{origin}/dl?db=0&stop=0')
        page.wait_for_selector('[data-testid=unified-author-row]')
        page.wait_for_timeout(150)

        metrics = page.evaluate("""() => {
            const heights = sel => [...document.querySelectorAll(sel)]
                .filter(e => e.checkVisibility({visibilityProperty: true}))
                .map(e => Math.round(e.getBoundingClientRect().height * 10) / 10);
            const search = document.querySelector('.pv-ud-search .q-field__control');
            const label = document.querySelector('.pv-ud-search .q-field__label');
            const native = document.querySelector('.pv-ud-search .q-field__native');
            const sr = search.getBoundingClientRect();
            const lr = label.getBoundingClientRect();
            return {
                tbtn: heights('.pv-ud-tbtn'),
                mode: heights('.pv-ud-mode'),
                ibtn: heights('.pv-ud-ibtn'),
                row: heights('.pv-ud-row'),
                search_h: Math.round(sr.height * 10) / 10,
                native_font: getComputedStyle(native).fontSize,
                label_font: getComputedStyle(label).fontSize,
                label_top: Math.round(lr.top * 10) / 10,
                label_bottom: Math.round(lr.bottom * 10) / 10,
                search_top: Math.round(sr.top * 10) / 10,
                search_bottom: Math.round(sr.bottom * 10) / 10,
                label_clipped: label.scrollWidth > label.clientWidth + 1,
            };
        }""")
        for key in ('tbtn', 'mode', 'ibtn'):
            assert metrics[key] and min(metrics[key]) >= 28.0, f'{key}: {metrics[key]}'
        assert all(abs(h - 42.0) <= 0.5 for h in metrics['mode']), metrics['mode']
        assert abs(metrics['search_h'] - 42.0) <= 0.5, metrics['search_h']
        assert all(abs(h - 32.0) <= 0.5 for h in metrics['tbtn']), metrics['tbtn']
        assert metrics['row'] and all(abs(h - 34.0) <= 0.5 for h in metrics['row']), metrics['row']
        assert metrics['native_font'] == '16px', metrics['native_font']
        assert metrics['label_font'] == '16px', metrics['label_font']
        assert metrics['label_top'] >= metrics['search_top'] - 0.5, metrics
        assert metrics['label_bottom'] <= metrics['search_bottom'] + 0.5, metrics
        assert not metrics['label_clipped'], metrics

        page.set_viewport_size({'width': 640, 'height': 400})
        page.wait_for_timeout(150)
        overflow = page.evaluate("""() => {
            const left = document.querySelector('[data-testid=unified-left]');
            return {
                doc_overflow: document.documentElement.scrollWidth > window.innerWidth + 1,
                left_overflow: left.scrollWidth > left.clientWidth + 1,
            };
        }""")
        assert not overflow['doc_overflow'], overflow
        assert not overflow['left_overflow'], overflow
    finally:
        ctx.close()


def test_download_640x400_no_overlap_and_all_controls_reachable(ui_browser):
    """640x400 ダウンロードタブ(作者一覧)で左ペインはみ出し・重なり 0、先頭行含む全操作へスクロール到達。"""
    browser, origin = ui_browser
    ctx = browser.new_context(viewport={'width': 640, 'height': 400},
                              reduced_motion='reduce', service_workers='block')
    ctx.route('**/*', lambda r: r.continue_() if r.request.url.startswith(origin + '/') else r.abort())
    ctx.route_web_socket('**/*', lambda r: r.connect_to_server() if r.url.startswith('ws' + origin[4:] + '/') else r.close())
    try:
        page = ctx.new_page()
        page.set_default_timeout(10000)
        page.goto(f'{origin}/dl?db=0&stop=0')
        page.wait_for_selector('[data-testid=unified-author-row]')
        page.wait_for_timeout(150)

        layout = page.evaluate("""() => {
            const rect = el => el.getBoundingClientRect();
            const overlapH = (a, b) => {
                const w = Math.max(0, Math.min(a.right, b.right) - Math.max(a.left, b.left));
                const h = Math.max(0, Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top));
                return w > 0.5 ? h : 0;
            };
            const left = document.querySelector('[data-testid=unified-left]');
            const right = document.querySelector('[data-testid=unified-right]');
            const card = document.querySelector('[data-testid=unified-target-card]');
            const table = document.querySelector('.pv-ud-table');
            const thead = document.querySelector('[data-testid=unified-thead]');
            const list = document.querySelector('[data-testid=unified-author-list]');
            const firstRow = document.querySelector('[data-testid=unified-author-row]');
            const ud = document.querySelector('[data-testid=unified-download-view]');
            return {
                doc_overflow_x: document.documentElement.scrollWidth > window.innerWidth + 1,
                ud_overflow_x: ud.scrollWidth > ud.clientWidth + 1,
                left_overflow_x: left.scrollWidth > left.clientWidth + 1,
                right_overflow_x: right.scrollWidth > right.clientWidth + 1,
                list_overflow_x: list.scrollWidth > list.clientWidth + 1,
                left_client_h: left.clientHeight,
                left_scroll_h: left.scrollHeight,
                table_h: table ? Math.round(rect(table).height * 10) / 10 : null,
                overlap_left_right: Math.round(overlapH(rect(left), rect(right)) * 10) / 10,
                overlap_thead_card: Math.round(overlapH(rect(thead), rect(card)) * 10) / 10,
                overlap_first_row_card: Math.round(overlapH(rect(firstRow), rect(card)) * 10) / 10,
                overlap_list_card: Math.round(overlapH(rect(list), rect(card)) * 10) / 10,
            };
        }""")
        assert not layout['doc_overflow_x'], layout
        assert not layout['ud_overflow_x'] and not layout['left_overflow_x'], layout
        assert not layout['right_overflow_x'] and not layout['list_overflow_x'], layout
        assert layout['left_scroll_h'] <= layout['left_client_h'] + 1, layout
        assert layout['table_h'] is not None and layout['table_h'] >= 130.0, layout
        assert layout['overlap_left_right'] == 0, layout
        assert layout['overlap_thead_card'] == 0, layout
        assert layout['overlap_first_row_card'] == 0, layout
        assert layout['overlap_list_card'] == 0, layout

        hits = page.evaluate("""() => {
            const targets = [
                ['mode-followed', '[data-testid=unified-mode-followed]'],
                ['mode-bookmark', '[data-testid=unified-mode-bookmark]'],
                ['search', '[data-testid=unified-search]'],
                ['count', '[data-testid=unified-count]'],
                ['page-prev', '[data-testid=unified-page-prev]'],
                ['page-next', '[data-testid=unified-page-next]'],
                ['select-all', '[data-testid=unified-select-all]'],
                ['deselect-all', '[data-testid=unified-deselect-all]'],
                ['star-only', '[data-testid=unified-star-only]'],
                ['sort', '[data-testid=unified-sort]'],
                ['sort-asc', '[data-testid=unified-sort-asc]'],
                ['sort-desc', '[data-testid=unified-sort-desc]'],
                ['header-check', '[data-testid=unified-header-check]'],
                ['first-row', '[data-testid=unified-author-row]'],
                ['first-row-check', '[data-testid=unified-author-row] [data-testid=unified-row-check]'],
                ['first-row-star', '[data-testid=unified-author-row] [data-testid=unified-row-star]'],
                ['target-card', '[data-testid=unified-target-card]'],
                ['run', '[data-testid=unified-run]'],
                ['band', '[data-testid=unified-band]'],
            ];
            const out = {};
            for (const [name, sel] of targets) {
                const el = document.querySelector(sel);
                if (!el) { out[name] = {missing: true}; continue; }
                el.scrollIntoView({block: 'center', inline: 'nearest'});
                const r = el.getBoundingClientRect();
                const cx = (r.left + r.right) / 2;
                const cy = (r.top + r.bottom) / 2;
                const hit = document.elementFromPoint(cx, cy);
                const inViewport = r.top >= -0.5 && r.bottom <= window.innerHeight + 0.5
                    && r.left >= -0.5 && r.right <= window.innerWidth + 0.5;
                const hitSelf = !!hit && (el === hit || el.contains(hit));
                out[name] = {
                    inViewport,
                    hitSelf,
                    hitDesc: hit ? (hit.getAttribute('data-testid') || hit.className || hit.tagName) : null,
                };
            }
            return out;
        }""")
        for name, info in hits.items():
            assert not info.get('missing'), (name, info)
            assert info['inViewport'], (name, info)
            assert info['hitSelf'], (name, info)
    finally:
        ctx.close()


@pytest.mark.parametrize(('width', 'height'), ((1280, 800), (1024, 768), (1920, 1080)))
def test_download_a4_list_separated_and_last_row_clickable(ui_browser, width, height):
    browser, origin = ui_browser
    ctx = browser.new_context(viewport={'width': width, 'height': height},
                              reduced_motion='reduce', service_workers='block')
    ctx.route('**/*', lambda r: r.continue_() if r.request.url.startswith(origin + '/') else r.abort())
    ctx.route_web_socket('**/*', lambda r: r.connect_to_server() if r.url.startswith('ws' + origin[4:] + '/') else r.close())
    try:
        page = ctx.new_page()
        page.set_default_timeout(10000)
        page.goto(f'{origin}/dl?db=0&stop=0')
        page.wait_for_selector('[data-testid=unified-author-row]')
        page.wait_for_timeout(150)

        res = page.evaluate("""() => {
            const list = document.querySelector('[data-testid=unified-author-list]');
            const band = document.querySelector('.pv-ud-band');
            const lr = list.getBoundingClientRect();
            const br = band.getBoundingClientRect();
            list.scrollTop = list.scrollHeight;
            const rows = [...list.querySelectorAll('[data-testid=unified-author-row]')];
            const last = rows[rows.length - 1];
            const star = last.querySelector('[data-testid=unified-row-star]');
            const rr = last.getBoundingClientRect();
            const sr = star.getBoundingClientRect();
            const hit_row = document.elementFromPoint((rr.left + rr.right) / 2, (rr.top + rr.bottom) / 2);
            const hit_star = document.elementFromPoint((sr.left + sr.right) / 2, (sr.top + sr.bottom) / 2);
            return {
                list_bottom: lr.bottom,
                band_top: br.top,
                last_bottom: rr.bottom,
                last_top: rr.top,
                list_top: lr.top,
                star_inside: sr.top >= lr.top - 0.5 && sr.bottom <= lr.bottom + 0.5,
                row_clickable: !!hit_row && last.contains(hit_row),
                star_clickable: !!hit_star && star.contains(hit_star),
            };
        }""")
        assert res['list_bottom'] <= res['band_top'] + 0.5, res
        assert res['last_top'] >= res['list_top'] - 0.5 and res['last_bottom'] <= res['list_bottom'] + 0.5, res
        assert res['star_inside'] and res['row_clickable'] and res['star_clickable'], res
    finally:
        ctx.close()


@pytest.mark.parametrize('mode', ('grid', 'list'))
@pytest.mark.parametrize(('width', 'height'), ((1280, 800), (1920, 1080)))
def test_view_history_a4_list_separated_and_last_row_clickable(ui_browser, mode, width, height):
    browser, origin = ui_browser
    ctx = browser.new_context(viewport={'width': width, 'height': height},
                              reduced_motion='reduce', service_workers='block')
    ctx.route('**/*', lambda r: r.continue_() if r.request.url.startswith(origin + '/') else r.abort())
    ctx.route_web_socket('**/*', lambda r: r.connect_to_server() if r.url.startswith('ws' + origin[4:] + '/') else r.close())
    try:
        page = ctx.new_page()
        page.set_default_timeout(10000)
        page.goto(f'{origin}/history?mode={mode}')
        page.get_by_test_id('view-history-open').click()
        page.wait_for_selector('[data-testid=view-history-row]')
        page.wait_for_timeout(250)

        res = page.evaluate("""() => {
            const dlg = document.querySelector('[data-testid=view-history-dialog]');
            const body = dlg.querySelector('.pv-tone-b-history-list');
            const br = body.getBoundingClientRect();
            const delSummary = dlg.querySelector('.pv-manual-toolbar > summary')?.getBoundingClientRect();
            const exportBtn = dlg.querySelector('[data-testid=view-history-export]').getBoundingClientRect();
            const closeBtn = dlg.querySelector('[data-testid=view-history-close]').getBoundingClientRect();
            const footerTop = Math.min(delSummary ? delSummary.top : Infinity, exportBtn.top, closeBtn.top);
            body.scrollTop = body.scrollHeight;
            const rows = [...body.querySelectorAll('[data-testid=view-history-row]')];
            const last = rows[rows.length - 1];
            const lr = last.getBoundingClientRect();
            const ext = [...last.querySelectorAll('a, button')].find(el => el.textContent.includes('Pixiv'));
            const er = ext ? ext.getBoundingClientRect() : null;
            const hit_last = document.elementFromPoint((lr.left + lr.right) / 2, (lr.top + lr.bottom) / 2);
            const hit_ext = er ? document.elementFromPoint((er.left + er.right) / 2, (er.top + er.bottom) / 2) : null;
            return {
                body_top: br.top,
                body_bottom: br.bottom,
                footer_top: footerTop,
                last_top: lr.top,
                last_bottom: lr.bottom,
                ext_inside: !!er && er.top >= br.top - 0.5 && er.bottom <= br.bottom + 0.5,
                last_clickable: !!hit_last && last.contains(hit_last),
                ext_clickable: !!hit_ext && (ext === hit_ext || ext.contains(hit_ext)),
                ext_text: ext ? ext.textContent.trim() : '',
            };
        }""")
        assert res['body_bottom'] <= res['footer_top'] + 0.5, res
        assert res['last_top'] >= res['body_top'] - 0.5 and res['last_bottom'] <= res['body_bottom'] + 0.5, res
        assert res['ext_inside'] and res['last_clickable'] and res['ext_clickable'], res
        assert 'Pixiv' in res['ext_text'], res
    finally:
        ctx.close()


@pytest.mark.parametrize(('width', 'height'), ((640, 400), (1024, 640), (1280, 800)))
@pytest.mark.parametrize(('count', 'extra_error'), ((34, 0), (60, 1)))
def test_view_history_delete_controls_reachable_and_not_leaking_when_closed(ui_browser, width, height, count, extra_error):
    """閲覧履歴の削除確認入力欄と全件削除ボタン:
    - 折りたたみ閉時はカード外にゴースト矩形を残さない
    - 展開後は 640x400 / 1024x640 / 1280x800 でスクロール到達・elementFromPoint 一致・Tab 到達
    - 入力欄とボタンの寸法を縮めていないこと
    """
    browser, origin = ui_browser
    ctx = browser.new_context(viewport={'width': width, 'height': height},
                              reduced_motion='reduce', service_workers='block')
    ctx.route('**/*', lambda r: r.continue_() if r.request.url.startswith(origin + '/') else r.abort())
    ctx.route_web_socket('**/*', lambda r: r.connect_to_server() if r.url.startswith('ws' + origin[4:] + '/') else r.close())
    try:
        page = ctx.new_page()
        page.set_default_timeout(10000)
        page.goto(f'{origin}/history?mode=grid&count={count}&extra_error={extra_error}')
        page.get_by_test_id('view-history-open').click()
        page.wait_for_selector('[data-testid=toolbar-toggle-view-history]')
        page.wait_for_timeout(250)

        closed = page.evaluate("""() => {
            const d = document.querySelector('[data-testid=toolbar-view-history]');
            const p = document.querySelector('[data-testid=toolbar-controls-view-history]');
            const c = document.querySelector('[data-testid=view-history-confirm]');
            const clr = document.querySelector('[data-testid=view-history-clear]');
            const box = el => {
                const r = el.getBoundingClientRect();
                return {
                    w: Math.round(r.width * 10) / 10,
                    h: Math.round(r.height * 10) / 10,
                    t: Math.round(r.top * 10) / 10,
                    b: Math.round(r.bottom * 10) / 10,
                    offsetParent: el.offsetParent !== null,
                    vis: el.checkVisibility({visibilityProperty: true, contentVisibilityAuto: true}),
                };
            };
            return {
                open: d.open,
                panel: box(p),
                confirm: box(c),
                clear: box(clr),
            };
        }""")
        assert closed['open'] is False, closed
        for key in ('panel', 'confirm', 'clear'):
            assert closed[key]['w'] == 0 and closed[key]['h'] == 0, (key, closed)
            assert closed[key]['offsetParent'] is False, (key, closed)
            assert closed[key]['vis'] is False, (key, closed)

        toggle = page.locator('[data-testid=toolbar-toggle-view-history]')
        toggle.scroll_into_view_if_needed()
        toggle.click()
        page.wait_for_timeout(200)

        # Scroll reachability and elementFromPoint for both confirm input and clear button.
        scroll_res = page.evaluate("""() => {
            const card = document.querySelector('.pv-tone-b-history-card');
            const c = document.querySelector('[data-testid=view-history-confirm]');
            const clr = document.querySelector('[data-testid=view-history-clear]');
            const check = el => {
                card.scrollTop = 0;
                el.scrollIntoView({block: 'center', inline: 'nearest'});
                const cr = card.getBoundingClientRect();
                const r = el.getBoundingClientRect();
                const hit = document.elementFromPoint((r.left + r.right) / 2, (r.top + r.bottom) / 2);
                return {
                    w: Math.round(r.width * 10) / 10,
                    h: Math.round(r.height * 10) / 10,
                    top: Math.round(r.top * 10) / 10,
                    bottom: Math.round(r.bottom * 10) / 10,
                    inViewport: r.top >= -0.5 && r.bottom <= window.innerHeight + 0.5
                        && r.left >= -0.5 && r.right <= window.innerWidth + 0.5,
                    inCard: r.top >= cr.top - 0.5 && r.bottom <= cr.bottom + 0.5,
                    hitSelf: !!hit && (el === hit || el.contains(hit)),
                    hitDesc: hit ? (hit.getAttribute('data-testid') || hit.className || hit.tagName) : null,
                };
            };
            return {
                confirm: check(c),
                clear: check(clr),
            };
        }""")
        assert scroll_res['confirm']['inViewport'] and scroll_res['confirm']['inCard'], scroll_res
        assert scroll_res['confirm']['hitSelf'], scroll_res
        assert scroll_res['confirm']['h'] >= 36.0, scroll_res
        assert scroll_res['clear']['inViewport'] and scroll_res['clear']['inCard'], scroll_res
        assert scroll_res['clear']['hitSelf'], scroll_res
        assert scroll_res['clear']['h'] >= 28.0, scroll_res

        # Tab reachability: summary -> confirm -> (after typing count) -> clear.
        toggle.focus()
        page.keyboard.press('Tab')
        page.wait_for_timeout(100)
        tab_confirm = page.evaluate("""() => {
            const c = document.querySelector('[data-testid=view-history-confirm]');
            const r = c.getBoundingClientRect();
            const hit = document.elementFromPoint((r.left + r.right) / 2, (r.top + r.bottom) / 2);
            return {
                focused: document.activeElement === c,
                inViewport: r.top >= -0.5 && r.bottom <= window.innerHeight + 0.5,
                hitSelf: !!hit && (c === hit || c.contains(hit)),
            };
        }""")
        assert tab_confirm['focused'] and tab_confirm['inViewport'] and tab_confirm['hitSelf'], tab_confirm

        page.keyboard.type(str(count))
        page.wait_for_function(
            "() => !document.querySelector('[data-testid=view-history-clear]').disabled"
        )
        page.keyboard.press('Tab')
        page.wait_for_timeout(100)
        tab_clear = page.evaluate("""() => {
            const clr = document.querySelector('[data-testid=view-history-clear]');
            const r = clr.getBoundingClientRect();
            const hit = document.elementFromPoint((r.left + r.right) / 2, (r.top + r.bottom) / 2);
            return {
                focused: document.activeElement === clr,
                disabled: clr.disabled,
                inViewport: r.top >= -0.5 && r.bottom <= window.innerHeight + 0.5,
                hitSelf: !!hit && (clr === hit || clr.contains(hit)),
            };
        }""")
        assert tab_clear['focused'] and not tab_clear['disabled'], tab_clear
        assert tab_clear['inViewport'] and tab_clear['hitSelf'], tab_clear
    finally:
        ctx.close()


@pytest.mark.parametrize(('width', 'height'), ((640, 400), (1024, 640), (1280, 800)))
def test_view_history_failure_banner_keeps_card_y_within_2px(ui_browser, width, height):
    """実 ViewHistoryView ダイアログで失敗表示の出入り時に履歴カードの Y 差が 2px 以内に保たれること。"""
    browser, origin = ui_browser
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160">'
        '<rect width="160" height="160" fill="#30658b"/></svg>'
    )
    fail_once = {'active': True}

    ctx = browser.new_context(viewport={'width': width, 'height': height},
                              reduced_motion='reduce', service_workers='block')

    def handle_route(r):
        url = r.request.url
        if not url.startswith(origin + '/'):
            r.abort()
            return
        if '/media/history-' in url:
            if fail_once['active'] and url.endswith('/media/history-900000001'):
                r.fulfill(status=503, content_type='text/plain', body='')
            else:
                r.fulfill(status=200, content_type='image/svg+xml',
                          headers={'Cache-Control': 'no-store'}, body=svg)
            return
        r.continue_()

    ctx.route('**/*', handle_route)
    ctx.route_web_socket('**/*', lambda r: r.connect_to_server() if r.url.startswith('ws' + origin[4:] + '/') else r.close())
    try:
        page = ctx.new_page()
        page.set_default_timeout(10000)
        page.goto(f'{origin}/history?mode=grid&count=34&media=route')
        page.get_by_test_id('view-history-open').click()
        page.wait_for_selector('[data-testid=view-history-row]')
        page.wait_for_selector('.pv-image-progress-failed')
        page.wait_for_function("""() => {
            const card = document.querySelector('.pv-tone-b-history-card');
            return card && getComputedStyle(card).transform === 'none'
                && Math.abs(card.getBoundingClientRect().top - 24) < 0.5;
        }""")
        page.wait_for_timeout(100)

        failed_state = page.evaluate("""() => {
            const first = document.querySelector('[data-testid=view-history-row]');
            const slot = document.querySelector('.pv-tone-b-history-card .pv-image-progress-footer');
            return {
                cardY: first.getBoundingClientRect().top,
                slotH: slot ? slot.getBoundingClientRect().height : 0,
            };
        }""")
        assert failed_state['slotH'] > 0, failed_state

        fail_once['active'] = False
        page.evaluate("() => document.querySelector('[data-testid=test-retry-thumbs]').click()")
        page.wait_for_function("() => !document.querySelector('.pv-image-progress-failed')")
        page.wait_for_timeout(150)

        recovered_state = page.evaluate("""() => {
            const first = document.querySelector('[data-testid=view-history-row]');
            const slot = document.querySelector('.pv-tone-b-history-card .pv-image-progress-footer');
            return {
                cardY: first.getBoundingClientRect().top,
                slotH: slot ? slot.getBoundingClientRect().height : 0,
            };
        }""")
        assert recovered_state['slotH'] == 0, recovered_state
        assert abs(recovered_state['cardY'] - failed_state['cardY']) <= 2.0, (failed_state, recovered_state)
    finally:
        ctx.close()


if __name__ == '__main__':
    serve(int(sys.argv[1]))
