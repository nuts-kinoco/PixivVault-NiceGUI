"""Non-viewer focus, with real NiceGUI widgets in a data-free loopback harness."""

import asyncio
import os
from pathlib import Path
import subprocess
import sys
import time
from threading import Event
from types import SimpleNamespace
from urllib.error import URLError
from urllib.request import urlopen

import pytest


ORIGIN = 'http://127.0.0.1:22455'


def _serve():
    from nicegui import app, ui
    from pixivvault_nicegui.job_service import JobService
    from pixivvault_nicegui.preferences import PreferencesStore
    from pixivvault_nicegui.ui import novel_save_view
    from pixivvault_nicegui.ui.automation_dialog import AutomationDialog
    from pixivvault_nicegui.ui.card_context_menu import MenuEntry
    from pixivvault_nicegui.ui.preferences_view import PreferencesView
    from pixivvault_nicegui.ui.premium_gate_view import PremiumGateDialog
    from pixivvault_nicegui.ui.ranking_card_menus import RankingCardMenus
    from pixivvault_nicegui.ui.recommend_view import RecommendView
    from pixivvault_nicegui.ui.ugoira_view import UgoiraLibraryView
    from pixivvault_nicegui.ui.view_history_view import ViewHistoryView
    from pixivvault_nicegui.ui.job_views import QueueView
    from pixivvault_nicegui.ui.management_dialog import install_focus_recovery
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState, PENDING, VERIFIED

    @app.get('/ready')
    def ready():
        return 'ready'

    delete_release = Event()
    pending_queue = {}
    pending_ugoira = {}

    @app.post('/finish-queue-verification')
    def finish_queue_verification():
        state, job = pending_queue['current']
        state.finish_pending('ugoira', job.job_id, job.result, VERIFIED)

    @app.post('/finish-ugoira-verification')
    async def finish_ugoira_verification():
        state, view = pending_ugoira['current']
        state.finish_pending('ugoira', 'job', 'receipt', VERIFIED)
        view.explicit_save_refreshed()

    @app.post('/release-delete')
    def release_delete():
        delete_release.set()

    class TakingTime(JobService):
        def control(self, job_id, action, **kwargs):
            if action == 'delete' and not delete_release.wait(timeout=5):
                raise RuntimeError('test did not release the in-memory job')
            return super().control(job_id, action, **kwargs)

    @ui.page('/verification-queue')
    async def verification_queue():
        def complete(_job, context):
            context.progress(1, 1)
            return 'test receipt'
        jobs = JobService(complete)
        app.on_shutdown(jobs.close)
        jobs.enqueue('ugoira-gif', '1', title='text-only test job')
        async with asyncio.timeout(5):
            while jobs.snapshot()[0].state != 'done':
                await asyncio.sleep(0.01)
        job = jobs.snapshot()[0]
        state = MediaVerificationState()
        state.mark('ugoira', job.job_id, PENDING, generation=job.result)
        pending_queue['current'] = state, job
        owner = SimpleNamespace(_media_verification=state)
        with ui.column().classes('pv-shell'):
            with ui.column().classes('pv-content'):
                QueueView(SimpleNamespace(jobs=jobs, artworks=(), queue_log=None, ugoira=owner))

    @ui.page('/verification-ugoira')
    def verification_ugoira():
        state = MediaVerificationState()
        state.mark('ugoira', 'job', PENDING, generation='receipt')
        entry = {'spec': {'title': '保存結果', 'work_id': '1', 'output': 'gif'},
                 'actual_output': 'gif'}
        owner = SimpleNamespace(_media_verification=state,
                                library=lambda: () if state.has_pending('ugoira') else (entry,))
        with ui.column().classes('pv-shell'):
            with ui.column().classes('pv-content'):
                view = UgoiraLibraryView(SimpleNamespace(ugoira=owner))
                pending_ugoira['current'] = state, view
                view.set_active(True)

    @ui.page('/queue')
    async def queue(block: bool = False, regular: bool = False):
        def fail(*_):
            raise RuntimeError('test-only runner failure')

        def complete(_job, context):
            context.progress(7, 7)
            return 'test receipt'

        runner = complete if regular else fail
        service = TakingTime(runner) if block else JobService(runner)
        app.on_shutdown(service.close)
        service.enqueue('demo', '1', title='text-only test job')
        async with asyncio.timeout(5):
            while service.snapshot()[0].state != ('done' if regular else 'error'):
                await asyncio.sleep(0.01)

        install_focus_recovery(ui.context.client)
        with ui.column().classes('pv-shell'):
            with ui.column().classes('pv-content'):
                QueueView(SimpleNamespace(jobs=service, artworks=(), queue_log=None), failed_only=not regular)

    @ui.page('/overlays')
    def overlays():
        install_focus_recovery(ui.context.client)
        with ui.column().classes('pv-shell'):
            with ui.column().classes('pv-content') as root:
                store = PreferencesStore(Path.cwd() / 'preferences.sqlite')
                app.on_shutdown(store.close)
                preferences = PreferencesView(store)
                settings_button = ui.button('設定', on_click=preferences.open).props('data-testid=settings-opener')

                async def history_rows():
                    return []
                history = ViewHistoryView(SimpleNamespace(root=root, active=True,
                    services=SimpleNamespace(), state=SimpleNamespace(generation=0)),
                    SimpleNamespace(view_history=history_rows))
                ui.button('履歴', on_click=history.open).props('data-testid=history-opener')

                automation_button = ui.button('自動処理').props('data-testid=automation-opener')
                automation = AutomationDialog(SimpleNamespace(client=ui.context.client, closed=False,
                    services=SimpleNamespace(managed_schedule_runner=None, managed_scheduler=None,
                        managed_downloads=None, shared_log=SimpleNamespace(snapshot=lambda: ()), following_sync=None),
                    get_recovery_view=None, request_status_view=None, _tab_available=lambda _: False),
                    automation_button, settings_button)
                automation.build_status()
                automation_button.on_click(automation.open)

                gate_stub = SimpleNamespace(status=lambda: {'error': None, 'retry_after': 0},
                                            begin_prompt=lambda: 1, end_prompt=lambda: None,
                                            has_saved_material=lambda: False)
                gate = PremiumGateDialog(gate_stub, default_uid_path=None)
                ui.button('借用確認', on_click=gate.request_enable).props('data-testid=premium-opener')

                ranking = RankingCardMenus()
                ranking.active, ranking.closed = True, False
                ranking.services = SimpleNamespace()
                ranking._build_hide_manager()
                ranking._build_hide_status()

                recommend = RecommendView.__new__(RecommendView)
                recommend.services = SimpleNamespace()
                recommend.active, recommend.closed, recommend.busy, recommend.epoch = True, False, False, 0
                recommend._action_bindings = {'test': []}
                recommend._card_menu_entries = lambda *_: ('test-card-menu', [
                    MenuEntry('bookmark', 'ブックマーク', enabled=False),
                    MenuEntry('follow', 'フォロー', enabled=False),
                    MenuEntry('hide-reason', '理由を記録', enabled=False),
                    MenuEntry('close-item', '閉じる項目'),
                ])
                recommend._card_generation_current = lambda generation: generation == 0
                recommend.hide_dialog = ui.dialog()
                with ui.element('div').props('tabindex=0 data-testid=test-card').style('position:relative; width:300px') as card:
                    ui.label('画像なしカード')
                    recommend._card_menu('test', SimpleNamespace(work_id='1', title='文字',
                                         author_id='2', author_name='著者'), 0, card, {})

                text_entry = SimpleNamespace(title='文字小説', author='著者', work_id='1',
                    output_format='txt', saved=SimpleNamespace(output_names=('text.txt',),
                        relative_receipt='test', metadata=None))
                original_presentation = novel_save_view.NovelSavePresentation
                novel_save_view.NovelSavePresentation = lambda _, **_kwargs: SimpleNamespace(practical=False,
                    library=lambda: (text_entry,), read_saved=lambda _: '画面テストの本文', read_images=lambda _: ())
                try:
                    novel = novel_save_view.NovelLibraryView(SimpleNamespace())
                    novel.set_active(True)
                finally:
                    novel_save_view.NovelSavePresentation = original_presentation

    refresh_player = None
    player_entries = []

    @app.post('/refresh-player')
    async def refresh_ugoira(drop: bool = False):
        if refresh_player is not None:
            if drop:
                player_entries[:] = player_entries[:1]
            refresh_player.explicit_save_refreshed()

    @ui.page('/player')
    async def player():
        nonlocal refresh_player
        install_focus_recovery(ui.context.client)
        sample = {'spec': {'title': '保存結果', 'work_id': '1', 'output': 'gif'},
                  'actual_output': 'gif'}
        player_entries[:] = [{'spec': {'title': '別の作品', 'work_id': '2', 'output': 'gif'},
                              'actual_output': 'gif'}, sample]
        with ui.column().classes('pv-shell'):
            with ui.column().classes('pv-content'):
                view = refresh_player = UgoiraLibraryView(SimpleNamespace(
                    ugoira=SimpleNamespace(library=lambda: tuple(player_entries),
                        playback=lambda _: {'width': 1, 'height': 1, 'duration_ms': 0, 'frames': []})))
                # Leave real open/close and save-triggered refresh paths in place;
                # omit frame loading/painting entirely. No image is created or read.
                client = ui.context.client
                original_js = client.run_javascript

                async def paused():
                    return True

                def run_js(code, *args, **kwargs):
                    if 'const images=await Promise.all(data.frames' in code:
                        return paused()
                    return original_js(code, *args, **kwargs)

                client.run_javascript = run_js
                view.set_active(True)

    ui.run(host='127.0.0.1', port=22455, reload=False, show=False, favicon='data:,')


