"""Real CardGrid with anonymous, image-free slots on an isolated loopback page."""
import os
from pathlib import Path
import subprocess
import sys
import time
from dataclasses import dataclass
from types import SimpleNamespace
from urllib.error import URLError
from urllib.request import urlopen

import pytest


PORT = int(os.environ.get('PV_D4_LOOPBACK_PORT', '22468'))
ORIGIN = f'http://127.0.0.1:{PORT}'


def _serve():
    if os.environ.get('PV_D4_IDLE_BASELINE'):
        # Read only the baseline versions of the two changed timer modules;
        # all supporting code and the empty data set remain identical.
        import importlib
        repository = Path(__file__).resolve().parents[1]
        for name in ('job_views', 'shell'):
            module = importlib.import_module('pixivvault_nicegui.ui.' + name)
            source = subprocess.check_output(['git', 'show',
                f'0f28c9b1:src/pixivvault_nicegui/ui/{name}.py'], cwd=repository)
            exec(compile(source, f'<baseline-{name}>', 'exec'), module.__dict__)
    from nicegui import app, ui
    from pixivvault_nicegui.ui.card_grid import CardGrid
    from pixivvault_nicegui.ui.theme import CSS

    @app.get('/ready')
    def ready():
        return 'ready'

    @ui.page('/')
    def page():
        ui.add_css(CSS)
        result = ui.label('').props('data-testid=slot-event')
        def action(event):
            args = event.args
            if args['action'] == 'menu-open':
                grid.props['recommend_menu_state'] = dict(work_id=args['work_id'], epoch=args['epoch'],
                    sequence=args['value'], bookmark=dict(enabled=True, label='状態を確認', token='slot-token'))
            elif args['action'] == 'menu-close':
                return
            else:
                result.set_text(args['action'] + (':' + args['value']['token']
                    if args['action'] == 'bookmark' else ''))
        grid = CardGrid(action).classes('pv-grid')
        grid.props['layout'] = 'recommend'
        grid.publish([dict(work_id='slot-a', title='A', author='', src=None,
                           open_without_image=True, disabled=False,
                           menu_id='recommend-pixiv-context-test-slot-a',
                           menu=[dict(key='inspect', label='確認', enabled=True, testid='slot-inspect'),
                                 dict(key='bookmark', label='未準備', enabled=True, testid='slot-bookmark')], kind='test'),
                      dict(work_id='slot-b', title='B', author='', src='/media/anonymous',
                           visual_src=None, hide_original=True, open_without_image=True, disabled=False,
                           menu_id='recommend-pixiv-context-test-slot-b', menu=[], kind='test')])

    @dataclass(frozen=True)
    class Frame:
        work_id: str = 'slot-a'
        title: str = 'A'
        author_id: str = ''
        author_name: str = ''
        tags: tuple = ()
        deleted: bool = False
        unavailable: bool = False

    @ui.page('/novel-input')
    def novel_input():
        from pixivvault_nicegui.managed_novel_jobs import PinnedNovelSource
        from pixivvault_nicegui.ui.novel_save_view import NovelDownloadView
        ui.add_css(CSS)
        services = SimpleNamespace(closing=False, novel_fixture_source=PinnedNovelSource(None, {}), novel_jobs=object())
        with ui.column().classes('pv-content w-full'):
            NovelDownloadView(services, navigate=lambda _: None)

    @ui.page('/shelf')
    def shelf(kind: str = 'superlike'):
        from pixivvault_nicegui.services import ApplicationServices
        from pixivvault_nicegui.ui.recommend_view import RecommendView
        ui.add_css(CSS)
        services = ApplicationServices(1)
        view = RecommendView(services)
        view.active = True
        view._render_generation = 1
        group = SimpleNamespace(key='frames', title='Frames', works=(Frame(),), exhausted=True)
        view.data = dict(order=(kind,), sections={kind: (group,)}, writable=False,
                         can_acquire=False, unavailable=(), collapsed=(), boosted=(),
                         added_tags=(), certain_group_collapsed=(), errors={})
        with view.body:
            view._shelf_boxes[kind] = ui.column()
        view._render_shelf(kind, {})

    @ui.page('/offscreen-shelf')
    def offscreen_shelf():
        with ui.column().style('height:200px;overflow:auto;width:600px'):
            ui.element('div').style('height:4000px;min-height:4000px')
            grid = CardGrid(lambda _event: None).classes('pv-grid')
            grid.props['layout'] = 'recommend'
            grid.publish([dict(work_id='slot', kind='test', title='Frame', author='',
                               src='/media/tracked-thumb', open_without_image=True, disabled=False,
                               menu_id='offscreen-menu', menu=[])])

    @ui.page('/shelf-actions')
    def shelf_actions(observed: bool = False, extras: bool = False):
        from pixivvault_nicegui.services import ApplicationServices
        from pixivvault_nicegui.ui.recommend_view import RecommendView
        from test_x_ctx_ranking_20261118 import FakeActions
        ui.add_css(CSS)
        result = ui.label('').props('data-testid=fake-action-result')

        class InMemoryActions(FakeActions):
            async def execute(self, intent, **kwargs):
                answer = await super().execute(intent, **kwargs)
                result.set_text(intent.action + ':' + intent.target_id + ':' + intent.author_id)
                return answer

        services = ApplicationServices(1)
        services.pixiv_actions = InMemoryActions(observed)
        view = RecommendView(services, on_enqueue=(lambda *_args, **_kwargs: None) if extras else None,
                             on_open=(lambda *_args: None) if extras else None)
        view.active = True
        view._render_generation = 1
        group = SimpleNamespace(key='frames', title='Frames', works=(
            Frame(work_id='1001', author_id='91'), Frame(work_id='1002', author_id='92')))
        view.data = dict(order=('superlike',), sections={'superlike': (group,)}, writable=True,
                         can_acquire=False, unavailable=(), collapsed=(), boosted=(), errors={})
        with view.body:
            view._shelf_boxes['superlike'] = ui.column()
        view._render_shelf('superlike', {})

    @ui.page('/shelf-controller')
    async def shelf_controller():
        from pixivvault_nicegui.recommendation_state import (
            RecommendationController, RecommendationGroup, RecommendationPreferences, RecommendationSnapshot)
        from pixivvault_nicegui.services import ApplicationServices
        from pixivvault_nicegui.ui.recommend_view import RecommendView
        ui.add_css(CSS)
        frame = Frame(work_id='1001', author_id='91')
        group = RecommendationGroup('frames', 'Frames', (frame,))
        source = SimpleNamespace(load=lambda: RecommendationSnapshot(sections=(('superlike', (group,)),)))
        preferences = RecommendationPreferences(Path(os.environ['TEMP']) / 'recommend-settings')
        app.on_shutdown(preferences.close)
        services = ApplicationServices(1)
        services.recommendations = RecommendationController(source, preferences)
        view = RecommendView(services)
        view.active = True
        await view.refresh()

    @ui.page('/integrated-library')
    def integrated_library():
        from pixivvault_nicegui.saved_media_guard import VERIFIED, MediaVerificationState
        from pixivvault_nicegui.services import ApplicationServices
        from pixivvault_nicegui.ui.library_view import LibraryView
        from pixivvault_nicegui.ui.recommend_view import RecommendView

        ui.add_css(CSS)
        services = ApplicationServices(120)
        app.on_shutdown(services.close)
        work = services.library_snapshot().work_for_id('demo-0060').artwork
        receipt = ('receipt', {'work_id': work.work_id}, 'proof')
        catalog = SimpleNamespace(receipts=(receipt,), source_pages={work.work_id: (0, 1, 2)}, revision=1)
        proof = MediaVerificationState()
        proof.mark('image', work.work_id, VERIFIED, generation=(receipt[0], receipt[2]))

        def search(work_id, page_no, *, allowed_page_keys, **_):
            assert (work_id, page_no) == (work.work_id, 2)
            assert (work_id, page_no) in allowed_page_keys
            return {'status': 'ok', 'pool_size': 1, 'results': []}

        services.similarity_source = SimpleNamespace(search=search, close=lambda: None)
        with ui.column().classes('pv-content').style('height:90vh'):
            library = LibraryView(services, navigation_view='downloaded')
            library.open_author('demo-author-01')
            binding = library.similarity.verified_search
            binding.writer = SimpleNamespace(_media_verification=proof,
                                             catalog_snapshot_tolerant=lambda **_: catalog)
            view = RecommendView(services, on_open=library.open_saved_work)
        frame = Frame(work_id=work.work_id, title=work.title, author_id=work.author_id,
                      author_name=work.author)
        group = SimpleNamespace(key='frames', title='Frames', works=(frame,), exhausted=True)
        view.active = True
        view._render_generation = 1
        view.data = dict(order=('superlike',), sections={'superlike': (group,)}, writable=False,
                         can_acquire=False, unavailable=(), collapsed=(), boosted=(),
                         added_tags=(), certain_group_collapsed=(), errors={})
        with view.body:
            view._shelf_boxes['superlike'] = ui.column()
        view._render_shelf('superlike', {})

    @ui.page('/queue-layout')
    def queue_layout():
        from pixivvault_nicegui.job_service import JobSnapshot
        from pixivvault_nicegui.job_failure import _MESSAGES
        from pixivvault_nicegui.ui.job_views import QueueView
        from pixivvault_nicegui.ui.network_stop_message import FORBIDDEN_NOTICE
        ui.add_css(CSS)
        # Exercise the designed long 403 guidance through the actual row renderer.
        _MESSAGES['network_stopped'] = FORBIDDEN_NOTICE
        job = JobSnapshot(job_id='slot', kind='demo', target_id='1', title='Queue frame',
                          state='stopped', error_code='network_stopped')
        jobs = SimpleNamespace(snapshot=lambda: (job,), faulted=False)
        with ui.column().classes('pv-shell'):
            with ui.column().classes('pv-content'):
                QueueView(SimpleNamespace(jobs=jobs, artworks=(), queue_log=None))

    @ui.page('/idle-measure')
    def idle_measure():
        from pixivvault_nicegui.services import ApplicationServices
        from pixivvault_nicegui.ui.shell import DemoShell
        services = ApplicationServices(0)
        services._request_retry = SimpleNamespace(progress_snapshot=lambda: [])
        app.on_shutdown(services.close)
        shell = DemoShell(services)
        shell.show('queue')

    ui.run(host='127.0.0.1', port=PORT, reload=False, show=False, favicon='data:,')


