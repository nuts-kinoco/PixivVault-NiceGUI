"""Exercise the management tabs through the isolated audit application."""
from dataclasses import replace
from io import BytesIO
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sys
from unittest.mock import patch

import pytest
from PIL import Image, ImageChops

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import p5_design_evidence as p5, uiux_audit as audit, uiux_fixture


@pytest.fixture(scope='module')
def application(tmp_path_factory, request):
    if audit.QUIET.is_file():
        pytest.skip('D6 quiet window')
    playwright = pytest.importorskip('playwright.sync_api')
    profile_scope = getattr(request, 'param', 'read')
    work = tmp_path_factory.mktemp(f'management-browser-{profile_scope}')
    original = work / 'original'
    original.mkdir()
    profile = work / 'port'
    p5.seed_profile(profile, original, 'long', tone_mode=True)
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    with p5.running_app('port', sys.executable, profile, port, secrets.token_urlsafe(24),
                        tone_mode=True, personal_fixture=True, server_script=Path(__file__).resolve(),
                        extra_env={'PV_UIUX_STATE': 'long', 'PV_LAYOUT_FIXTURE': profile_scope}):
        with playwright.sync_playwright() as runner, runner.chromium.launch(
            headless=True,
            env=os.environ | {'LOCALAPPDATA': str(work / 'local'), 'APPDATA': str(work / 'roaming')},
            args=['--disable-gpu', '--disable-background-networking', '--no-proxy-server',
                  '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'],
        ) as browser:
            yield browser, f'http://127.0.0.1:{port}'


@pytest.fixture(params=('light', 'dark'))
def browser_page(application, request):
    from playwright.sync_api import expect

    browser, origin = application
    context = browser.new_context(viewport={'width': 1024, 'height': 768},
                                  reduced_motion='reduce', service_workers='block')
    context.route('**/*', lambda route: route.continue_()
                  if route.request.url.startswith(origin + '/') else route.abort())
    context.route_web_socket('**/*', lambda route: route.connect_to_server()
                             if route.url.startswith('ws' + origin[4:] + '/') else route.close())
    try:
        page = context.new_page()
        page.set_default_timeout(6500)
        cell = audit.Cell('download', 'long', request.param, 1024, 768, 100, None)
        audit.load_page(page, origin, cell)
        yield page, expect, request.param
    finally:
        context.close()


@pytest.mark.parametrize('trigger', ('duplicate-move', 'duplicate-group-move'))
def test_quarantine_cancel_restores_keyboard_focus(browser_page, trigger):
    page, expect, _ = browser_page
    page.get_by_test_id('tab-dedup').click()
    page.get_by_test_id('duplicate-scan').click()
    expect(page.get_by_test_id('duplicate-status')).to_have_text(re.compile('枚を確認'))
    page.get_by_test_id('duplicate-mode-near').click()
    candidate = page.locator('[data-testid^=duplicate-select-]').first
    candidate.click()
    expect(candidate).to_have_attribute('aria-checked', 'true')
    opener = page.get_by_test_id(trigger).first
    expect(opener).to_be_enabled()
    opener.press('Enter')
    cancel = page.get_by_test_id('duplicate-confirm-cancel')
    expect(cancel).to_be_focused()
    if trigger == 'duplicate-group-move':
        page.keyboard.press('Escape')
    else:
        page.keyboard.press('Enter')
    expect(cancel).to_be_hidden()
    expect(opener).to_be_focused()


def test_nested_restore_cancel_returns_to_its_own_trigger(browser_page):
    page, expect, _ = browser_page
    page.get_by_test_id('tab-dedup').click()
    page.get_by_test_id('duplicate-trash').press('Enter')
    page.get_by_test_id('duplicate-trash-details').get_by_role('button').first.click()
    opener = page.get_by_test_id('duplicate-restore-choice').nth(1)
    expect(opener).to_be_visible()
    expect(opener).to_be_enabled()
    opener.press('Enter')
    cancel = page.get_by_test_id('duplicate-restore-cancel')
    expect(cancel).to_be_focused()
    page.keyboard.press('Enter')
    expect(cancel).to_be_hidden()
    expect(opener).to_be_focused()
    expect(page.get_by_test_id('duplicate-trash-close')).to_be_visible()


