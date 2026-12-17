"""UI 中指摘 11 件（M1〜M11）の回帰テスト（画像生成なし・オフライン）。"""
from __future__ import annotations

from pixivvault_nicegui.ui.unified_download_view import CSS as UNIFIED_CSS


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
            view._render_candidate_tags({'trend_rows': [{'tag': 'sky', 'display': '空'}]})
            assert view.candidates_row.props['data-has-candidates'] == 'true'
            view._render_candidate_tags({'trend_rows': []})
            assert view.candidates_row.props['data-has-candidates'] == 'false'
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
            assert 'overflow-y:scroll' in THEME_CSS.split('.q-card.pv-preferences-card {', 1)[1].split('}', 1)[0]
            assert '.q-card.pv-preferences-card::-webkit-scrollbar-thumb' in THEME_CSS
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
