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


@pytest.mark.asyncio
async def test_failed_then_404_clears_failure_and_prevents_another_get(tmp_path, monkeypatch):
    view, _, service, cleanup = await open_discovery_view(tmp_path, monkeypatch)
    calls = []
    try:
        def fail(*_):
            calls.append(1)
            raise HTTPStatusRejected(500 if len(calls) == 1 else 404)
        monkeypatch.setattr(service.reader, 'get_artwork_metadata_raw', fail)
        with view.client:
            view._summary_sync()
            assert not await view.request_summary(view._summary_click_token())
            assert not await view.request_summary(view._summary_click_token())
            assert view.state.current_artwork.work_id not in view._summary_failed
            assert not await view.request_summary(view._summary_click_token())
            assert len(calls) == 2
    finally:
        await cleanup()