def test_dialog_focus_ring_tab_cycle_and_escape(browser_page, tmp_path):
    page, expect, theme = browser_page
    page.get_by_test_id('job-delete').first.press('Enter')
    confirm = page.get_by_test_id('job-delete-confirm')
    cancel = page.get_by_role('button', name='キャンセル', exact=True)
    expect(cancel).to_be_focused()
    page.keyboard.press('Shift+Tab')
    expect(confirm).to_be_focused()
    page.locator('.q-dialog__inner').evaluate('''async el => {
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        await Promise.all(el.getAnimations({subtree: true}).map(animation => animation.finished));
    }''')
    shadow = confirm.evaluate('e => getComputedStyle(e).boxShadow')
    assert shadow != 'none', 'Quasar button has no visible focus shadow'
    bounds = confirm.bounding_box()
    assert bounds is not None
    x, y = round(bounds['x'] + bounds['width'] / 2), round(bounds['y'])
    with Image.open(BytesIO(page.screenshot(animations='disabled'))) as screenshot:
        assert audit.contrast(screenshot.getpixel((x, y - 3))[:3], screenshot.getpixel((x, y - 1))[:3]) >= 3
    if os.environ.get('PV_FIX3_CAPTURE') == '1':
        page.screenshot(path=tmp_path / f'queue-dialog-{theme}.png', animations='disabled')
    page.keyboard.press('Tab')
    expect(cancel).to_be_focused()
    page.keyboard.press('Escape')
    expect(cancel).to_be_hidden()
    expect(page.get_by_test_id('job-delete').first).to_be_focused()


@pytest.mark.parametrize('application', ['delete'], indirect=True, scope='function')
def test_queue_delete_moves_focus_after_row_is_removed(browser_page):
    page, expect, _ = browser_page
    # Each theme starts with both rows. A surviving neighbor takes priority.
    buttons = page.get_by_test_id('job-delete')
    expect(buttons).to_have_count(2)
    first, second = (buttons.nth(i).get_attribute('data-job-id') for i in range(2))
    assert first and second and first != second

    def delete(job):
        button = page.locator(f'[data-testid=job-delete][data-job-id={json.dumps(job)}]')
        button.press('Enter')
        confirm = page.get_by_test_id('job-delete-confirm')
        expect(confirm).to_be_visible()
        page.keyboard.press('Tab')
        expect(confirm).to_be_focused()
        page.keyboard.press('Enter')
        expect(button).to_have_count(0)

    delete(first)
    expect(buttons).to_have_count(1)
    expect(buttons).to_have_attribute('data-job-id', second)
    expect(buttons).to_be_focused()
    delete(second)
    expect(buttons).to_have_count(0)
    expect(page.get_by_test_id('queue-select-mode')).to_be_focused()


def test_failed_record_dialog_escape_restores_focus(browser_page):
    page, expect, _ = browser_page
    page.set_viewport_size({'width': 1920, 'height': 1080})
    page.get_by_test_id('tab-failed').click()
    opener = page.get_by_test_id('failed-row-delete').first
    expect(opener).to_be_enabled()
    opener.press('Enter')
    cancel = page.get_by_test_id('failed-remove-cancel')
    expect(cancel).to_be_focused()
    page.keyboard.press('Escape')
    expect(cancel).to_be_hidden()
    expect(opener).to_be_focused()


def test_long_author_keyboard_tooltip_is_painted_inside_viewport(browser_page, tmp_path):
    page, expect, theme = browser_page
    page.get_by_test_id('tab-download').click()
    label = page.locator('.pv-ud-c-name').filter(has_text=p5.LONG[:20]).first
    row = label.locator('..')
    name = label.get_attribute('title')
    assert name and label.evaluate('e => e.scrollWidth > e.clientWidth')
    page.mouse.move(0, 0)
    row.get_by_test_id('unified-row-star').focus()
    page.keyboard.press('Shift+Tab')
    expect(row).to_be_focused()
    tooltip = page.get_by_role('tooltip').filter(has_text=name)
    expect(tooltip).to_be_visible()
    expect(tooltip).to_have_css('opacity', '1')
    box = tooltip.bounding_box()
    assert box and box['x'] >= 0 and box['y'] >= 0
    assert box['x'] + box['width'] <= 1024 and box['y'] + box['height'] <= 768
    shown = page.screenshot(animations='disabled')
    if os.environ.get('PV_FIX3_CAPTURE') == '1':
        (tmp_path / f'full-author-name-{theme}.png').write_bytes(shown)
    page.keyboard.press('Escape')
    expect(tooltip).to_be_hidden()
    expect(row).to_be_focused()
    bounds = (int(box['x']), int(box['y']), int(box['x'] + box['width']), int(box['y'] + box['height']))
    before = Image.open(BytesIO(shown)).convert('RGB').crop(bounds)
    after = Image.open(BytesIO(page.screenshot(animations='disabled'))).convert('RGB').crop(bounds)
    assert ImageChops.difference(before, after).getbbox(), 'tooltip did not paint into the screenshot'