@pytest.fixture
def page(tmp_path):
    playwright = pytest.importorskip('playwright.sync_api')
    src = Path(__file__).resolve().parents[1] / 'src'
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, (os.environ.get('PV_OFFLINE_GUARD'), str(src)))),
               PYTHONDONTWRITEBYTECODE='1', NICEGUI_STORAGE_PATH=str(tmp_path / 'nicegui'),
               NICEGUI_SCREEN_TEST_PORT=str(PORT),
               USERPROFILE=str(tmp_path), APPDATA=str(tmp_path / 'roaming'), LOCALAPPDATA=str(tmp_path / 'local'),
               TEMP=str(tmp_path), TMP=str(tmp_path))
    env.pop('HOME', None)
    with playwright.sync_playwright() as runner:
        with (tmp_path / 'server.log').open('w+', encoding='utf-8') as log:
            server = subprocess.Popen([sys.executable, '-B', str(Path(__file__).resolve())],
                                      cwd=tmp_path, env=env, stdout=log, stderr=subprocess.STDOUT)
            try:
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline and server.poll() is None:
                    try:
                        with urlopen(ORIGIN + '/ready', timeout=0.25) as response:
                            if response.status == 200:
                                break
                    except (TimeoutError, URLError):
                        time.sleep(.1)
                else:
                    log.seek(0)
                    pytest.fail('loopback harness failed: ' + log.read())
                with runner.chromium.launch(headless=True, env=env,
                        args=['--disable-background-networking', '--no-proxy-server',
                              '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1']) as browser:
                    with browser.new_context(viewport={'width': 1280, 'height': 800}, service_workers='block') as context:
                        context.route('**/*', lambda route: route.continue_()
                                      if route.request.url.startswith(ORIGIN + '/') else route.abort())
                        context.route_web_socket('**/*', lambda route: route.connect_to_server()
                                                 if route.url.startswith('ws' + ORIGIN[4:] + '/') else route.close())
                        page = context.new_page()
                        page.goto(ORIGIN + '/')
                        yield page, playwright.expect
            finally:
                if server.poll() is None:
                    server.terminate()
                    server.wait(timeout=10)


