"""Data-free browser coverage of settings opening focus and restoration."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import urlopen

import pytest


PORT = int(os.environ.get('PV_F2_4_PORT', '22464'))
ORIGIN = f'http://127.0.0.1:{PORT}'


def serve():
    from types import SimpleNamespace
    from nicegui import app, ui
    from pixivvault_nicegui.native_profile import NativeProfileSnapshot
    from pixivvault_nicegui.preferences import PreferencesSnapshot, SPECS
    from pixivvault_nicegui.ui.native_profile_view import NativeProfileView
    from pixivvault_nicegui.ui.automation_dialog import AutomationDialog
    from pixivvault_nicegui.ui.management_dialog import install_focus_recovery
    from pixivvault_nicegui.ui.preferences_view import PreferencesView
    from pixivvault_nicegui.ui.theme import CSS
    from pixivvault_nicegui.ui.view_history_view import ViewHistoryView

    class ReadOnlySettings:
        def snapshot(self):
            return PreferencesSnapshot(0, {spec.key: spec.default for spec in SPECS})

    class EmptyNativeProfile:
        def snapshot(self):
            return NativeProfileSnapshot(0)

    class EarlyChoice:
        def deactivate(self):
            pass

        def build(self, *, embedded):
            ui.input('読み取り専用テスト欄').props('readonly data-testid=fixture-focus-choice')

    startup_complete = {}

    @app.post('/fixture/promote-settings')
    async def promote_settings():
        startup_complete['apply']()
        return {}

    @app.get('/ready')
    def ready():
        return 'ready'

    @ui.page('/fixture/ranking')
    def ranking():
        from pixivvault_nicegui.ui.personal_ranking_view import PersonalRankingView
        from test_y_ranking_personal_20261118 import make

        ui.add_css(CSS)
        ui.dark_mode()
        services, _ = make()
        ui.context.client.on_delete(services.close)
        view = PersonalRankingView(services, initially_active=True)
        view.open_with_tag('fixture')

    @ui.page('/')
    def page(transition_ms: int = 300, native: bool = False, delay_heading: bool = False,
             early_choice: bool = False, startup_pending: bool = False):
        ui.add_css(CSS)
        if delay_heading:
            # Inject a real visibility/rendering delay, not a focus call/removal.
            # The existing QDialog remains intact; only its preferred target is
            # temporarily unavailable at the first native autofocus attempt.
            ui.add_css('''
                @keyframes test-preferences-heading-render {
                    from { visibility: hidden; }
                    to { visibility: visible; }
                }
                .pv-preferences-top .pv-dialog-title {
                    animation: test-preferences-heading-render 620ms steps(1,end) both;
                }
            ''')
        if early_choice:
            # Preserve the real late QDialog show event without making the
            # pointer coordinate move midway through the input gesture.
            ui.add_css('.q-dialog__inner,.q-dialog__inner > * { transition:none !important; }')
        ui.dark_mode().enable()
        install_focus_recovery(ui.context.client)

        def observe(dialog, name):
            if transition_ms != 300:
                dialog.props(f'transition-duration={transition_ms}')
            for event in ('before-show', 'show', 'before-hide', 'hide'):
                dialog.on(event, js_handler=(
                    '() => window.recordPVDialog?.('
                    f'{json.dumps(name)}, {json.dumps(event)})'
                ))

        preferences = None

        def open_preferences(*, focus_key=None):
            nonlocal preferences
            if preferences is None:
                profile = NativeProfileView(EmptyNativeProfile()) if native else None
                preferences = PreferencesView(ReadOnlySettings(), enabled_keys={'external_viewer_path'},
                                              pixiv_actions_mode='preferences', native_profile=profile,
                                              following_sync=EarlyChoice() if early_choice else None)
                if startup_pending:
                    generation = object()
                    permission = None
                    latest = ReadOnlySettings()
                    values = {spec.key: spec.default for spec in SPECS}
                    values['external_viewer_path'] = 'S:/fixture/viewer.exe'
                    latest.snapshot = lambda: PreferencesSnapshot(1, values)
                    preferences.readonly_reason = '保存データを確認中です。確認が終わるまで設定は閲覧のみになります'
                    preferences.startup_permission = lambda: permission
                    preferences.startup_options = lambda: {
                        'native_profile': NativeProfileView(EmptyNativeProfile()),
                        'create_backup': lambda _destination: None,
                        'pick_backup_folder': lambda: None,
                        'export_legacy': lambda: None,
                        'export_metadata': lambda: None,
                    }

                    def promote():
                        nonlocal permission
                        permission = generation
                        preferences.sync_startup_editing(
                            permission, store=latest, enabled_keys={'external_viewer_path'}, reason='')

                    startup_complete['apply'] = promote
                observe(preferences.dialog, 'preferences-dialog')
            preferences.open(focus_key=focus_key)

        with ui.column().classes('pv-shell'):
            with ui.row().classes('pv-header'):
                settings_button = ui.button(icon='settings', on_click=open_preferences).classes('pv-hbtn').props(
                    'flat round data-testid=preferences-open aria-label=設定')
                history_button = ui.button('閲覧履歴').props('data-testid=view-history-open')
                automation_button = ui.button('自動処理').props('data-testid=automation-open')
                ui.button('設定の入力欄へ', on_click=lambda: open_preferences(
                    focus_key='external_viewer_path')).props('data-testid=preferences-input-opener')
            with ui.column().classes('pv-content') as root:
                async def history_rows():
                    return []

                history = ViewHistoryView(
                    SimpleNamespace(root=root, active=True, services=SimpleNamespace(),
                                    state=SimpleNamespace(generation=0)),
                    SimpleNamespace(view_history=history_rows))
                observe(history.dialog, 'view-history-dialog')
                history_button.on_click(history.open)

                automation = AutomationDialog(SimpleNamespace(
                    client=ui.context.client, closed=False,
                    services=SimpleNamespace(managed_schedule_runner=None, managed_scheduler=None,
                        managed_downloads=None, shared_log=SimpleNamespace(snapshot=lambda: ()),
                        following_sync=None),
                    get_recovery_view=None, request_status_view=None,
                    _tab_available=lambda key: key == 'scheduler'),
                    automation_button, settings_button)
                # Enable the real scheduler tab without a runner or a backing store.
                automation.views['scheduler'] = SimpleNamespace(
                    set_detail_active=lambda _: None, update_automation_controls=lambda *_, **__: None)
                automation.build_status()

                def open_automation():
                    automation.open()
                    if not getattr(automation.dialog, '_pv_test_observed', False):
                        observe(automation.dialog, 'automation-dialog')
                        automation.dialog._pv_test_observed = True

                automation_button.on_click(open_automation)

    ui.run(host='127.0.0.1', port=PORT, reload=False, show=False, favicon='data:,')


@pytest.fixture(scope='module')
def browser(tmp_path_factory):
    pw = pytest.importorskip('playwright.sync_api')
    scratch = tmp_path_factory.mktemp('preferences-surface')
    repo_src = Path(os.environ.get('PV_F2_4_SRC', Path(__file__).resolve().parents[1] / 'src'))
    env = dict(os.environ, PYTHONPATH=str(repo_src), PYTHONDONTWRITEBYTECODE='1',
               NICEGUI_STORAGE_PATH=str(scratch / 'nicegui'), HOME=str(scratch),
               APPDATA=str(scratch / 'roaming'), LOCALAPPDATA=str(scratch / 'local'),
               TEMP=str(scratch), TMP=str(scratch))
    env.pop('PYTEST_CURRENT_TEST', None)
    with socket.socket() as guard:
        guard.bind(('127.0.0.1', PORT))
    with pw.sync_playwright() as runner, (scratch / 'server.log').open('w+', encoding='utf-8') as log:
        override = os.environ.get('PV_F2_4_BROWSER')
        executable = Path(override or runner.chromium.executable_path)
        if not executable.is_file():
            pytest.skip(f'Browser not available: {executable}')
        server = subprocess.Popen([sys.executable, '-B', str(Path(__file__).resolve())],
                                  cwd=scratch, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and server.poll() is None:
                try:
                    with urlopen(ORIGIN + '/ready', timeout=.25) as response:
                        if response.status == 200:
                            break
                except (TimeoutError, URLError):
                    time.sleep(.1)
            else:
                log.seek(0)
                pytest.fail('Isolated browser harness did not start:\n' + log.read())
            with runner.chromium.launch(executable_path=executable, headless=True, env=env,
                    args=['--disable-background-networking', '--no-proxy-server',
                          '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1']) as chromium:
                yield chromium
        finally:
            if server.poll() is None:
                server.terminate()
                server.wait(timeout=10)


@pytest.fixture
def page(browser):
    with browser.new_context(viewport={'width': 1600, 'height': 900}, color_scheme='dark',
                             service_workers='block') as context:
        context.route('**/*', lambda route: route.continue_()
                      if route.request.url.startswith(ORIGIN + '/') else route.abort())
        context.route_web_socket('**/*', lambda route: route.connect_to_server()
                                 if route.url.startswith('ws' + ORIGIN[4:] + '/') else route.close())
        page = context.new_page()
        page.set_default_timeout(4000)
        page.add_init_script('''(() => {
            window.pvDialogEvents = [];
            window.pvFocusState = element => ({
                tag: element?.tagName ?? null,
                testid: element?.getAttribute('data-testid') ?? null,
                name: element?.getAttribute('aria-label') ?? null,
                role: element?.getAttribute('role') ?? null,
                id: element?.id ?? null,
                tabIndex: element?.tabIndex ?? null,
                same: element === window.pvDialogOrigin,
            });
            window.recordPVDialog = (dialog, stage) => {
                const surface = document.querySelector('[data-testid="' + dialog + '"]');
                const heading = document.getElementById(surface?.getAttribute('aria-labelledby'));
                window.pvDialogEvents.push({at: performance.now(), dialog, stage,
                    active: window.pvFocusState(document.activeElement),
                    headingVisible: heading?.checkVisibility({visibilityProperty: true}) ?? null});
            };
            document.addEventListener('focusin', event => window.recordPVDialog('document','focusin'));
            document.addEventListener('pointerdown', event => window.pvDialogEvents.push({
                at: performance.now(), dialog: 'document', stage: 'pointerdown', trusted: event.isTrusted,
                testid: event.target.closest('[data-testid]')?.getAttribute('data-testid') ?? null,
            }), true);
        })();''')
        yield page


def _sample(page, surface):
    return page.evaluate('''surface => {
        const dialog = document.querySelector('[data-testid="' + surface + '"]');
        const active = document.activeElement;
        const label = document.getElementById(dialog?.getAttribute('aria-labelledby'));
        return {active: window.pvFocusState(active), inside: dialog?.contains(active) ?? false,
                label: window.pvFocusState(label), labelFocusable: label?.hasAttribute('tabindex'),
                labelRendered: !!label?.checkVisibility(), labelCorner: label?.getBoundingClientRect()?.top,
                scroll: dialog?.querySelector('.pv-preferences-content')?.scrollTop ?? null,
                count: [...document.querySelectorAll('[role=dialog]')].filter(x => x.checkVisibility()).length};
    }''', surface)


def _record(case, **values):
    evidence = os.environ.get('PV_F2_4_EVIDENCE')
    if evidence:
        with Path(evidence).open('a', encoding='utf-8') as out:
            print(json.dumps({'case': case, **values}, ensure_ascii=False), file=out)


def test_d3_startup_promotion_preserves_dialog_focus_scroll_and_disclosure(page):
    from playwright.sync_api import expect

    page.goto(ORIGIN + '/?startup_pending=true')
    page.wait_for_function('window.did_handshake === true')
    page.get_by_test_id('preferences-open').click()
    dialog = page.get_by_test_id('preferences-dialog')
    viewer_input = dialog.get_by_role('textbox', name='外部ビューアの実行ファイル')
    expect(viewer_input).to_be_disabled()
    backup = dialog.get_by_test_id('preferences-backup-create')
    metadata_export = dialog.get_by_test_id('preferences-export-metadata')
    expect(backup).to_be_disabled()
    expect(metadata_export).to_be_disabled()
    details = dialog.get_by_test_id('preferences-network-details').locator('[aria-expanded]').first
    details.click()
    expect(details).to_have_attribute('aria-expanded', 'true')
    details.focus()
    page.evaluate('window.d3Focused = document.activeElement')
    before = _sample(page, 'preferences-dialog')
    assert before['scroll'] > 0
    assert page.request.post(ORIGIN + '/fixture/promote-settings').ok
    expect(viewer_input).to_be_enabled()
    expect(viewer_input).to_have_value('S:/fixture/viewer.exe')
    expect(backup).to_be_enabled()
    expect(metadata_export).to_be_enabled()
    expect(details).to_have_attribute('aria-expanded', 'true')
    assert page.evaluate('document.activeElement === window.d3Focused')
    after = _sample(page, 'preferences-dialog')
    assert after['scroll'] == before['scroll'] and after['count'] == before['count'] == 1
    _record('d3-startup-promotion', before=before, after=after)


@pytest.mark.parametrize('theme', ['dark', 'light'])
def test_d3_ranking_condition_keyboard_and_borrowed_r18(page, theme):
    from playwright.sync_api import expect

    page.emulate_media(color_scheme=theme)
    page.goto(ORIGIN + '/fixture/ranking')
    page.wait_for_function('window.did_handshake === true')
    page.get_by_test_id('personal-filter-toggle').click()
    field = page.get_by_role('textbox', name='含むタグ')
    field.fill('混在')
    field.dispatch_event('keydown', dict(key='Enter', code='Enter', isComposing=True))
    expect(field).to_have_value('混在')
    field.press('Enter')
    expect(field).to_have_value('')
    field.evaluate('''(node, text) => {
        const payload = new DataTransfer();
        payload.setData('text/plain', text);
        node.dispatchEvent(new ClipboardEvent('paste', {bubbles: true, cancelable: true, clipboardData: payload}));
    }''', '混在\nTag\ntag')
    expect(page.get_by_test_id('personal-remove-condition-tag')).to_have_count(3)
    remove = page.get_by_role('button', name='Tag を解除', exact=True)
    remove.focus()
    remove.press('Enter')
    expect(field).to_be_focused()
    expect(page.get_by_test_id('personal-remove-condition-tag')).to_have_count(2)
    field.press('Escape')
    expect(field).to_be_visible()
    r18 = page.get_by_role('switch', name='R-18')
    expect(r18).to_be_disabled()
    expect(r18).to_have_accessible_description('借用検索（原 API）では R-18 絞り込みが適用されません')


@pytest.mark.parametrize('method,close_action', [('pointer', 'button'), ('keyboard', 'escape')])
@pytest.mark.parametrize('opener_id,surface,close_id', [
    ('preferences-open', 'preferences-dialog', 'preferences-close-top'),
    ('view-history-open', 'view-history-dialog', 'view-history-close'),
    ('automation-open', 'automation-dialog', 'automation-close'),
])
def test_dialog_initial_focus_and_exact_return(page, opener_id, surface, close_id, method, close_action):
    from playwright.sync_api import expect

    page.goto(ORIGIN + '/?native=true')
    page.wait_for_function('window.did_handshake === true')
    opener = page.get_by_test_id(opener_id)
    opener.focus()
    opener.evaluate('e => window.pvDialogOrigin = e')
    if method == 'pointer':
        opener.click()
    else:
        opener.press('Enter')
    dialog = page.get_by_test_id(surface)
    expect(dialog).to_be_visible()
    # UC5 sampled once Quasar's enter transition and widget mounting had completed.
    page.wait_for_timeout(800)
    snap = _sample(page, surface)
    # Escape is only useful if the focus was inside the persistent dialog.
    if close_action == 'button' or not snap['inside']:
        page.get_by_test_id(close_id).click()
    else:
        page.keyboard.press('Escape')
    expect(dialog).to_be_hidden()
    expect(opener).to_be_focused(timeout=1500)
    final = _sample(page, surface)
    events = page.evaluate('window.pvDialogEvents')
    _record(f'{surface}-{method}', during=snap, after=final, events=events)
    assert snap['inside'], (snap, events)
    if surface == 'view-history-dialog':
        assert snap['active']['testid'] == 'view-history-close', snap
    elif surface == 'automation-dialog':
        assert snap['active']['testid'] == 'automation-scheduler', snap
    assert final['active']['same'], final



@pytest.mark.parametrize('method', ['pointer', 'keyboard'])
def test_delayed_heading_does_not_leave_focus_on_body(page, method):
    from playwright.sync_api import expect

    page.goto(ORIGIN + '/?native=true&delay_heading=true')
    page.wait_for_function('window.did_handshake === true')
    opener = page.get_by_test_id('preferences-open')
    opener.focus()
    opener.evaluate('e => window.pvDialogOrigin = e')
    opener.click() if method == 'pointer' else opener.press('Enter')
    dialog = page.get_by_test_id('preferences-dialog')
    expect(dialog).to_be_visible()
    page.wait_for_timeout(800)
    during = _sample(page, 'preferences-dialog')
    if method == 'keyboard' and during['inside']:
        page.keyboard.press('Escape')
    else:
        page.get_by_test_id('preferences-close-top').click()
    expect(dialog).to_be_hidden()
    expect(opener).to_be_focused(timeout=1500)
    after = _sample(page, 'preferences-dialog')
    events = page.evaluate('window.pvDialogEvents')
    _record(f'delayed-heading-{method}', during=during, after=after, events=events)
    assert during['labelRendered'] and during['labelFocusable'], during
    assert during['inside'], (during, events)
    assert after['active']['same'], after



def test_late_show_does_not_steal_an_early_trusted_control_choice(page):
    from playwright.sync_api import expect

    page.goto(ORIGIN + '/?native=true&transition_ms=2200&delay_heading=true&early_choice=true')
    page.wait_for_function('window.did_handshake === true')
    opener = page.get_by_test_id('preferences-open')
    opener.focus()
    opener.evaluate('el => window.pvDialogOrigin = el')
    opener.click()
    dialog = page.get_by_test_id('preferences-dialog')
    choice = dialog.locator('input[data-testid="fixture-focus-choice"], [data-testid="fixture-focus-choice"] input')
    choice.evaluate('element => window.pvChosenControl = element')
    # Resolve a genuine hit position while Quasar's transition is still
    # running. Do not force focus, dispatch events, or change a saved setting.
    page.wait_for_function('''() => {
        const node = window.pvChosenControl;
        if (!node) return false;
        const r = node.getBoundingClientRect();
        return node.contains(document.elementFromPoint((r.left + r.right) / 2, (r.top + r.bottom) / 2));
    }''')
    hit = choice.bounding_box()
    page.mouse.click(hit['x'] + hit['width'] / 2, hit['y'] + hit['height'] / 2)
    _record('early-input-gesture', box=hit, actual=_sample(page,'preferences-dialog'),
            events=page.evaluate('window.pvDialogEvents'))
    expect(choice).to_be_focused()
    page.wait_for_function('''() => window.pvDialogEvents.some(
        event => event.dialog === 'preferences-dialog' && event.stage === 'show')''')
    expect(choice).to_be_focused()
    events = page.evaluate('window.pvDialogEvents')
    pointer = next(event for event in events if event['stage'] == 'pointerdown'
                   and event.get('testid') == 'fixture-focus-choice')
    shown = next(event for event in events if event['dialog'] == 'preferences-dialog'
                 and event['stage'] == 'show')
    during = _sample(page, 'preferences-dialog')
    page.keyboard.press('Escape')
    expect(dialog).to_be_hidden()
    expect(opener).to_be_focused(timeout=2000)
    after = _sample(page, 'preferences-dialog')
    _record('early-trusted-control', during=during, after=after, events=events,
            pointer=pointer, shown=shown)
    assert pointer['trusted'] and pointer['at'] < shown['at'], (pointer, shown)
    assert after['active']['same']


def test_explicit_settings_input_is_not_overridden_by_initial_focus(page):
    from playwright.sync_api import expect

    page.goto(ORIGIN + '/?native=true')
    page.wait_for_function('window.did_handshake === true')
    opener = page.get_by_test_id('preferences-input-opener')
    opener.focus()
    opener.evaluate('el => window.pvDialogOrigin = el')
    opener.press('Enter')
    dialog = page.get_by_test_id('preferences-dialog')
    expect(dialog).to_be_visible()
    page.wait_for_function('''() => window.pvDialogEvents.some(
        event => event.dialog === 'preferences-dialog' && event.stage === 'show')''')
    target = dialog.locator('input[data-testid="preference-external_viewer_path"], '
                           '[data-testid="preference-external_viewer_path"] input')
    expect(target).to_be_focused()
    during = _sample(page, 'preferences-dialog')
    page.keyboard.press('Escape')
    expect(dialog).to_be_hidden()
    expect(opener).to_be_focused(timeout=1500)
    after = _sample(page, 'preferences-dialog')
    events = page.evaluate('window.pvDialogEvents')
    _record('explicit-input', during=during, after=after, events=events)
    assert after['active']['same']



if __name__ == '__main__':
    serve()
