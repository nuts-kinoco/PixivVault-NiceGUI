"""PR45. Exercise the card grid, page writer and novel lookup with synthetic input."""
import hashlib
import json
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.managed_downloads import ManagedDownloadError
from pixivvault_nicegui.managed_novel_jobs import ManagedNovelError, PinnedNovelSource
from pixivvault_nicegui.ui.card_grid import CardGrid
from pixivvault_nicegui.ui.novel_save_view import NovelDownloadView
from test_author_storage_20261219 import open_writer, png, record
from test_q07_novel_retry import Reader
from test_uiux_h3_h4_fold_20261230 import _resolve, ui_page


@pytest.mark.asyncio
async def test_novel_lookup_after_256_selections():
    reader = Reader()
    source = PinnedNovelSource(reader, {str(i): '23' for i in range(1, 257)})

    async def read(_reader, operation, *args, **kwargs):
        return operation(*args)

    services = SimpleNamespace(novel_jobs=SimpleNamespace(current=lambda *a, **kw: None),
                               novel_fixture_source=source, closing=False, live_client=reader,
                               _run_save_read=read)
    client = Client(ui.page('/_duet45_novel'))
    with client:
        view = NovelDownloadView(services, navigate=lambda _: None)
        try:
            view.author_input.set_value('23')
            for wid in ('1', '257', '258'):
                view.change_work_id(wid)
                assert await view.lookup(), (wid, view.notice.text, reader.calls)
                assert view.selection.intent.work_id == wid
            assert reader.calls == ['1', '257', '258']
            assert len(source.authors) == 256
            assert '1' in source.authors and '2' not in source.authors
            with pytest.raises(ManagedNovelError):
                source.select('258', '24')
            # A queued request retains its own author pin even after eviction.
            assert source.fetch_selected('2', '23')['id'] == '2'
            reader.wrong = True
            with pytest.raises(ManagedNovelError):
                source.fetch_selected('2', '23')
        finally:
            view.close()
            client.delete()


