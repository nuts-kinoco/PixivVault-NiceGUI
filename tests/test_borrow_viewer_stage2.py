from datetime import datetime
from types import SimpleNamespace

import pytest
from test_original_author_follow import action_stack  # noqa: F401

from pixivvault_nicegui.external_vault import VaultError
from pixivvault_nicegui.premium_read import BorrowedReadUnavailable
from pixivvault_nicegui.viewer_metadata import ViewerRead

WORK = "101"
AUTHOR = "202"
CDN = "https://i.pximg.net/img-original/"
ACCESS = "synthetic-access"
OWN_COOKIE = "synthetic-own"


class FakeVault:
    def __init__(self):
        self.calls = []
        self.open = True
        self.premium_authorization = SimpleNamespace(status=lambda: {"enabled": True})

    def status(self):
        return {"open": self.open, "mode": "nana7mi"}

    def public_illust(self, work, *, pages=False):
        self.calls.append(("public", work, pages))
        if pages:
            return [{"urls": {"regular": CDN + f"p{n}.jpg"}, "width": 500,
                     "height": 600} for n in range(2)]
        return {"id": WORK, "userId": AUTHOR, "description": "description",
                "tags": {"tags": [{"tag": "tag"}]}, "createDate": "2026-01-01",
                "width": 500, "height": 600, "bookmarkCount": 0, "viewCount": 23,
                "xRestrict": 0, "pageCount": 2, "bookmarkData": {"id": "303"}}

    def illust_detail(self, work):
        self.calls.append(("app", work))
        return {"id": int(WORK), "user": {"id": int(AUTHOR), "is_followed": True},
                "is_bookmarked": True, "caption": "restricted", "x_restrict": 1,
                "meta_pages": [{"image_urls": {"large": CDN + f"p{n}.jpg"}} for n in range(2)]}


def test_public_viewer_details_and_image_order_are_reused():
    vault = FakeVault()
    session = ViewerRead(vault, object(), WORK, AUTHOR, restriction=0)
    assert session.get_artwork_pages(WORK) == tuple(CDN + f"p{n}.jpg" for n in range(2))
    metadata = session.details()
    assert [metadata[key] for key in ("description", "tags", "create_date",
                                    "bookmarkCount", "viewCount", "width", "height")] == [
        "description", ("tag",), "2026-01-01", 0, 23, 500, 600]
    assert "bookmarkData" not in metadata
    assert len(vault.calls) == 2


def test_restricted_viewer_never_calls_own_or_public_and_keeps_missing_fields_unknown():
    vault = FakeVault()
    session = ViewerRead(vault, object(), WORK, AUTHOR, restriction=1)
    assert len(session.get_artwork_pages(WORK)) == 2
    assert session.details()["bookmarkCount"] is None
    assert session.details()["tags"] is None
    assert vault.calls == [("app", WORK)]


def test_borrow_unavailable_does_not_switch_to_own():
    vault = FakeVault()
    vault.open = False
    with pytest.raises(BorrowedReadUnavailable) as raised:
        ViewerRead(vault, object(), WORK, AUTHOR, restriction=1).details()
    assert raised.value.may_use_own
    assert vault.calls == []

@pytest.mark.parametrize("status", [401, 403, 429])
def test_public_stop_latches_for_every_pixiv_read_route(tmp_path, status):
    from pixivvault_nicegui.external_vault_transport import VaultResponse
    from test_oauth_send_boundary import make_vault

    vault, wire, scope = make_vault(tmp_path, [VaultResponse(status, {"error": True})])
    try:
        with pytest.raises(VaultError, match="pixiv-network-stopped"):
            vault.public_illust(WORK)
        assert scope.gate.snapshot().blocked
        with pytest.raises(VaultError, match="pixiv-network-stopped"):
            vault.public_illust(WORK, pages=True)
        with vault.transport.session_guard(lambda: True):
            with pytest.raises(VaultError, match="pixiv-network-stopped"):
                vault.transport.illust_detail(ACCESS, illust_id=WORK)
        assert len(wire.calls) == 1
    finally:
        vault.close()


