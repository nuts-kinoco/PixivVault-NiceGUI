"""UI 中指摘 11 件（M1〜M11）の回帰テスト（画像生成なし・オフライン）。"""
from __future__ import annotations

from pixivvault_nicegui.ui.unified_download_view import CSS as UNIFIED_CSS


def test_r2_m3_type_button_has_secondary_colors_in_both_states():
    rule = UNIFIED_CSS.split('.pv-ud-type {', 1)[1].split('}', 1)[0]
    dim = UNIFIED_CSS.split('.pv-ud-type[data-dim=true] {', 1)[1].split('}', 1)[0]
    assert 'background:var(--pv-raised)' in rule
    assert 'border-color:var(--pv-download-accent-text)' in rule
    assert 'background:var(--pv-surface)' in dim and 'border-color:var(--pv-border)' in dim
    assert '.pv-ud-type:hover { background:var(--pv-accent-tint); }' in UNIFIED_CSS


def test_r2_secondary_outline_styles_and_following_buttons(monkeypatch):
    from types import SimpleNamespace
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.following_sync_view import FollowingSyncView
    from pixivvault_nicegui.ui.theme import CSS
    from nicegui import background_tasks

    def discard_refresh(coroutine, **_kwargs):
        coroutine.close()
        return None
    monkeypatch.setattr(background_tasks, 'create', discard_refresh)

    assert 'currentColor 38%' in CSS and 'currentColor 65%' in CSS
    assert '.q-btn.q-btn--outline.pv-btn-secondary:is(:disabled, .disabled) { opacity:.48 !important;' in CSS
    client = Client(ui.page('/_med11_r2_following'))
    try:
        with client:
            view = FollowingSyncView(SimpleNamespace())
            view.build()
            assert view.cancel_button.props.get('outline')
            assert view.more_button.props.get('outline')
            view.close()
    finally:
        client.delete()


def test_m1_unified_author_row_focus_ring_stays_inside_scroll_container():
    rule = next(
        block for block in UNIFIED_CSS.split('}')
        if '.pv-ud-list .pv-ud-row.pv-focus-ring:focus-visible' in block
    )
    assert 'outline-offset:-2px' in rule
    assert 'box-shadow:none' in rule
    assert 'outline:var(--pv-focus-ring-outline)' in rule


def test_m2_idle_band_boxes_show_dashes_and_running_shows_calculating():
    from datetime import datetime
    from types import SimpleNamespace
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.unified_download_view import UnifiedDownloadView

    services = SimpleNamespace(managed_downloads=object(), jobs=None, closing=False)
    client = Client(ui.page('/_med11_m2'))
    try:
        with client:
            view = UnifiedDownloadView(services)
            view.toggle_band()
            assert view.box_values['start'].text == '—'
            assert view.box_values['eta'].text == '—'
            assert view.box_values['elapsed'].text == '—'

            view.run_started = datetime.now()
            view.band_state = 'running'
            view.render_band_boxes()
            assert view.box_values['start'].text not in ('', '—')
            assert view.box_values['eta'].text == '算出中…'
            assert '経過' in view.box_values['elapsed'].text

            view.band_state = 'stopped'
            view.render_band_boxes()
            assert view.box_values['eta'].text == '—'
            view.close()
    finally:
        client.delete()


def test_m4_queue_and_failed_filter_chips_share_selected_style():
    from pixivvault_nicegui.ui.theme import CSS as THEME_CSS
    from pixivvault_nicegui.ui.failed_records_view import CSS as FAILED_CSS

    queue_rule = next(b for b in THEME_CSS.split('}') if '.pv-job-chips [aria-pressed=true] {' in b)
    failed_rule = next(b for b in FAILED_CSS.split('}') if '.pv-failure-chip[aria-pressed=true] {' in b)
    for token in ('background:var(--pv-fill)', 'color:var(--pv-action-text)', 'border-color:var(--pv-fill)'):
        assert token in queue_rule
        assert token in failed_rule
    assert '.pv-job-chips [aria-pressed=true] .pv-failure-chip-count' in THEME_CSS