@pytest.mark.parametrize('layout', ['history', 'bookmark', 'library-page', 'library-author', 'ranking', 'recommend'])
@pytest.mark.parametrize('width', [360, 600, 900])
def test_scrolled_thumbnail_feedback(ui_page, layout, width):
    page, pending, expect = ui_page
    # Use the server component's actual slot placement. All media requests are
    # intercepted by ui_page.
    client = Client(ui.page(f'/_duet45_{layout}_{width}'))
    try:
        with client, ui.column() as panel:
            if layout == 'history':
                classes = 'column pv-tone-b-history-list pv-tone-b-list gap-2'
            elif layout == 'recommend':
                classes = 'pv-recommend-shelves'
            else:
                classes = 'pv-gallery-scroll'
            with ui.element('div').classes(classes) as scroll:
                grid = CardGrid(lambda _: None)
            slot = next(e for e in client.elements.values() if e.html_id == grid.props['progress_slot'])
            assert slot.parent_slot.parent in (panel, scroll)
            outside = slot.parent_slot.parent is panel
            slot_classes = ' '.join(slot.classes)
            if layout != 'recommend':
                assert outside, (layout, slot_classes)
                assert 'pv-image-progress-footer' in slot.classes
                assert panel.default_slot.children.index(scroll) + 1 == panel.default_slot.children.index(slot)
    finally:
        client.delete()

    cols = 2 if width < 720 else 4
    page.evaluate("""([layout, classes, outside, slotClasses, width, cols]) => {
        window.path_prefix = '';
        window.props = Vue.reactive({
            layout: layout === 'ranking' ? undefined : layout,
            cards: Array.from({length: 64}, (_, i) => ({
                work_id: String(i), key: 'k' + i, kind: 'trend', artwork_id: String(i),
                menu: [], menu_id: 'm' + i, count: null,
                saved_thumb: layout.startsWith('library'), rank: '#' + i,
                title: '作品 ' + i, author: '合成', src: '/media/ok' + i,
            })),
            grid_active: true, render_epoch: 1, retry_epoch: 0, progress_slot: 'progress-slot',
        });
        const app = Vue.createApp({render: () => {
            const slot = Vue.h('div', {id:'progress-slot', class:slotClasses});
            const grid = Vue.h(CardGrid, {...props, class:'pv-grid',
                style:'grid-template-columns:repeat(' + cols + ',1fr)'});
            const scroll = Vue.h('div', {id:'scroll', class:classes,
                style:'flex:1 1 0; min-height:0; width:100%; overflow-y:auto; overflow-anchor:none'},
                outside ? [grid] : [grid, slot]);
            return Vue.h('div', {class:'column no-wrap', style:`width:${width}px;height:520px;display:flex;flex-direction:column`},
                outside ? [scroll, slot] : [scroll]);
        }});
        app.use(Quasar);
        app.mount('#app');
        document.querySelector('#scroll').scrollTop = 1000;
    }""", [layout, classes, outside, slot_classes, width, cols])
    scroll = page.locator('#scroll')
    assert scroll.evaluate('el => el.scrollTop') == 1000
    expect(scroll).to_have_css('overflow-anchor', 'none')
    cards = page.locator('.pv-card')
    slot_el = page.locator('#progress-slot')

    # Pick two cards that are visibly in the upper portion of the scrolled viewport.
    picked = page.evaluate("""() => {
        const s = document.querySelector('#scroll').getBoundingClientRect();
        const nodes = [...document.querySelectorAll('.pv-card')];
        const visible = nodes.map((el, idx) => ({idx, r: el.getBoundingClientRect()}))
            .filter(item => item.r.top >= s.top - 1 && item.r.top < s.bottom - 140);
        return visible.slice(0, 2).map(item => item.idx);
    }""")
    assert len(picked) == 2, f'{layout}@{width}: could not pick 2 visible cards at scrollTop=1000'
    target_idx, slow_idx = picked
    expect(cards.nth(target_idx).locator('img')).to_have_js_property('naturalWidth', 160)
    expect(cards.nth(slow_idx).locator('img')).to_have_js_property('naturalWidth', 160)

    banner = page.locator('.pv-image-progress')
    failure = page.locator('.pv-image-progress-failed')
    progress = page.get_by_role('progressbar')
    retry_btn = page.get_by_test_id('thumbnail-retry')
    samples = {}

    def measure(stage, check_text_and_retry=False):
        samples[stage] = page.evaluate("""([idx, checkText, isOutside]) => {
            const s = document.querySelector('#scroll').getBoundingClientRect();
            const slot = document.querySelector('#progress-slot');
            const sr = slot.getBoundingClientRect();
            const scs = getComputedStyle(slot);
            const cards = [...document.querySelectorAll('.pv-card')].map(c => c.getBoundingClientRect());
            const bEl = document.querySelector('.pv-image-progress');
            const b = bEl ? bEl.getBoundingClientRect() : null;
            const overlap = b ? cards.filter(c => Math.max(c.top, s.top, b.top) <
                Math.min(c.bottom, s.bottom, b.bottom) && Math.max(c.left, s.left, b.left) <
                Math.min(c.right, s.right, b.right)).length : 0;
            let textClipped = false;
            let retryHit = null;
            let retryInside = null;
            if (checkText && bEl) {
                const fEl = bEl.querySelector('.pv-image-progress-failed');
                const fr = fEl ? fEl.getBoundingClientRect() : null;
                textClipped = !fEl || fEl.scrollWidth > fEl.clientWidth + 1 ||
                    fr.left < b.left - 0.5 || fr.right > b.right + 0.5 ||
                    fr.bottom > b.bottom + 0.5 || b.right > s.right + 1;
                const rEl = bEl.querySelector('[data-testid=thumbnail-retry]');
                if (rEl && isOutside) {
                    const rr = rEl.getBoundingClientRect();
                    retryInside = rr.left >= b.left - 0.5 && rr.right <= b.right + 0.5 &&
                        rr.top >= b.top - 0.5 && rr.bottom <= b.bottom + 0.5 &&
                        rr.bottom <= window.innerHeight + 0.5;
                    const hit = document.elementFromPoint((rr.left + rr.right) / 2, (rr.top + rr.bottom) / 2);
                    retryHit = !!hit && (hit === rEl || rEl.contains(hit));
                }
            }
            return {
                y: cards[idx].top,
                visible: cards[idx].top >= s.top - 0.5 && cards[idx].top < s.bottom - 0.5,
                overlap,
                position: scs.position,
                slotHeight: sr.height,
                belowScroll: b && isOutside ? b.top >= s.bottom - 0.5 : true,
                textClipped,
                retryInside,
                retryHit,
            };
        }""", [target_idx, check_text_and_retry, outside])

    # 1. Idle: zero permanent reserved gap.
    measure('initial')
    assert samples['initial']['slotHeight'] == 0, (layout, width, samples['initial'])
    assert samples['initial']['position'] == 'static', (layout, width, samples['initial'])

    # 2. Failed only.
    page.evaluate("idx => { props.cards[idx].src = '/media/fail'; }", target_idx)
    _resolve(page, pending, 'fail', 503)
    expect(failure).to_contain_text('1 件失敗')
    expect(progress).to_be_hidden()
    measure('failed', check_text_and_retry=True)

    # 3. Mixed: loading + failed.
    page.evaluate("idx => { props.cards[idx].src = '/media/slow'; }", slow_idx)
    expect(progress).to_be_visible()
    expect(failure).to_be_visible()
    measure('mixed', check_text_and_retry=True)

    # 4. Settled: loading finished, failure remains.
    _resolve(page, pending, 'slow')
    expect(progress).to_be_hidden()
    expect(failure).to_be_visible()
    measure('settled', check_text_and_retry=True)

    # 5. Click retry button (for inline recommend slot, verify after scrolling to it too).
    assert retry_btn.count() == 1, f'{layout}@{width}: missing [data-testid=thumbnail-retry]'
    if not outside:
        saved_scroll = scroll.evaluate('el => el.scrollTop')
        retry_btn.scroll_into_view_if_needed()
        expect(retry_btn).to_be_visible()
        retry_box = retry_btn.bounding_box()
        assert retry_box is not None
        retry_btn.click()
        scroll.evaluate('(el, top) => { el.scrollTop = top; }', saved_scroll)
    else:
        retry_btn.click()
    expect(failure).to_be_hidden()
    measure('retrying')
    _resolve(page, pending, 'fail')
    expect(cards.nth(target_idx).locator('img')).to_have_js_property('naturalWidth', 160)
    expect(banner).to_be_hidden()
    measure('retried')

    ys = [m['y'] for m in samples.values()]
    assert max(ys) - min(ys) <= 2, (layout, width, samples)
    assert all(m['visible'] and m['overlap'] == 0 and m['position'] == 'static' for m in samples.values()), (layout, width, samples)
    assert all(m['belowScroll'] for m in samples.values()), (layout, width, samples)
    for st in ('failed', 'mixed', 'settled'):
        assert not samples[st]['textClipped'], (layout, width, st, samples[st])
        if outside:
            assert samples[st]['retryInside'] and samples[st]['retryHit'], (layout, width, st, samples[st])
    assert samples['retried']['slotHeight'] == 0, (layout, width, samples['retried'])
    page.evaluate('props.cards = []')
    expect(slot_el).to_be_hidden()