@pytest.fixture(scope='module')
def browser(tmp_path_factory):
    playwright = pytest.importorskip('playwright.sync_api')
    scratch = tmp_path_factory.mktemp('overlay-harness')
    src = Path(__file__).resolve().parents[1] / 'src'
    pythonpath = os.pathsep.join(filter(None, (os.environ.get('PV_OFFLINE_GUARD'), str(src))))
    env = dict(os.environ, PYTHONPATH=pythonpath, PYTHONDONTWRITEBYTECODE='1',
               NICEGUI_STORAGE_PATH=str(scratch / 'nicegui'), NICEGUI_SCREEN_TEST_PORT='22455',
               HOME=str(scratch), APPDATA=str(scratch / 'roaming'),
               LOCALAPPDATA=str(scratch / 'local'), TEMP=str(scratch), TMP=str(scratch))
    with playwright.sync_playwright() as runner:
        if not Path(runner.chromium.executable_path).is_file():
            pytest.skip('Playwright Chromium is unavailable')
        with (scratch / 'server.log').open('w+', encoding='utf-8') as log:
            server = subprocess.Popen([sys.executable, '-B', str(Path(__file__).resolve())],
                                      cwd=scratch, env=env, stdout=log, stderr=subprocess.STDOUT)
            try:
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline and server.poll() is None:
                    try:
                        with urlopen(ORIGIN + '/ready', timeout=0.25) as response:
                            if response.status == 200:
                                break
                    except (TimeoutError, URLError):
                        time.sleep(0.1)
                else:
                    log.seek(0)
                    pytest.fail('Loopback harness did not start:\n' + log.read())
                with runner.chromium.launch(
                    executable_path=runner.chromium.executable_path, headless=True, env=env,
                    args=['--disable-background-networking', '--no-proxy-server',
                          '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'],
                ) as chromium:
                    yield chromium
            finally:
                if server.poll() is None:
                    server.terminate()
                    server.wait(timeout=10)