def test_integrated_spread_menu_and_dialog_restore_focus(page):
    browser, expect = page
    browser.route('**/media/**', lambda route: route.fulfill(status=404))
    browser.goto(ORIGIN + '/integrated-library')
    card = browser.locator('.pv-library-page-card[data-work-id="demo-0060"][data-page-no="1"]')
    card.press('Enter')
    viewer = browser.get_by_test_id('library-viewer')
    expect(viewer).to_be_visible()
    toggle = viewer.get_by_test_id('viewer-spread')
    toggle.click()
    expect(toggle).to_have_attribute('aria-pressed', 'true')
    menu = viewer.get_by_test_id('viewer-work-menu')
    toggle.focus()
    browser.set_viewport_size({'width': 700, 'height': 800})
    expect(menu).to_be_focused()
    menu.click()
    spread = browser.get_by_test_id('viewer-spread-menu').filter(visible=True)
    expect(spread).to_have_attribute('aria-checked', 'true')
    spread.click()
    expect(menu).to_be_focused()
    menu.click()
    expect(spread).to_have_attribute('aria-checked', 'false')
    browser.keyboard.press('Escape')
    expect(menu).to_be_focused()
    browser.keyboard.press('Escape')
    expect(card).to_be_focused()


def test_integrated_recommend_grid_opens_saved_viewer_then_library_similarity(page):
    browser, expect = page
    browser.route('**/media/**', lambda route: route.fulfill(status=404))
    browser.goto(ORIGIN + '/integrated-library')
    trigger = browser.get_by_test_id('recommend-pixiv-context-superlike-demo-0060-open')
    trigger.click()
    saved = browser.get_by_text('保存済みを開く', exact=True)
    expect(saved).to_be_visible()
    saved.click()
    viewer = browser.get_by_test_id('library-viewer')
    expect(viewer).to_be_visible()
    viewer.get_by_test_id('viewer-close').click()
    card = browser.locator('.pv-library-page-card[data-work-id="demo-0060"][data-page-no="1"]')
    similar = card.get_by_test_id('library-similar-open')
    similar.press('Enter')
    expect(browser.get_by_test_id('similar-status')).to_have_text('条件に合う保存作品がありません')
    expect(viewer).to_be_hidden()
    browser.keyboard.press('Escape')
    expect(similar).to_be_focused()


