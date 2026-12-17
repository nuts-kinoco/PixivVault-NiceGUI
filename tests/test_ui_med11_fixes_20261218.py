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
