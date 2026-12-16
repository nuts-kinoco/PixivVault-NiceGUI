import asyncio
from types import SimpleNamespace
from z_learning_support_20261118 import open_discovery_view

async def test_summary_explicit_click_opens_board(tmp_path, monkeypatch):
    view, _, service, cleanup = await open_discovery_view(tmp_path, monkeypatch)
    try:
        item = view.state.current_artwork
        monkeypatch.setattr(service.reader, 'get_artwork_metadata_raw', lambda wid, aid: {'id': wid, 'userId': aid, 'description': 'example description'})
        with view.client:
            view._summary_sync()
            payload = view._summary_click_token()
            assert await view.request_summary(payload)
            assert view.summary_board.visible
    finally:
        await cleanup()
