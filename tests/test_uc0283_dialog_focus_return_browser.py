"""UC-0283 regression suite: dialog dismissal focus return under real-world timing,
re-rendering, and WebView2/UIA focus conditions across the product."""

import asyncio
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from types import SimpleNamespace
from urllib.error import URLError
from urllib.request import urlopen

import pytest


def _serve(port: int):
    from nicegui import app, ui
    from pixivvault_nicegui.duplicate_inspection import DuplicateGroup, DuplicatePage, DuplicateScan, QuarantinePlan
    from pixivvault_nicegui.failed_records_state import FailureRecord
    from pixivvault_nicegui.job_service import JobService
    from pixivvault_nicegui.preferences import PreferencesSnapshot, SPECS
    from pixivvault_nicegui.ui.action_controls import dialog_actions, dialog_card, secondary_button
    from pixivvault_nicegui.ui.duplicate_view import DuplicateView
    from pixivvault_nicegui.ui.failed_records_view import FailedRecordsView
    from pixivvault_nicegui.ui.job_views import QueueView
    from pixivvault_nicegui.ui.management_dialog import focus_after_dialog, install_focus_recovery, managed_dialog
    from pixivvault_nicegui.ui.preferences_view import PreferencesView
    from pixivvault_nicegui.ui.ranking_card_menus import RankingCardMenus
    from pixivvault_nicegui.ui.theme import CSS

    @app.get('/ready')
    def ready():
        return 'ready'

    state = {}

    @app.post('/queue/rebuild')
    def queue_rebuild():
        view = state.get('queue_view')
        if view is not None:
            view._rows_signature = None
            view.refresh()
        return {'ok': True}

    @app.post('/queue/drop-first')
    def queue_drop_first():
        jobs = state.get('queue_jobs')
        view = state.get('queue_view')
        if jobs is not None and view is not None:
            snap = jobs.snapshot()
            if snap:
                jobs.control(snap[0].job_id, 'delete')
                view.refresh()
        return {'ok': True}

    @ui.page('/queue-multi')
    async def queue_multi(count: int = 2):
        def complete(_job, context):
            context.progress(7, 7)
            return 'ok'

        jobs = JobService(complete)
        app.on_shutdown(jobs.close)
        for index in range(1, count + 1):
            jobs.enqueue('demo', str(index), title=f'既存履歴 {index}')
        async with asyncio.timeout(5):
            while any(job.state != 'done' for job in jobs.snapshot()):
                await asyncio.sleep(0.01)

        ui.add_css(CSS)
        install_focus_recovery(ui.context.client)
        with ui.column().classes('pv-shell'):
            with ui.column().classes('pv-content'):
                view = QueueView(SimpleNamespace(jobs=jobs, artworks=(), queue_log=None), failed_only=False)
        state['queue_jobs'] = jobs
        state['queue_view'] = view

    @app.post('/plain/rebuild')
    def plain_rebuild():
        render = state.get('plain_render')
        if callable(render):
            render()
        return {'ok': True}

    @ui.page('/dialog-timing')
    def dialog_timing():
        ui.add_css(CSS)
        install_focus_recovery(ui.context.client)
        with ui.column().classes('pv-shell'):
            with ui.column().classes('pv-content'):
                # 1. Closing race: focus_after_dialog called while dialog is still in its 150ms leave transition
                race_host = ui.column()
                race_opener_box = {}
                with managed_dialog(focus_after_update=True).props(
                    'transition-duration=150 data-testid=race-dialog'
                ) as race_dialog, dialog_card('Race confirm'):
                    def close_with_race():
                        race_dialog.close()
                        focus_after_dialog(
                            ui.context.client,
                            '[data-testid=race-opener]',
                        )
                    with dialog_actions():
                        secondary_button('キャンセル', close_with_race, testid='race-cancel').props('autofocus')

                def render_race_opener():
                    race_host.clear()
                    with race_host:
                        btn = ui.button('レース起点', on_click=race_dialog.open).props(
                            'data-testid=race-opener data-pv-focus-key=race-opener-key'
                        )
                        race_opener_box['btn'] = btn
                render_race_opener()

                @app.post('/race/rebuild')
                def race_rebuild():
                    render_race_opener()
                    return {'ok': True}

                # 2. Plain managed_dialog() without explicit return_focus, with dynamic trigger rebuild
                plain_host = ui.column()
                with managed_dialog().props(
                    'no-refocus transition-duration=150 data-testid=plain-dialog'
                ) as plain_dialog, dialog_card('Plain confirm'):
                    with dialog_actions():
                        secondary_button('キャンセル', plain_dialog.close, testid='plain-cancel').props('autofocus')

                def render_plain_opener():
                    plain_host.clear()
                    with plain_host:
                        ui.button('通常起点', on_click=plain_dialog.open).props(
                            'data-testid=plain-opener data-pv-focus-key=plain-opener-key'
                        )
                render_plain_opener()
                state['plain_render'] = render_plain_opener

    @ui.page('/settings-dialogs')
    def settings_dialogs():
        ui.add_css(CSS)
        install_focus_recovery(ui.context.client)

        class ReadOnlyStore:
            def snapshot(self):
                return PreferencesSnapshot(0, {spec.key: spec.default for spec in SPECS})

        visual_cleared = {'done': False}

        class VisualStub:
            def visual_preference_status(self):
                return {
                    'phase': 'idle',
                    'automatic': False,
                    'worker_available': True,
                    'can_clear': not visual_cleared['done'],
                    'clear_target': None if visual_cleared['done'] else 'gen-1',
                    'error': None,
                    'indexed': 0 if visual_cleared['done'] else 3,
                    'pending': 0,
                    'generation': 1,
                    'waiting_for_lease': False,
                }

            def clear_visual_preference(self, _expected):
                visual_cleared['done'] = True

            def start_visual_preference(self):
                pass

            def pause_visual_preference(self):
                pass

        class DesktopStub:
            protocol = object()

            def protocol_registration_available(self):
                return True

            def set_uri_registration(self, _enabled, confirmed=False):
                return confirmed

        with ui.column().classes('pv-shell'):
            with ui.column().classes('pv-content'):
                prefs = PreferencesView(
                    ReadOnlyStore(),
                    visual_service=VisualStub(),
                    desktop=DesktopStub(),
                )
                ui.button('設定を開く', on_click=prefs.open).props('data-testid=open-prefs')
                ranking = RankingCardMenus()
                ranking.active, ranking.closed = True, False
                ranking.services = SimpleNamespace()
                ranking._build_hide_manager()
                ranking._build_hide_status()

    @ui.page('/failed-records')
    async def failed_records_page():
        ui.add_css(CSS)
        install_focus_recovery(ui.context.client)
        records = [
            FailureRecord('101', 'u1', '失敗作品A', 'illust', 'HTTP 404', '2026-12-01', 1),
            FailureRecord('102', 'u2', '失敗作品B', 'illust', 'HTTP 500', '2026-12-02', 1),
        ]

        class ServicesStub:
            data_mode = 'managed'
            failed_records_available = True
            failed_record_removal_available = True
            jobs = None
            visible_save_jobs = None

            async def read_failed_records_view(self):
                return SimpleNamespace(records=tuple(records))

            def dismiss_failed_records(self, _snapshot, selected):
                remove_ids = {item.work_id for item in selected}
                records[:] = [item for item in records if item.work_id not in remove_ids]

        with ui.column().classes('pv-shell'):
            with ui.column().classes('pv-content'):
                view = FailedRecordsView(ServicesStub())
                view.set_active(True)
                view.request_refresh()

    @ui.page('/duplicate-dialogs')
    async def duplicate_dialogs_page():
        ui.add_css(CSS)
        install_focus_recovery(ui.context.client)

        item_a1 = DuplicatePage('10', 1, 'author-1', '作者1', 'r1', 'h1', 'i1', 100, 100, 1000, None, 'managed', 'a1.png')
        item_a2 = DuplicatePage('10', 2, 'author-1', '作者1', 'r2', 'h2', 'i2', 100, 100, 900, None, 'managed', 'a2.png')
        item_b1 = DuplicatePage('20', 1, 'author-2', '作者2', 'r3', 'h3', 'i3', 100, 100, 1000, None, 'managed', 'b1.png')
        item_b2 = DuplicatePage('20', 2, 'author-2', '作者2', 'r4', 'h4', 'i4', 100, 100, 900, None, 'managed', 'b2.png')
        groups_data = [
            DuplicateGroup('g1', 'author-1', '作者1', (item_a1, item_a2), ((0, 1, 1),)),
            DuplicateGroup('g2', 'author-2', '作者2', (item_b1, item_b2), ((0, 1, 1),)),
        ]
        trash_moves = [
            ('op-1', 'committed', 1, 1),
            ('op-2', 'committed', 2, 1),
        ]

        class DupSourceStub:
            def scan(self):
                return DuplicateScan(
                    scan_id='scan-1',
                    snapshot_sha256='snap-1',
                    groups=tuple(groups_data),
                    scanned_files=4,
                    unreadable=(),
                    skipped_authors=(),
                )

            def plan(self, scan_result, selected, _query=''):
                chosen = []
                chosen_groups = []
                for group in groups_data:
                    keys = selected.get(group.group_id, frozenset())
                    items = [item for item in group.items if item.key in keys]
                    if items:
                        chosen.extend(items)
                        chosen_groups.append(group)
                return QuarantinePlan(
                    scan_id=scan_result.scan_id,
                    snapshot_sha256=scan_result.snapshot_sha256,
                    items=tuple(chosen),
                    remaining=tuple((g.group_id, 1) for g in chosen_groups),
                    mutation_allowed=True,
                    blocked_reason='',
                    state_revision='rev-1',
                    groups=tuple(chosen_groups),
                )

            def quarantine_snapshot(self):
                return SimpleNamespace(
                    state='ready',
                    location=None,
                    copy_count=len(trash_moves),
                    copy_bytes=1000,
                    purgeable_count=len(trash_moves),
                    purgeable_bytes=1000,
                    total_bytes=1000,
                    excluded_pages=len(trash_moves),
                    missing_count=0,
                    corrupt_count=0,
                    unconfirmed_count=0,
                )

            def recoverable_moves(self):
                return tuple(trash_moves)

            def restore_move(self, op_id, expected_revision=None):
                trash_moves[:] = [row for row in trash_moves if row[0] != op_id]
                return SimpleNamespace(restored=1, skipped=0)

        with ui.column().classes('pv-shell'):
            with ui.column().classes('pv-content'):
                view = DuplicateView(DupSourceStub())
                view.set_active(True)
                await view.scan()
                view.set_mode('near')
                view.toggle('g1', '10:2', True, view.selection_revision)
                view.toggle('g2', '20:2', True, view.selection_revision)
                state['dup_view'] = view

        @app.post('/dup/rebuild')
        def dup_rebuild():
            dup = state.get('dup_view')
            if dup is not None:
                with dup.client:
                    dup.render()
                    dup.sync()
            return {'ok': True}

        @app.post('/dup/rebuild-trash')
        def dup_rebuild_trash():
            dup = state.get('dup_view')
            if dup is not None:
                with dup.client:
                    dup._render_trash()
                    dup.sync()
            return {'ok': True}

    ui.run(host='127.0.0.1', port=port, reload=False, show=False, favicon='data:,')


