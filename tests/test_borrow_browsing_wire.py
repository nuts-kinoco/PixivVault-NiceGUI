import pytest

from pixivvault_nicegui.external_vault import VaultError
from pixivvault_nicegui.external_vault_transport import ACCOUNT, INVALID, OAUTH, ONLINE, VaultResponse
from pixivvault_nicegui.request_policy import request_scope
from test_borrow_viewer_stage2 import ACCESS, AUTHOR, WORK
from test_oauth_send_boundary import make_vault


@pytest.mark.parametrize("route", ["ranking", "author", "detail", "animation"])
@pytest.mark.parametrize("stop", [401, 429])
def test_browsing_stop_sends_once_and_blocks_all_routes(tmp_path, route, stop):
    vault, wire, scope = make_vault(tmp_path, [
        VaultResponse(200, {"account": {"access_token": ACCESS}, "expiresAt": 9000000}),
        VaultResponse(stop, {}),
    ])
    reads = {
        "ranking": vault.ranking,
        "author": lambda: vault.user_illusts(AUTHOR),
        "detail": lambda: vault.illust_detail(WORK),
        "animation": lambda: vault.ugoira_metadata(WORK),
    }
    try:
        vault.refresh(1)
        with pytest.raises(VaultError, match="pixiv-network-stopped"):
            reads[route]()
        assert scope.gate.snapshot().status_code == stop
        for read in reads.values():
            with pytest.raises(VaultError, match="pixiv-network-stopped"):
                read()
        assert wire.calls[0] == ACCOUNT and len(wire.calls) == 2
        assert vault._snapshot()[1]["slots"]["1"]["consecutive_failures"] == 0
    finally:
        vault.close()


def test_cancelled_detail_does_not_publish_borrowed_account_failure(tmp_path):
    vault, wire, _ = make_vault(tmp_path, [
        VaultResponse(200, {"account": {"access_token": ACCESS}, "expiresAt": 9000000}),
        VaultResponse(200, {"illust": {"id": WORK}}),
    ])

    def cancel():
        raise VaultError("stale-session")

    try:
        vault.refresh(1)
        with request_scope(before_send=cancel, allow_retry=False):
            with pytest.raises(VaultError, match="stale-session"):
                vault.illust_detail(WORK)
        assert wire.calls == [ACCOUNT]
        assert vault._snapshot()[1]["slots"]["1"]["consecutive_failures"] == 0
    finally:
        vault.close()


@pytest.mark.parametrize("route", ["ranking", "author", "detail", "animation"])
@pytest.mark.parametrize("status, code", [(400, "invalid-grant"), (429, "borrowed-rate-limited")])
def test_browsing_does_not_replay_a_rejected_get_with_a_second_account(tmp_path, route, status, code):
    alternate = ACCESS + "-alternate"
    body = {"error": "invalid_grant"} if status == 400 else {}
    vault, wire, scope = make_vault(tmp_path, [
        VaultResponse(200, {"account": {"access_token": ACCESS, "user": {"id": 71}}, "expiresAt": 9000000}),
        VaultResponse(200, {"account": {"access_token": alternate, "user": {"id": 72}}, "expiresAt": 9000000}),
        VaultResponse(status, body),
        VaultResponse(200, {"illusts": [], "illust": {}, "ugoira_metadata": {}}),
    ])
    reads = {
        "ranking": vault.ranking,
        "author": lambda: vault.user_illusts(AUTHOR),
        "detail": lambda: vault.illust_detail(WORK),
        "animation": lambda: vault.ugoira_metadata(WORK),
    }
    try:
        vault.enable_request_budget(min_interval=0)
        if status == 429:
            vault.transport.set_borrowed_429_scope("account")
        vault.refresh(1)
        vault.refresh(2)
        with pytest.raises(VaultError, match=code):
            reads[route]()
        assert not scope.gate.snapshot().blocked
        assert len(wire.calls) == 3
    finally:
        vault.close()


@pytest.mark.parametrize("route", ["ranking", "author", "detail", "animation"])
def test_expired_browsing_deadline_does_not_start_another_request(tmp_path, route, monkeypatch):
    from time import monotonic
    from types import SimpleNamespace

    from pixivvault_nicegui import external_vault
    from pixivvault_nicegui.pixiv_read_client import read_deadline_scope

    vault, wire, _ = make_vault(tmp_path, [])
    reads = {
        "ranking": vault.ranking,
        "author": lambda: vault.user_illusts(AUTHOR),
        "detail": lambda: vault.illust_detail(WORK),
        "animation": lambda: vault.ugoira_metadata(WORK),
    }
    try:
        deadline = monotonic() + 2
        with read_deadline_scope(deadline):
            monkeypatch.setattr(external_vault, "time", SimpleNamespace(monotonic=lambda: deadline + 1))
            with pytest.raises(VaultError, match="read-deadline"):
                reads[route]()
        assert not wire.calls
    finally:
        vault.close()