def test_anonymous_recommend_slot_keyboard_menu_and_focus(page):
    page, expect = page
    card = page.get_by_test_id('recommend-open-test-slot-a')
    expect(card).to_be_visible()
    hidden_source = page.get_by_test_id('recommend-open-test-slot-b').locator('img')
    expect(hidden_source).to_have_css('opacity', '0')
    card.focus()
    card.press('Enter')
    expect(page.get_by_test_id('slot-event')).to_have_text('open')
    trigger = page.get_by_test_id('recommend-pixiv-context-test-slot-a-open')
    trigger.focus()
    trigger.press('Enter')
    expect(page.get_by_test_id('slot-inspect')).to_be_visible()
    page.keyboard.press('Escape')
    expect(trigger).to_have_attribute('aria-expanded', 'false')
    expect(trigger).to_be_focused()
    card.click(button='right')
    expect(page.get_by_test_id('slot-inspect')).to_be_visible()
    page.keyboard.press('Escape')
    expect(card).to_be_focused()
    card.press('Shift+F10')
    expect(page.get_by_test_id('slot-inspect')).to_be_visible()
    page.get_by_test_id('slot-inspect').click()
    expect(page.get_by_test_id('slot-event')).to_have_text('inspect')
    trigger.click()
    expect(page.get_by_test_id('slot-bookmark')).to_have_text('状態を確認')
    page.get_by_test_id('slot-bookmark').click()
    expect(page.get_by_test_id('slot-event')).to_have_text('bookmark:slot-token')


