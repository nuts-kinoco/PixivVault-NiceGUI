import pytest

from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected
from z_learning_support_20261118 import open_discovery_view


@pytest.mark.asyncio
async def test_selected_404_is_unavailable_and_not_retryable(tmp_path, monkeypatch):
    view, _, service, cleanup = await open_discovery_view(tmp_path, monkeypatch)
    try:
        def fail(*_):
            raise HTTPStatusRejected(404)
        monkeypatch.setattr(service.reader, 'get_artwork_metadata_raw', fail)
        with view.client:
            view._summary_sync()
            assert not await view.request_summary(view._summary_click_token())
            assert '削除または非公開' in view.summary_status.text
            assert not view.summary_button.enabled
    finally:
        await cleanup()


@pytest.mark.asyncio
async def test_other_http_failure_remains_retryable(tmp_path, monkeypatch):
    view, _, service, cleanup = await open_discovery_view(tmp_path, monkeypatch)
    try:
        def fail(*_):
            raise HTTPStatusRejected(500)
        monkeypatch.setattr(service.reader, 'get_artwork_metadata_raw', fail)
        with view.client:
            view._summary_sync()
            assert not await view.request_summary(view._summary_click_token())
            assert view.summary_button.enabled
    finally:
        await cleanup()
