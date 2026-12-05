"""3. 全 round ボタン（画集ビューアの閉じる × を含む）のブラウザ実測寸法テスト。

theme.py の実 CSS を読み込んだ隔離 NiceGUI サーバー上で、
アプリ内の全 round ボタン（.q-btn--round）の getBoundingClientRect() を測り、
幅と高さが等しい真円（|width - height| <= 1.0px）かつ border-radius: 50% であることを検証する。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import urllib.request

import pytest


SERVER_CODE = r"""
import sys
from pathlib import Path
from nicegui import app, ui
from pixivvault_nicegui.ui.theme import CSS
from pixivvault_nicegui.ui.artwork_viewer import ArtworkViewer

port = int(sys.argv[1])
app.on_startup(lambda: print('READY', flush=True))

@ui.page('/')
def index():
    ui.add_css(CSS)
    # 1) ヘッダー (.pv-header / .pv-hbtn)
    with ui.element('div').classes('pv-shell'):
        with ui.row().classes('pv-header w-full items-center'):
            with ui.row().classes('pv-header-main items-center'):
                ui.button(icon='history', color=None).classes('pv-hbtn').props('flat round data-testid=tab-history aria-label=直近のバックアップ')
                ui.button(icon='schedule', color=None).classes('pv-hbtn').props('flat round data-testid=view-history-open aria-label=閲覧履歴')
                ui.button(icon='folder_open', color=None).classes('pv-hbtn').props('flat round data-testid=saved-folder-open aria-label=保存フォルダを開く')
                ui.button(icon='light_mode', color=None).classes('pv-hbtn').props('flat round data-testid=theme-toggle aria-label=ライトモードへ切り替え')
                ui.button(icon='settings', color=None).classes('pv-hbtn').props('flat round data-testid=preferences-open aria-label=設定')
                ui.button(icon='sync', color=None).classes('pv-hbtn pv-hit28').props('flat round data-testid=automation-open aria-label=自動処理')
        with ui.row().classes('pv-cookie-banner items-center'):
            ui.button(icon='close', color=None).classes('pv-hbtn pv-hit28').props('flat round dense aria-label=閉じる data-testid=cookie-banner-close')

        # 2) 画集ビューア（実コンポーネント ArtworkViewer を開いた状態）
        with ui.element('div').style('position:relative; width:100%; height:420px;'):
            viewer = ArtworkViewer(
                on_previous=lambda: None,
                on_next=lambda: None,
                on_close=lambda: None,
                on_details=lambda: None,
                on_retry=lambda: None,
            )
            viewer.open()

        # 3) ライブラリ作者カード・詳細閉じる・絞り込みカレンダー・タグボタン
        with ui.column().classes('pv-library w-full'):
            with ui.row().classes('items-center gap-2'):
                ui.button(icon='open_in_new', color=None).classes('pv-library-profile').props('flat dense round data-testid=library-author-profile aria-label=pixivの作者ページ')
                ui.button(icon='close', color=None).classes('pv-hit28').props('flat dense round aria-label=作者一覧へ戻る data-testid=library-detail-close')
                ui.button(icon='calendar_month', color=None).classes('pv-hit28').props('flat round dense aria-label=開始日のカレンダーを開く… data-testid=library-date-from-calendar')
                ui.button(icon='calendar_month', color=None).classes('pv-hit28').props('flat round dense aria-label=終了日のカレンダーを開く… data-testid=library-date-to-calendar')
                ui.button(icon='swap_horiz', color=None).classes('pv-hit28').props('flat dense round data-testid=library-filter-tag-flip aria-label=タグ条件を反転')
                ui.button(icon='close', color=None).classes('pv-hit28').props('flat dense round data-testid=library-filter-tag-remove aria-label=タグ条件を削除')

        # 4) 学習概要 頁送り・pixivリンク
        with ui.column().classes('pv-learning w-full'):
            with ui.row().classes('pv-learning-title-row items-center gap-2'):
                ui.button(icon='chevron_left', color=None).classes('pv-hit28').props('flat dense round aria-label=前の頁 data-testid=learning-summary-prev')
                ui.button(icon='chevron_right', color=None).classes('pv-hit28').props('flat dense round aria-label=次の頁 data-testid=learning-summary-next')
                ui.button(icon='open_in_new', color=None).classes('pv-hit28').props('flat dense round data-testid=learning-open-pixiv aria-label=pixivで開く')

        # 5) 個人ランキング タグ削除・出さない一覧・統合DL詳細閉じる
        with ui.row().classes('items-center gap-2'):
            ui.button(icon='close', color=None).classes('pv-hit28').props('flat dense round size=xs data-testid=personal-remove-tag aria-label=タグを解除')
            ui.button(icon='visibility_off', color=None).props('flat round dense aria-label=出さない一覧の管理 data-testid=ranking-hide-manage')
            ui.button(icon='close', color=None).classes('pv-hit28').props('flat round dense aria-label=閉じる data-testid=ranking-hidden-close')
            ui.button(icon='close', color=None).classes('pv-hit28').props('flat round dense aria-label=閉じる data-testid=unified-details-close')