def test_download_controls_fit_at_effective_200_percent_width(browser_page):
    page, expect, _ = browser_page
    page.set_viewport_size({'width': 640, 'height': 400})
    page.get_by_test_id('nav-toggle').click()
    page.get_by_test_id('tab-download').click()
    author = page.locator('.pv-ud-c-name').filter(has_text=p5.LONG[:20]).first
    author.wait_for(state='visible')
    left = page.get_by_test_id('unified-left')
    assert left.evaluate('el => el.scrollWidth <= el.clientWidth'), 'author tools overflow their panel'
    # The owner-approved execution panel is initially collapsed at every width.
    toggle = page.get_by_test_id('unified-panel-toggle')
    panel = page.get_by_test_id('unified-right')
    expect(toggle).to_have_attribute('aria-expanded', 'false')
    expect(panel).to_be_hidden()
    toggle.press('Enter')
    expect(toggle).to_have_attribute('aria-expanded', 'true')
    expect(page.get_by_test_id('unified-panel-close')).to_be_focused()
    expect(panel).to_be_visible()
    assert panel.evaluate('el => el.scrollWidth <= el.clientWidth'), 'execution tools overflow their panel'
    page.get_by_test_id('unified-run').scroll_into_view_if_needed()
    expect(page.get_by_test_id('unified-run')).to_be_in_viewport()
    page.keyboard.press('Escape')
    expect(toggle).to_be_focused()
    expect(panel).to_be_hidden()


def test_queue_delete_hit_area_at_effective_200_percent_width(browser_page):
    page, _, _ = browser_page
    page.set_viewport_size({'width': 640, 'height': 400})
    action = page.get_by_test_id('job-delete').first
    action.evaluate("el => el.scrollIntoView({block: 'center', inline: 'nearest'})")
    assert action.evaluate('''el => {
        const {x, y, width, height} = el.getBoundingClientRect();
        const cx = x + width/2, cy = y + height/2;
        return [[-13,0], [13,0], [0,-13], [0,13]].every(([dx, dy]) =>
            el.contains(document.elementFromPoint(cx + dx, cy + dy)));
    }''')


def test_detail_inputs_have_names_and_follow_search_fits(browser_page):
    page, expect, _ = browser_page
    page.get_by_test_id('tab-download').click()
    page.get_by_test_id('unified-details-open').press('Enter')
    dialog = page.get_by_test_id('unified-details-dialog')
    expect(dialog).to_be_visible()
    names = ('作品名・作者・IDで検索', '単一作品ID（数字）', '作者ID（作品IDではありません）',
             'フォロー作者名・作者IDで絞り込み')
    for name in names:
        control = dialog.get_by_role('textbox', name=name, exact=True)
        expect(control).to_have_attribute('aria-label', name)
    follow = dialog.get_by_role('textbox', name=names[-1], exact=True)
    assert follow.evaluate('''input => {
        const css = getComputedStyle(input);
        const canvas = document.createElement('canvas').getContext('2d');
        canvas.font = css.font;
        return canvas.measureText(input.placeholder).width <= input.clientWidth;
    }''')


def test_dedup_candidate_corner_hit_toggles_one_checkbox(browser_page):
    page, expect, _ = browser_page
    page.get_by_test_id('tab-dedup').click()
    page.get_by_test_id('duplicate-scan').click()
    expect(page.get_by_test_id('duplicate-status')).to_have_text(re.compile('枚を確認'))
    page.get_by_test_id('duplicate-mode-near').click()
    candidates = page.locator('[data-testid^=duplicate-select-]')
    candidate = candidates.first
    candidate.scroll_into_view_if_needed()
    candidate.evaluate("el => el.scrollIntoView({behavior: 'instant', block: 'center', inline: 'nearest'})")
    bounds = candidate.bounding_box()
    assert bounds is not None and bounds['height'] < 28
    x, y = bounds['x'] + bounds['width'] / 2, bounds['y'] + bounds['height'] / 2
    for dx, dy in ((13, 0), (-13, 0), (0, 13), (0, -13)):
        assert candidate.evaluate('(el, point) => el.contains(document.elementFromPoint(...point))', (x + dx, y + dy))
    page.mouse.click(x, y + 13)
    expect(candidate).to_have_attribute('aria-checked', 'true')
    expect(candidates.and_(page.locator('[aria-checked=true]'))).to_have_count(1)


