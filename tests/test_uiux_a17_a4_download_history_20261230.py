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
    def dl_page(db: int = 0, stop: int = 0):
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
                        ui.label('この起動で認証を確認済みです。').classes('pv-auth').props(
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

    @ui.page('/history')
    def history_page(mode: str = 'grid'):
        ui.add_css(CSS)
        ui.dark_mode(True)
        artworks = tuple(Artwork(str(900000001 + n), f'試験作品 {n + 1}', '試験作者') for n in range(34))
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
            def url(self, *args):
                raise KeyError('media intentionally unavailable')

        storage = Storage()
        services = SimpleNamespace(artworks=artworks, images=NoMedia())
        with ui.column().classes('pv-shell'), ui.column().classes('pv-content') as root:
            shell = SimpleNamespace(services=services, content=root, closed=False)
            view = ViewHistoryView(HeaderHistoryHost(shell, storage), storage)
            ui.button('閲覧履歴', on_click=view.open).props('data-testid=view-history-open')
        view.mode = mode
        view._sync_layout_button()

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


@pytest.mark.parametrize(('width', 'height', 'threshold', 'min_top_y', 'max_top_y'), (
    (1280, 800, 0.56, 344.0, 352.0),
    (1024, 768, 0.40, 414.0, 422.0),
    (1920, 1080, 0.60, 344.0, 352.0),
))
def test_download_a17_height_ratio_meets_thresholds(ui_browser, width, height, threshold, min_top_y, max_top_y):
    from tools import uiux_image_area as img_area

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

        top_y = page.evaluate("() => document.querySelector('[data-testid=unified-author-list]').getBoundingClientRect().top")
        height_ratio = (height - top_y) / height
        ia = img_area.measure_image_area(page, img_area.target_for('download'))
        assert ia['area_ratio'] is not None and ia['area_ratio'] > 0
        assert min_top_y - 0.5 <= top_y <= max_top_y + 0.5, f'normal {width}x{height}: topY={top_y:.1f} not in [{min_top_y}, {max_top_y}]'
        assert height_ratio >= threshold - 1e-4, f'normal {width}x{height}: height_ratio={height_ratio:.3f} < {threshold}'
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


if __name__ == '__main__':
    serve(int(sys.argv[1]))
