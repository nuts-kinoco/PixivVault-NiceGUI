"""DEF-002 reproduction and regression tests for large media idle timeouts.

Uses synthetic openers and a logical clock (no real network, no long wall-clock sleeps).
Verifies that:
- Original images, ugoira ZIPs, display originals, and novel embedded/cover images
  succeed while data keeps arriving past 10 s (and past 120 s / 90 s).
- Idle stalls abort at the original thresholds (15 s for images, 30 s for ugoira ZIP).
- An emergency total deadline prevents infinite Slowloris trickles.
- API 10 s wall-clock limit, size limits, STOP/429, client close, and job cancellation
  are never weakened.
"""

from __future__ import annotations

from contextlib import closing
from email.message import Message
import io
from pathlib import Path
import time
from types import SimpleNamespace
import zipfile

from PIL import Image
import pytest

from pixivvault_nicegui import managed_novel_jobs, owned_https, pixiv_read_client, request_policy
from pixivvault_nicegui.job_service import JobCancelled
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopGate, ManagedNetworkStopped
from pixivvault_nicegui.managed_network_stop_reader import create_exact_managed_read_client
from pixivvault_nicegui.managed_network_stop_shared_scope import ManagedUserNetworkStopGate
from pixivvault_nicegui.managed_network_stop_transport import ManagedNetworkStopTransport
from pixivvault_nicegui.managed_novel_jobs import NovelJobIntent, PinnedNovelSource
from pixivvault_nicegui.media_parity_policy import UgoiraFrame, UgoiraManifest
from pixivvault_nicegui.pixiv_read_client import (
    ClientClosed,
    IMAGE_LIMIT,
    LivePixivReadClient,
    MAX_REQUEST_SECONDS,
    PublicImageReadClient,
    ReadDeadlineExceeded,
    ResponseLimitExceeded,
    UgoiraResponseLimitExceeded,
    read_display_image,
    read_saved_image,
)
from pixivvault_nicegui.request_policy import request_scope
from pixivvault_nicegui.ugoira_archive import MAX_ARCHIVE_BYTES
from pixivvault_nicegui.viewer_metadata import ViewerRead
from read_test_clock import LogicalTimer, ReadClock


ORIGINAL_IMAGE_URL = "https://i.pximg.net/img-original/img/2026/12/22/00/00/00/123456_p0.png"
NOVEL_EMBED_URL = "https://i.pximg.net/novel-cover-original/img/2026/12/22/00/00/00/embed_1.png"
NOVEL_COVER_URL = "https://i.pximg.net/novel-cover-original/img/2026/12/22/00/00/00/cover_1.png"
UGOIRA_ZIP_URL = "https://i.pximg.net/img-zip-ugoira/img/2026/12/22/00/00/00/123456_ugoira1920x1080.zip"
API_EXTRA_URL = "https://www.pixiv.net/ajax/user/extra"


def _write_cookie(root: Path) -> Path:
    path = root / "synthetic-cookie.txt"
    path.write_text(
        "# Netscape HTTP Cookie File\n"
        ".pixiv.net\tTRUE\t/\tTRUE\t4102444800\tPHPSESSID\t55_synthetic\n",
        encoding="ascii",
    )
    return path


def _png_bytes(color=(12, 34, 56)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buf, format="PNG")
    return buf.getvalue()


def _ugoira_zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("000000.png", _png_bytes((10, 20, 30)))
    return buf.getvalue()


class _FakeStreamingResponse:
    """Synthetic HTTP response that advances the logical clock on each read1()."""

    def __init__(
        self,
        clock: ReadClock,
        chunks: list[tuple[float, bytes]],
        *,
        status: int = 200,
        content_length: int | None = None,
        owner=None,
        on_chunk=None,
        open_delay: float = 0.0,
    ):
        self._clock = clock
        self._chunks = list(chunks)
        self._index = 0
        self._status = status
        self._owner = owner
        self._on_chunk = on_chunk
        self._open_delay = open_delay
        self.headers = Message()
        if content_length is not None:
            self.headers["Content-Length"] = str(content_length)
        else:
            self.headers["Content-Length"] = str(sum(len(part) for _, part in self._chunks))
        self.length = int(self.headers["Content-Length"])
        self.closed = False

    def getcode(self) -> int:
        return self._status

    def read1(self, size: int = -1) -> bytes:
        if self._index >= len(self._chunks):
            self.length = 0
            return b""
        delay, payload = self._chunks[self._index]
        self._index += 1
        if self._on_chunk is not None:
            self._on_chunk(self._index - 1)
        if delay:
            self._clock.advance_to(self._clock.monotonic() + delay)
            if self._owner is not None:
                # Mirror socket timeout / fence abort when idle deadline is crossed.
                self._owner.check()
        self.length = max(0, self.length - len(payload))
        return payload

    def close(self) -> None:
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


def _install_fake_wire(monkeypatch, clock: ReadClock, handler):
    """Replace build_opener inside pixiv_read_client while keeping _OwnedReadTransport & HTTPSOwner real."""
    monkeypatch.setattr(owned_https, "Timer", LogicalTimer)
    monkeypatch.setattr(time, "monotonic", clock.monotonic)

    def fake_build_opener(*handlers):
        owner = next((h.owner for h in handlers if isinstance(h, owned_https.OwnedHTTPSHandler)), None)

        class _Opener:
            def open(self, request, timeout=None):
                return handler(request, timeout, owner)

        return _Opener()

    monkeypatch.setattr(pixiv_read_client, "build_opener", fake_build_opener)


