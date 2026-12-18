"""B1: history overlay round-trip with a real list re-sort, without any media."""
from datetime import datetime
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest


def serve(port):
    from nicegui import ui
    from pixivvault_nicegui.models import Artwork
    from pixivvault_nicegui.ui.theme import CSS
    from pixivvault_nicegui.ui.view_history_view import HeaderHistoryHost, ViewHistoryView

    @ui.page('/history')
    async def page(timing: str = 'displayed', mode: str = 'list'):
        ui.add_css(CSS)
        ui.dark_mode(True)
        # Numeric, entirely invented identities exercise the list's numeric-ID DOM branch.
        artworks = tuple(Artwork(str(900000001 + n), f'試験作品 {n + 1}', '試験作者') for n in range(31 if mode == 'list' else 100))
        rows = [dict(work_id=a.work_id, title=a.title, author_name=a.author,
                     open_count=1, last_opened_at=None, thumbnail_url=None) for a in artworks]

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
        view.dialog.on('show', js_handler='() => { window.b1Shows = (window.b1Shows || 0) + 1; }')

        viewed = None
        returned_at = None

        def record_after_display():
            # A real successful decode causes the viewer to write history;
            # images are forbidden here. Drive only its documented in-memory
            # repository effect when the real viewer becomes visible.
            nonlocal viewed, returned_at
            if storage.view_history_revision == 2:
                return
            if view.viewer.viewer.is_open and viewed is None:
                viewed = view.viewer._viewer_state.selected_id
                view.dialog.client.run_javascript('window.b1Displayed = true;')
            if viewed is None:
                return
            if timing == 'late':
                if not view.opened or not view.dialog.value or view._resume_focus is not None:
                    return
                if returned_at is None:
                    returned_at = time.monotonic()
                if time.monotonic() - returned_at < .55:
                    return
            index = next(i for i, row in enumerate(rows) if row['work_id'] == viewed)
            new_row = dict(rows.pop(index), open_count=2)
            rows.insert(0, new_row)
            storage.view_history_revision = 2
            print(json.dumps(dict(kind='display_repository_effect', original_index=index,
                                  first=rows[0]['work_id'], viewed=viewed, revision=2)), flush=True)
            view.dialog.client.run_javascript('window.b1Stored = true;')

        ui.timer(.025, record_after_display)

    ui.run(host='127.0.0.1', port=port, show=False, reload=False)