def test_o1_no_permanent_gap_and_a17_non_regression(tmp_path):
    import os
    import socket
    import subprocess
    import sys
    import time
    from pathlib import Path

    playwright = pytest.importorskip('playwright.sync_api')
    src_root = Path(__file__).resolve().parents[1]
    script = tmp_path / 'serve_ranking.py'
    script.write_text("""
import sys
from types import SimpleNamespace
from nicegui import ui
from pixivvault_nicegui.models import Artwork
from pixivvault_nicegui.ui.ranking_view import RankingView
from pixivvault_nicegui.ui.theme import CSS

@ui.page('/ranking')
def ranking_page():
    ui.add_css(CSS)
    ui.dark_mode(True)
    artworks = tuple(Artwork(str(1000 + i), f'合成作品{i}', f'合成作者{i}') for i in range(40))
    class Images:
        def url(self, *_): return None
        def can_open(self, *_): return False
    services = SimpleNamespace(artworks=artworks, images=Images(), closing=False,
                               local_tag_view=None, _request_retry=None)
    with ui.column().classes('pv-shell'):
        with ui.element('div').classes('pv-shell-chrome'):
            with ui.element('div').classes('pv-header'):
                with ui.column().classes('pv-header-main'):
                    ui.label('PixivVault').classes('pv-title').props('role=heading aria-level=1')
                    ui.label('この起動で認証を確認済みです。').classes('pv-auth').props('role=status data-testid=auth-status')
                    with ui.row().classes('pv-conn-row items-center'):
                        ui.button('保存した解錠情報を削除').props('flat dense no-caps')
                        ui.switch('API切り替え', value=True).props('dense')
                        ui.button('取得停止の確認・回復').props('flat dense no-caps')
                with ui.element('div').classes('pv-header-actions'):
                    for ic in ('history', 'visibility', 'folder', 'light_mode', 'public', 'settings', 'autorenew'):
                        ui.button(icon=ic, color=None).classes('pv-hbtn').props('flat round')
            with ui.element('div').classes('pv-nav-region'):
                with ui.element('nav').classes('pv-nav'):
                    for lbl in ('ダウンロード', 'キュー', '失敗リスト', '重複整理', '学習', 'ランキング',
                                'カスタムランキング', 'ライブラリ', 'マイブックマーク', 'おすすめ'):
                        ui.button(lbl, icon='download', color=None).classes('pv-tab pv-hit28').props('flat no-caps')
        with ui.column().classes('pv-content w-full'):
            view = RankingView(services)
            view.gallery.replace_artworks(artworks)

ui.run(host='127.0.0.1', port=int(sys.argv[1]), show=False, reload=False, favicon='data:,')
""", encoding='utf-8')
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    env = os.environ | {
        'TEMP': str(tmp_path), 'TMP': str(tmp_path),
        'APPDATA': str(tmp_path / 'roaming'), 'LOCALAPPDATA': str(tmp_path / 'local'),
        'NICEGUI_STORAGE_PATH': str(tmp_path / 'nicegui'),
        'PYTHONDONTWRITEBYTECODE': '1',
        'PYTHONPATH': str(src_root / 'src'),
    }
    env.pop('PYTEST_CURRENT_TEST', None)
    log_path = tmp_path / 'server.log'
    with log_path.open('w', encoding='utf-8') as log:
        proc = subprocess.Popen([sys.executable, '-B', str(script), str(port)],
                                env=env, cwd=tmp_path, stdout=log, stderr=subprocess.STDOUT)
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
                pytest.fail('local ranking fixture did not start')
            with playwright.sync_playwright() as runner, runner.chromium.launch(
                headless=True, env=env,
                args=['--disable-gpu', '--disable-background-networking', '--no-proxy-server',
                      '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'],
            ) as browser:
                origin = f'http://127.0.0.1:{port}'
                ctx = browser.new_context(viewport={'width': 1280, 'height': 800},
                                          reduced_motion='reduce', service_workers='block')
                ctx.route('**/*', lambda r: r.continue_() if r.request.url.startswith(origin + '/') else r.abort())
                ctx.route_web_socket('**/*', lambda r: r.connect_to_server() if r.url.startswith('ws' + origin[4:] + '/') else r.close())
                try:
                    page = ctx.new_page()
                    page.set_default_timeout(10000)
                    page.goto(f'{origin}/ranking')
                    page.wait_for_selector('[data-testid=ranking-view] .pv-card')
                    page.wait_for_timeout(150)
                    from tools import uiux_image_area as img_area
                    ia = img_area.measure_image_area(page, img_area.target_for('ranking'))
                    ratio = ia['visible_rect'][3] / 800.0
                    slot_h = page.evaluate("""() => {
                        const s = document.querySelector('.pv-image-progress-anchor');
                        return s ? s.getBoundingClientRect().height : 0;
                    }""")
                    assert slot_h == 0, f'permanent reserved gap on ranking: {slot_h}px'
                    assert ratio >= 0.55, f'ranking 1280x800 visible height ratio {ratio:.3f} < 0.55'
                finally:
                    ctx.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