@pytest.fixture
def widget_page(browser):
    from playwright.sync_api import expect

    with browser.new_context(viewport={'width': 1000, 'height': 720},
                             reduced_motion='reduce', service_workers='block') as context:
        context.route('**/*', lambda route: route.continue_()
                      if route.request.url.startswith(ORIGIN + '/') else route.abort())
        context.route_web_socket('**/*', lambda route: route.connect_to_server()
                                 if route.url.startswith('ws' + ORIGIN[4:] + '/') else route.close())
        page = context.new_page()
        page.set_default_timeout(4000)
        yield page, expect


def test_queue_shows_pending_until_saved_ugoira_is_verified(widget_page):
    page, expect = widget_page
    page.goto(ORIGIN + '/verification-queue')
    row = page.get_by_test_id('job-row')
    expect(row.get_by_test_id('job-state')).to_have_text('確認中')
    expect(row).not_to_contain_text('ライブラリで確認できます')
    assert page.request.post(ORIGIN + '/finish-queue-verification').ok
    expect(row.get_by_test_id('job-state')).to_have_text('完了', timeout=6000)
    expect(row).to_contain_text('ライブラリで確認できます')


def test_ugoira_library_shows_pending_until_verification_finishes(widget_page):
    page, expect = widget_page
    page.goto(ORIGIN + '/verification-ugoira')
    notice = page.get_by_test_id('ugoira-library-notice')
    expect(notice).to_contain_text('確認中')
    expect(page.get_by_test_id('ugoira-read-1-gif')).to_have_count(0)
    assert page.request.post(ORIGIN + '/finish-ugoira-verification').ok
    expect(notice).not_to_contain_text('確認中')
    expect(page.get_by_test_id('ugoira-read-1-gif')).to_be_visible()