def test_public_unknown_result_stops_following_gets(tmp_path):
    from test_oauth_send_boundary import make_vault

    vault, wire, scope = make_vault(tmp_path, [VaultError("transport-failed")])
    try:
        with pytest.raises(VaultError, match="pixiv-outcome-uncertain"):
            vault.public_illust(WORK)
        assert scope.preview_uncertain_get_recovery() is not None
        with pytest.raises(VaultError, match="pixiv-network-stopped"):
            vault.public_illust(WORK, pages=True)
        assert len(wire.calls) == 1
    finally:
        vault.close()


def test_public_and_app_gets_share_pacing_without_auth_on_public():
    from time import monotonic
    from pixivvault_nicegui import external_vault_transport as wire
    from test_premium_borrow_routes import transport

    sent = []

    def send(method, url, *, headers, **kwargs):
        sent.append((method, url, {key.casefold(): value for key, value in headers.items()},
                     monotonic()))
        return wire.VaultResponse(200, {"error": False, "body": {"id": WORK}})

    shaft = transport(send)
    shaft.public_illust(WORK)
    shaft.illust_detail(ACCESS, illust_id=WORK)
    assert [entry[0] for entry in sent] == ["GET", "GET"]
    assert "cookie" not in sent[0][2] and "authorization" not in sent[0][2]
    assert "cookie" not in sent[1][2] and sent[1][2]["authorization"] == "Bearer " + ACCESS
    assert sent[1][3] - sent[0][3] >= 0.299
    with pytest.raises(VaultError, match="pixiv-method-rejected"):
        shaft._request("POST", wire.DETAIL, {})
    with pytest.raises(VaultError, match="authorization-rejected"):
        shaft._request("GET", sent[0][1], {"Authorization": ACCESS})
    with pytest.raises(VaultError, match="cookie-rejected"):
        shaft._request("GET", sent[0][1], {"Cookie": OWN_COOKIE})
    assert len(sent) == 2


def test_unknown_public_payload_may_use_app_but_stop_cannot():
    vault = FakeVault()

    def masked(*_args, **_kwargs):
        vault.calls.append(("public", WORK, False))
        return {"id": WORK, "userId": AUTHOR, "isMasked": True}

    vault.public_illust = masked
    assert len(ViewerRead(vault, object(), WORK, AUTHOR).get_artwork_pages(WORK)) == 2
    assert vault.calls == [("public", WORK, False), ("app", WORK)]

    def stopped(*_args, **_kwargs):
        raise VaultError("pixiv-network-stopped")

    vault.public_illust = stopped
    with pytest.raises(VaultError, match="pixiv-network-stopped"):
        ViewerRead(vault, object(), WORK, AUTHOR).get_artwork_pages(WORK)
    assert len(vault.calls) == 2