def test_m5_learning_review_timestamp_matches_history_format():
    from pathlib import Path
    from pixivvault_nicegui.ui.learning_view import _format_review_timestamp

    assert _format_review_timestamp('2026-12-18T01:31:08.555356') == '2026-12-18 01:31:08'
    assert _format_review_timestamp('2026-12-18T01:31:08') == '2026-12-18 01:31:08'
    assert _format_review_timestamp('') == ''
    assert _format_review_timestamp(None) == ''
    src = (Path(__file__).resolve().parents[1] / 'src/pixivvault_nicegui/ui/learning_view.py').read_text(encoding='utf-8')
    assert "_format_review_timestamp(row.get('judged_at', ''))" in src


def test_m6_personal_candidates_order_and_empty_suppression(tmp_path):
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.personal_ranking_view import PersonalRankingView
    from pixivvault_nicegui.ui.theme import CSS as THEME_CSS
    from test_external_vault_ui import setup

    services, vault, _, _ = setup(tmp_path)
    client = Client(ui.page('/_med11_m6'))
    try:
        with client:
            view = PersonalRankingView(services)
            children = view.candidates_row.default_slot.children
            assert [c.props.get('data-testid') for c in children] == [
                'personal-candidates-label',
                'personal-candidates-box',
                'personal-candidates-toggle',
            ]
            assert view.candidates_row.props['data-has-candidates'] == 'false'
            assert not view.candidates_row.visible
            view._render_candidate_tags({'trend_rows': [{'tag': 'sky', 'display': '空'}]})
            assert view.candidates_row.props['data-has-candidates'] == 'true'
            assert view.candidates_row.visible
            view._render_candidate_tags({'trend_rows': []})
            assert view.candidates_row.props['data-has-candidates'] == 'false'
            assert not view.candidates_row.visible
            assert '.pv-personal-candidates[data-has-candidates="false"]' in THEME_CSS
            view.close()
    finally:
        client.delete()
        vault.close()
        services.close()


def test_m7_library_refresh_colors_and_toolbar_sizing_and_divider():
    from pathlib import Path
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.theme import CSS as THEME_CSS
    from pixivvault_nicegui.ui.ugoira_view import UgoiraLibraryView
    from pixivvault_nicegui.ui.novel_save_view import NovelLibraryView
    from types import SimpleNamespace

    novel_src = (Path(__file__).resolve().parents[1] / 'src/pixivvault_nicegui/ui/novel_save_view.py').read_text(encoding='utf-8')
    ugoira_src = (Path(__file__).resolve().parents[1] / 'src/pixivvault_nicegui/ui/ugoira_view.py').read_text(encoding='utf-8')
    library_src = (Path(__file__).resolve().parents[1] / 'src/pixivvault_nicegui/ui/library_view.py').read_text(encoding='utf-8')

    assert 'ui.button("保存結果を確認", color=None)' in novel_src
    assert "ui.button('保存結果を確認',color=None," in ugoira_src
    assert 'data-testid=library-toolbar-divider' in library_src
    assert '.pv-library-toolbar > .q-btn, .pv-library-summary > .q-btn { min-height:34px;' in THEME_CSS

    from pixivvault_nicegui.novel_save_presentation import FixtureNovelSource
    client = Client(ui.page('/_med11_m7'))
    try:
        with client:
            uview = UgoiraLibraryView(SimpleNamespace(ugoira=None))
            ubtn = next(e for e in uview.root.descendants() if getattr(e, 'props', {}).get('data-testid') == 'ugoira-library-refresh')
            assert ubtn.props.get('color') is None and 'text-primary' not in ubtn.classes
            nview = NovelLibraryView(SimpleNamespace(novel_jobs=object(), novel_fixture_source=FixtureNovelSource({})))
            nbtn = next(e for e in nview.root.descendants() if getattr(e, 'props', {}).get('data-testid') == 'novel-library-refresh')
            assert nbtn.props.get('color') is None and 'text-primary' not in nbtn.classes
    finally:
        client.delete()


