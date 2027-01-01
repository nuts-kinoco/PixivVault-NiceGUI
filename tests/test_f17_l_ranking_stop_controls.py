"""F17-L display guard for the ordinary ranking tab; no Pixiv transport."""

from types import SimpleNamespace

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.managed_network_stop_gate import (
    ManagedNetworkGateBusy, ManagedNetworkGateStorageError, ManagedNetworkStopped,
)
from pixivvault_nicegui.ranking_source import RankingPage, RankingReadFailed, RankingSource
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.personal_ranking_view import PersonalRankingView
from pixivvault_nicegui.ui.ranking_view import RankingView


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["403", "429", "unknown"])
@pytest.mark.parametrize("already_stopped", [False, True])
@pytest.mark.parametrize("retain_previous", [False, True])
async def test_durable_refusal_latches_until_tab_reopens(monkeypatch, kind, already_stopped, retain_previous):
    services = ApplicationServices(1)
    services.ranking_source = RankingSource(SimpleNamespace())
    client = Client(ui.page(f"/_f17_ranking_{kind}_{already_stopped}"))
    must_refuse = already_stopped
    calls = []
    reads = []
    view = None

    def snapshot():
        reads.append(must_refuse)
        if must_refuse and kind == "unknown":
            raise ManagedNetworkGateStorageError("local record unavailable")
        return SimpleNamespace(blocked=must_refuse, status_code=int(kind) if must_refuse else None)

    def fetch(*_args, **_kwargs):
        nonlocal must_refuse
        calls.append("local source entry")
        if len(calls) == 1 and not already_stopped:
            must_refuse = True
            if kind == "unknown":
                raise RankingReadFailed(display_refusal=ManagedNetworkGateStorageError("local record unavailable"))
            raise ManagedNetworkStopped(int(kind))
        raise ValueError("ordinary fixture rejection")

    scope = SimpleNamespace(gate=SimpleNamespace(snapshot=snapshot))
    try:
        with client, monkeypatch.context() as local:
            local.setattr(services, "managed_network_stop", scope)
            local.setattr(services, "_pixiv_actions_stop_scopes", (None, scope))
            local.setattr(services, "live_client", SimpleNamespace(close=lambda: None))
            local.setattr(services.ranking_source, "fetch", fetch)
            view = RankingView(services)
            local.setattr(view, "_schedule_hidden_refresh", lambda: None)
            previous = RankingPage(view.query(), 1, (), False, "fixture page") if retain_previous else None
            view.page = previous
            view._auto_loaded = not already_stopped
            view.set_active(True)
            await view._stop_observation_task
            if not already_stopped:
                assert view.fetch_button.enabled
                await view.refresh()
            expected_message = {"403": "選択したCookieの認証を確認", "429": "アクセス制限",
                                "unknown": "記録を確認できません"}[kind]
            assert expected_message in view.notice.text
            assert view.page is previous
            assert ("前の一覧を保持" in view.notice.text) is retain_previous
            assert not view.fetch_button.enabled and not view.gallery.more_button.enabled
            assert len(calls) == (0 if already_stopped else 1)
            assert view._auto_task is None

            # A clear record while the view stays visible does not release this latch.
            must_refuse = False
            read_count, call_count = len(reads), len(calls)
            view.set_active(True)
            view._sync_local_revision()
            await view.refresh()
            assert len(reads) == read_count and len(calls) == call_count
            assert not view.fetch_button.enabled

            view.set_active(False)
            view.set_active(True)
            await view._stop_observation_task
            assert len(reads) == read_count + 1
            assert view.fetch_button.enabled and len(calls) == call_count
            assert view.gallery.more_button.enabled is retain_previous
            assert view._auto_task is None
            await view.refresh()
            assert len(calls) == call_count + 1
            assert view.fetch_button.enabled and view._ranking_stop_notice is None
    finally:
        if view is not None:
            view.close()
        client.delete()
        services.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["ordinary", "busy", "process429"])
async def test_retryability_and_process_restart_are_unchanged(monkeypatch, kind):
    services = ApplicationServices(1)
    services.ranking_source = RankingSource(SimpleNamespace())
    client = Client(ui.page(f"/_f17_control_{kind}"))
    local_entries = []
    view = None

    def fetch(*_args, **_kwargs):
        local_entries.append("local source entry")
        if kind == "busy":
            raise RankingReadFailed(display_refusal=ManagedNetworkGateBusy("fixture contention"))
        raise ValueError("ordinary fixture rejection")

    try:
        with client, monkeypatch.context() as local:
            local.setattr(services, "_request_retry", SimpleNamespace(_rate_stopped=kind == "process429"))
            local.setattr(services.ranking_source, "fetch", fetch)
            view = RankingView(services)
            local.setattr(view, "_schedule_hidden_refresh", lambda: None)
            view.set_active(True)
            await view.refresh()
            if kind == "process429":
                assert not local_entries and "再起動" in view.notice.text
                assert not view.fetch_button.enabled and not view.gallery.more_button.enabled
            else:
                assert len(local_entries) == 1 and view.fetch_button.enabled
                assert view._ranking_stop_notice is None
    finally:
        if view is not None:
            view.close()
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_personal_tab_keeps_its_own_rules(monkeypatch):
    services = ApplicationServices(1)
    calls = []

    def snapshot():
        calls.append("ordinary-ranking gate observation")
        return SimpleNamespace(blocked=True, status_code=403)

    scope = SimpleNamespace(gate=SimpleNamespace(snapshot=snapshot))
    client = Client(ui.page("/_f17_personal_unchanged"))
    view = None
    try:
        with client, monkeypatch.context() as local:
            local.setattr(services, "_pixiv_actions_stop_scopes", (None, scope))
            view = PersonalRankingView(services)
            # This view-only test doesn't start NiceGUI's background server loop.
            local.setattr(view, "_start_context_refresh", lambda: None)
            view.set_active(True)
            view.set_active(False)
            view.set_active(True)
            assert not hasattr(view, "_ranking_stop_notice")
            assert calls == []
    finally:
        if view is not None:
            view.close()
        client.delete()
        services.close()
