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
