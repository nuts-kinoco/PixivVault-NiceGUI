import asyncio
import pytest
from nicegui import Client, core, ui
from pixivvault_nicegui.recommendation_state import ORDER
from pixivvault_nicegui.ui.card_grid import CardGrid
from test_x_ctx_recommend_20261118 import make, open_view

@pytest.mark.asyncio
async def test_shelves_keep_order_and_card_actions_are_in_the_menu(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = make(tmp_path)
    client = Client(ui.page('/_r5_parity'))
    try:
        with client:
            view = await open_view(services, on_enqueue=lambda *a, **k: None, on_open=lambda w: None)
            shelves = [n for n in view.body.default_slot.children if str(n.props.get('data-testid', '')).startswith('recommend-section-')]
            assert [n.props['data-testid'].removeprefix('recommend-section-') for n in shelves] == list(ORDER)
            assert any(getattr(n, 'text', None) == '今日は該当なし' for n in shelves[0].descendants())
            grid = next(n for n in shelves[-1].descendants() if isinstance(n, CardGrid))
            tile = next(card for card in grid.props['cards'] if card['work_id'] == '11')
            assert tile['menu_id'] == 'recommend-pixiv-context-superlike-11'
            assert not tile.get('actions')
            assert any(entry['testid'] == 'recommend-action-superlike-11-bookmark' for entry in tile['menu'])
            view.close()
    finally:
        client.delete()
        services.close()