@pytest.mark.asyncio
async def test_viewer_public_pages_decode_before_detail_and_own_actions_remain_own(action_stack, tmp_path):
    import asyncio
    from io import BytesIO
    from PIL import Image
    from nicegui import Client, ui
    from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
    from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopGate
    from pixivvault_nicegui.pixiv_read_client import PublicImageReadClient
    from pixivvault_nicegui.recommendation_media import RecommendationSelection
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ui.recommendation_viewer import RecommendationViewer
    from test_ad_i09_action_boundary_20261119 import Remote

    await action_stack.actions.verify_account()
    assert action_stack.actions.cached_verified_account_id is not None
    services = ApplicationServices(1)
    services.external_vault = vault = FakeVault()
    services.live_client = action_stack.reader
    services.pixiv_actions = action_stack.actions
    services._viewer_bookmark_sync = (
        action_stack.reader, action_stack.actions.cached_verified_account_id,
        datetime.now().isoformat(), frozenset({("illust", WORK)}),
    )
    services.following_sync = SimpleNamespace(snapshot=lambda account: SimpleNamespace(
        account_id=account, last_synced_at=datetime.now().isoformat(), authors=(),
    ))
    output = BytesIO()
    Image.new("RGB", (8, 12), "red").save(output, format="PNG")
    sent_cdn = []

    def cdn(request, *_args):
        assert not request.has_header("Cookie") and not request.has_header("Authorization")
        sent_cdn.append(request.full_url)
        return output.getvalue()

    services._public_images = PublicImageReadClient(transport=cdn)
    icon = RemoteBookmark(WORK, "illustration", "show", "sample", AUTHOR, "author",
                          (), CDN + "thumb.jpg", "", 2, 1, 0)
    original_pin = services.acquire_ranking_images((icon,))
    item = icon.as_artwork()
    own = Remote(action_stack, item, ManagedNetworkStopGate(tmp_path / "write-stop.sqlite"))
    client = Client(ui.page("/_borrow_stage2_isolated"))
    try:
        with client:
            viewer = RecommendationViewer(services, ui.column(), on_close=lambda: None)
            viewer.show(RecommendationSelection(item, original_pin), card_size="large")
            await viewer._stage2_task
            assert vault.calls == [("public", WORK, True)]
            assert viewer._stage2_pin is not None
            await asyncio.to_thread(viewer._stage2_pin.get, WORK, 0)
            viewer.move_page(1)
            assert viewer.viewer_counter.text == "2/2"
            await asyncio.to_thread(viewer._stage2_pin.get, WORK, 1)
            assert sent_cdn == [CDN + "p0.jpg", CDN + "p1.jpg"]

            viewer.toggle_details()
            await viewer._stage2_detail_task
            assert viewer.description.text == "description"
            assert "ブクマ 0 · 閲覧 23 · 解像度 500 × 600" in viewer.viewer.numbers.text
            assert vault.calls == [("public", WORK, True), ("public", WORK, False)]
            assert own.gets == [] and own.posts == []
            binding = viewer._pixiv_actions
            assert binding.bookmark.text == "ブクマ解除"
            assert binding.follow.text == "フォロー"
            assert await binding.click("bookmark", binding.bookmark.props["data-action-token"])
            assert binding.bookmark.text == "ブクマ"
            assert await binding.click("bookmark", binding.bookmark.props["data-action-token"])
            assert [path.rsplit("/", 1)[-1] for path in own.posts] == ["delete", "add"]
            action_stack.actions._writer._transport = action_stack.http.post
            assert await binding.click("follow", binding.follow.props["data-action-token"])
            assert binding.follow.text == "フォロー解除"
            assert AUTHOR in action_stack.http.following
            assert len(vault.calls) == 2

            services._viewer_bookmark_sync = None
            viewer.close()
    finally:
        client.delete()
        original_pin.close()
        services.external_vault = None
        services.live_client = None
        services.pixiv_actions = None
        services.following_sync = None
        services.close()


@pytest.mark.asyncio
async def test_unknown_own_state_requires_an_explicit_get_before_write(action_stack, tmp_path):
    from nicegui import Client, ui
    from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopGate
    from pixivvault_nicegui.ui.pixiv_action_buttons import PixivActionButtons
    from test_ad_i09_action_boundary_20261119 import Remote

    item = SimpleNamespace(work_id=WORK, author_id=AUTHOR)
    own = Remote(action_stack, item, ManagedNetworkStopGate(tmp_path / "own-confirm.sqlite"))
    services = SimpleNamespace(pixiv_actions=action_stack.actions, live_client=action_stack.reader)
    client = Client(ui.page("/_borrow_stage2_own_state"))
    try:
        with client:
            controls = PixivActionButtons(services)
            controls.bind(WORK, AUTHOR, confirm_unknown=True)
            assert "未確認" in controls.bookmark.text
            assert own.gets == [] and own.posts == []
            assert await controls.click("bookmark", controls.bookmark.props["data-action-token"])
            assert controls.bookmark.text == "ブクマ解除"
            assert f"/ajax/illust/{WORK}" in own.gets
            assert own.posts == []
    finally:
        client.delete()

