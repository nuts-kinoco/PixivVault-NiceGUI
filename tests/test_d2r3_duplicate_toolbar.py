import pytest
from nicegui import Client, ui
from pixivvault_nicegui.ui.duplicate_view import DuplicateView
from test_duplicate_view import StubSource, loaded


@pytest.mark.asyncio
async def test_duplicate_toolbar_original_presentation_and_modes():
    client = Client(ui.page('/_r3_duplicate_toolbar'))
    try:
        with client:
            view = DuplicateView(StubSource())
            view.set_active(True)
        await loaded(view)
        nodes = list(view.root.descendants())
        assert any(isinstance(n, ui.label) and n.text == '重複整理' for n in nodes)
        assert 'pv-btn-primary' in view.scan_button.classes
        details = next(n for n in nodes if n.props.get('data-testid') == 'toolbar-dedup')
        assert not details.props.get('open')
        folded = set(details.descendants())
        assert not {view.search, *view.size_buttons.values(), view.low_button} & folded
        assert not view.low_button.enabled  # 未スキャンでは一括操作を有効にしない

        assert view.mode_counts['undecidable'].text == '1'
        assert view.mode_counts['near'].text == '–'
        assert view.mode_buttons['undecidable'].props['aria-label'] == '自動判定できないもの（1）'
        assert not view.mode_buttons['undecidable'].props.get('label')
        assert view.mode_buttons['near'].props.get('disable') is True
        await view.scan()
        assert view.mode_counts['near'].text == '2'
        view.set_mode('near')
        assert view.mode_buttons['near'].props['aria-pressed'] == 'true'
        assert view.near_panel.visible and not view.undecidable_panel.visible
        badges = [n for n in view.rows.descendants() if n.props.get('data-testid') == 'duplicate-quality']
        assert {'pv-dedup-quality-best', 'pv-dedup-quality-low'} <= {c for n in badges for c in n.classes}
    finally:
        view.close()
        client.delete()
