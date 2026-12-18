import asyncio

import pytest
from nicegui import Client, core, ui

from test_x_ctx_recommend_20261118 import make, open_view


@pytest.mark.asyncio
async def test_menu_trigger_is_overlaid_on_each_recommendation_card(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = make(tmp_path)
    client = Client(ui.page('/formal3-f13-menu'))
    try:
        with client:
            view = await open_view(services)
            for kind, work_id in [('superlike', '11'), ('certain', '12')]:
                tile = next(e for e in view.body.descendants()
                            if e.props.get('data-testid') == f'recommend-work-{kind}-{work_id}')
                card = next(e for e in tile.descendants()
                            if e.props.get('data-testid') == f'recommend-open-{kind}-{work_id}')
                button = next(e for e in tile.descendants()
                              if e.props.get('data-testid') == f'recommend-pixiv-context-{kind}-{work_id}-open')
                anchor = button.parent_slot.parent
                assert anchor.parent_slot.parent is tile
                assert anchor.style.get('position') == 'absolute'
                assert anchor.style.get('top') == '4px'
                assert anchor.style.get('right') == '4px'
                menu = next(e for e in tile.descendants()
                            if e.props.get('data-testid') == f'recommend-pixiv-context-{kind}-{work_id}')
                assert isinstance(menu, ui.context_menu)
                assert menu.parent_slot.parent is tile
                assert any(listener.type == 'keydown' for listener in card._event_listeners.values())
            view.close()
    finally:
        client.delete()
        services.close()
