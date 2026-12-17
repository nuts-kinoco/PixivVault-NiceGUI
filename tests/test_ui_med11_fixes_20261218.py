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