@pytest.mark.parametrize('open_method, close_method, next_focus', [
    ('keyboard', 'escape', 'failed-clear'),
    ('pointer', 'cancel', 'failed-clear'),
    ('keyboard', 'confirm', 'failed-refresh'),
])
def test_managed_failure_clear_restores_focus_after_dialog(
        widget_page, open_method, close_method, next_focus):
    page, expect = widget_page
    page.goto(ORIGIN + '/queue')
    page.wait_for_function('window.did_handshake === true')
    opener = page.get_by_test_id('failed-clear')
    if open_method == 'keyboard':
        opener.press('Enter')
    else:
        opener.click()
    cancel = page.get_by_role('button', name='キャンセル', exact=True)
    expect(cancel).to_be_focused()
    if close_method == 'escape':
        page.keyboard.press('Escape')
    elif close_method == 'cancel':
        cancel.click()
    else:
        page.get_by_test_id('managed-failed-clear-confirm').press('Enter')
    expect(cancel).to_be_hidden()
    if close_method == 'confirm':
        expect(opener).to_be_disabled()
    else:
        expect(opener).to_be_enabled()
    expect(page.get_by_test_id(next_focus)).to_be_focused(timeout=1500)


@pytest.mark.parametrize('close_method', ['cancel', 'escape'])
def test_queue_row_cancel_returns_focus(widget_page, close_method):
    page, expect = widget_page
    page.goto(ORIGIN + '/queue?regular=true')
    page.wait_for_function('window.did_handshake === true')
    opener = page.get_by_test_id('job-delete').first
    expect(page.get_by_test_id('queue-view')).to_contain_text('7/7')
    opener.click()
    cancel = page.get_by_role('button', name='キャンセル', exact=True)
    expect(cancel).to_be_focused()
    page.evaluate('''() => {
        window.closedFrameFocus = null;
        const observer = new MutationObserver(() => {
            if (document.querySelector('.q-dialog__inner')) return;
            observer.disconnect();
            requestAnimationFrame(() => window.closedFrameFocus =
                document.activeElement?.getAttribute('data-testid') || document.activeElement?.tagName);
        });
        observer.observe(document.body, {childList: true, subtree: true});
    }''')
    if close_method == 'cancel':
        cancel.click()
    else:
        page.keyboard.press('Escape')
    expect(cancel).to_be_hidden()
    expect(opener).to_be_visible()
    expect(opener).to_be_focused(timeout=1500)
    page.wait_for_function('window.closedFrameFocus !== null')
    assert page.evaluate('window.closedFrameFocus') == 'job-delete'


def test_queue_dialog_handles_removed_opener(widget_page):
    page, expect = widget_page
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.goto(ORIGIN + '/queue?regular=true')
    page.wait_for_function('window.did_handshake === true')
    opener = page.get_by_test_id('job-delete').first
    opener.click()
    cancel = page.get_by_role('button', name='キャンセル', exact=True)
    expect(cancel).to_be_focused()
    opener.evaluate('(element) => element.remove()')
    cancel.click()
    expect(cancel).to_be_hidden()
    expect(page.get_by_test_id('queue-select-mode')).to_be_focused()
    assert not errors


def test_queue_confirmation_returns_to_surviving_control(widget_page):
    page, expect = widget_page
    page.goto(ORIGIN + '/queue?regular=true')
    page.wait_for_function('window.did_handshake === true')
    opener = page.get_by_test_id('job-delete').first
    opener.click()
    page.get_by_test_id('job-delete-confirm').click()
    expect(opener).to_have_count(0)
    expect(page.get_by_test_id('queue-select-mode')).to_be_focused()


def test_managed_failure_clear_does_not_reclaim_focus_after_user_moves(widget_page):
    page, expect = widget_page
    page.goto(ORIGIN + '/queue?block=true')
    page.wait_for_function('window.did_handshake === true')
    opener = page.get_by_test_id('failed-clear')
    opener.press('Enter')
    page.get_by_test_id('managed-failed-clear-confirm').press('Enter')
    expect(page.get_by_test_id('managed-failed-clear-confirm')).to_be_hidden()
    search = page.get_by_placeholder('タイトル・IDで検索')
    search.focus()
    status = page.evaluate("async () => (await fetch('/release-delete', {method:'POST'})).status")
    assert status == 200
    expect(page.get_by_test_id('failed-count')).to_have_text('0件')
    page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
    expect(search).to_be_focused()