def test_m8_preferences_version_moves_to_scroll_end_and_scrollbar_visible():
    from types import SimpleNamespace
    from nicegui import Client, ui
    from pixivvault_nicegui.preferences import SPECS
    from pixivvault_nicegui.ui.preferences_view import PreferencesView
    from pixivvault_nicegui.ui.theme import CSS as THEME_CSS

    store = SimpleNamespace(snapshot=lambda: SimpleNamespace(values={s.key: s.default for s in SPECS}, revision=1))
    client = Client(ui.page('/_med11_m8'))
    try:
        with client:
            view = PreferencesView(store)
            view.open()
            content = next(e for e in view.dialog.descendants() if 'pv-preferences-content' in getattr(e, 'classes', []))
            footer = next(e for e in view.dialog.descendants() if 'pv-preferences-footer' in getattr(e, 'classes', []))
            assert any(getattr(e, 'props', {}).get('data-testid') == 'preferences-version' for e in content.descendants())
            assert not any(getattr(e, 'props', {}).get('data-testid') == 'preferences-version' for e in footer.descendants())
            content_rule = THEME_CSS.rsplit('.pv-preferences-content {', 1)[1].split('}', 1)[0]
            assert 'overflow-y:scroll' in content_rule
            assert 'scrollbar-width' not in content_rule
            assert '.pv-preferences-content::-webkit-scrollbar-thumb' in THEME_CSS
            view.close()
    finally:
        client.delete()


def test_m9_three_dialogs_unify_close_button_position_and_outline_style():
    from pathlib import Path
    from types import SimpleNamespace
    from nicegui import Client, ui
    from pixivvault_nicegui.preferences import SPECS
    from pixivvault_nicegui.ui.preferences_view import PreferencesView
    from pixivvault_nicegui.ui.view_history_view import ViewHistoryView
    from pixivvault_nicegui.ui.automation_dialog import AutomationDialog

    root = Path(__file__).resolve().parents[1] / 'src/pixivvault_nicegui/ui'
    assert "secondary_button('閉じる', close, outline=True, testid='preferences-close-top')" in (root / 'preferences_view.py').read_text(encoding='utf-8')
    assert "secondary_button('閉じる', self.dialog.close, outline=True, testid='view-history-close')" in (root / 'view_history_view.py').read_text(encoding='utf-8')
    auto_src = (root / 'automation_dialog.py').read_text(encoding='utf-8')
    assert "secondary_button('閉じる', self.dialog.close, outline=True, testid='automation-close')" in auto_src
    assert auto_src.index('with dialog_actions():') < auto_src.index("testid='automation-close'")

    store = SimpleNamespace(snapshot=lambda: SimpleNamespace(values={s.key: s.default for s in SPECS}, revision=1))
    client = Client(ui.page('/_med11_m9'))
    try:
        with client:
            pview = PreferencesView(store)
            pview.open()
            pclose = next(e for e in pview.dialog.descendants() if getattr(e, 'props', {}).get('data-testid') == 'preferences-close-top')
            assert 'pv-btn-secondary' in pclose.classes and pclose.props.get('outline')
            assert 'pv-btn-primary' not in pclose.classes
            pview.close()
    finally:
        client.delete()


def test_m10_preferences_action_buttons_consistently_use_outline(tmp_path):
    from types import SimpleNamespace
    from nicegui import Client, ui
    from pixivvault_nicegui.native_profile import NativeProfileStore
    from pixivvault_nicegui.preferences import SPECS
    from pixivvault_nicegui.ui.native_profile_view import NativeProfileView
    from pixivvault_nicegui.ui.preferences_view import PreferencesView

    pstore = NativeProfileStore(tmp_path / 'profile')
    store = SimpleNamespace(snapshot=lambda: SimpleNamespace(values={s.key: s.default for s in SPECS}, revision=1))
    client = Client(ui.page('/_med11_m10'))
    try:
        with client:
            npview = NativeProfileView(pstore, pick_file=lambda: None, pick_folder=lambda: None)
            view = PreferencesView(
                store,
                enabled_keys={'external_viewer_path'},
                native_profile=npview,
                pick_external_viewer=lambda: None,
                clear_cache=lambda: 0,
            )
            view.open()
            by_testid = {
                e.props['data-testid']: e
                for e in view.dialog.descendants()
                if isinstance(getattr(e, 'props', None), dict) and 'data-testid' in e.props
            }
            for tid in (
                'native-profile-pick-cookie',
                'native-profile-clear-cookie',
                'native-profile-pick-folder',
                'native-profile-clear-folder',
                'preference-external_viewer_path-pick',
                'preference-external_viewer_path-clear',
                'preferences-clear-cache',
            ):
                assert tid in by_testid, tid
                assert by_testid[tid].props.get('outline'), tid
            view.close()
    finally:
        client.delete()
        pstore.close()


