import asyncio

import pytest
from nicegui import Client, core, ui

from test_x_ctx_recommend_20261118 import ctx_items, make, open_view


@pytest.mark.asyncio
async def test_menu_trigger_is_overlaid_on_each_recommendation_card(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = make(tmp_path)
    client = Client(ui.page('/formal3-f13-menu'))
    try:
        with client:
            view = await open_view(services)
            for kind, work_id in [('superlike', '11'), ('certain', '12')]:
                items = ctx_items(view, kind, work_id)
                assert items
                card, binding = items[0].card, items[0].binding
                assert card['menu_id'] == f'recommend-pixiv-context-{kind}-{work_id}'
                assert binding.grid.props['recommend_menu_state']['work_id'] == work_id
                # The real rendered anchor's containment and 4px offsets, and
                # the actual keyboard-opened menu, are checked in the browser.
            view.close()
    finally:
        client.delete()
        services.close()
