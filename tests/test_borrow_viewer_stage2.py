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


@pytest.mark.parametrize("route", ["public", "app", "animation"])
@pytest.mark.parametrize("status", [None, 408, 425, 500, 503, "partial"])
def test_viewer_wire_failure_matches_other_borrowed_gets(tmp_path, monkeypatch, route, status):
    from pixivvault_nicegui.external_vault_transport import ShaftTransport, UrlopenVaultRequest
    from pixivvault_nicegui.managed_network_stop_shared_scope import SharedGetOutcomeUncertain
    from stage5_generated_shared_owner import generated_shared_scope
    from test_external_vault import profile
    from test_shared_get_faults import fake_wire

    scope = generated_shared_scope(tmp_path)
    shaft = ShaftTransport(UrlopenVaultRequest(), oauth_profiles=[profile()])
    shaft.bind_shared_pixiv_stop(scope)
    shaft.bind_premium_authorization(lambda: None)
    if status == "partial":
        reply = b"HTTP/1.1 4"
    elif status is None:
        reply = b""
    else:
        reply = f"HTTP/1.1 {status} Fixture\r\nContent-Length: 2\r\n\r\n{{}}".encode("ascii")

    def read():
        if route == "public":
            return shaft.public_illust(WORK)
        if route == "animation":
            return shaft.ugoira_metadata(ACCESS, illust_id=WORK)
        return shaft.illust_detail(ACCESS, illust_id=WORK)

    with monkeypatch.context() as patch, shaft.session_guard(lambda: True):
        state = fake_wire(patch, reply)
        with pytest.raises(VaultError, match="pixiv-outcome-uncertain"):
            read()
        assert sum(part.startswith(b"GET ") for part in state.sends) == 1
        if status == "partial":
            assert scope.gate.inflight_path.exists()
            with pytest.raises(SharedGetOutcomeUncertain):
                scope.require_allowed()
            with pytest.raises(VaultError, match="pixiv-network-stopped"):
                read()
            assert sum(part.startswith(b"GET ") for part in state.sends) == 1
        else:
            assert not scope.gate.inflight_path.exists()
            scope.require_allowed()
            body = b'{"error":false,"body":{"sample":true}}'
            success = fake_wire(patch, f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
            assert shaft.public_illust(WORK) == {"sample": True}
            assert sum(part.startswith(b"GET ") for part in success.sends) == 1


def test_public_and_app_gets_share_pacing_without_auth_on_public():
    from time import monotonic
    from pixivvault_nicegui import external_vault_transport as wire
    from pixivvault_nicegui.pixiv_read_client import _JSON_HEADERS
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
    assert sent[0][2].get("user-agent") == _JSON_HEADERS["User-Agent"]
    assert sent[0][2].get("referer") == _JSON_HEADERS["Referer"]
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
@pytest.mark.parametrize('present', [False, True])
async def test_unknown_own_state_is_checked_on_the_normal_bookmark_button(action_stack, tmp_path, present):
    from nicegui import Client, ui
    from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopGate
    from pixivvault_nicegui.ui.pixiv_action_buttons import PixivActionButtons
    from test_ad_i09_action_boundary_20261119 import Remote

    item = SimpleNamespace(work_id=WORK, author_id=AUTHOR)
    own = Remote(action_stack, item, ManagedNetworkStopGate(tmp_path / "own-confirm.sqlite"), present=present)
    services = SimpleNamespace(pixiv_actions=action_stack.actions, live_client=action_stack.reader)
    client = Client(ui.page("/_borrow_stage2_own_state"))
    try:
        with client:
            controls = PixivActionButtons(services)
            controls.bind(WORK, AUTHOR, confirm_unknown=True)
            assert controls.bookmark.text == "ブクマ"
            assert controls.bookmark.props["icon"] == "favorite_border"
            assert own.gets == [] and own.posts == []
            assert await controls.click("bookmark", controls.bookmark.props["data-action-token"])
            assert controls.bookmark.text == "ブクマ解除"
            assert f"/ajax/illust/{WORK}" in own.gets
            assert own.posts == ([] if present else ["/ajax/illusts/bookmarks/add"])
    finally:
        client.delete()

@pytest.mark.asyncio
async def test_locked_viewer_shows_failure_and_reopen_uses_borrow_again():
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
            assert viewer.viewer.is_open and viewer.viewer.image_status.text
            assert not hasattr(viewer, '_borrow_retry')
            assert not hasattr(viewer, '_borrow_own')
            assert own == []
            viewer.show(RecommendationSelection(artwork, None), card_size="large")
            await viewer._stage2_task
            assert own == []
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


@pytest.mark.asyncio
@pytest.mark.parametrize("known, restriction", [(False, None), (True, 1)])
async def test_borrowed_animation_displays_using_app_metadata_and_cookieless_cdn(known, restriction):
    from fastapi import FastAPI, Request
    from httpx import ASGITransport, AsyncClient
    from nicegui import Client, ui
    from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
    from pixivvault_nicegui.media_routes import register_media_routes
    from pixivvault_nicegui.pixiv_read_client import PublicImageReadClient
    from pixivvault_nicegui.recommendation_media import RecommendationSelection
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ui.recommendation_viewer import RecommendationViewer
    from pixivvault_nicegui.ugoira_fixtures import FixtureUgoiraReader

    fixture = FixtureUgoiraReader()
    manifest = fixture.get_ugoira_manifest(WORK)
    archive = fixture.get_ugoira_archive(manifest)
    medium_url = manifest.archive_url.replace('_ugoira.zip', '_ugoira600x600.zip')
    original_url = manifest.archive_url.replace('_ugoira.zip', '_ugoira1920x1080.zip')

    class AnimationVault(FakeVault):
        def public_illust(self, work, *, pages=False):
            self.calls.append(("public", work, pages))
            return {"id": WORK, "userId": AUTHOR, "illustType": 2, "pageCount": 1}

        def illust_detail(self, work):
            self.calls.append(("app", work))
            return {"id": WORK, "user": {"id": AUTHOR}, "type": "ugoira"}

        def ugoira_metadata(self, work):
            self.calls.append(("animation", work))
            return {"zip_urls": {"medium": medium_url},
                    "frames": [{"file": frame.filename, "delay": frame.delay_ms}
                               for frame in manifest.frames]}

    def own_get(_):
        pytest.fail("Borrowed viewing attempted an own-account GET")

    sent = []

    def cdn(request, _timeout, limit, _deadline):
        assert not request.has_header("Cookie") and not request.has_header("Authorization")
        assert limit >= len(archive)
        sent.append(request.full_url)
        return archive

    services = ApplicationServices(1)
    own = SimpleNamespace(get_ugoira_manifest=own_get, get_ugoira_archive=own_get)
    services.live_client = own
    services._public_images = PublicImageReadClient(transport=cdn)
    vault = AnimationVault()
    services.external_vault = vault
    record = RemoteBookmark(WORK, "illustration", "show", "sample", AUTHOR, "author",
                            (), CDN + "thumb.jpg", "", 1, 2 if known else 0, restriction)
    pin = services.acquire_ranking_images((record,)) if known else None
    app = FastAPI()
    register_media_routes(app, services.images)
    request = Request({"type": "http", "path": "/", "headers": [], "app": app})
    client = Client(ui.page("/_borrow_stage2_animation"), request=request)
    try:
        with client:
            viewer = RecommendationViewer(services, ui.column(), on_close=lambda: None)
            viewer.show(RecommendationSelection(record.as_artwork(), pin), card_size="large")
            try:
                await viewer._stage2_task
                await viewer._animation_task
                detail = ("public", WORK, False) if restriction is None else ("app", WORK)
                assert vault.calls == [detail, ("animation", WORK)]
                assert sent == [original_url]
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as http:
                    response = await http.get(viewer.viewer_image.props["src"])
                assert response.status_code == 200
                assert response.headers["content-type"] == "image/gif"
                assert response.content == viewer._displayed_gif.data
            finally:
                viewer.close()
    finally:
        client.delete()
        if pin is not None:
            pin.close()
        services.external_vault = None
        services.live_client = None
        services.close()


def test_vault_reads_ugoira_metadata_with_the_borrowed_app_route(tmp_path):
    from pixivvault_nicegui.external_vault_transport import ACCOUNT, UGOIRA_METADATA, VaultResponse
    from test_oauth_send_boundary import make_vault

    metadata = {"zip_urls": {}, "frames": []}
    vault, wire, scope = make_vault(tmp_path, [
        VaultResponse(200, {"account": {"access_token": ACCESS}, "expiresAt": 9000000}),
        VaultResponse(200, {"ugoira_metadata": metadata}),
        VaultResponse(403, {}),
    ])
    try:
        vault.refresh(1)
        assert vault.ugoira_metadata(WORK) == metadata
        with pytest.raises(VaultError, match="pixiv-network-stopped"):
            vault.ugoira_metadata(WORK)
        assert scope.gate.snapshot().status_code == 403
        with pytest.raises(VaultError, match="pixiv-network-stopped"):
            vault.public_illust(WORK)
        endpoint = f"{UGOIRA_METADATA}?illust_id={WORK}"
        assert wire.calls == [ACCOUNT, endpoint, endpoint]
    finally:
        vault.close()


def test_unknown_image_source_does_not_use_the_own_viewer_path():
    from pixivvault_nicegui.ui.viewer_controller import ViewerController

    def own_path(_):
        pytest.fail("Unknown image source reached the own-account viewer path")

    selected = SimpleNamespace(work_id=WORK)
    starts = []
    viewer = SimpleNamespace(
        _viewer_state=SimpleNamespace(selected_artwork=selected, closed=False, begin_request=own_path),
        _viewer_active=True, _stage2_pin=None, _stage2_task=None, _stage2_failure=None,
        _uses_stage2=lambda _: True, _viewer_provider=object, _start_stage2=lambda: starts.append(WORK),
    )
    ViewerController.request_image(viewer)
    assert starts == [WORK]


def test_partial_borrowed_details_keep_valid_tags_and_valid_page_variants():
    class Premium(FakeVault):
        def illust_detail(self, work):
            self.calls.append(("app", work))
            return {
                "id": WORK, "user": {"id": AUTHOR}, "type": "manga",
                "tags": [{"name": "known"}, {}, 9, {"name": "also known"}],
                "caption": "<p>kept</p>", "width": True, "height": 640,
                "total_bookmarks": 0, "total_view": "wrong",
                "meta_pages": [
                    {"image_urls": {"large": [], "original": CDN + "p0.jpg"}},
                    {"image_urls": {"large": CDN + "p1.jpg", "original": {}}},
                ],
            }

    vault = Premium()
    session = ViewerRead(vault, object(), WORK, AUTHOR, restriction=1)
    assert session.get_artwork_pages(WORK) == (CDN + "p0.jpg", CDN + "p1.jpg")
    assert session.details() == {
        "description": "kept", "tags": ("known", "also known"), "create_date": None,
        "bookmarkCount": 0, "viewCount": None, "width": None, "height": 640,
    }
    assert not session.supports_original
    assert vault.calls == [("app", WORK)]


@pytest.mark.parametrize("fields", [{"visible": False}, {"is_deleted": True}, {"is_masked": True}])
def test_detail_never_exposes_unavailable_app_work(fields):
    class Premium(FakeVault):
        def illust_detail(self, work):
            return dict(super().illust_detail(work), **fields)

    vault = Premium()
    with pytest.raises(VaultError, match="borrow-unsupported"):
        ViewerRead(vault, object(), WORK, AUTHOR, restriction=1).details()
    assert vault.calls == [("app", WORK)]


@pytest.mark.asyncio
async def test_author_card_keeps_animation_when_detail_type_is_missing():
    from fastapi import FastAPI, Request
    from httpx import ASGITransport, AsyncClient
    from nicegui import Client, ui
    from pixivvault_nicegui.media_routes import register_media_routes
    from pixivvault_nicegui.pixiv_read_client import PublicImageReadClient
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ugoira_fixtures import FixtureUgoiraReader
    from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView

    fixture = FixtureUgoiraReader()
    manifest = fixture.get_ugoira_manifest(WORK)
    archive = fixture.get_ugoira_archive(manifest)
    high_quality = manifest.archive_url.replace('_ugoira.zip', '_ugoira1920x1080.zip')

    class Premium(FakeVault):
        def __init__(self):
            FakeVault.__init__(self)
            self.session = object()

        def viewer_read_epoch(self):
            return 1

        def user_illusts(self, author, **kwargs):
            self.calls.append(("author", author))
            return {"illusts": [{"id": WORK, "user": {"id": AUTHOR},
                                 "type": "ugoira", "x_restrict": 1}],
                    "_borrow_session": self.session}

        def illust_detail(self, work):
            self.calls.append(("app", work))
            return {"id": work, "user": {"id": AUTHOR}, "caption": "animation description"}

        def ugoira_metadata(self, work):
            self.calls.append(("animation", work))
            return {"zip_urls": {"medium": [], "original": high_quality},
                    "frames": [{"file": frame.filename, "delay": frame.delay_ms}
                               for frame in manifest.frames]}

    def own_get(*args, **kwargs):
        pytest.fail("Borrowed author/viewer attempted an own-account read")

    sent = []

    def cdn(request, _timeout, limit, _deadline):
        assert not request.has_header("Cookie") and not request.has_header("Authorization")
        assert limit >= len(archive)
        sent.append(request.full_url)
        return archive

    services = ApplicationServices(1)
    own = SimpleNamespace(get_ugoira_manifest=own_get, get_ugoira_archive=own_get,
                          get_user_works=own_get, get_artwork_pages=own_get)
    services.live_client = own
    services._public_images = PublicImageReadClient(transport=cdn)
    vault = services.external_vault = Premium()
    app = FastAPI()
    register_media_routes(app, services.images)
    request = Request({"type": "http", "path": "/", "headers": [], "app": app})
    client = Client(ui.page("/_borrow_author_animation"), request=request)
    try:
        with client:
            overlay = AuthorBrowseView(services, own)
            try:
                await overlay.show(AUTHOR, "Author")
                overlay.gallery.open(WORK)
                gallery = overlay.gallery
                await gallery._stage2_task
                await gallery._animation_task
                gallery.toggle_details()
                await gallery._stage2_detail_task
                assert vault.calls == [("author", AUTHOR), ("app", WORK), ("animation", WORK)]
                assert sent == [high_quality]
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as http:
                    response = await http.get(gallery.viewer_image.props["src"])
                assert response.status_code == 200 and response.headers["content-type"] == "image/gif"
                assert response.content == gallery._displayed_gif.data
                assert gallery._stage2_read.details()["description"] == "animation description"
            finally:
                overlay.close()
    finally:
        client.delete()
        services.external_vault = None
        services.live_client = None
        services.close()


def test_partial_public_first_image_does_not_reject_later_regular_variant():
    class Premium(FakeVault):
        def public_illust(self, work, *, pages=False):
            result = super().public_illust(work, pages=pages)
            if not pages:
                result["urls"] = {"original": CDN + "first-original.jpg"}
            else:
                result[0]["urls"]["original"] = CDN + "first-original.jpg"
            return result

    vault = Premium()
    read = ViewerRead(vault, object(), WORK, AUTHOR)
    expected = (CDN + "p0.jpg", CDN + "p1.jpg")
    read.prepare_pages(0)
    assert read.get_artwork_pages(WORK) == expected
    assert vault.calls == [("public", WORK, False), ("public", WORK, True)]


def test_unusable_optional_animation_original_does_not_hide_valid_archive():
    class Premium(FakeVault):
        def ugoira_metadata(self, work):
            return {"zip_urls": {"original": CDN + "not-archive.jpg",
                                 "medium": f"https://i.pximg.net/img-zip-ugoira/{WORK}_ugoira600x600.zip"},
                    "frames": [{"file": "000001.jpg", "delay": 100}]}

    session = ViewerRead(Premium(), object(), WORK, AUTHOR, restriction=1)
    assert session.get_ugoira_manifest(WORK).archive_url.endswith(f"/{WORK}_ugoira1920x1080.zip")