@pytest.mark.parametrize("reason", ["stale-page", "stale-session", "read-deadline"])
def test_cancelled_borrowed_payout_cannot_start_oauth(tmp_path, reason):
    from time import monotonic

    from pixivvault_nicegui.pixiv_read_client import _READ_DEADLINE, read_deadline_scope
    from test_oauth_send_boundary import payout

    account = dict(payout().body, quotas=[{"remaining": 0, "resetsAt": 4000000}])
    vault, wire, _ = make_vault(tmp_path, [
        VaultResponse(200, account),
        VaultResponse(200, {"access_token": ACCESS, "expires_in": 3600}),
    ])
    cancelled = False
    deadline_token = None

    def after_payout_send(url):
        nonlocal cancelled, deadline_token
        if url == ACCOUNT:
            if reason != "read-deadline":
                cancelled = True
            else:
                deadline_token = _READ_DEADLINE.set(monotonic() - 1)

    def checkpoint():
        if cancelled:
            raise VaultError(reason)

    wire.before_send = after_payout_send
    try:
        with read_deadline_scope(monotonic() + 30), request_scope(checkpoint=checkpoint, allow_retry=False):
            try:
                with pytest.raises(VaultError, match=reason):
                    vault.illust_detail(WORK)
                assert wire.calls == [ACCOUNT]
                slot = vault._snapshot()[1]["slots"]["1"]
                assert not slot.get("oauth_send_pending")
                assert slot["consecutive_failures"] == 0
                assert slot["payout_not_before"] == 4000
            finally:
                if deadline_token is not None:
                    _READ_DEADLINE.reset(deadline_token)
    finally:
        vault.close()


def test_cancelled_browsing_keeps_unsent_invalid_report_for_keeper(tmp_path):
    from time import monotonic

    from pixivvault_nicegui.pixiv_read_client import read_deadline_scope
    from test_oauth_send_boundary import payout

    vault, wire, _ = make_vault(tmp_path, [
        payout(),
        VaultResponse(400, {"error": "invalid_grant"}),
        VaultResponse(200, {}),
    ])
    cancelled = False

    def after_send(url):
        nonlocal cancelled
        if url == OAUTH:
            cancelled = True

    def checkpoint():
        if cancelled:
            raise VaultError("stale-page")

    wire.before_send = after_send
    try:
        with read_deadline_scope(monotonic() + 30), request_scope(checkpoint=checkpoint, allow_retry=False):
            with pytest.raises(VaultError, match="stale-page"):
                vault.illust_detail(WORK)
            with pytest.raises(VaultError, match="stale-page"):
                vault.transport.online_tick(1000)
        assert wire.calls == [ACCOUNT, OAUTH]
        slot = vault._snapshot()[1]["slots"]["1"]
        assert slot["rejected_refresh_hashes"] and not slot.get("oauth_send_pending")
        assert not slot.get("reported_refresh_hash")
        for _ in range(2):
            vault.transport.online_tick(1000)
        assert wire.calls == [ACCOUNT, OAUTH, INVALID]
    finally:
        vault.close()


def test_cancellation_during_oauth_marker_save_prevents_oauth_send(tmp_path, monkeypatch):
    from time import monotonic

    from pixivvault_nicegui.pixiv_read_client import read_deadline_scope
    from test_oauth_send_boundary import payout

    vault, wire, scope = make_vault(tmp_path, [
        payout(), VaultResponse(200, {"access_token": ACCESS, "expires_in": 3600}),
    ])
    cancelled = False
    publish = vault._publish

    def save_marker(epoch, data):
        nonlocal cancelled
        publish(epoch, data)
        if data["slots"]["1"].get("oauth_send_pending"):
            cancelled = True

    def checkpoint():
        if cancelled:
            raise VaultError("stale-page")

    monkeypatch.setattr(vault, "_publish", save_marker)
    try:
        with read_deadline_scope(monotonic() + 30), request_scope(checkpoint=checkpoint, allow_retry=False):
            with pytest.raises(VaultError, match="stale-page"):
                vault.illust_detail(WORK)
        assert cancelled and wire.calls == [ACCOUNT]
        assert not scope.gate.snapshot().blocked
        assert not vault.status()["oauth_review_required"]
        assert vault._snapshot()[1]["slots"]["1"]["consecutive_failures"] == 0
    finally:
        vault.close()


def test_cancelled_browsing_keeps_online_report_retry_budget(tmp_path):
    from time import monotonic

    from pixivvault_nicegui.pixiv_read_client import read_deadline_scope

    vault, wire, _ = make_vault(tmp_path, [VaultResponse(503, {})] * 4 + [VaultResponse(200, {})])
    transport = vault.transport

    def cancel():
        raise VaultError("stale-page")

    try:
        transport.queue_online("fixture-signing-input", 42, {
            "access_token": ACCESS, "refresh_token": ACCESS + "-refresh",
        }, 1000)
        for now in (1000, 1030, 1090, 1210):
            transport.online_tick(now)
        with read_deadline_scope(monotonic() + 30), request_scope(checkpoint=cancel, allow_retry=False):
            transport.online_tick(1450)
        assert wire.calls == [ONLINE] * 4
        transport.online_tick(1480)
        assert wire.calls == [ONLINE] * 5 and not transport._online
    finally:
        vault.close()


def test_redacted_app_rows_revoke_the_cached_image_urls(tmp_path):
    from test_premium_borrow_routes import row

    listing = dict(row(int(WORK)), page_count=1, image_urls={"large": "https://i.pximg.net/page.jpg"})
    vault, wire, _ = make_vault(tmp_path, [
        VaultResponse(200, {"account": {"access_token": ACCESS}, "expiresAt": 9000000}),
        VaultResponse(200, {"illusts": [listing]}),
        VaultResponse(200, {"illusts": [dict(listing, visible=False)]}),
    ])
    try:
        vault.refresh(1)
        vault.ranking()
        assert vault.get_artwork_pages(WORK) == ("https://i.pximg.net/page.jpg",)
        vault.ranking()
        with pytest.raises(VaultError, match="search-page-metadata-unavailable"):
            vault.get_artwork_pages(WORK)
        assert len(wire.calls) == 3
    finally:
        vault.close()