ui.run(host='127.0.0.1', port=port, reload=False, show=False, uvicorn_logging_level='warning')
"""


MEASURE_JS = """() => {
  const results = [];
  for (const el of document.querySelectorAll('.q-btn--round')) {
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    if (r.width === 0 && r.height === 0) continue;
    results.push({
      testid: el.getAttribute('data-testid') || '',
      aria: el.getAttribute('aria-label') || '',
      width: Math.round(r.width * 100) / 100,
      height: Math.round(r.height * 100) / 100,
      diff: Math.round(Math.abs(r.width - r.height) * 100) / 100,
      borderRadius: cs.borderRadius,
      flexShrink: cs.flexShrink,
    });
  }
  return results;
}"""


def _wait_ready(proc: subprocess.Popen, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    assert proc.stdout is not None
    while time.monotonic() < deadline:
        line = proc.stdout.readline()
        if line:
            if b'READY' in line:
                return
        elif proc.poll() is not None:
            _, err = proc.communicate(timeout=2)
            raise RuntimeError(f'server exited early ({proc.returncode}): {err.decode(errors="replace")}')
        else:
            time.sleep(0.05)
    raise RuntimeError('isolated round-button server did not signal READY')


def test_all_round_buttons_are_circular_across_viewports(tmp_path):
    playwright = pytest.importorskip('playwright.sync_api')
    script = tmp_path / 'round_server.py'
    script.write_text(SERVER_CODE, encoding='utf-8')
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]

    env = os.environ.copy()
    env.pop('PYTEST_CURRENT_TEST', None)
    env['PYTHONPATH'] = str(Path(__file__).resolve().parents[1] / 'src')
    proc = subprocess.Popen(
        [sys.executable, '-B', str(script), str(port)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    origin = f'http://127.0.0.1:{port}'
    try:
        _wait_ready(proc)
        with playwright.sync_playwright() as runner, runner.chromium.launch(
            channel='chromium',
            headless=True,
            env=os.environ | {'LOCALAPPDATA': str(tmp_path / 'local'), 'APPDATA': str(tmp_path / 'roaming')},
            args=['--disable-gpu', '--disable-background-networking', '--no-proxy-server',
                  '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'],
        ) as browser:
            failures = []
            for vw, vh in ((1920, 1080), (1024, 768), (600, 800)):
                context = browser.new_context(
                    viewport={'width': vw, 'height': vh},
                    reduced_motion='reduce',
                    service_workers='block',
                )
                context.route('**/*', lambda route: route.continue_()
                              if route.request.url.startswith(origin + '/') else route.abort())
                context.route_web_socket('**/*', lambda route: route.connect_to_server()
                                         if route.url.startswith('ws' + origin[4:] + '/') else route.close())
                try:
                    page = context.new_page()
                    page.goto(origin + '/', wait_until='networkidle')
                    page.wait_for_selector('[data-testid="viewer-close"]', timeout=8000)
                    items = page.evaluate(MEASURE_JS)
                    assert len(items) >= 20, f'expected >=20 round buttons, got {len(items)}'
                    for item in items:
                        name = item['testid'] or item['aria']
                        if item['diff'] > 1.0 or item['borderRadius'] != '50%':
                            failures.append(
                                f"{vw}x{vh} {name}: {item['width']}x{item['height']} "
                                f"(diff={item['diff']}, radius={item['borderRadius']}, shrink={item['flexShrink']})"
                            )
                finally:
                    context.close()
            assert not failures, 'Non-circular .q-btn--round buttons found:\n' + '\n'.join(failures)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