def test_single_page_corrects_original_suffix_and_reuses_verified_bytes(tmp_path):
    writer = open_writer(tmp_path, settings={'use_work_folder': '1'})
    writer.client.get_artwork_original_pages = lambda _: ['https://i.pximg.net/123_p0.jpg',
                                                         'https://i.pximg.net/123_p1.jpg']
    try:
        saved = writer.save_viewer_page('123', 1, 2, '456', record)
        proof = json.loads((writer.root / saved.relative_receipt).read_bytes())
        assert proof['original_name'] == '123_p1.png'
        assert proof['file']['name'] == 'page-2.png'
        assert proof['file']['sha256'] == hashlib.sha256(png()).hexdigest()
        with ZipFile(tmp_path / 'tester(456).zip') as archive:
            assert archive.read('synthetic title(123)/123_p1.png') == png()
        assert writer.save_viewer_page('123', 1, 2, '456', record).reused
        assert writer.client.count == 1
    finally:
        writer.close()


def test_single_page_rejects_invalid_image_before_publication(tmp_path):
    writer = open_writer(tmp_path)
    writer.client.get_artwork_original_pages = lambda _: ['https://i.pximg.net/123_p0.jpg',
                                                         'https://i.pximg.net/123_p1.jpg']
    writer.client.payload = png()[:24]
    try:
        with pytest.raises(ManagedDownloadError):
            writer.save_viewer_page('123', 1, 2, '456', record)
        assert writer.client.count == 1
        assert not (tmp_path / 'tester(456).zip').exists()
        assert not (writer.root / 'viewer-pages/work-123-page-2').exists()
    finally:
        writer.close()
