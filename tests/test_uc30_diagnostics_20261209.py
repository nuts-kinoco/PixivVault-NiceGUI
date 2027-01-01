import logging
from types import SimpleNamespace

import pytest

from pixivvault_nicegui.discovery_summary_fetch import fetch_summary, SummaryFetchFailed
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped
from pixivvault_nicegui.request_policy import request_scope
from z_learning_support_20261118 import open_discovery_view


def test_summary_failure_logs_only_stage_type_and_status(caplog):
    def fail(*args):
        raise HTTPStatusRejected(404)
    with request_scope(checkpoint=lambda: None), caplog.at_level(logging.WARNING), pytest.raises(SummaryFetchFailed):
        fetch_summary(SimpleNamespace(get_artwork_metadata_raw=fail), '12', '34')
    assert 'stage=read' in caplog.text
    assert 'HTTPStatusRejected' in caplog.text and 'status=404' in caplog.text
    assert '12' not in caplog.text and '34' not in caplog.text


def test_summary_gate_status_is_logged(caplog):
    def fail(*args):
        raise ManagedNetworkStopped(401)
    with request_scope(checkpoint=lambda: None), caplog.at_level(logging.WARNING), pytest.raises(SummaryFetchFailed):
        fetch_summary(SimpleNamespace(get_artwork_metadata_raw=fail), '12', '34')
    assert 'stage=read' in caplog.text and 'status=401' in caplog.text


async def test_empty_summary_is_visible_and_distinct_from_failure(tmp_path, monkeypatch):
    view, _, service, cleanup = await open_discovery_view(tmp_path, monkeypatch)
    try:
        monkeypatch.setattr(service.reader, 'get_artwork_metadata_raw',
                            lambda wid, aid: {'id': wid, 'userId': aid, 'description': ''})
        with view.client:
            view._summary_sync()
            assert await view.request_summary(view._summary_click_token())
            assert '説明がありません' in view.summary_status.text
            assert view._summary_state() == 'none'
    finally:
        await cleanup()


async def test_no_current_artwork_does_not_claim_empty_description(tmp_path, monkeypatch):
    view, _, _, cleanup = await open_discovery_view(tmp_path, monkeypatch, count=0)
    try:
        with view.client:
            view._summary_sync()
            assert view.state.current_artwork is None
            assert view.summary_status.text == ''
    finally:
        await cleanup()
