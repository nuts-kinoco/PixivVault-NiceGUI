"""Exercise the real NiceGUI entry points with offline, image-free data."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from uuid import uuid4

import pytest


def serve(port):
    import asyncio
    from types import SimpleNamespace
    from nicegui import ui
    from pixivvault_nicegui.models import Artwork
    from pixivvault_nicegui.recommendation_media import RecommendationSelection
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ui.library_view import LibraryView
    from pixivvault_nicegui.ui.ranking_view import RankingView
    from pixivvault_nicegui.ui.recommend_view import RecommendView
    from pixivvault_nicegui.ui.theme import CSS
    from pixivvault_nicegui.ui.view_history_view import HeaderHistoryHost, ViewHistoryView
    from test_ranking_ui import setup
    from test_p3_viewer_author import Images
    from test_x_ctx_recommend_20261118 import make

    @ui.page('/{entry}')
    async def page(entry: str, history_update: str = '', history_count: int = 3, history_transition: int = 300):
        ui.add_head_html('<style>' + CSS + '</style>')
        if entry in ('ranking', 'ranking-author'):
            services, reader, _ = setup()
            if entry == 'ranking-author':
                from test_ranking_source import row
                from test_p3_viewer_author import Reader
                reader.rows = [row(1000+i) for i in range(72)]
                services.live_client = Reader()
            view = RankingView(services)
            view.active = True
            await view.load()
        elif entry == 'library':
            services = ApplicationServices(120)
            view = LibraryView(services)
            view.open_author('demo-author-01')
        elif entry in ('recommend', 'recommend-author'):
            work = Path(os.environ['PV_F14_A4_DIR']) / uuid4().hex
            work.mkdir()
            services = make(work)
            if entry == 'recommend-author':
                from pixivvault_nicegui.recommendation_state import (RecommendationWork, RecommendationGroup,
                    RecommendationSnapshot, RecommendationController)
                from test_p3_viewer_author import Reader
                works = tuple(RecommendationWork(str(1000+i), f'Work {i}', '91', 'Author') for i in range(72))
                services.recommendations = RecommendationController(SimpleNamespace(load=lambda: RecommendationSnapshot(
                    sections=(('superlike', (RecommendationGroup('g', 'Works', works),)),))))
                services.live_client = Reader()
                services.acquire_ranking_images = lambda records: Images()
            view = RecommendView(services)
            view.active = True
            if entry == 'recommend-author':
                view.visible[('superlike', 'g')] = 72
            await view.refresh()
            media = view._media
            media.needs_detail = lambda _: False
            media.select = lambda wid, resolved: RecommendationSelection(
                Artwork(wid, 'Artwork', 'Author', author_id='91'), Images())
            media.ensure_source = lambda _: None
        elif entry in ('history', 'history-list'):
            services = ApplicationServices(max(3, min(history_count, 70)))

            class Storage:
                view_history_revision = 1
                async def view_history(self):
                    artworks = services.artworks
                    if history_update and view.viewer.viewer.has_opened and not view.viewer.viewer.is_open:
                        # Deliberately let Quasar finish reopening the dialog
                        # before a newer history snapshot redraws its rows.
                        await asyncio.sleep(.9)
                        first, second, third = artworks
                        artworks = (third, first) if history_update == 'remove' else (second, third, first)
                    return [dict(work_id=art.work_id, title=art.title, author_name=art.author,
                                 last_opened_at=None, open_count=1, discovery_verdict=None, thumbnail_url=None)
                            for art in artworks]

            storage = Storage()
            with ui.column() as root:
                view = ViewHistoryView(HeaderHistoryHost(
                    SimpleNamespace(services=services, content=root, closed=False), storage), storage)
            if entry == 'history-list':
                view.mode = 'list'
            view.dialog.props(f'transition-duration={history_transition}')
            for event in ('before-show', 'show', 'before-hide', 'hide'):
                view.dialog.on(event, js_handler=(f'() => window.f14Events?.push('
                    f'[Math.round(performance.now()), {json.dumps(event)}, null, null,'
                    ' window.f14Node(document.activeElement)])'))
            await view.open()
        else:
            raise ValueError(entry)

    ui.run(host='127.0.0.1', port=port, show=False, reload=False, storage_secret='test-only')


@pytest.fixture(scope='module')
def browser_app(tmp_path_factory):
    pw = pytest.importorskip('playwright.sync_api')

    work = tmp_path_factory.mktemp('f14-a4-browser')
    requested_port = os.environ.get('PV_F14_A4_PORT')
    with socket.socket() as guard:
        guard.bind(('127.0.0.1', int(requested_port or 0)))
        port = guard.getsockname()[1]
    local = work / 'local-app-data'
    local.mkdir()
    env = os.environ | {
        'PV_F14_A4_DIR': str(work), 'TEMP': str(work), 'TMP': str(work),
        'APPDATA': str(local), 'LOCALAPPDATA': str(local),
        'PYTHONDONTWRITEBYTECODE': '1',
        'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'src'),
    }
    env.pop('PYTEST_CURRENT_TEST', None)
    with (work / 'server.log').open('w', encoding='utf-8') as log:
        process = subprocess.Popen(
            [sys.executable, '-B', str(Path(__file__).resolve()), str(port)],
            env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    pytest.fail((work / 'server.log').read_text(encoding='utf-8'))
                with socket.socket() as probe:
                    if probe.connect_ex(('127.0.0.1', port)) == 0:
                        break
                time.sleep(.1)
            else:
                pytest.fail('component test server did not start')
            with pw.sync_playwright() as runner:
                launch_options = {
                    'headless': True, 'ignore_default_args': ['--hide-scrollbars'],
                    'args': ['--disable-background-networking', '--proxy-server=http://127.0.0.1:1'],
                }
                executable = os.environ.get('PV_F14_BROWSER')
                if executable:
                    launch_options['executable_path'] = executable
                if not Path(executable or runner.chromium.executable_path).is_file():
                    pytest.skip('Configured Chromium executable is unavailable')
                browser = runner.chromium.launch(**launch_options)
                try:
                    yield browser, f'http://127.0.0.1:{port}', pw.expect, work
                finally:
                    browser.close()
        finally:
            # Own fixture only; no product process or shared settings.
            process.terminate()
            process.wait(timeout=10)


TRACE = r"""
() => {
    window.f14Events = [];
    function node(el) {
        if (!el) return null;
        const box = el.closest('[data-testid], [data-work-id]');
        return [el.tagName, box?.dataset?.testid, box?.dataset?.workId,
                el.closest('[data-pv-focus-region]')?.dataset?.pvFocusRegion,
                box?.dataset?.pageNo, el.getAttribute('role'),
                el.closest('[data-testid]')?.dataset?.testid, el.className];
    }
    window.f14Node = node;
    for (const type of ['pointerdown', 'mousedown', 'focusin', 'focusout', 'click', 'keydown']) {
        document.addEventListener(type, e => {
            if (!e.isTrusted) return;
            window.f14Events.push([Math.round(performance.now()), type, e.key,
                node(e.target), node(document.activeElement)]);
        }, true);
    }
}
"""


@contextmanager
def component_page(browser_app, name):
    browser, origin, expect, work = browser_app
    context = browser.new_context(viewport={'width': 1600, 'height': 900}, service_workers='block')

    pending_thumbnails = []
    clicked = False

    def isolate(route):
        if not route.request.url.startswith(f'{origin}/'):
            route.abort()
        elif route.request.resource_type == 'image':
            # Keep the real image element as a pointer target without loading,
            # substituting, or manufacturing a single image.
            if clicked or '#request-' in route.request.url:
                route.abort()
            else:
                pending_thumbnails.append(route)
        else:
            route.continue_()

    context.route('**/*', isolate)
    page = context.new_page()
    page.add_init_script(f'({TRACE})()')

    def release_media():
        nonlocal clicked
        clicked = True
        for media in pending_thumbnails:
            media.abort()
        pending_thumbnails.clear()

    try:
        yield page, origin, expect, release_media
    finally:
        events = page.evaluate("""() => ({
            active: window.f14Node?.(document.activeElement),
            events: window.f14Events,
            measurement: window.f14Measurement ?? null,
        })""")
        (work / f'{name}.json').write_text(
            json.dumps(events, indent=2, ensure_ascii=False), encoding='utf-8')
        for media in pending_thumbnails:
            media.abort()
        context.close()


@pytest.mark.parametrize('entry', ['history', 'history-list', 'ranking', 'library', 'recommend'])
@pytest.mark.parametrize('close_method', ['nested-escape', 'button', 'direct-escape'])
@pytest.mark.parametrize('activate', ['pointer', 'enter'])
def test_f14_exact_opener(browser_app, entry, close_method, activate):
    with component_page(browser_app, f'{entry}-{activate}-{close_method}') as (page, origin, expect, release_media):
        page.goto(f'{origin}/{entry}', wait_until='domcontentloaded')
        if entry in ('history', 'history-list'):
            first = page.get_by_test_id('view-history-row').nth(1)
            expect(first).to_be_visible()
            work_id = first.get_attribute('data-work-id')
            opener = page.locator(f'[data-testid=view-history-row][data-work-id="{work_id}"]')
            if entry == 'history-list':
                opener = opener.locator('.pv-tone-b-history-title')
            viewer = page.get_by_test_id('view-history-viewer')
        elif entry == 'ranking':
            first = page.locator('[data-testid=gallery-scroll] .pv-card[role=button]').first
            expect(first).to_be_visible()
            work_id = first.get_attribute('data-work-id')
            opener = page.locator(f'[data-testid=gallery-scroll] .pv-card[role=button][data-work-id="{work_id}"]')
            viewer = page.get_by_test_id('gallery-viewer')
        elif entry == 'library':
            first = page.locator('.pv-library-page-card').first
            expect(first).to_be_visible()
            work_id = first.get_attribute('data-work-id')
            page_no = first.get_attribute('data-page-no')
            opener = page.locator(f'.pv-library-page-card[data-work-id="{work_id}"][data-page-no="{page_no}"]')
            viewer = page.get_by_test_id('library-viewer')
        else:
            first = page.locator('[data-testid^=recommend-open-]').first
            expect(first).to_be_visible()
            opener = page.get_by_test_id(first.get_attribute('data-testid'))
            viewer = page.get_by_test_id('recommend-viewer')

        if activate == 'pointer':
            target = opener.locator('.pv-grid-image img') if entry in ('history', 'ranking', 'library') else opener
            expect(target).to_be_visible()
            target.scroll_into_view_if_needed()
            target.click()
        else:
            opener.press('Enter')
        release_media()
        expect(viewer).to_have_attribute('aria-hidden', 'false')
        expect(viewer.get_by_test_id('viewer-close')).to_be_focused()
        detail = viewer.get_by_test_id('viewer-detail-panel')
        if close_method == 'nested-escape':
            for key in ('Tab', 'Shift+Tab'):
                page.keyboard.press(key)
                assert viewer.evaluate('(node) => node.contains(document.activeElement)')
            expect(detail).to_be_visible()
        # Wait for Quasar's entry transitions rather than guessing with sleeps.
        page.wait_for_function("""id => {
            const host = document.getElementById(id);
            return host?.contains(document.elementFromPoint(5, 5));
        }""", arg=viewer.get_attribute('id'))
        if close_method == 'nested-escape':
            page.keyboard.press('Escape')
            expect(detail).to_be_hidden()
            expect(viewer).to_have_attribute('aria-hidden', 'false')
            page.keyboard.press('Escape')
        elif close_method == 'direct-escape':
            page.keyboard.press('Escape')
        else:
            viewer.get_by_test_id('viewer-close').click()
        expect(viewer).to_have_attribute('aria-hidden', 'true')
        expect(opener).to_be_focused()


@pytest.mark.parametrize('mode', ['history', 'history-list'])
@pytest.mark.parametrize('change', ['reorder', 'remove', 'keep-user-focus', 'keep-close-after-tab'])
def test_history_resume_waits_for_refresh_and_respects_new_focus(browser_app, mode, change):
    with component_page(browser_app, f'{mode}-refresh-{change}') as (page, origin, expect, release_media):
        update = 'remove' if change == 'remove' else 'reorder'
        page.goto(f'{origin}/{mode}?history_update={update}', wait_until='domcontentloaded')
        first = page.get_by_test_id('view-history-row').nth(1)
        expect(first).to_be_visible()
        requested = first.get_attribute('data-work-id')
        opener = first if mode == 'history' else first.locator('.pv-tone-b-history-title')
        opener.click()
        release_media()
        viewer = page.get_by_test_id('view-history-viewer')
        expect(viewer.get_by_test_id('viewer-close')).to_be_focused()
        viewer.get_by_test_id('viewer-close').click()
        expect(viewer).to_have_attribute('aria-hidden', 'true')
        history_close = page.get_by_test_id('view-history-close')
        expect(history_close).to_be_focused()
        if change in ('keep-user-focus', 'keep-close-after-tab'):
            layout = page.get_by_test_id('view-history-layout')
            page.keyboard.press('Tab')
            expect(layout).to_be_focused()
            if change == 'keep-close-after-tab':
                page.keyboard.press('Shift+Tab')
                expect(history_close).to_be_focused()
        if change == 'remove':
            expect(page.locator(f'[data-testid=view-history-row][data-work-id="{requested}"]')).to_have_count(0)
            expect(history_close).to_be_focused()
        else:
            # Reopening from the viewer continues the same history visit.
            # The backend has reordered, but the user must land on the same
            # visible row; only a separate new visit applies the MRU order.
            row = page.get_by_test_id('view-history-row').nth(1)
            expect(row).to_have_attribute('data-work-id', requested)
            if change == 'keep-user-focus':
                expect(layout).to_be_focused()
            elif change == 'keep-close-after-tab':
                expect(history_close).to_be_focused()
            else:
                successor = row if mode == 'history' else row.locator('.pv-tone-b-history-title')
                expect(successor).to_be_focused()


@pytest.mark.parametrize('mode', ['history', 'history-list'])
@pytest.mark.parametrize('duration', [300, 900])
def test_cancel_while_decoding_waits_for_old_history_hide(browser_app, mode, duration):
    with component_page(browser_app, f'{mode}-pending-cancel-{duration}') as (page, origin, expect, release_media):
        page.goto(f'{origin}/{mode}?history_transition={duration}', wait_until='domcontentloaded')
        row = page.get_by_test_id('view-history-row').nth(1)
        expect(row).to_be_visible()
        wid = row.get_attribute('data-work-id')
        opener = page.locator(f'[data-testid=view-history-row][data-work-id="{wid}"]')
        if mode == 'history-list':
            opener = opener.locator('.pv-tone-b-history-title')
        opener.press('Enter')
        viewer = page.get_by_test_id('view-history-viewer')
        expect(viewer).to_have_attribute('data-viewer-pending', 'true')
        loading = page.locator('#' + viewer.get_attribute('id') + '-loading')
        expect(loading.get_by_test_id('viewer-loading-close')).to_be_focused()
        page.keyboard.press('Escape')
        expect(viewer).to_have_attribute('aria-hidden', 'true')
        release_media()
        # The retiring row can briefly regain focus before it is removed.
        # Accept only the replacement dialog after its own transition ends.
        page.wait_for_function("""() => {
            const timeline = window.f14Events.map(event => event[1]);
            const second = timeline.lastIndexOf('before-show');
            return second > timeline.indexOf('before-show') && timeline.slice(second + 1).includes('show');
        }""")
        expect(opener).to_be_focused()
        lifecycle = page.evaluate("""() => window.f14Events.map(event => event[2] === 'Escape' ? 'Escape' : event[1])""")
        assert lifecycle.index('Escape') < lifecycle.index('hide') < len(lifecycle) - 1 - lifecycle[::-1].index('before-show')


@pytest.mark.parametrize('mode', ['history', 'history-list'])
def test_history_scrolled_opener_remains_visible_after_close(browser_app, mode):
    with component_page(browser_app, f'{mode}-scrolled') as (page, origin, expect, release_media):
        page.goto(f'{origin}/{mode}?history_count=65', wait_until='domcontentloaded')
        rows = page.get_by_test_id('view-history-row')
        expect(rows).to_have_count(50)
        page.get_by_test_id('view-history-more').click()
        expect(rows).to_have_count(65)
        row = rows.nth(61)
        expect(row).to_be_visible()
        wid = row.get_attribute('data-work-id')
        opener = page.locator(f'[data-testid=view-history-row][data-work-id="{wid}"]')
        if mode == 'history-list':
            opener = opener.locator('.pv-tone-b-history-title')
        opener.scroll_into_view_if_needed()
        scroll = page.locator('.pv-tone-b-history-list')
        top = scroll.evaluate('(node) => node.scrollTop')
        assert top > 0
        row_y = opener.evaluate("(node) => node.getBoundingClientRect().top - node.closest('.pv-tone-b-history-list').getBoundingClientRect().top")
        opener.click()
        release_media()
        viewer = page.get_by_test_id('view-history-viewer')
        expect(viewer.get_by_test_id('viewer-close')).to_be_focused()
        viewer.get_by_test_id('viewer-close').click()
        expect(opener).to_be_focused()
        expect(opener).to_be_in_viewport()
        after = scroll.evaluate('(node) => node.scrollTop')
        page.evaluate('(reading) => { window.f14Measurement = reading; }',
                      {'row': 62, 'work_id': wid, 'scroll_before': top, 'scroll_after': after})
        # A failed-thumbnail banner adds in-flow height above the viewport; scroll
        # anchoring then changes scrollTop. What the reader sees must not move.
        assert opener.evaluate("(node) => node.getBoundingClientRect().top - node.closest('.pv-tone-b-history-list').getBoundingClientRect().top") == pytest.approx(row_y, abs=2)


if __name__ == '__main__':
    serve(int(sys.argv[1]))


@pytest.mark.parametrize('entry', ['recommend', 'ranking'])
def test_viewer_author_return_preserves_card_and_scroll(browser_app, entry):
    with component_page(browser_app, f'{entry}-author-return') as (page, origin, expect, release_media):
        page.goto(f'{origin}/{entry}-author', wait_until='domcontentloaded')
        cards = (page.locator('[data-testid^=recommend-open-]') if entry == 'recommend' else
                 page.get_by_test_id('gallery-scroll').first.locator('.pv-card[role=button]'))
        if entry == 'recommend':
            expect(cards).to_have_count(72)
        else:
            expect(cards.nth(30)).to_be_visible()
        identities = cards.evaluate_all('(nodes) => nodes.map(node => node.dataset.testid || node.dataset.workId)')
        release_media()
        opener = cards.nth(55 if entry == 'recommend' else 30)
        opener.scroll_into_view_if_needed()
        opener.focus()
        before = opener.bounding_box()['y']
        page.keyboard.press('Enter')
        viewer = page.get_by_test_id('recommend-viewer' if entry == 'recommend' else 'gallery-viewer')
        expect(viewer).to_have_attribute('aria-hidden', 'false')
        opened = opener.bounding_box()['y']
        viewer.get_by_test_id('viewer-author-open').click()
        author = page.get_by_test_id('author-browse-overlay')
        expect(author).to_be_visible()
        expect(page.get_by_test_id('author-tab-public')).to_have_attribute('aria-pressed', 'true')
        expect(author.locator('.pv-card[role=button]').first).to_be_visible()
        during = opener.bounding_box()['y']
        page.get_by_test_id('author-browse-close').click()
        expect(author).to_be_hidden()
        expect(opener).to_be_focused()
        assert abs(opener.bounding_box()['y'] - opened) < 3, (before, opened, during, opener.bounding_box()['y'])
        assert abs(opened - before) < 25
        assert cards.evaluate_all('(nodes) => nodes.map(node => node.dataset.testid || node.dataset.workId)') == identities
