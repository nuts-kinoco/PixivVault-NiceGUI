"""Rev43: real NiceGUI lookup handler, errors only, no content and no network."""
import socket
from types import SimpleNamespace

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateBusy, ManagedNetworkGateStorageError, ManagedNetworkStopped
from pixivvault_nicegui.managed_novel_jobs import PinnedNovelSource
from pixivvault_nicegui.pixiv_read_client import AuthenticationMissing, HTTPStatusRejected
from pixivvault_nicegui.ui.novel_save_view import NovelDownloadView


@pytest.mark.asyncio
@pytest.mark.parametrize("case,work,author,expected", [
    ("author_empty", "123", "", "作者IDを入力してください"),
    ("author_invalid", "123", "004", "作者IDは先頭が0でない"),
    ("work_invalid", "abc", "456", "小説IDは先頭が0でない"),
    ("401", "123", "456", "HTTP 401"),
    ("404", "123", "456", "HTTP 404"),
    ("403", "123", "456", "HTTP 403"),
    ("429", "123", "456", "HTTP 429"),
    ("stopped", "123", "456", "取得停止中です"),
    ("stopped_429", "123", "456", "取得停止中です"),
    ("policy_429", "123", "456", "取得停止中です（HTTP 429）"),
    ("gate_unavailable", "123", "456", "取得停止の記録を確認できない"),
    ("busy", "123", "456", "通信記録を使用中"),
    ("auth", "123", "456", "認証を確認できません"),
    ("unknown", "123", "456", "作品を取得できませんでした"),
])
async def test_novel_lookup_distinguishes_actual_failure_paths(monkeypatch, case, work, author, expected):
    def no_network(*args, **kwargs):
        pytest.fail("unexpected external network")
    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    calls = []

    def get_novel_payload(*args):
        calls.append(args)
        if case in {"401", "404", "403", "429"}:
            raise HTTPStatusRejected(int(case))
        if case in {"stopped", "stopped_429"}:
            raise ManagedNetworkStopped(401 if case == "stopped" else 429)
        if case == "policy_429":
            error = HTTPStatusRejected(429)
            error.process_rate_stopped = True
            raise error
        if case == "gate_unavailable":
            raise ManagedNetworkGateStorageError()
        if case == "busy":
            raise ManagedNetworkGateBusy(lock_contended=True)
        if case == "auth":
            raise AuthenticationMissing()
        raise OSError("private-marker")

    reader = SimpleNamespace(require_identity=lambda: None, get_novel_payload=get_novel_payload)

    async def run_save_read(_reader, read, *args, **kwargs):
        return read(*args)

    services = SimpleNamespace(novel_jobs=object(), novel_fixture_source=PinnedNovelSource(reader, {}),
                               closing=False, live_client=reader, _run_save_read=run_save_read)
    client = Client(ui.page(f"/_rev43_novel_{case}"))
    with client:
        view = NovelDownloadView(services, navigate=lambda _: None)
        try:
            view.change_work_id(work)
            view.author_input.set_value(author)
            assert await view.lookup() is False
            assert (expected in view.notice.text, "private-marker" not in view.notice.text) == (True, True)
            assert calls == ([] if case.endswith(("empty", "invalid")) else [(work, author)])
            assert view.selection is None
            assert not view.submit_button.enabled
        finally:
            view.close()
            client.delete()