def _split_chunks(payload: bytes, count: int, delay: float) -> list[tuple[float, bytes]]:
    size = max(1, (len(payload) + count - 1) // count)
    parts = [payload[i : i + size] for i in range(0, len(payload), size)]
    return [(delay, part) for part in parts]


# ---------------------------------------------------------------------------
# Group 1: Reproduction tests (MUST FAIL on 04ddaf0f, PASS after DEF-002 fix)
# ---------------------------------------------------------------------------


def test_original_image_streaming_past_10s_and_120s_succeeds(tmp_path, monkeypatch):
    clock = ReadClock(monkeypatch, owned_https)
    payload = _png_bytes() + b"\x00" * (28 * 1024)
    # 30 chunks * 5.0 s = 150.0 s total (> 10 s and > 120 s), each gap 5.0 s < 15.0 s.
    chunks = _split_chunks(payload, 30, 5.0)
    seen_timeouts = []

    def handle(request, timeout, owner):
        seen_timeouts.append(timeout)
        return _FakeStreamingResponse(clock, chunks, owner=owner)

    _install_fake_wire(monkeypatch, clock, handle)
    gate = ManagedNetworkStopGate(tmp_path / "gate.sqlite")
    with create_exact_managed_read_client(_write_cookie(tmp_path), gate) as client:
        client.set_request_admission(lambda _deadline: None)
        result = read_saved_image(client, ORIGINAL_IMAGE_URL)

    assert result == payload
    assert seen_timeouts == [pytest.approx(15.0, abs=0.01)]
    assert not gate.snapshot().blocked


def test_ugoira_zip_streaming_past_10s_and_15s_gap_succeeds(tmp_path, monkeypatch):
    clock = ReadClock(monkeypatch, owned_https)
    payload = _ugoira_zip_bytes() + b"\x00" * (14 * 1024)
    # 7 chunks * 20.0 s = 140.0 s total (> 10 s, > 120 s), each gap 20.0 s (> 15 s image idle, < 30 s ugoira idle).
    chunks = _split_chunks(payload, 7, 20.0)
    seen_timeouts = []

    def handle(request, timeout, owner):
        seen_timeouts.append(timeout)
        return _FakeStreamingResponse(clock, chunks, owner=owner)

    _install_fake_wire(monkeypatch, clock, handle)
    manifest = UgoiraManifest(
        work_id="123456",
        archive_url=UGOIRA_ZIP_URL,
        frames=(UgoiraFrame("000000.png", 100),),
        duration_ms=100,
    )

    # 1) LivePixivReadClient.get_ugoira_archive
    with LivePixivReadClient(_write_cookie(tmp_path)) as client:
        client._verified_identity = "55"
        client.set_request_admission(lambda _deadline: None)
        assert client.get_ugoira_archive(manifest) == payload

    # 2) PublicImageReadClient.get_ugoira_archive
    with closing(PublicImageReadClient()) as public_client:
        public_client.set_request_admission(lambda _deadline: None)
        assert public_client.get_ugoira_archive(UGOIRA_ZIP_URL) == payload

    # 3) ViewerRead.get_ugoira_archive (previously capped by read_deadline_scope(120s))
    with LivePixivReadClient(_write_cookie(tmp_path)) as own_reader:
        own_reader._verified_identity = "55"
        own_reader.set_request_admission(lambda _deadline: None)
        viewer = ViewerRead(None, own_reader, "123456", "55", own_once=True)
        assert viewer.get_ugoira_archive(manifest) == payload

    assert seen_timeouts == [
        pytest.approx(30.0, abs=0.01),
        pytest.approx(30.0, abs=0.01),
        pytest.approx(30.0, abs=0.01),
    ]


def test_display_original_image_streaming_past_10s_succeeds(tmp_path, monkeypatch):
    clock = ReadClock(monkeypatch, owned_https)
    payload = _png_bytes((200, 100, 50)) + b"\x00" * (22 * 1024)
    # 22 chunks * 6.0 s = 132.0 s total (> 10 s and > 120 s), each gap 6.0 s < 15.0 s.
    chunks = _split_chunks(payload, 22, 6.0)

    def handle(request, timeout, owner):
        return _FakeStreamingResponse(clock, chunks, owner=owner)

    _install_fake_wire(monkeypatch, clock, handle)
    with LivePixivReadClient(_write_cookie(tmp_path)) as client:
        assert read_display_image(client, ORIGINAL_IMAGE_URL) == payload
    with closing(PublicImageReadClient()) as public_client:
        assert read_display_image(public_client, ORIGINAL_IMAGE_URL) == payload


def test_novel_embedded_and_cover_images_streaming_past_10s_and_90s_succeed(tmp_path, monkeypatch):
    clock = ReadClock(monkeypatch, owned_https)
    embed_png = _png_bytes((10, 120, 200))
    cover_png = _png_bytes((200, 120, 10))
    # Each image takes 10 chunks * 5.5 s = 55.0 s -> total 110.0 s (> 10 s AND > 90 s novel bundle cap).
    by_url = {
        NOVEL_EMBED_URL: _split_chunks(embed_png, 10, 5.5),
        NOVEL_COVER_URL: _split_chunks(cover_png, 10, 5.5),
    }

    def handle(request, timeout, owner):
        return _FakeStreamingResponse(clock, by_url[request.full_url], owner=owner)

    _install_fake_wire(monkeypatch, clock, handle)
    with LivePixivReadClient(_write_cookie(tmp_path)) as client:
        client.set_request_admission(lambda _deadline: None)
        source = PinnedNovelSource(client, {"1001": "55"})
        body = {
            "id": "1001",
            "userId": "55",
            "userName": "Synthetic Author",
            "title": "Slow Embedded Assets Novel",
            "content": "Before [uploadedimage:9001] After",
            "coverUrl": NOVEL_COVER_URL,
            "textEmbeddedImages": {
                "9001": {"urls": {"original": NOVEL_EMBED_URL}},
            },
        }
        intent = NovelJobIntent("1001", "55", output_format="EPUB", chapter_ids=("1001",))
        context = SimpleNamespace(checkpoint=lambda: None)
        bundle, metadata = source.bundle(body, intent, context)

    assert metadata["title"] == "Slow Embedded Assets Novel"
    assert any(name.endswith(".epub") for name in bundle)


# ---------------------------------------------------------------------------
# Group 2: Idle stall cutoff, emergency cap, API 10 s limit, safety invariants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stall_phase", ["before_headers", "mid_body"])
def test_image_stall_at_15s_raises_read_deadline_exceeded(tmp_path, monkeypatch, stall_phase):
    clock = ReadClock(monkeypatch, owned_https)
    start = clock.monotonic()
    payload = _png_bytes()

    def handle(request, timeout, owner):
        if stall_phase == "before_headers":
            # 14.0 s is still under the 15.0 s image idle timeout; 15.0 s triggers cutoff.
            clock.advance_to(clock.monotonic() + 14.0)
            owner.check()
            clock.advance_to(clock.monotonic() + 1.0)
            owner.check()
            raise AssertionError("owner.check() should have fired at 15 s")
        # Make progress for 20 s (4 * 5 s), then stall for 15 s (total 35 s).
        chunks = _split_chunks(payload, 5, 5.0)
        chunks[-1] = (15.0, chunks[-1][1])
        return _FakeStreamingResponse(clock, chunks, owner=owner)

    _install_fake_wire(monkeypatch, clock, handle)
    with LivePixivReadClient(_write_cookie(tmp_path)) as client:
        client.set_request_admission(lambda _deadline: None)
        with pytest.raises(ReadDeadlineExceeded):
            read_saved_image(client, ORIGINAL_IMAGE_URL)
    elapsed = clock.monotonic() - start
    assert elapsed == pytest.approx(15.0 if stall_phase == "before_headers" else 35.0, abs=0.01)


def test_ugoira_zip_stall_at_30s_raises_read_deadline_exceeded(tmp_path, monkeypatch):
    clock = ReadClock(monkeypatch, owned_https)
    start = clock.monotonic()
    payload = _ugoira_zip_bytes()
    # Two chunks at 20 s each (40 s total), then 30 s stall -> must abort at 70 s.
    chunks = [(20.0, payload[:10]), (20.0, payload[10:20]), (30.0, payload[20:])]

    def handle(request, timeout, owner):
        return _FakeStreamingResponse(clock, chunks, owner=owner)

    _install_fake_wire(monkeypatch, clock, handle)
    manifest = UgoiraManifest(
        work_id="123456",
        archive_url=UGOIRA_ZIP_URL,
        frames=(UgoiraFrame("000000.png", 100),),
        duration_ms=100,
    )
    with LivePixivReadClient(_write_cookie(tmp_path)) as client:
        client._verified_identity = "55"
        client.set_request_admission(lambda _deadline: None)
        with pytest.raises(ReadDeadlineExceeded):
            client.get_ugoira_archive(manifest)
    assert (clock.monotonic() - start) == pytest.approx(70.0, abs=0.01)


def test_large_media_emergency_total_deadline_stops_infinite_trickle(tmp_path, monkeypatch):
    clock = ReadClock(monkeypatch, owned_https)
    start = clock.monotonic()
    # 1 byte every 10 s (< 15 s idle timeout), repeated 400 times = 4000 s (> 3600 s emergency cap).
    chunks = [(10.0, b"x") for _ in range(400)]

    def handle(request, timeout, owner):
        return _FakeStreamingResponse(clock, chunks, owner=owner)

    _install_fake_wire(monkeypatch, clock, handle)
    with LivePixivReadClient(_write_cookie(tmp_path)) as client:
        client.set_request_admission(lambda _deadline: None)
        with pytest.raises(ReadDeadlineExceeded):
            read_saved_image(client, ORIGINAL_IMAGE_URL)
    assert (clock.monotonic() - start) == pytest.approx(3600.0, abs=0.01)


def test_api_request_still_capped_at_10s_even_while_streaming(tmp_path, monkeypatch):
    clock = ReadClock(monkeypatch, owned_https)
    body = b'{"error":false,"body":{"id":"55"}}'
    # 5 chunks * 3.0 s = 15.0 s (> MAX_REQUEST_SECONDS = 10.0): API MUST still fail at 10 s.
    chunks = _split_chunks(body, 5, 3.0)
    seen_timeouts = []

    def handle(request, timeout, owner):
        seen_timeouts.append(timeout)
        return _FakeStreamingResponse(clock, chunks, owner=owner)

    _install_fake_wire(monkeypatch, clock, handle)
    with LivePixivReadClient(_write_cookie(tmp_path)) as client:
        client.set_request_admission(lambda _deadline: None)
        with pytest.raises(ReadDeadlineExceeded):
            client._get("identity", API_EXTRA_URL, deadline=clock.monotonic() + 60.0)
    assert seen_timeouts == [pytest.approx(MAX_REQUEST_SECONDS, abs=0.01)]


def test_size_limits_stop_429_close_and_cancel_not_weakened(tmp_path, monkeypatch):
    clock = ReadClock(monkeypatch, owned_https)
    mode = {"kind": "image_oversize"}
    payload = _png_bytes() + b"\x00" * 4096
    cancelled = {"flag": False}
    close_target = {"client": None}

    def handle(request, timeout, owner):
        current = mode["kind"]
        if current == "image_oversize":
            return _FakeStreamingResponse(clock, [(1.0, b"x")], content_length=IMAGE_LIMIT + 1, owner=owner)
        if current == "ugoira_oversize":
            return _FakeStreamingResponse(clock, [(1.0, b"x")], content_length=MAX_ARCHIVE_BYTES + 1, owner=owner)
        if current == "rate_limit_429":
            return _FakeStreamingResponse(clock, [], status=429, content_length=0, owner=owner)
        if current == "close_mid_stream":
            def on_chunk(idx):
                if idx == 2:
                    close_target["client"].close()
            return _FakeStreamingResponse(
                clock, _split_chunks(payload, 6, 4.0), owner=owner, on_chunk=on_chunk,
            )
        if current == "cancel_mid_stream":
            def on_chunk(idx):
                if idx == 2:
                    cancelled["flag"] = True
            return _FakeStreamingResponse(
                clock, _split_chunks(payload, 6, 4.0), owner=owner, on_chunk=on_chunk,
            )
        raise AssertionError(f"unexpected mode: {current}")

    _install_fake_wire(monkeypatch, clock, handle)

    # 1) Size limits: 256 MiB image & 64 MiB ugoira ZIP
    with LivePixivReadClient(_write_cookie(tmp_path)) as client:
        client._verified_identity = "55"
        client.set_request_admission(lambda _deadline: None)
        with pytest.raises(ResponseLimitExceeded):
            read_saved_image(client, ORIGINAL_IMAGE_URL)

        mode["kind"] = "ugoira_oversize"
        manifest = UgoiraManifest(
            work_id="123456",
            archive_url=UGOIRA_ZIP_URL,
            frames=(UgoiraFrame("000000.png", 100),),
            duration_ms=100,
        )
        with pytest.raises(UgoiraResponseLimitExceeded):
            client.get_ugoira_archive(manifest)

    # 2) 429 trips durable STOP gate
    mode["kind"] = "rate_limit_429"
    gate = ManagedNetworkStopGate(tmp_path / "gate429.sqlite")
    with create_exact_managed_read_client(_write_cookie(tmp_path), gate) as client:
        client.set_request_admission(lambda _deadline: None)
        with pytest.raises(ManagedNetworkStopped) as exc_info:
            read_saved_image(client, ORIGINAL_IMAGE_URL)
        assert exc_info.value.status_code == 429
    assert gate.snapshot().blocked and gate.snapshot().status_code == 429

    # 3) Client close aborts mid-stream cleanly
    mode["kind"] = "close_mid_stream"
    client = LivePixivReadClient(_write_cookie(tmp_path))
    close_target["client"] = client
    client.set_request_admission(lambda _deadline: None)
    with pytest.raises(ClientClosed):
        read_saved_image(client, ORIGINAL_IMAGE_URL)
    assert not client.shutdown_unverified
    assert client._owned_transport.active_count == 0

    # 4) Job cancellation interrupts mid-stream AND cleanly settles shared STOP gate
    mode["kind"] = "cancel_mid_stream"
    shared_gate = ManagedUserNetworkStopGate(tmp_path / "shared" / "gate.sqlite")
    with LivePixivReadClient(_write_cookie(tmp_path)) as client:
        client.set_request_admission(lambda _deadline: None)
        client._transport = ManagedNetworkStopTransport(shared_gate, client._owned_transport)

        def check_cancel():
            if cancelled["flag"]:
                raise JobCancelled("user cancelled")

        with request_scope(checkpoint=check_cancel, wait_checkpoint=check_cancel):
            with pytest.raises(JobCancelled):
                read_saved_image(client, ORIGINAL_IMAGE_URL)

    assert not shared_gate.inflight_path.exists()
    assert not shared_gate.snapshot().blocked


def test_watchdog_timer_rearms_during_progress_and_aborts_on_real_stall():
    """Exercise the real threading.Timer watchdog with a short synthetic idle timeout."""
    now = time.monotonic()
    owner = owned_https.HTTPSOwner(0.15, now + 5.0, "i.pximg.net", 443, idle_timeout=0.15)
    owner.start()
    try:
        # Keep advancing progress past 2x idle_timeout (0.36 s > 0.15 s): must NOT abort.
        for _ in range(6):
            time.sleep(0.06)
            owner.check()
            owner.note_progress()
        # Now stop reporting progress: watchdog must abort within ~0.25 s.
        time.sleep(0.25)
        with pytest.raises(TimeoutError):
            owner.check()
    finally:
        owner.stop_timer()
        assert owner.timer is None


def test_managed_downloads_original_request_succeeds_past_10s(tmp_path, monkeypatch):
    """End-to-end ManagedPixivDownloads save with slow-streaming original_request (> 10 s)."""
    from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
    from pixivvault_nicegui.job_service import JobService
    from pixivvault_nicegui.managed_downloads import ManagedPixivDownloads
    from pixivvault_nicegui.request_policy import job_request_runner

    clock = ReadClock(monkeypatch, owned_https)
    payload = _png_bytes((33, 66, 99)) + b"\x00" * (16 * 1024)
    chunks = _split_chunks(payload, 5, 5.0)  # 25.0 s total (> 10 s), 5.0 s per chunk (< 15 s)

    def handle(request, timeout, owner):
        if request.full_url == ORIGINAL_IMAGE_URL:
            return _FakeStreamingResponse(clock, chunks, owner=owner)
        if request.full_url == "https://www.pixiv.net/ajax/illust/123456/pages":
            body = (
                '{"error":false,"body":[{"urls":{"original":"'
                + ORIGINAL_IMAGE_URL
                + '"}}]}'
            ).encode("utf-8")
            return _FakeStreamingResponse(clock, [(0.1, body)], owner=owner)
        if request.full_url == "https://www.pixiv.net/":
            body = b'<html><meta id="meta-global-data" content=\'{"userData":{"id":"55"}}\'></html>'
            return _FakeStreamingResponse(clock, [(0.1, body)], owner=owner)
        if request.full_url == API_EXTRA_URL:
            body = b'{"error":false,"body":{"id":"55"}}'
            return _FakeStreamingResponse(clock, [(0.1, body)], owner=owner)
        raise AssertionError(f"unexpected URL: {request.full_url}")

    _install_fake_wire(monkeypatch, clock, handle)
    gate = ManagedNetworkStopGate(tmp_path / "gate.sqlite")
    record = RemoteBookmark(
        remote_id="123456",
        kind="illustration",
        visibility="show",
        title="Slow Large Original",
        author_id="77",
        author_name="Author77",
        tags=("tag1",),
        thumbnail=ORIGINAL_IMAGE_URL,
        created_at="2026-12-22T00:00:00+09:00",
        page_count=1,
        illustration_type=0,
        x_restrict=0,
    )
    with create_exact_managed_read_client(_write_cookie(tmp_path), gate) as client:
        client.set_request_admission(lambda _deadline: None)
        downloads = ManagedPixivDownloads(
            tmp_path / "downloads",
            client,
            resolve_record=lambda wid: record if wid == "123456" else None,
        )
        jobs = JobService(job_request_runner(downloads.run), tmp_path / "jobs.sqlite3")
        try:
            job = jobs.enqueue("pixiv-illust", "123456", operation_id="op-def002-1")
            with jobs._condition:
                assert jobs._condition.wait_for(
                    lambda: any(
                        item.job_id == job.job_id and item.state in {"done", "error", "stopped"}
                        for item in jobs.snapshot()
                    ),
                    timeout=5,
                )
            finished = next(item for item in jobs.snapshot() if item.job_id == job.job_id)
            assert finished.state == "done"
            assert finished.error_code == ""
            assert finished.result is not None
            assert len(downloads.saved_receipts()) == 1
        finally:
            jobs.close()
            downloads.close()


def test_managed_viewer_page_save_succeeds_past_10s(tmp_path, monkeypatch):
    """Single-page original save via managed_viewer_page.save_page succeeds past 10 s."""
    from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
    from pixivvault_nicegui.managed_downloads import ManagedPixivDownloads
    from pixivvault_nicegui.managed_viewer_page import save_page

    clock = ReadClock(monkeypatch, owned_https)
    payload = _png_bytes((44, 88, 132)) + b"\x00" * (16 * 1024)
    chunks = _split_chunks(payload, 5, 5.0)  # 25 s total (> 10 s), 5 s gap (< 15 s)

    def handle(request, timeout, owner):
        if request.full_url == ORIGINAL_IMAGE_URL:
            return _FakeStreamingResponse(clock, chunks, owner=owner)
        if request.full_url == "https://www.pixiv.net/ajax/illust/123456/pages":
            body = (
                '{"error":false,"body":[{"urls":{"original":"'
                + ORIGINAL_IMAGE_URL
                + '"}}]}'
            ).encode("utf-8")
            return _FakeStreamingResponse(clock, [(0.1, body)], owner=owner)
        if request.full_url == "https://www.pixiv.net/":
            body = b'<html><meta id="meta-global-data" content=\'{"userData":{"id":"55"}}\'></html>'
            return _FakeStreamingResponse(clock, [(0.1, body)], owner=owner)
        if request.full_url == API_EXTRA_URL:
            body = b'{"error":false,"body":{"id":"55"}}'
            return _FakeStreamingResponse(clock, [(0.1, body)], owner=owner)
        raise AssertionError(f"unexpected URL: {request.full_url}")

    _install_fake_wire(monkeypatch, clock, handle)
    gate = ManagedNetworkStopGate(tmp_path / "gate.sqlite")
    record = RemoteBookmark(
        remote_id="123456",
        kind="illustration",
        visibility="show",
        title="Slow Viewer Page",
        author_id="77",
        author_name="Author77",
        tags=("tag1",),
        thumbnail=ORIGINAL_IMAGE_URL,
        created_at="2026-12-22T00:00:00+09:00",
        page_count=1,
        illustration_type=0,
        x_restrict=0,
    )
    with create_exact_managed_read_client(_write_cookie(tmp_path), gate) as client:
        client.set_request_admission(lambda _deadline: None)
        downloads = ManagedPixivDownloads(
            tmp_path / "downloads",
            client,
            resolve_record=lambda wid: record if wid == "123456" else None,
        )
        try:
            saved = save_page(downloads, "123456", 0, 1, "77", lambda: record)
            assert saved.work_id == "123456"
            assert saved.page_no == 0
            assert not saved.reused
        finally:
            downloads.close()


def test_practical_ugoira_source_archive_succeeds_past_10s_and_15s_gap(tmp_path, monkeypatch):
    """PinnedUgoiraSource.archive (PracticalUgoiraJobs path) succeeds with 20 s gaps."""
    from pixivvault_nicegui.ugoira_practical import PinnedUgoiraSource

    clock = ReadClock(monkeypatch, owned_https)
    payload = _ugoira_zip_bytes() + b"\x00" * (12 * 1024)
    chunks = _split_chunks(payload, 3, 20.0)  # 60 s total (> 10 s), 20 s gap (< 30 s)

    def handle(request, timeout, owner):
        return _FakeStreamingResponse(clock, chunks, owner=owner)

    _install_fake_wire(monkeypatch, clock, handle)
    manifest = UgoiraManifest(
        work_id="123456",
        archive_url=UGOIRA_ZIP_URL,
        frames=(UgoiraFrame("000000.png", 100),),
        duration_ms=100,
    )
    with LivePixivReadClient(_write_cookie(tmp_path)) as client:
        client._verified_identity = "55"
        client.set_request_admission(lambda _deadline: None)
        source = PinnedUgoiraSource(client)
        assert source.archive(manifest) == payload


def test_shared_public_cdn_parallel_and_ugoira_succeed_past_10s_and_settle_gate(tmp_path, monkeypatch):
    """PublicImageReadClient bound via bind_public_cdn_shared_stop succeeds past 10 s & 120 s."""
    from pixivvault_nicegui.managed_network_stop_public_cdn import bind_public_cdn_shared_stop
    from stage5_generated_shared_owner import generated_shared_scope

    clock = ReadClock(monkeypatch, owned_https)
    img_payload = _png_bytes((77, 88, 99)) + b"\x00" * (16 * 1024)
    zip_payload = _ugoira_zip_bytes() + b"\x00" * (12 * 1024)
    by_url = {
        ORIGINAL_IMAGE_URL: _split_chunks(img_payload, 25, 5.5),   # 137.5 s (> 120 s), 5.5 s gap
        UGOIRA_ZIP_URL: _split_chunks(zip_payload, 7, 20.0),       # 140.0 s (> 120 s), 20.0 s gap
    }

    def handle(request, timeout, owner):
        return _FakeStreamingResponse(clock, by_url[request.full_url], owner=owner)

    _install_fake_wire(monkeypatch, clock, handle)
    scope = generated_shared_scope(tmp_path)
    with closing(PublicImageReadClient()) as public_client:
        public_client.set_request_admission(lambda _deadline: None)
        bind_public_cdn_shared_stop(public_client, scope)
        assert public_client.get_display_image_bytes(ORIGINAL_IMAGE_URL) == img_payload
        assert not scope.gate.inflight_path.exists()
        assert scope.preview_uncertain_get_recovery() is None
        assert public_client.get_ugoira_archive(UGOIRA_ZIP_URL) == zip_payload
        assert not scope.gate.inflight_path.exists()
        assert scope.preview_uncertain_get_recovery() is None


# ---------------------------------------------------------------------------
# Group 3: Borrowing-side invariance proofs (shared transport / STOP / budget /
# cancellation / error classification MUST remain unchanged)
# ---------------------------------------------------------------------------


def _shared_scope(base: Path, name: str):
    from stage5_generated_shared_owner import generated_shared_scope

    folder = base / name
    folder.mkdir(parents=True, exist_ok=True)
    return generated_shared_scope(folder)


def _make_borrowed_shaft(scope):
    from pixivvault_nicegui.external_vault_transport import ShaftTransport, UrlopenVaultRequest
    from test_external_vault import profile

    shaft = ShaftTransport(UrlopenVaultRequest(), oauth_profiles=[profile()])
    shaft.bind_shared_pixiv_stop(scope)
    shaft.bind_premium_authorization(lambda: None)
    return shaft


def _no_borrow_pace(monkeypatch):
    from pixivvault_nicegui import external_vault_transport as evt

    monkeypatch.setattr(evt._BORROWED_GET_ADMISSION, "sleep", lambda _s: None)
    monkeypatch.setattr(evt._BORROWED_GET_ADMISSION, "_next", None)


@pytest.mark.parametrize("status", [401, 403, 429])
def test_borrow_shared_stop_gate_and_stop_status_bidirectional(tmp_path, monkeypatch, status):
    """Shared STOP gate behaves identically in both directions: borrowed <-> shared CDN."""
    from pixivvault_nicegui.external_vault import VaultError
    from pixivvault_nicegui.managed_network_stop_public_cdn import bind_public_cdn_shared_stop
    from stage5_generated_shared_owner import generated_shared_scope
    from test_shared_get_faults import fake_wire

    _no_borrow_pace(monkeypatch)
    monkeypatch.setattr(request_policy, "_METADATA_AUTO_RATE_OBSERVED", __import__("threading").Event())

    # Direction A: borrowed App API hits 401/403/429 -> latches shared STOP -> blocks public CDN too.
    scope_a = _shared_scope(tmp_path, "dir_a")
    shaft_a = _make_borrowed_shaft(scope_a)
    reply = f"HTTP/1.1 {status} Stopped\r\nContent-Length: 2\r\n\r\n{{}}".encode("ascii")
    with monkeypatch.context() as patch:
        wire_state = fake_wire(patch, reply)
        with shaft_a.session_guard(lambda: True):
            with pytest.raises(VaultError, match="pixiv-network-stopped"):
                shaft_a.illust_detail("synthetic-access", illust_id="123456")
        assert sum(part.startswith(b"GET ") for part in wire_state.sends) == 1
        assert scope_a.gate.snapshot().blocked
        assert scope_a.gate.snapshot().status_code == status
        # Subsequent borrowed route is blocked with 0 additional sends.
        with shaft_a.session_guard(lambda: True):
            with pytest.raises(VaultError, match="pixiv-network-stopped"):
                shaft_a.public_illust("123456")
        assert sum(part.startswith(b"GET ") for part in wire_state.sends) == 1
        # Shared PublicImageReadClient is also blocked by the same gate with 0 sends.
        with closing(PublicImageReadClient()) as public_a:
            public_a.set_request_admission(lambda _deadline: None)
            bind_public_cdn_shared_stop(public_a, scope_a)
            with pytest.raises(ManagedNetworkStopped) as exc_info:
                public_a.get_display_image_bytes(ORIGINAL_IMAGE_URL)
            assert exc_info.value.status_code == status
            with pytest.raises(ManagedNetworkStopped) as exc_info:
                public_a.get_ugoira_archive(UGOIRA_ZIP_URL)
            assert exc_info.value.status_code == status
        assert sum(part.startswith(b"GET ") for part in wire_state.sends) == 1

    # Direction B: shared PublicImageReadClient hits 401/403/429 -> latches shared STOP -> blocks borrowed too.
    scope_b = _shared_scope(tmp_path, "dir_b")
    shaft_b = _make_borrowed_shaft(scope_b)
    with monkeypatch.context() as patch:
        clock = ReadClock(patch, owned_https)
        cdn_calls = []

        def handle_cdn(request, timeout, owner):
            cdn_calls.append(request.full_url)
            return _FakeStreamingResponse(clock, [], status=status, content_length=0, owner=owner)

        _install_fake_wire(patch, clock, handle_cdn)
        with closing(PublicImageReadClient()) as public_b:
            public_b.set_request_admission(lambda _deadline: None)
            bind_public_cdn_shared_stop(public_b, scope_b)
            with pytest.raises(ManagedNetworkStopped) as exc_info:
                public_b.get_display_image_bytes(ORIGINAL_IMAGE_URL)
            assert exc_info.value.status_code == status
        assert cdn_calls == [ORIGINAL_IMAGE_URL]
        assert scope_b.gate.snapshot().blocked
        assert scope_b.gate.snapshot().status_code == status
        wire_b = fake_wire(patch, b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
        with shaft_b.session_guard(lambda: True):
            with pytest.raises(VaultError, match="pixiv-network-stopped"):
                shaft_b.illust_detail("synthetic-access", illust_id="123456")
            with pytest.raises(VaultError, match="pixiv-network-stopped"):
                shaft_b.public_illust("123456")
        assert wire_b.sends == []


def test_borrow_app_429_is_terminal_and_shaft_429_does_not_trip_pixiv_stop(tmp_path, monkeypatch):
    """Borrowed App 429 stays terminal (no retry, trips STOP); Shaft payout 429 stays RateLimited."""
    import threading
    from pixivvault_nicegui.external_vault import VaultError
    from pixivvault_nicegui.external_vault_transport import RateLimited
    from stage5_generated_shared_owner import generated_shared_scope
    from test_shared_get_faults import fake_wire

    _no_borrow_pace(monkeypatch)
    monkeypatch.setattr(request_policy, "_METADATA_AUTO_RATE_OBSERVED", threading.Event())

    # 1) Borrowed App API 429 is terminal even inside an active _BOUNDED_GET_RETRY context.
    scope = _shared_scope(tmp_path, "app429")
    shaft = _make_borrowed_shaft(scope)
    observed = []
    shaft.bind_borrowed_app_rate_stop(lambda: observed.append("429"))
    reply_429 = b"HTTP/1.1 429 Too Many Requests\r\nContent-Length: 2\r\n\r\n{}"
    with monkeypatch.context() as patch:
        wire_state = fake_wire(patch, reply_429)
        token = request_policy._BOUNDED_GET_RETRY.set(True)
        try:
            with shaft.session_guard(lambda: True):
                with pytest.raises(VaultError, match="pixiv-network-stopped"):
                    shaft.illust_detail("synthetic-access", illust_id="123456")
        finally:
            request_policy._BOUNDED_GET_RETRY.reset(token)
        assert sum(part.startswith(b"GET ") for part in wire_state.sends) == 1
        assert observed == ["429"]
        assert request_policy.metadata_auto_rate_stopped()
        assert scope.gate.snapshot().blocked and scope.gate.snapshot().status_code == 429

    # 2) Shaft payout 429 raises RateLimited without tripping Pixiv shared STOP gate.
    scope_shaft = _shared_scope(tmp_path, "shaft429")
    shaft_payout = _make_borrowed_shaft(scope_shaft)
    now = 1_700_000_000.0
    reset_ms = int((now + 180) * 1000)
    body = f'{{"quotas":[{{"remaining":0,"resetsAt":{reset_ms}}}]}}'.encode("ascii")
    reply_shaft = f"HTTP/1.1 429 Too Many Requests\r\nContent-Length: {len(body)}\r\n\r\n".encode("ascii") + body
    with monkeypatch.context() as patch:
        fake_wire(patch, reply_shaft)
        with shaft_payout.session_guard(lambda: True):
            with pytest.raises(RateLimited) as exc_info:
                shaft_payout.fetch_account(123, "synthetic-secret", {}, now)
        assert exc_info.value.retry_at == pytest.approx(now + 180, abs=0.1)
        assert not scope_shaft.gate.snapshot().blocked
        assert not scope_shaft.gate.inflight_path.exists()


def test_borrow_budget_and_metadata_timeout_bounds_unchanged(tmp_path, monkeypatch):
    """Borrowed request budget gate and 10 s / 120 s metadata bounds are untouched."""
    from pixivvault_nicegui.external_vault import VAULT_HTTP_TIMEOUT, VaultError
    from pixivvault_nicegui.pixiv_read_client import MAX_OPERATION_SECONDS, _READ_DEADLINE
    from stage5_generated_shared_owner import generated_shared_scope
    from test_shared_get_faults import fake_wire

    _no_borrow_pace(monkeypatch)
    scope = _shared_scope(tmp_path, "budget")
    shaft = _make_borrowed_shaft(scope)
    budget_calls = []

    def reject_budget(kind, account):
        budget_calls.append((kind, account))
        raise VaultError("borrow-accounts-cooling-down" if kind == "borrow" else "payout-limit")

    shaft.bind_request_budget(reject_budget)
    with monkeypatch.context() as patch:
        wire_state = fake_wire(patch, b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
        with shaft.session_guard(lambda: True), shaft.borrowed_account("acct-1"):
            with pytest.raises(VaultError, match="borrow-accounts-cooling-down"):
                shaft.illust_detail("synthetic-access", illust_id="123456")
            with pytest.raises(VaultError, match="payout-limit"):
                shaft.fetch_account(77, "synthetic-secret", {}, 1_700_000_000.0)
        assert budget_calls == [("borrow", "acct-1"), ("payout", 77)]
        assert wire_state.sends == []
        assert not scope.gate.snapshot().blocked
        assert not scope.gate.inflight_path.exists()

    # Verify UrlopenVaultRequest still passes VAULT_HTTP_TIMEOUT (10 s) to ObservedHTTPSConnection
    # and borrowed ViewerRead metadata calls still cap _READ_DEADLINE at MAX_OPERATION_SECONDS (120 s).
    seen_conn_timeouts = []
    orig_conn = owned_https.ObservedHTTPSConnection

    class _SpyConn(orig_conn):
        def __init__(self, *args, timeout=None, **kwargs):
            seen_conn_timeouts.append(timeout)
            super().__init__(*args, timeout=timeout, **kwargs)

    seen_viewer_deadlines = []

    class _SpyVault:
        premium_authorization = SimpleNamespace(status=lambda: {"enabled": True})

        def status(self):
            return {"open": True, "mode": "nana7mi"}

        def viewer_read_epoch(self):
            return 1

        def illust_detail(self, work_id):
            seen_viewer_deadlines.append(_READ_DEADLINE.get() - time.monotonic())
            return {
                "id": int(work_id),
                "user": {"id": 202, "name": "Author"},
                "title": "Sample",
                "caption": "desc",
                "type": "illust",
                "page_count": 1,
                "image_urls": {"large": ORIGINAL_IMAGE_URL},
                "meta_single_page": {"original_image_url": ORIGINAL_IMAGE_URL},
            }

        def ugoira_metadata(self, work_id):
            seen_viewer_deadlines.append(_READ_DEADLINE.get() - time.monotonic())
            return {
                "zip_urls": {"original": UGOIRA_ZIP_URL},
                "frames": [{"file": "000000.png", "delay": 100}],
            }

    scope_t = _shared_scope(tmp_path, "timeout")
    shaft_t = _make_borrowed_shaft(scope_t)
    ok_body = b'{"error":false,"body":{"id":"123456"}}'
    ok_reply = f"HTTP/1.1 200 OK\r\nContent-Length: {len(ok_body)}\r\n\r\n".encode("ascii") + ok_body
    with monkeypatch.context() as patch:
        fake_wire(patch, ok_reply)
        patch.setattr(owned_https, "ObservedHTTPSConnection", _SpyConn)
        with shaft_t.session_guard(lambda: True):
            assert shaft_t.public_illust("123456") == {"id": "123456"}
    assert seen_conn_timeouts == [pytest.approx(VAULT_HTTP_TIMEOUT, abs=0.05)]

    viewer = ViewerRead(_SpyVault(), None, "123456", "202", restriction=1)
    viewer.details()
    viewer.get_ugoira_manifest("123456")
    assert len(seen_viewer_deadlines) == 2
    assert all(0 < left <= MAX_OPERATION_SECONDS for left in seen_viewer_deadlines)


def test_borrow_cancellation_and_stale_session_cleanly_settle_shared_gate(tmp_path, monkeypatch):
    """Borrowed ViewerRead mid-stream cancel/stale-session aborts cleanly without gate poison."""
    from pixivvault_nicegui.external_vault import VaultError
    from pixivvault_nicegui.managed_network_stop_public_cdn import bind_public_cdn_shared_stop
    from pixivvault_nicegui.request_policy import ReadOperationCancelled, RequestRetryPolicy
    from stage5_generated_shared_owner import generated_shared_scope

    clock = ReadClock(monkeypatch, owned_https)
    img_payload = _png_bytes((50, 150, 250)) + b"\x00" * 4096
    zip_payload = _ugoira_zip_bytes() + b"\x00" * 4096
    state = {"epoch": 1, "cancel": False}

    class _EpochVault:
        premium_authorization = SimpleNamespace(status=lambda: {"enabled": True})

        def status(self):
            return {"open": True, "mode": "nana7mi"}

        def viewer_read_epoch(self):
            return state["epoch"]

    mode = {"kind": "stale_image"}

    def handle(request, timeout, owner):
        def on_chunk(idx):
            if idx == 2:
                if mode["kind"] in ("stale_image", "stale_ugoira"):
                    state["epoch"] += 1
                elif mode["kind"] == "cancel_image":
                    state["cancel"] = True

        body = zip_payload if request.full_url == UGOIRA_ZIP_URL else img_payload
        return _FakeStreamingResponse(clock, _split_chunks(body, 6, 4.0), owner=owner, on_chunk=on_chunk)

    _install_fake_wire(monkeypatch, clock, handle)
    scope = _shared_scope(tmp_path, "cancel")
    policy = RequestRetryPolicy(
        lambda: SimpleNamespace(retry_limit=3, rate_limit_wait_seconds=3.0),
        clock=clock.monotonic, sleep=lambda _s: None, jitter=lambda *_: 0.0,
    )
    manifest = UgoiraManifest(
        work_id="123456",
        archive_url=UGOIRA_ZIP_URL,
        frames=(UgoiraFrame("000000.png", 100),),
        duration_ms=100,
    )

    with closing(PublicImageReadClient()) as public_client:
        public_client.set_request_admission(lambda _deadline: None)
        bind_public_cdn_shared_stop(public_client, scope)
        public_client.set_retry_policy(policy)

        def check_cancel():
            if state["cancel"]:
                raise ReadOperationCancelled()

        # 1) Borrowed ViewerRead stale-session mid-body on display image (ParallelCdnRequests)
        viewer = ViewerRead(_EpochVault(), None, "123456", "202", checkpoint=check_cancel)
        viewer.images = public_client
        viewer._epoch = 1
        with pytest.raises(VaultError, match="stale-session"):
            viewer.get_display_image_bytes(ORIGINAL_IMAGE_URL)
        assert not scope.gate.inflight_path.exists()
        assert scope.preview_uncertain_get_recovery() is None
        assert not scope.gate.snapshot().blocked
        assert all(rec.get("failure_code") is None for rec in policy.progress_snapshot())

        # 2) Borrowed ViewerRead stale-session mid-body on ugoira archive (serial shared gate)
        mode["kind"] = "stale_ugoira"
        state["epoch"] = 2
        viewer2 = ViewerRead(_EpochVault(), None, "123456", "202", checkpoint=check_cancel)
        viewer2.images = public_client
        with pytest.raises(VaultError, match="stale-session"):
            viewer2.get_ugoira_archive(manifest)
        assert not scope.gate.inflight_path.exists()
        assert scope.preview_uncertain_get_recovery() is None
        assert not scope.gate.snapshot().blocked
        assert all(rec.get("failure_code") is None for rec in policy.progress_snapshot())

        # 3) Borrowed ViewerRead explicit ReadOperationCancelled mid-body on display image
        mode["kind"] = "cancel_image"
        state["epoch"] = 10
        viewer3 = ViewerRead(_EpochVault(), None, "123456", "202", checkpoint=check_cancel)
        viewer3.images = public_client
        viewer3._epoch = 10
        with pytest.raises(ReadOperationCancelled):
            viewer3.get_display_image_bytes(ORIGINAL_IMAGE_URL)
        assert not scope.gate.inflight_path.exists()
        assert scope.preview_uncertain_get_recovery() is None
        assert not scope.gate.snapshot().blocked
        assert all(rec.get("failure_code") is None for rec in policy.progress_snapshot())

    # 4) Borrowed ShaftTransport clear_pending() socket fence invalidation stays stale-session.
    shaft = _make_borrowed_shaft(scope)
    with shaft.session_guard(lambda: True):
        shaft.clear_pending()
        with pytest.raises(VaultError, match="stale-session"):
            shaft.public_illust("123456")


def test_borrow_error_classification_unchanged(tmp_path, monkeypatch):
    """Borrowed error codes (deadline, uncertain, partial, 400/404, 503, invalid_grant) are preserved."""
    from pixivvault_nicegui.external_vault import VaultError
    from pixivvault_nicegui.managed_network_stop_shared_scope import SharedGetOutcomeUncertain
    from pixivvault_nicegui.pixiv_read_client import read_deadline_scope
    from pixivvault_nicegui.premium_read import BorrowedReadUnavailable
    from stage5_generated_shared_owner import generated_shared_scope
    from test_shared_get_faults import fake_wire

    _no_borrow_pace(monkeypatch)

    # 1) Pre-send deadline expired -> read-deadline (no inflight poison)
    scope = _shared_scope(tmp_path, "err_class")
    shaft = _make_borrowed_shaft(scope)
    with monkeypatch.context() as patch:
        wire_state = fake_wire(patch, b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
        with shaft.session_guard(lambda: True):
            with read_deadline_scope(time.monotonic() + 0.05):
                # Advance past deadline via read_deadline_scope token
                from pixivvault_nicegui import pixiv_read_client as prc
                tok = prc._READ_DEADLINE.set(time.monotonic() - 1.0)
                try:
                    with pytest.raises(VaultError, match="read-deadline"):
                        shaft.illust_detail("synthetic-access", illust_id="123456")
                finally:
                    prc._READ_DEADLINE.reset(tok)
        assert wire_state.sends == []
        assert not scope.gate.inflight_path.exists()

    # 2) HTTP 503 -> pixiv-outcome-uncertain without retaining inflight marker
    with monkeypatch.context() as patch:
        fake_wire(patch, b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 2\r\n\r\n{}")
        with shaft.session_guard(lambda: True):
            with pytest.raises(VaultError, match="pixiv-outcome-uncertain"):
                shaft.illust_detail("synthetic-access", illust_id="123456")
        assert not scope.gate.inflight_path.exists()
        scope.require_allowed()

    # 3) HTTP 400 / 404 / invalid_grant on illust_detail & 404 on public_illust -> exact VaultError codes
    cases = [
        ("detail", 400, b'{"error":{"message":"bad"}}', "viewer-read-bad-request"),
        ("detail", 404, b'{"error":{"message":"missing"}}', "viewer-work-unavailable"),
        ("detail", 400, b'{"error":"invalid_grant"}', "invalid-grant"),
        ("public", 404, b'{"error":true}', "public-illust-unavailable"),
    ]
    for route, code, body, expected_code in cases:
        reply = f"HTTP/1.1 {code} Fixture\r\nContent-Length: {len(body)}\r\n\r\n".encode("ascii") + body
        with monkeypatch.context() as patch:
            fake_wire(patch, reply)
            with shaft.session_guard(lambda: True):
                with pytest.raises(VaultError) as exc_info:
                    if route == "detail":
                        shaft.illust_detail("synthetic-access", illust_id="123456")
                    else:
                        shaft.public_illust("123456")
            assert exc_info.value.code == expected_code
            assert not scope.gate.inflight_path.exists()

    # 4) ViewerRead wraps viewer-work-unavailable in BorrowedReadUnavailable
    class _UnavailableVault:
        premium_authorization = SimpleNamespace(status=lambda: {"enabled": True})

        def status(self):
            return {"open": True, "mode": "nana7mi"}

        def viewer_read_epoch(self):
            return 1

        def illust_detail(self, work_id):
            raise VaultError("viewer-work-unavailable")

    viewer = ViewerRead(_UnavailableVault(), object(), "123456", "202", restriction=1)
    with pytest.raises(BorrowedReadUnavailable) as exc_info:
        viewer.details()
    assert exc_info.value.code == "viewer-work-unavailable"
    assert exc_info.value.may_use_own

    # 5) Partial status line -> pixiv-outcome-uncertain AND retains shared inflight marker
    scope_partial = _shared_scope(tmp_path, "err_partial")
    shaft_partial = _make_borrowed_shaft(scope_partial)
    with monkeypatch.context() as patch:
        fake_wire(patch, b"HTTP/1.1 4")
        with shaft_partial.session_guard(lambda: True):
            with pytest.raises(VaultError, match="pixiv-outcome-uncertain"):
                shaft_partial.illust_detail("synthetic-access", illust_id="123456")
        assert scope_partial.gate.inflight_path.exists()
        with pytest.raises(SharedGetOutcomeUncertain):
            scope_partial.require_allowed()