def test_failed_selected_chip_contrast_without_body_dark_class(browser_page):
    page, _, theme = browser_page
    page.get_by_test_id('tab-failed').click()
    selected = page.get_by_test_id('failed-category-all')
    if theme == 'dark':
        page.evaluate("document.body.classList.remove('body--dark')")
    foreground, background = selected.evaluate(r'''e => {
        const style = getComputedStyle(e);
        return [style.color, style.backgroundColor].map(color => color.match(/\d+/g).slice(0, 3).map(Number));
    }''')
    assert audit.contrast(foreground, background) >= 4.5


@pytest.mark.parametrize('application', ['compare-layout'], indirect=True, scope='module')
@pytest.mark.parametrize('viewport', ((1280, 800), (1920, 1080)))
def test_near_duplicate_five_medium_images_are_visible_in_one_row(browser_page, viewport):
    page, expect, _ = browser_page
    page.set_viewport_size(dict(zip(('width', 'height'), viewport)))
    page.get_by_test_id('tab-dedup').click()
    page.get_by_test_id('duplicate-scan').click()
    expect(page.get_by_test_id('duplicate-status')).to_have_text(re.compile('枚を確認'))
    mode = page.get_by_test_id('duplicate-mode-near')
    mode.click()
    expect(mode).to_have_attribute('aria-pressed', 'true')
    panel = page.get_by_test_id('duplicate-near-panel')
    expect(panel).to_be_visible()
    group = panel.get_by_test_id('duplicate-near-group').first
    thumbnails = group.get_by_test_id('duplicate-thumbnail')
    expect(thumbnails).to_have_count(5)
    assert group.evaluate('''node => {
        for (let e = node; e; e = e.parentElement) {
            if (e.scrollWidth > e.clientWidth + 1) return false;
        }
        return true;
    }''')
    assert '+5枚' in group.inner_text()
    boxes = thumbnails.evaluate_all('nodes => nodes.map(node => node.getBoundingClientRect().toJSON())')
    assert len(boxes) == 5
    assert all(box and 143 <= box['width'] <= 145 for box in boxes), boxes
    assert max(box['y'] for box in boxes) - min(box['y'] for box in boxes) <= 1, boxes
    assert all(left['x'] + left['width'] <= right['x'] + 1
               for left, right in zip(boxes, boxes[1:])), boxes
    viewport_box = group.locator('xpath=..').bounding_box()
    assert all(box['y'] + box['height'] <= min(viewport[1], viewport_box['y'] + viewport_box['height']) + 1
               and box['x'] + box['width'] <= viewport[0] + 1 for box in boxes), boxes


@pytest.mark.parametrize('application', ['compare-layout'], indirect=True, scope='module')
@pytest.mark.parametrize('viewport', ((1280, 800), (1920, 1080)))
@pytest.mark.parametrize(('job_id', 'message'), (
    ('layout-stopped', '停止しました。保存結果を確認してください。'),
    ('layout-interrupted', '途中データ・保存未完了'),
    ('layout-export', '保存済み · ライブラリで確認できます'),
    ('layout-ugoira', '代替形式で保存しました。'),
    ('layout-error', '処理に失敗しました。状態を確認してから再試行してください。'),
))
def test_queue_result_text_fits_in_its_job_row(browser_page, viewport, job_id, message):
    page, expect, _ = browser_page
    page.set_viewport_size(dict(zip(('width', 'height'), viewport)))
    row = page.locator(f'[data-testid=job-row][data-job-id={job_id}]')
    result = row.get_by_test_id('job-save-result')
    expect(result).to_be_visible()
    expect(result).to_contain_text(message)
    assert result.evaluate("""el => {
        const range = document.createRange();
        range.selectNodeContents(el);
        const row = el.closest('[data-testid=job-row]').getBoundingClientRect();
        const progress = el.parentElement.querySelector('.pv-job-progress').getBoundingClientRect();
        const lines = [...range.getClientRects()];
        return lines.length > 0 && lines.every(line =>
            line.top >= row.top && line.bottom <= row.bottom &&
            line.left >= row.left && line.right <= row.right && line.bottom <= progress.top + 1
        );
    }""")
    compact = page.locator('[data-testid=job-row][data-job-id=layout-plain]')
    expect(compact.get_by_test_id('job-save-result')).to_be_hidden()
    assert compact.bounding_box()['height'] == pytest.approx(36, abs=1)