@pytest.fixture(scope='module')
def browser_harness(tmp_path_factory):
    playwright = pytest.importorskip('playwright.sync_api')
    scratch = tmp_path_factory.mktemp('uc0283-focus')
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
    origin = f'http://127.0.0.1:{port}'
    src = Path(__file__).resolve().parents[1] / 'src'
    pythonpath = os.pathsep.join(filter(None, (os.environ.get('PV_OFFLINE_GUARD'), str(src))))
    env = dict(
        os.environ,
        PYTHONPATH=pythonpath,
        PYTHONDONTWRITEBYTECODE='1',
        NICEGUI_STORAGE_PATH=str(scratch / 'nicegui'),
        NICEGUI_SCREEN_TEST_PORT=str(port),
        HOME=str(scratch),
        APPDATA=str(scratch / 'roaming'),
        LOCALAPPDATA=str(scratch / 'local'),
        TEMP=str(scratch),
        TMP=str(scratch),
    )
    with playwright.sync_playwright() as runner:
        if not Path(runner.chromium.executable_path).is_file():
            pytest.skip('Playwright Chromium is unavailable')
        with (scratch / 'server.log').open('w+', encoding='utf-8') as log:
            server = subprocess.Popen(
                [sys.executable, '-B', str(Path(__file__).resolve()), str(port)],
                cwd=scratch,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            try:
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline and server.poll() is None:
                    try:
                        with urlopen(origin + '/ready', timeout=0.25) as response:
                            if response.status == 200:
                                break
                    except (TimeoutError, URLError):
                        time.sleep(0.1)
                else:
                    log.seek(0)
                    pytest.fail('UC-0283 harness did not start:\n' + log.read())
                with runner.chromium.launch(
                    executable_path=runner.chromium.executable_path,
                    headless=True,
                    env=env,
                    args=[
                        '--disable-background-networking',
                        '--no-proxy-server',
                        '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
                    ],
                ) as chromium:
                    yield chromium, origin
            finally:
                if server.poll() is None:
                    server.terminate()
                    server.wait(timeout=10)


@pytest.fixture
def page_ctx(browser_harness):
    from playwright.sync_api import expect

    chromium, origin = browser_harness
    with chromium.new_context(
        viewport={'width': 1100, 'height': 760},
        reduced_motion='no-preference',
        service_workers='block',
    ) as context:
        context.route(
            '**/*',
            lambda route: route.continue_() if route.request.url.startswith(origin + '/') else route.abort(),
        )
        context.route_web_socket(
            '**/*',
            lambda route: route.connect_to_server()
            if route.url.startswith('ws' + origin[4:] + '/')
            else route.close(),
        )
        page = context.new_page()
        page.set_default_timeout(5000)
        yield page, origin, expect


@pytest.mark.parametrize('close_method', ['cancel', 'escape'])
def test_queue_cancel_restores_focus_when_document_has_focus_false(page_ctx, close_method):
    """WebView2/UIA condition: document.hasFocus() is false when confirmation closes."""
    page, origin, expect = page_ctx
    page.goto(origin + '/queue-multi?count=1')
    page.wait_for_function('window.did_handshake === true')
    opener = page.get_by_test_id('job-delete').first
    job_id = opener.get_attribute('data-job-id')
    page.evaluate('() => { document.hasFocus = () => false; }')
    opener.click()
    cancel = page.get_by_role('button', name='キャンセル', exact=True)
    expect(cancel).to_be_visible()
    if close_method == 'cancel':
        cancel.click()
    else:
        page.keyboard.press('Escape')
    expect(cancel).to_be_hidden()
    expect(page.locator(f'[data-testid=job-delete][data-job-id="{job_id}"]')).to_be_focused(timeout=1500)
    page.wait_for_timeout(300)
    expect(page.locator(f'[data-testid=job-delete][data-job-id="{job_id}"]')).to_be_focused()


def test_queue_cancel_restores_focus_after_row_rebuild_during_and_after_dialog(page_ctx):
    """Periodic 2s refresh recreates the row while dialog is open and right after cancel."""
    page, origin, expect = page_ctx
    page.goto(origin + '/queue-multi?count=2')
    page.wait_for_function('window.did_handshake === true')
    opener = page.get_by_test_id('job-delete').first
    job_id = opener.get_attribute('data-job-id')
    old_id = opener.get_attribute('id')
    opener.click()
    cancel = page.get_by_role('button', name='キャンセル', exact=True)
    expect(cancel).to_be_focused()
    assert page.request.post(origin + '/queue/rebuild').ok
    same_btn = page.locator(f'[data-testid=job-delete][data-job-id="{job_id}"]')
    expect(same_btn).not_to_have_attribute('id', old_id)
    cancel.click()
    expect(cancel).to_be_hidden()
    expect(same_btn).to_be_focused(timeout=1500)

    # Another periodic rebuild after focus has returned must keep focus on the same action button.
    mid_id = same_btn.get_attribute('id')
    assert page.request.post(origin + '/queue/rebuild').ok
    expect(same_btn).not_to_have_attribute('id', mid_id)
    expect(same_btn).to_be_focused(timeout=1500)


def test_queue_delete_target_gone_focuses_next_row(page_ctx):
    """Deleting a row (or target vanishing during dialog) moves focus to the next row."""
    page, origin, expect = page_ctx
    page.goto(origin + '/queue-multi?count=2')
    page.wait_for_function('window.did_handshake === true')
    buttons = page.get_by_test_id('job-delete')
    first_id = buttons.nth(0).get_attribute('data-job-id')
    second_id = buttons.nth(1).get_attribute('data-job-id')
    buttons.nth(0).click()
    page.get_by_test_id('job-delete-confirm').click()
    expect(page.locator(f'[data-testid=job-delete][data-job-id="{first_id}"]')).to_have_count(0)
    expect(page.locator(f'[data-testid=job-delete][data-job-id="{second_id}"]')).to_be_focused(timeout=1500)


def test_focus_after_dialog_waits_for_closing_transition(page_ctx):
    """focus_after_dialog must not give up when called while a 150ms leave transition is active."""
    page, origin, expect = page_ctx
    page.goto(origin + '/dialog-timing')
    page.wait_for_function('window.did_handshake === true')
    opener = page.get_by_test_id('race-opener')
    old_id = opener.get_attribute('id')
    # Open unfocused (like UIA Invoke) and rebuild opener while dialog is open.
    opener.evaluate('el => el.click()')
    cancel = page.get_by_test_id('race-cancel')
    expect(cancel).to_be_visible()
    assert page.request.post(origin + '/race/rebuild').ok
    expect(page.get_by_test_id('race-opener')).not_to_have_attribute('id', old_id)
    cancel.click()
    expect(cancel).to_be_hidden()
    expect(page.get_by_test_id('race-opener')).to_be_focused(timeout=1500)


def test_plain_managed_dialog_restores_recreated_opener_after_portal_unmount(page_ctx):
    """Quasar removes the dialog portal before emitting hide; opener key must survive."""
    page, origin, expect = page_ctx
    page.goto(origin + '/dialog-timing')
    page.wait_for_function('window.did_handshake === true')
    opener = page.get_by_test_id('plain-opener')
    old_id = opener.get_attribute('id')
    opener.click()
    cancel = page.get_by_test_id('plain-cancel')
    expect(cancel).to_be_visible()
    assert page.request.post(origin + '/plain/rebuild').ok
    expect(page.get_by_test_id('plain-opener')).not_to_have_attribute('id', old_id)
    cancel.click()
    expect(cancel).to_be_hidden()
    expect(page.get_by_test_id('plain-opener')).to_be_focused(timeout=1500)


def test_settings_confirm_and_menu_dialogs_restore_focus_under_webview_condition(page_ctx):
    """Settings confirmation dialogs and menu-triggered dialogs restore focus even when hasFocus() is false."""
    page, origin, expect = page_ctx
    page.goto(origin + '/settings-dialogs')
    page.wait_for_function('window.did_handshake === true')

    # Menu-triggered dialog (RankingCardMenus)
    manage_btn = page.get_by_test_id('ranking-hide-manage')
    manage_btn.click()
    page.evaluate('() => { document.hasFocus = () => false; }')
    page.get_by_test_id('ranking-hide-manage-open').click()
    hidden_close = page.get_by_test_id('ranking-hidden-close')
    expect(hidden_close).to_be_visible()
    hidden_close.click()
    expect(hidden_close).to_be_hidden()
    expect(manage_btn).to_be_focused(timeout=1500)

    # Settings dialog -> URI confirmation dialog -> cancel
    page.get_by_test_id('open-prefs').click()
    prefs_dialog = page.get_by_test_id('preferences-dialog')
    expect(prefs_dialog).to_be_visible()
    prefs_dialog.get_by_text('ブラウザ拡張機能', exact=True).click()
    uri_btn = page.get_by_test_id('preferences-uri')
    uri_btn.scroll_into_view_if_needed()
    uri_btn.click()
    uri_dialog = page.get_by_test_id('preferences-uri-dialog')
    expect(uri_dialog).to_be_visible()
    uri_dialog.get_by_role('button', name='キャンセル', exact=True).click()
    expect(uri_dialog).to_be_hidden()
    expect(uri_btn).to_be_focused(timeout=1500)

    # Settings dialog -> Visual clear confirmation dialog -> cancel
    prefs_dialog.get_by_text('絵柄解析の手動操作・データ削除', exact=True).click()
    visual_clear = page.get_by_test_id('preferences-visual-clear')
    expect(visual_clear).to_be_enabled(timeout=3000)
    visual_clear.scroll_into_view_if_needed()
    visual_clear.click()
    visual_cancel = page.get_by_test_id('preferences-visual-clear-cancel')
    expect(visual_cancel).to_be_visible()
    visual_cancel.click()
    expect(visual_cancel).to_be_hidden()
    expect(visual_clear).to_be_focused(timeout=1500)


def test_failed_records_remove_dialog_restores_recreated_or_next_row(page_ctx):
    """FailedRecordsView remove confirmation restores recreated row on cancel and next row on confirm."""
    page, origin, expect = page_ctx
    page.goto(origin + '/failed-records')
    page.wait_for_function('window.did_handshake === true')
    row_a = page.locator('[data-testid=failed-record][data-work-id="101"] [data-testid=failed-row-delete]')
    row_b = page.locator('[data-testid=failed-record][data-work-id="102"] [data-testid=failed-row-delete]')
    expect(row_a).to_be_visible()
    page.evaluate('() => { document.hasFocus = () => false; }')
    row_a.click()
    cancel = page.get_by_test_id('failed-remove-cancel')
    expect(cancel).to_be_visible()
    cancel.click()
    expect(cancel).to_be_hidden()
    expect(row_a).to_be_focused(timeout=1500)

    # Confirm removal of row 101 -> focus moves to next surviving row 102
    row_a.click()
    page.get_by_test_id('failed-remove-confirm').click()
    expect(row_a).to_have_count(0)
    expect(row_b).to_be_focused(timeout=1500)


def test_duplicate_confirm_and_restore_dialogs_restore_across_rerender(page_ctx):
    """DuplicateView confirm/restore dialogs return to recreated opener or next surviving row."""
    page, origin, expect = page_ctx
    page.goto(origin + '/duplicate-dialogs')
    page.wait_for_function('window.did_handshake === true')
    group_btn = page.get_by_test_id('duplicate-group-move').first
    expect(group_btn).to_be_visible()
    old_id = group_btn.get_attribute('id')
    group_btn.click()
    cancel = page.get_by_test_id('duplicate-confirm-cancel')
    expect(cancel).to_be_visible()
    # Rebuild duplicate rows while confirm dialog is open
    assert page.request.post(origin + '/dup/rebuild').ok
    expect(page.get_by_test_id('duplicate-group-move').first).not_to_have_attribute('id', old_id)
    cancel.click()
    expect(cancel).to_be_hidden()
    expect(page.get_by_test_id('duplicate-group-move').first).to_be_focused(timeout=1500)

    # Open trash dialog -> restore dialog -> rebuild restore rows -> cancel -> recreated restore button
    page.get_by_test_id('duplicate-trash').click()
    trash_dialog = page.get_by_test_id('duplicate-trash-dialog')
    expect(trash_dialog).to_be_visible()
    trash_dialog.get_by_text('詳細・復元', exact=True).click()
    restore_btn = page.get_by_test_id('duplicate-restore-choice').first
    expect(restore_btn).to_be_visible()
    old_restore_id = restore_btn.get_attribute('id')
    restore_btn.click()
    restore_cancel = page.get_by_test_id('duplicate-restore-cancel')
    expect(restore_cancel).to_be_visible()
    assert page.request.post(origin + '/dup/rebuild-trash').ok
    expect(page.get_by_test_id('duplicate-restore-choice').first).not_to_have_attribute('id', old_restore_id)
    restore_cancel.click()
    expect(restore_cancel).to_be_hidden()
    expect(page.get_by_test_id('duplicate-restore-choice').first).to_be_focused(timeout=1500)

    # Confirm restore of op-1 -> moves to next restore button (op-2)
    page.get_by_test_id('duplicate-restore-choice').first.click()
    page.get_by_test_id('duplicate-restore-execute').click()
    expect(page.get_by_test_id('duplicate-restore-choice')).to_have_count(1)
    expect(page.get_by_test_id('duplicate-restore-choice').first).to_be_focused(timeout=1500)


if __name__ == '__main__':
    _serve(int(sys.argv[1]))
