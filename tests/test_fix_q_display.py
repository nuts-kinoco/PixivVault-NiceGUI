"""Regression checks for download controls and the two affected layouts."""
import pytest

from pixivvault_nicegui.ui.theme import CSS
from test_w_dl_screen_20261118 import make, finish


@pytest.mark.asyncio
async def test_sort_choice_and_direction_buttons(tmp_path):
    rows = [dict(user_id='1', name='b', follow_order=1, is_favorite=False, last_downloaded='2026-01'),
            dict(user_id='2', name='a', follow_order=0, is_favorite=True, last_downloaded='2026-02')]
    services, client, view = make(tmp_path, rows)
    services.counts = {'1': 0, '2': 8}
    try:
        await view.reload()
        for key, ascending in [('follow_order', ['2', '1']), ('name', ['2', '1']),
                               ('work_count', ['1', '2']), ('last_downloaded', ['1', '2']),
                               ('favorite', ['2', '1'])]:
            view.set_sort_dir(False)
            view.set_sort(key)
            assert list(view._rows) == (ascending[::-1] if key == 'work_count' else ascending)
            assert view.desc_button.props['data-on'] == ('true' if key == 'work_count' else 'false')
            view.set_sort_dir(False)
            assert list(view._rows) == ascending
            view.set_sort_dir(True)
            assert list(view._rows) == ascending[::-1]
        view.set_sort('work_count')
        view.set_sort('favorite')
        assert list(view._rows) == ['2', '1']
        assert view.asc_button.props['data-on'] == 'true'
    finally:
        finish(services, client)


@pytest.mark.asyncio
async def test_target_type_updates_band(tmp_path):
    services, client, view = make(tmp_path)
    try:
        for label in ('イラスト・漫画', '小説', '両方'):
            view.cycle_type()
            assert f'差分DL · {label} ·' in view.band_summary.text
            assert view.band_summary.props['title'] == view.band_summary.text
    finally:
        finish(services, client)


@pytest.mark.parametrize('layout', ['queue', 'trend'])
def test_queue_and_trend_real_styles_in_headless_browser(layout):
    sync_playwright = pytest.importorskip('playwright.sync_api').sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={'width': 1600, 'height': 900})
            page.set_content('''<style>.row{display:flex}.column{display:flex;flex-direction:column}
                .w-full{width:100%}.items-center{align-items:center}.no-wrap{flex-wrap:nowrap}
                .truncate{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}''' + CSS + '''</style>
                <div class="pv-queue-view" style="width:1400px"><div class="pv-job-description">
                <div class="row pv-job-head w-full"><span class="pv-job-title">ブックマーク互換配置</span>
                <span class="pv-job-state">完了</span><span class="pv-job-progress-count">0/1</span>
                <span class="pv-job-id-seat">913225cc6c06576868d5385c46264abcd123456789012345678901234567890</span>
                <span class="pv-job-actions">操作</span></div></div></div>
                <div class="pv-trend-layout" data-mode="rail" style="display:block;width:440px"><div class="pv-trend-rows w-full"><div class="row pv-trend-item w-full no-wrap"><span class="pv-trend-tag pv-trend-name truncate" title="短い">短い</span><span class="pv-trend-cap"></span><span class="pv-trend-bar"></span><span class="pv-trend-count">いいね1・表示2</span></div>
                <div class="row pv-trend-item w-full no-wrap"><span class="pv-trend-tag pv-trend-name truncate" title="ピューキーゴッデスショットトリック">ピューキーゴッデスショットトリック</span><span class="pv-trend-cap"></span><span class="pv-trend-bar"></span><span class="pv-trend-count">いいね1・表示2</span></div></div></div>''')
            if layout == 'queue':
                target = page.locator('.pv-job-id-seat')
                assert target.evaluate('(e) => e.clientWidth >= e.scrollWidth')
                page.locator('.pv-queue-view').evaluate('(e) => e.style.width = "430px"')
                assert target.evaluate('(e) => e.clientWidth < e.scrollWidth')
                assert page.locator('.pv-job-actions').bounding_box()['x'] + page.locator('.pv-job-actions').bounding_box()['width'] <= 438
            else:
                bars = page.locator('.pv-trend-bar')
                assert abs(bars.nth(0).bounding_box()['x'] - bars.nth(1).bounding_box()['x']) < 1
                assert page.locator('.pv-trend-tag').nth(1).evaluate('(e) => e.clientWidth >= e.scrollWidth')
                heights = [page.locator('.pv-trend-item').nth(i).bounding_box()['height'] for i in (0, 1)]
                assert heights == [17, 17]
                page.locator('.pv-trend-layout').evaluate('(e) => e.dataset.mode = "band"')
                assert abs(bars.nth(0).bounding_box()['width'] - bars.nth(1).bounding_box()['width']) < 1
                assert page.locator('.pv-trend-tag').nth(1).get_attribute('title') == 'ピューキーゴッデスショットトリック'
        finally:
            browser.close()
