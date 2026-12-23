"""HIG2 empty-state acceptance: read-only, with no application startup or example content."""
import ast
import re
from pathlib import Path

from pixivvault_nicegui.ui.theme import CSS


def test_current_navigation_has_a_non_color_cue_without_size_or_focus_changes():
    match = re.search(r'\.pv-nav\s+\.pv-tab\[aria-current="page"\]\s+\.q-btn__content\s*>\s*\.block\s*\{([^}]+)\}', CSS)
    assert match, "current-page label must be visually identifiable without color"
    styles = match.group(1)
    assert re.search(r'text-decoration(?:-line)?\s*:\s*underline', styles)
    assert re.search(r'text-decoration-thickness\s*:\s*2px', styles)
    assert not re.search(r'(?<![-\w])(padding|border|line-height|width|height|outline|box-shadow)\s*:', styles)


def test_existing_queue_instructions_share_the_13px_subtitle_style():
    # Do not instantiate unrelated job/image fixture services just to inspect these two labels.
    path = Path(__file__).resolve().parents[1]/'src/pixivvault_nicegui/ui/job_views.py'
    tree = ast.parse(path.read_text(encoding='utf8'))
    nodes = {entry.value: entry for entry in ast.walk(tree) if isinstance(entry, ast.Constant) and isinstance(entry.value,str)}
    parent = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    for suffix in ('秒毎に自動更新','一覧かタイトルのダブルクリックでログと切替'):
        node = nodes[suffix]
        while not isinstance(node, ast.Expr):
            node = parent[node]
        expr = ast.unparse(node)
        assert 'pv-subtitle' in expr and '.style(' not in expr
    assert re.search(r'\.pv-subtitle\s*\{[^}]*font-size:\s*13px', CSS)