@pytest.mark.asyncio
async def test_locked_viewer_sends_own_get_only_after_current_explicit_choice():
    from nicegui import Client, ui
    from pixivvault_nicegui.models import Artwork
    from pixivvault_nicegui.recommendation_media import RecommendationSelection
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ui.recommendation_viewer import RecommendationViewer

    services = ApplicationServices(1)
    services.external_vault = FakeVault()
    services.external_vault.open = False
    own = []
    services.live_client = SimpleNamespace(
        get_artwork_pages=lambda work_id: own.append(work_id) or (CDN + "p0.jpg",))
    # GET is faked and no browser is started. The adapter only publishes an
    # internal image URL, so no CDN data is needed in this test.
    services._public_images = SimpleNamespace(close=lambda: None)
    client = Client(ui.page("/_borrow_stage2_own_once"))
    try:
        with client:
            viewer = RecommendationViewer(services, ui.column(), on_close=lambda: None)
            artwork = Artwork(WORK, "sample", "author", author_id=AUTHOR, x_restrict=0)
            viewer.show(RecommendationSelection(artwork, None), card_size="large")
            await viewer._stage2_task
            assert viewer._borrow_own.visible and own == []
            choice = viewer._borrow_own.props["data-borrow-choice"]
            viewer._choose_viewer_route("stale", True)
            assert own == []
            viewer._choose_viewer_route(choice, True)
            await viewer._stage2_task
            assert own == [WORK]
            assert viewer._stage2_pin is not None
            viewer.show(RecommendationSelection(artwork, None), card_size="large")
            await viewer._stage2_task
            viewer._choose_viewer_route(choice, True)
            assert own == [WORK]
            viewer.close()
    finally:
        client.delete()
        services.external_vault = None
        services.live_client = None
        services.close()


def test_new_routes_respect_deadline_and_cancel_while_waiting():
    from time import monotonic
    from pixivvault_nicegui.external_vault_transport import VaultResponse
    from pixivvault_nicegui.pixiv_read_client import read_deadline_scope
    from pixivvault_nicegui.request_policy import request_scope
    from test_premium_borrow_routes import transport

    sent = []
    shaft = transport(lambda method, url, **_: sent.append(method) or
                      VaultResponse(200, {"error": False, "body": {}}))
    shaft.public_illust(WORK)
    with read_deadline_scope(monotonic() + .08):
        with pytest.raises(VaultError, match="read-deadline"):
            shaft.public_illust(WORK, pages=True)

    def cancel():
        raise VaultError("stale-session")

    with request_scope(checkpoint=cancel):
        with pytest.raises(VaultError, match="stale-session"):
            shaft.illust_detail(ACCESS, illust_id=WORK)
    assert sent == ["GET"]

def test_unknown_public_manga_can_start_first_image_before_the_full_list():
    class PublicManga(FakeVault):
        def public_illust(self, work, *, pages=False):
            result = super().public_illust(work, pages=pages)
            if not pages:
                result["urls"] = {"regular": CDN + "p0.jpg"}
                result["illustType"] = 1
            return result

    vault = PublicManga()
    reader = ViewerRead(vault, object(), WORK, AUTHOR)
    assert reader.prepare_pages(0) == (CDN + "p0.jpg",)
    assert reader.page_count == 2 and not reader.pages_complete
    assert reader.details()["viewCount"] == 23
    assert vault.calls == [("public", WORK, False)]
    assert reader.get_artwork_pages(WORK) == (CDN + "p0.jpg", CDN + "p1.jpg")
    assert reader.pages_complete
    assert vault.calls == [("public", WORK, False), ("public", WORK, True)]