@pytest.mark.parametrize('kind', ['superlike', 'certain'])
def test_recommend_trigger_is_overlaid_on_each_actual_shelf_card(page, kind):
    page, expect = page
    page.goto(ORIGIN + '/shelf?kind=' + kind)
    tile = page.get_by_test_id(f'recommend-work-{kind}-slot-a')
    card = tile.get_by_test_id(f'recommend-open-{kind}-slot-a')
    trigger = tile.get_by_test_id(f'recommend-pixiv-context-{kind}-slot-a-open')
    expect(card).to_be_visible()
    anchor = trigger.locator('..')
    assert anchor.evaluate('''e => {
        const css = getComputedStyle(e);
        return css.position === 'absolute' && css.top === '4px' && css.right === '4px';
    }''')
    card.focus()
    card.press('Shift+F10')
    expect(page.get_by_test_id(f'recommend-pixiv-context-{kind}-slot-a')).to_be_visible()
    page.keyboard.press('Escape')
    expect(card).to_be_focused()


def test_available_thumbnail_keeps_card_test_identifier(page):
    page, expect = page
    # The anonymous URL is intentionally absent; no image is created or read.
    thumb = page.get_by_test_id('recommend-thumb-test-slot-b')
    expect(thumb).to_have_count(1)
    expect(page.get_by_test_id('recommend-thumb-test-slot-a')).to_have_count(0)


def test_offscreen_recommendation_does_not_request_thumbnail_until_near(page):
    page, expect = page
    requests = []
    page.on('request', lambda request: requests.append(request.url)
            if request.url.endswith('/media/tracked-thumb') else None)
    page.goto(ORIGIN + '/offscreen-shelf')
    page.wait_for_timeout(2000)
    assert requests == []
    page.get_by_test_id('recommend-work-test-slot').scroll_into_view_if_needed()
    expect(page.get_by_test_id('recommend-thumb-test-slot')).to_have_count(1)
    page.wait_for_timeout(500)
    assert len(requests) == 1


def test_actual_shelf_opens_menu_and_blocks_unavailable_pixiv_actions(page):
    page, expect = page
    page.goto(ORIGIN + '/shelf')
    trigger = page.get_by_test_id('recommend-pixiv-context-superlike-slot-a-open')
    expect(trigger).to_be_visible()
    trigger.click()
    bookmark = page.get_by_test_id('recommend-action-superlike-slot-a-bookmark')
    expect(bookmark).to_be_visible()
    expect(bookmark).to_have_attribute('aria-disabled', 'true')
    page.keyboard.press('Escape')
    expect(trigger).to_be_focused()


def test_certain_shelf_shift_f10_menu_and_focus(page):
    page, expect = page
    page.goto(ORIGIN + '/shelf?kind=certain')
    card = page.get_by_test_id('recommend-open-certain-slot-a')
    expect(card).to_be_visible()
    card.focus()
    card.press('Shift+F10')
    expect(page.get_by_test_id('recommend-pixiv-context-certain-slot-a')).to_be_visible()
    expect(page.get_by_test_id('recommend-action-certain-slot-a-bookmark')).to_have_attribute('aria-disabled', 'true')
    page.keyboard.press('Escape')
    expect(card).to_be_focused()


@pytest.mark.parametrize('viewport', [(1280, 800), (640, 400)])
def test_queue_stop_reason_can_be_scrolled_fully_into_view(page, viewport):
    page, expect = page
    page.set_viewport_size({'width': viewport[0], 'height': viewport[1]})
    page.goto(ORIGIN + '/queue-layout')
    row = page.locator('.pv-job-row').filter(has_text='Queue frame')
    reason = row.locator('.pv-job-result')
    expect(reason).to_contain_text('取得停止')
    reason.scroll_into_view_if_needed()
    assert reason.evaluate('''e => {
        const r = e.getBoundingClientRect();
        const list = e.closest('.pv-jobs-scroll').getBoundingClientRect();
        return r.top >= list.top - 1 && r.bottom <= list.bottom + 1 &&
               r.top >= 0 && r.bottom <= innerHeight;
    }''')