if __name__ == '__main__':
    from pixivvault_nicegui.job_service import JobService
    from pixivvault_nicegui.ui.duplicate_view import DuplicateView

    open_trash = DuplicateView.open_trash
    snapshot_rows = uiux_fixture.AuditFixture.queue_rows
    control_job = JobService.control
    deleted_jobs = set()

    def queue_rows(fixture):
        return tuple(row for row in snapshot_rows(fixture) if row['jobId'] not in deleted_jobs)

    def delete_fixture_job(service, job_id, action, *args, **kwargs):
        if action == 'delete' and any(job.job_id == job_id for job in service.snapshot()):
            deleted_jobs.add(job_id)
            return True
        return control_job(service, job_id, action, *args, **kwargs)

    async def with_restore_candidates(view):
        records = [('synthetic-one', 'moved', 1, 1), ('synthetic-two', 'moved', 2, 1)]
        snapshot = replace(view.source.quarantine_snapshot(), state='ready')
        with (patch.object(type(view.source), 'quarantine_snapshot', return_value=snapshot),
              patch.object(type(view.source), 'recoverable_moves', return_value=records, create=True)):
            await open_trash(view)

    serve_port = p5.serve_port

    def with_layout_fixtures(port, nonce):
        from base64 import b64encode
        from pixivvault_nicegui.duplicate_inspection import DuplicateGroup, DuplicatePage, DuplicateScan
        from pixivvault_nicegui.job_service import JobSnapshot

        bitmap = BytesIO()
        Image.new('RGB', (360, 360), '#785ca2').save(bitmap, format='JPEG')
        b64 = b64encode(bitmap.getvalue()).decode()
        images = tuple(DuplicatePage(str(20100 + index), 0, '2001', 'Matrix Aster', '', '', '',
                                     360, 360, 1680, b64, filename=f'Matrix Aster {index:02}({20100 + index}).png')
                       for index in range(1, 11))
        # A connected ten-image group can report all 45 pairwise distances.
        edges = tuple((left, right, (left + right) % 5)
                      for left in range(10) for right in range(left + 1, 10))
        group = DuplicateGroup('layout-group', '2001', 'Matrix Aster', images, edges)
        scan = DuplicateScan('layout-scan', '', (group,), 10, (), ())

        def configure(services):
            services.duplicate_inspection.scan = lambda: scan
            snapshots = (
                JobSnapshot('layout-stopped', 'pixiv-illust', '38011', 'Stopped', state='stopped', total=1),
                JobSnapshot('layout-interrupted', 'pixiv-illust', '38012', 'Interrupted',
                            state='stopped', done=1, total=3, error_code='interrupted'),
                JobSnapshot('layout-export', 'novel-export', '38013', 'Exported', state='done', done=1, total=1),
                JobSnapshot('layout-ugoira', 'ugoira-save', '38014', 'Fallback', state='done', done=1, total=1),
                JobSnapshot('layout-error', 'pixiv-illust', '38015', 'Error', state='error', total=1),
                JobSnapshot('layout-plain', 'pixiv-illust', '38016', 'Ordinary completion', state='done', done=1, total=1),
            )
            services.jobs.snapshot = lambda: snapshots

        from types import SimpleNamespace
        from pixivvault_nicegui.ui.job_views import QueueView

        refresh = QueueView.refresh
        fallback = SimpleNamespace(
            fallback_message=lambda job: '代替形式で保存しました。' if job.job_id == 'layout-ugoira' else '',
        )

        def refresh_with_fallback(view):
            with patch.object(view.services, 'ugoira', fallback):
                refresh(view)

        with patch.object(QueueView, 'refresh', refresh_with_fallback):
            serve_port(port, nonce, configure_services=configure)

    assert len(sys.argv) == 4 and sys.argv[1] == '--serve-port'
    assert os.environ.get('PV_UIUX_STATE') == 'long' and Path('fixture.json').is_file()
    with (patch.object(DuplicateView, 'open_trash', with_restore_candidates),
          patch.object(uiux_fixture.AuditFixture, 'queue_rows', queue_rows),
          patch.object(JobService, 'control', delete_fixture_job),
          patch.object(p5, 'serve_port', with_layout_fixtures if os.environ['PV_LAYOUT_FIXTURE'] == 'compare-layout' else serve_port)):
        uiux_fixture.serve_port(int(sys.argv[2]), sys.argv[3].split('=', 1)[1])