@pytest.mark.parametrize('close_method', ['button', 'escape'])
@pytest.mark.parametrize('origin, surface, close_target', [
    ('settings-opener', 'preferences-dialog', 'preferences-close-top'),
    ('history-opener', 'view-history-dialog', 'view-history-close'),
    ('automation-opener', 'automation-dialog', 'automation-close'),
    ('premium-opener', 'premium-activation-dialog', 'cancel'),
    ('novel-read-1-txt', 'novel-reader', 'novel-reader-close'),
])
def test_dialog_close_returns_to_its_opener(widget_page, origin, surface, close_target, close_method):
    page, expect = widget_page
    page.goto(ORIGIN + '/overlays')
    page.wait_for_function('window.did_handshake === true')
    opener = page.get_by_test_id(origin)
    opener.press('Enter')
    dialog = page.get_by_test_id(surface)
    expect(dialog).to_be_visible()
    button = (dialog.get_by_role('button', name='キャンセル', exact=True) if close_target == 'cancel'
              else page.get_by_test_id(close_target))
    if close_method == 'escape':
        # Visibility can precede Quasar's initial focus during the enter transition.
        page.wait_for_function("""id => document.querySelector('[data-testid="' + id + '"]')
                                      ?.contains(document.activeElement)""", arg=surface)
        page.keyboard.press('Escape')
    else:
        button.click()
    expect(dialog).to_be_hidden()
    expect(opener).to_be_focused(timeout=1500)


@pytest.mark.parametrize('opener_id, key', [
    ('test-card', 'Shift+F10'), ('test-card-menu-open', 'Enter'), ('test-card-menu-open', None),
])
def test_card_context_menu_escape_returns_to_the_actual_opener(widget_page, opener_id, key):
    page, expect = widget_page
    page.goto(ORIGIN + '/overlays')
    page.wait_for_function('window.did_handshake === true')
    opener = page.get_by_test_id(opener_id)
    if key is None:
        opener.click()
    else:
        opener.press(key)
    menu = page.get_by_test_id('test-card-menu')
    expect(menu).to_be_visible()
    page.get_by_test_id('test-card-menu-close-item').focus()
    page.keyboard.press('Escape')
    expect(menu).to_be_hidden()
    expect(opener).to_be_focused(timeout=1500)


def test_cancelled_mouse_press_does_not_poison_keyboard_menu_origin(widget_page):
    page, expect = widget_page
    page.goto(ORIGIN + '/overlays')
    page.wait_for_function('window.did_handshake === true')
    more = page.get_by_test_id('test-card-menu-open')
    more.hover()
    page.mouse.down()
    # Release elsewhere; no click on the More button occurred.
    page.mouse.move(850, 560)
    page.mouse.up()
    menu = page.get_by_test_id('test-card-menu')
    expect(menu).to_be_hidden()
    card = page.get_by_test_id('test-card')
    card.press('Shift+F10')
    expect(menu).to_be_visible()
    page.get_by_test_id('test-card-menu-close-item').focus()
    page.keyboard.press('Escape')
    expect(menu).to_be_hidden()
    expect(card).to_be_focused(timeout=1500)
    assert page.evaluate('document.activeElement.dataset.testid') == 'test-card'


def test_ranking_menu_dialog_returns_to_management_button(widget_page):
    page, expect = widget_page
    page.goto(ORIGIN + '/overlays')
    page.wait_for_function('window.did_handshake === true')
    opener = page.get_by_test_id('ranking-hide-manage')
    opener.press('Enter')
    page.get_by_test_id('ranking-hide-manage-open').click()
    close = page.get_by_test_id('ranking-hidden-close')
    expect(close).to_be_visible()
    close.click()
    expect(close).to_be_hidden()
    expect(opener).to_be_focused(timeout=1500)


@pytest.mark.parametrize('refresh', ['none', 'replace', 'remove'])
def test_player_close_returns_to_same_work_across_library_refresh(widget_page, refresh):
    page, expect = widget_page
    page.goto(ORIGIN + '/player')
    page.wait_for_function('window.did_handshake === true')
    opener = page.get_by_test_id('ugoira-read-1-gif')
    opener.press('Enter')
    close = page.get_by_test_id('ugoira-player-close')
    expect(close).to_be_visible()
    close.focus()
    if refresh != 'none':
        changed = page.get_by_test_id('ugoira-read-2-gif')
        old_id = changed.get_attribute('id')
        status = page.evaluate("""async drop => (await fetch('/refresh-player?drop=' + drop,
                                                           {method:'POST'})).status""", refresh == 'remove')
        assert status == 200
        expect(changed).not_to_have_attribute('id', old_id)
        if refresh == 'remove':
            expect(opener).to_have_count(0)
    expect(close).to_be_focused()
    close.click()
    expect(close).to_be_hidden()
    target = page.get_by_test_id('ugoira-library-refresh') if refresh == 'remove' else opener
    expect(target).to_be_focused(timeout=1500)


if __name__ == '__main__':
    _serve()