@pytest.mark.skipif(not os.environ.get('PV_D4_IDLE_SECONDS'), reason='explicit long idle measurement only')
def test_idle_shell_queue_dom_mutations_over_real_time(page):
    page, expect = page
    page.goto(ORIGIN + '/idle-measure')
    expect(page.get_by_test_id('queue-view')).to_be_visible()
    page.wait_for_timeout(3000)
    page.evaluate('''() => {
        window.pvIdleMutations = 0;
        window.pvIdleObserver = new MutationObserver(records => window.pvIdleMutations += records.length);
        window.pvIdleObserver.observe(document.body, {subtree:true, childList:true, attributes:true, characterData:true});
    }''')
    page.wait_for_timeout(int(os.environ['PV_D4_IDLE_SECONDS']) * 1000)
    mutations = page.evaluate('''() => {
        window.pvIdleMutations += window.pvIdleObserver.takeRecords().length;
        window.pvIdleObserver.disconnect();
        return window.pvIdleMutations;
    }''')
    assert mutations == 0, f'idle DOM mutations: {mutations}'


def test_novel_chapter_instructions_fit_before_input(page):
    page, expect = page
    page.goto(ORIGIN + '/novel-input')
    label = page.locator('.q-field__label').filter(has_text='シリーズ章ID')
    expect(label).to_have_text('シリーズ章ID（入力順・カンマ区切り、省略可）')
    for width, height in ((1280, 800), (1920, 1080)):
        page.set_viewport_size(dict(width=width, height=height))
        expect(label).to_be_visible()
        assert label.evaluate('el => el.scrollWidth <= el.clientWidth')


@pytest.mark.parametrize('observed,icon', [(False, 'bookmark_add'), (True, 'bookmark_remove')])
def test_recommend_right_click_distinguishes_bookmark_from_preference(page, observed, icon):
    page, expect = page
    page.goto(ORIGIN + '/shelf-actions?observed=' + str(observed).lower())
    page.get_by_test_id('recommend-work-superlike-1002').click(button='right')
    bookmark = page.get_by_test_id('recommend-action-superlike-1002-bookmark')
    expect(bookmark).to_be_enabled()
    expect(bookmark.locator('.pv-menu-icon')).to_have_text(icon)
    prefer = page.get_by_role('menuitem', name='好み（保存してSuperLikeから取り下げる）')
    expect(prefer.locator('.pv-menu-icon')).to_have_text('favorite_border')


def test_actual_shelf_uses_bound_pixiv_action_for_the_current_frame(page):
    page, expect = page
    page.goto(ORIGIN + '/shelf-actions')
    page.get_by_test_id('recommend-pixiv-context-superlike-1002-open').click()
    bookmark = page.get_by_test_id('recommend-action-superlike-1002-bookmark')
    expect(bookmark).to_have_accessible_name('ブックマークする')
    expect(bookmark).to_be_enabled()
    expect(bookmark.locator('.pv-menu-icon')).to_have_text('bookmark_add')
    bookmark.click()
    expect(page.get_by_test_id('fake-action-result')).to_have_text('bookmark_add:1002:92')


def test_actual_shelf_preserves_menu_order_and_link(page):
    page, expect = page
    page.goto(ORIGIN + '/shelf-actions')
    tile = page.get_by_test_id('recommend-work-superlike-1002')
    expect(tile).to_be_visible()
    assert tile.locator('.pv-recommend-card-actions').count() == 0
    page.get_by_test_id('recommend-pixiv-context-superlike-1002-open').click()
    menu = page.get_by_test_id('recommend-pixiv-context-superlike-1002')
    expect(menu).to_be_visible()
    bookmark = page.get_by_test_id('recommend-action-superlike-1002-bookmark')
    expect(bookmark).to_have_accessible_name('ブックマークする')
    labels = menu.locator('[role=menuitem] .q-item__label:first-child').all_text_contents()
    assert labels == ['ブックマークする', '好み（保存してSuperLikeから取り下げる）', '取り下げる',
                      '出さない', '出さない（理由をつける）', 'ダウンロードキューへ積む',
                      'この作者をもっと見る', 'この作者を出さない', 'このタグで検索',
                      '作者の作品一覧へ飛ぶ', 'pixivでフォローする', 'pixivで作品ページを開く']
    link = page.get_by_test_id('recommend-pixiv-link-superlike-1002')
    assert link.get_attribute('href') == 'https://www.pixiv.net/artworks/1002'
    assert link.get_attribute('rel') == 'noopener noreferrer'