@pytest.fixture(scope='module')
def b1_browser(tmp_path_factory):
    pw = pytest.importorskip('playwright.sync_api')
    work = tmp_path_factory.mktemp('history-b1')
    selected_port = os.environ.get('PV_F14_A4_PORT')
    with socket.socket() as guard:
        guard.bind(('127.0.0.1', int(selected_port or 0)))
        port = guard.getsockname()[1]
    env = os.environ | {
        'TEMP': str(work), 'TMP': str(work),
        'APPDATA': str(work), 'LOCALAPPDATA': str(work),
        'PYTHONDONTWRITEBYTECODE': '1',
        'NICEGUI_STORAGE_PATH': str(work / 'nicegui'),
        'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'src'),
    }
    env.pop('PYTEST_CURRENT_TEST', None)
    env.pop('NICEGUI_REDIS_URL', None)
    with (work / 'server.log').open('w', encoding='utf-8') as log:
        fixture = subprocess.Popen(
            [sys.executable, '-B', str(Path(__file__).resolve()), str(port)],
            env=env, cwd=work, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if fixture.poll() is not None:
                    pytest.fail((work / 'server.log').read_text(encoding='utf-8'))
                with socket.socket() as probe:
                    if probe.connect_ex(('127.0.0.1', port)) == 0:
                        break
                time.sleep(.1)
            else:
                pytest.fail('B1 component fixture did not listen')
            with pw.sync_playwright() as runner:
                executable = os.environ.get('PV_F14_BROWSER')
                if not Path(executable or runner.chromium.executable_path).is_file():
                    pytest.skip('Configured Chromium executable is unavailable')
                browser = runner.chromium.launch(
                    executable_path=executable, headless=True,
                    ignore_default_args=['--hide-scrollbars'],
                    args=['--disable-background-networking', '--proxy-server=http://127.0.0.1:1'],
                )
                try:
                    yield browser, f'http://127.0.0.1:{port}', pw.expect, work
                finally:
                    browser.close()
        finally:
            fixture.terminate()
            fixture.wait(timeout=10)


MEASURE = """id => {
    const scope = document.querySelector('[data-testid="view-history-dialog"]');
    const body = scope.querySelector('.pv-tone-b-history-list');
    const card = scope.querySelector('.pv-tone-b-history-card');
    const rows = [...body.querySelectorAll('[data-testid="view-history-row"]')];
    const row = rows.find(e => e.dataset.workId === id);
    const opener = row?.querySelector('.pv-tone-b-history-title') ?? row;
    const active = document.activeElement;
    const describe = element => ({
        tag: element?.tagName, testid: element?.getAttribute('data-testid'),
        own_id: element?.getAttribute('data-work-id'),
        nearest_row_id: element?.closest('[data-testid="view-history-row"]')?.dataset.workId ?? null,
    });
    const dimensions = e => ({top:e.scrollTop, height:e.scrollHeight, client:e.clientHeight});
    const box = opener.getBoundingClientRect();
    const hit = document.elementFromPoint((box.left + box.right)/2, (box.top + box.bottom)/2);
    return {
        body: dimensions(body), card: dimensions(card), active: describe(active), opener: describe(opener),
        target_index: rows.indexOf(row), first: rows[0].dataset.workId,
        exact: active === opener, same_as_before: opener === window.b1FirstOpener,
        opener_at_hit: !!hit && opener.contains(hit),
    };
}"""


@pytest.mark.parametrize(('mode', 'method', 'detail', 'timing', 'depth'), [
    pytest.param('list', 'mouse', False, 'displayed', 1958, id='list-1958-direct-mouse'),
    pytest.param('list', 'enter', False, 'displayed', 1958, id='list-1958-direct-enter'),
    pytest.param('list', 'mouse', True, 'displayed', 1958, id='list-1958-details-mouse'),
    pytest.param('list', 'enter', True, 'displayed', 1958, id='list-1958-details-enter'),
    pytest.param('list', 'mouse', True, 'displayed', 1800, id='list-1800-details-mouse'),
    pytest.param('list', 'enter', True, 'displayed', 1800, id='list-1800-details-enter'),
    pytest.param('grid', 'mouse', False, 'displayed', 1800, id='grid-1800-direct-mouse'),
    pytest.param('grid', 'enter', False, 'displayed', 1800, id='grid-1800-direct-enter'),
    pytest.param('grid', 'mouse', True, 'displayed', 1800, id='grid-1800-details-mouse'),
    pytest.param('grid', 'enter', True, 'displayed', 1800, id='grid-1800-details-enter'),
    pytest.param('list', 'enter', True, 'late', 1958, id='list-1958-details-enter-delayed-record'),
])
def test_deep_history_round_trip_after_recent_view_reorders(b1_browser, mode, method, detail, timing, depth):
    browser, origin, expect, work = b1_browser
    started = datetime.now().astimezone().isoformat(timespec='milliseconds')
    context = browser.new_context(viewport={'width': 1600, 'height': 900},
                                  color_scheme='dark', service_workers='block')
    context.route('**/*', lambda route: route.continue_() if (
        route.request.url.startswith(origin + '/') and route.request.resource_type not in ('image', 'media')
    ) else route.abort())
    page = context.new_page()
    records = {'start': started, 'mode': mode, 'method': method, 'nested': detail, 'timing': timing, 'requested_scroll': depth}
    try:
        assert page.goto(f'{origin}/history?timing={timing}&mode={mode}').ok
        page.get_by_test_id('view-history-open').click()
        page.wait_for_function('() => window.b1Shows === 1')
        history = page.get_by_test_id('view-history-dialog')
        rows = history.get_by_test_id('view-history-row')
        expect(rows).to_have_count(31 if mode == 'list' else 50)
        if mode == 'grid':
            history.get_by_test_id('view-history-more').click()
            expect(rows).to_have_count(100)
        body = history.locator('.pv-tone-b-history-list')
        records['initial_scroll_extent'] = body.evaluate('e => e.scrollHeight - e.clientHeight')
        # Use a real wheel, then measure the centered visible row (zero-based
        # index 20 in the original UC script). Do not focus it during scrolling.
        assert records['initial_scroll_extent'] >= depth, records
        body.hover()
        page.mouse.wheel(0, depth)
        page.wait_for_function(
            'depth => document.querySelector(".pv-tone-b-history-list").scrollTop === depth',
            arg=depth, timeout=5000,
        )
        if mode == 'list':
            row = rows.nth(20)
            opener = row.locator('.pv-tone-b-history-title')
        else:
            # Choose the first fully clickable card in the deep viewport;
            # the number of responsive columns depends on the browser font.
            work_id = body.evaluate("""body => [...body.querySelectorAll('[data-testid=view-history-row]')]
                .find(row => {
                    const box = row.getBoundingClientRect(), bounds = body.getBoundingClientRect();
                    const x = (box.left + box.right) / 2, y = (box.top + box.bottom) / 2;
                    return y >= bounds.top && y < bounds.bottom && row.contains(document.elementFromPoint(x, y));
                })?.dataset.workId""")
            assert work_id, 'grid fixture did not expose a clickable card at this depth'
            row = history.locator(f'[data-testid=view-history-row][data-work-id="{work_id}"]')
            opener = row
        expect(opener).to_be_in_viewport()
        opener.evaluate("""opener => {
            window.b1FirstOpener = opener;
            const handler = event => {
                if (!event.isTrusted || (event.type === 'keydown' && event.key !== 'Enter')) return;
                window.b1Activation = {
                    input: event.type, work_id: opener.closest('[data-testid=view-history-row]').dataset.workId,
                    top: opener.closest('.pv-tone-b-history-list').scrollTop,
                };
            };
            opener.addEventListener('pointerdown', handler, true);
            opener.addEventListener('keydown', handler, true);
        }""")
        work_id = row.get_attribute('data-work-id')
        before = page.evaluate(MEASURE, work_id)
        records.update(work_id=work_id, before=before)
        assert before['body']['top'] >= 1800
        assert before['opener_at_hit'], before
        if method == 'enter':
            opener.evaluate('e => e.focus({preventScroll:true})')
            page.keyboard.press('Enter')
        else:
            # Locator.click may scroll a partially visible card before clicking
            # its center. A device pointer click must leave the scroll anchor
            # alone; the trusted triggering event independently records it.
            box = opener.bounding_box()
            page.mouse.click(box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
        viewer = page.get_by_test_id('view-history-viewer')
        expect(viewer).to_have_attribute('aria-hidden', 'false')
        records['activation'] = page.evaluate('window.b1Activation')
        assert records['activation'] == {
            'input': 'keydown' if method == 'enter' else 'pointerdown',
            'work_id': work_id, 'top': before['body']['top'],
        }, records
        expect(viewer.get_by_test_id('viewer-close')).to_be_focused()
        page.wait_for_function('() => window.b1Displayed === true')
        if timing != 'late':
            page.wait_for_function('() => window.b1Stored === true')
        assert viewer.get_attribute('data-quality-work') == work_id
        panel = viewer.get_by_test_id('viewer-detail-panel')
        expect(panel).to_be_hidden()
        if detail:
            page.keyboard.press('i')
            expect(panel).to_be_visible()
            page.keyboard.press('Escape')
            expect(panel).to_be_hidden()
            expect(viewer).to_have_attribute('aria-hidden', 'false')
        page.keyboard.press('Escape')
        expect(viewer).to_have_attribute('aria-hidden', 'true')
        page.wait_for_function('() => window.b1Shows === 2')
        fresh_row = history.locator(f'[data-testid=view-history-row][data-work-id="{work_id}"]')
        target = fresh_row.locator('.pv-tone-b-history-title') if mode == 'list' else fresh_row
        if timing == 'late':
            expect(target).to_be_focused()
            records['after_before_write'] = page.evaluate(MEASURE, work_id)
            page.wait_for_function('() => window.b1Stored === true')
            expect(fresh_row.locator('.pv-tone-b-history-facts')).to_contain_text('開いた回数: 2')
        if timing != 'late':
            expect(target).to_be_focused()
        after = page.evaluate(MEASURE, work_id)
        records['after'] = after
        assert abs(after['body']['top'] - before['body']['top']) <= 2, records
        assert after['target_index'] == before['target_index'], records
        assert after['exact'] and after['opener_at_hit'], records
        assert after['active']['own_id'] == after['active']['nearest_row_id'] == work_id, records
        assert after['active']['testid'] == ('view-history-row-open' if mode == 'list' else 'view-history-row'), records
        assert not after['same_as_before'], records
        # A later explicit re-open gets the current canonical recent order.
        history.get_by_test_id('view-history-close').click()
        expect(history).to_have_count(0)
        page.get_by_test_id('view-history-open').click()
        page.wait_for_function('() => window.b1Shows === 3')
        expect(history.get_by_test_id('view-history-row').first).to_have_attribute('data-work-id', work_id)
    finally:
        records['end'] = datetime.now().astimezone().isoformat(timespec='milliseconds')
        (work / f'b1-{mode}-{depth}-{method}-{detail}-{timing}.json').write_text(
            json.dumps(records, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        context.close()


if __name__ == '__main__':
    serve(int(sys.argv[1]))
