import asyncio
import pytest
from nicegui import Client, core, ui
from pixivvault_nicegui.recommendation_state import ORDER
from test_x_ctx_recommend_20261118 import make, open_view

@pytest.mark.asyncio
async def test_shelves_keep_order_and_card_actions_outside_menu(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = make(tmp_path)
    client = Client(ui.page('/_r5_parity'))
    try:
        with client:
            view = await open_view(services, on_enqueue=lambda *a, **k: None, on_open=lambda w: None)
            shelves = [n for n in view.body.default_slot.children if str(n.props.get('data-testid', '')).startswith('recommend-section-')]
            assert [n.props['data-testid'].removeprefix('recommend-section-') for n in shelves] == list(ORDER)
            assert any(getattr(n, 'text', None) == '今日は該当なし' for n in shelves[0].descendants())
            tile = next(n for n in view.body.descendants() if n.props.get('data-testid') == 'recommend-work-superlike-11')
            actions = next(n for n in tile.descendants() if 'pv-recommend-card-actions' in n.classes)
            menu = next(n for n in tile.descendants() if n.props.get('data-testid') == 'recommend-pixiv-context-superlike-11')
            assert actions not in list(menu.descendants())
            assert any(n.props.get('data-testid') == 'recommend-action-superlike-11-bookmark' for n in actions.descendants())
            view.close()
    finally:
        client.delete()
        services.close()