def test_actual_shelf_displays_optional_save_and_open_entries(page):
    page, expect = page
    page.goto(ORIGIN + '/shelf-actions?extras=true')
    card = page.get_by_test_id('recommend-open-superlike-1002')
    expect(card).to_be_visible()
    page.get_by_test_id('recommend-pixiv-context-superlike-1002-open').click()
    menu = page.get_by_test_id('recommend-pixiv-context-superlike-1002')
    expect(menu).to_be_visible()
    labels = menu.locator('[role=menuitem] .q-item__label:first-child').all_text_contents()
    assert labels == ['ブックマークする', '好み（保存してSuperLikeから取り下げる）', '保存済みを開く',
                      '保存する', '取り下げる', '出さない', '出さない（理由をつける）',
                      'ダウンロードキューへ積む', 'この作者をもっと見る', 'この作者を出さない',
                      'このタグで検索', '作者の作品一覧へ飛ぶ', 'pixivでフォローする',
                      'pixivで作品ページを開く']
    expect(page.get_by_test_id('recommend-ctx-dismiss-superlike-1002')).to_be_visible()
    expect(page.get_by_test_id('recommend-action-superlike-1002-bookmark')).to_be_visible()


def test_actual_shelf_preserves_remove_and_unfollow_actions(page):
    page, expect = page
    page.goto(ORIGIN + '/shelf-actions?observed=true')
    trigger = page.get_by_test_id('recommend-pixiv-context-superlike-1002-open')
    trigger.click()
    bookmark = page.get_by_test_id('recommend-action-superlike-1002-bookmark')
    expect(bookmark).to_have_accessible_name('ブックマークを解除する')
    expect(bookmark.locator('.pv-menu-icon')).to_have_text('bookmark_remove')
    bookmark.click()
    expect(page.get_by_test_id('fake-action-result')).to_have_text('bookmark_delete:1002:92')
    trigger.click()
    follow = page.get_by_test_id('recommend-action-superlike-1002-follow')
    expect(follow).to_have_accessible_name('pixivでフォローを解除する')
    follow.click()
    expect(page.get_by_test_id('fake-action-result')).to_have_text('unfollow:92:92')


def test_actual_shelf_reason_dialog_returns_focus_to_menu_trigger(page):
    page, expect = page
    page.goto(ORIGIN + '/shelf-actions')
    trigger = page.get_by_test_id('recommend-pixiv-context-superlike-1002-open')
    trigger.focus()
    trigger.press('Enter')
    page.get_by_test_id('recommend-pixiv-context-superlike-1002-hide-reason').click()
    dialog = page.get_by_test_id('recommend-hide-reason-dialog')
    expect(dialog).to_be_visible()
    dialog.get_by_text('キャンセル').click()
    expect(trigger).to_be_focused()


def test_actual_controller_hide_reason_and_undo(page):
    page, expect = page
    page.goto(ORIGIN + '/shelf-controller')
    trigger = page.get_by_test_id('recommend-pixiv-context-superlike-1001-open')
    expect(trigger).to_be_visible()
    trigger.click()
    page.get_by_test_id('recommend-pixiv-context-superlike-1001-hide-reason').click()
    page.get_by_test_id('recommend-hide-reason-dialog').get_by_text('絵柄が好みでない').click()
    expect(page.get_by_test_id('recommend-work-superlike-1001')).to_have_count(0)
    undo = page.get_by_test_id('recommend-undo')
    expect(undo).to_be_visible()
    undo.click()
    expect(page.get_by_test_id('recommend-work-superlike-1001')).to_be_visible()


def test_actual_controller_dismiss_and_undo(page):
    page, expect = page
    page.goto(ORIGIN + '/shelf-controller')
    page.get_by_test_id('recommend-pixiv-context-superlike-1001-open').click()
    page.get_by_test_id('recommend-ctx-dismiss-superlike-1001').click()
    expect(page.get_by_test_id('recommend-work-superlike-1001')).to_have_count(0)
    undo = page.get_by_test_id('recommend-undo')
    expect(undo).to_be_visible()
    undo.click()
    expect(page.get_by_test_id('recommend-work-superlike-1001')).to_be_visible()


if __name__ == '__main__':
    _serve()