def test_m11_automation_dialog_aligns_next_time_removes_duplicates_and_aligns_toolbars():
    from threading import Event, Lock
    from types import SimpleNamespace as NS
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.automation_dialog import summaries
    from pixivvault_nicegui.ui.metadata_view import MetadataView
    from pixivvault_nicegui.ui.scheduler_view import SchedulerView, format_next_due
    from pixivvault_nicegui.ui.theme import CSS as THEME_CSS

    state = NS(
        revision=1, interval_hours=24, startup_check=False, last_status='never',
        last_due_utc=None, next_due_utc='2026-12-18T04:29:00+00:00',
    )
    ledger = NS(_account_guard=False, snapshot=lambda: state, favourites=lambda _a: (), favourite_account=lambda: None)
    # Waiting for auth -> summary next is None ("次回 —"), body must also show "次回: —"
    services = NS(
        managed_scheduler=ledger,
        managed_schedule_runner=NS(display_state=None, display_phase='idle', display_failure=None),
        managed_downloads=object(),
        following_sync=None,
        _scheduler_waiting_for_auth=True,
        _metadata_auto_seen=False,
        _metadata_run_lock=Lock(),
        _metadata_cancel_event=Event(),
        _metadata_auto=None,
        live_client=None,
    )
    assert summaries(services)['scheduler'].next is None
    assert '次回 —' in summaries(services)['scheduler'].line('scheduler')

    client = Client(ui.page('/_med11_m11'))
    try:
        with client:
            sview = SchedulerView(services, hosted=True)
            sview._load(ledger)
            assert sview.status.text == '定期状態: 未実行 / 次回: —'
            sview.update_automation_controls('認証・フォロー情報の確認待ち', False, next_display=None)
            assert not sview.automation_status.visible and sview.automation_status.text == ''

            # Once confirmed, both summary and body share the same formatted next time
            services._scheduler_waiting_for_auth = False
            services.managed_schedule_runner.display_state = (state, None)
            expected_next = format_next_due(state.next_due_utc)
            assert summaries(services)['scheduler'].next == expected_next
            sview.update_automation_controls('予定待ち', False, next_display=expected_next)
            sview._load(ledger)
            assert sview.status.text == f'定期状態: 未実行 / 次回: {expected_next}'
            sview._detail_active = True
            services.managed_schedule_runner.request_dispatch_stop = lambda: True
            sview.request_dispatch_stop()
            assert sview.status.text == f'定期状態: 未実行 / 次回: {expected_next}'
            sview.update_automation_controls('予定待ち', False, next_display=None)
            assert sview.status.text == '定期状態: 未実行 / 次回: —'
            state.last_due_utc = '2026-12-18T03:00:00+00:00'
            assert summaries(services)['scheduler'].last == format_next_due(state.last_due_utc)

            # Hosted MetadataView omits duplicate heading; standalone keeps it
            m_hosted = MetadataView(services, hosted=True)
            m_standalone = MetadataView(services, hosted=False)
            hosted_headings = [e.text for e in m_hosted.root.descendants() if 'pv-library-heading' in getattr(e, 'classes', [])]
            standalone_headings = [e.text for e in m_standalone.root.descendants() if 'pv-library-heading' in getattr(e, 'classes', [])]
            assert 'メタデータ補完' not in hosted_headings
            assert 'メタデータ補完' in standalone_headings

            sview.close()
            m_hosted.close()
            m_standalone.close()
    finally:
        client.delete()

    assert '.pv-automation-scroll :is(.pv-scheduler-view, .pv-metadata-view) .pv-toolbar { padding:0;' in THEME_CSS
