"""Neutral saved-library/startup benchmark, no production app, profiles or network."""
from pathlib import Path
from threading import Event
from time import perf_counter
from types import SimpleNamespace
from zipfile import ZipFile
from io import BytesIO
import asyncio
import json
import os
import socket
import pytest
from PIL import Image

from pixivvault_nicegui.native_profile_activation import NativeMediaStartup
from pixivvault_nicegui.native_saved_artworks import NativeSavedArtworks
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui import learning_view
from pixivvault_nicegui.ui.shell import DemoShell
from test_author_storage_20261219 import open_writer
from test_native_saved_artworks_rev18 import scope_for

N, NA = 8456, 47

def fixture(save):
    png = BytesIO()
    gif = BytesIO()
    Image.new("RGB", (3, 4), (0, 120, 180)).save(png, "PNG")
    Image.new("RGB", (3, 4), (0, 120, 180)).save(gif, "GIF")
    gif_ids = []
    for idx in range(NA):
        aid = 710000 + idx
        author = f"synthetic-{idx:02d}({aid})"
        n = N // NA + (idx < N % NA)
        # Keep an entire set in folders and a mixed GIF/PNG title set in ZIPs.
        folder = idx in {44, 45, 46}
        if folder:
            dst = save / author
            dst.mkdir()
            (save / (author + ".zip")).write_bytes(b"invalid synthetic archive")
        else:
            z = ZipFile(save / (author + ".zip"), "w")
        try:
            for page in range(n):
                wid = 8100000 + idx * 1000 + page
                isgif = page == 0 and idx % 8 == 0
                if isgif:
                    gif_ids.append(str(wid))
                name = f"record({wid})" + (".gif" if isgif else ".png")
                data = gif.getvalue() if isgif else png.getvalue()
                if folder:
                    (dst / name).write_bytes(data)
                else:
                    z.writestr(name, data)
        finally:
            if not folder:
                z.close()
    return gif_ids

async def first_neutral_candidate(service, startup, monkeypatch):
    # Real learning load/publish ordering with a synthetic provider; no account,
    # remote work, actual storage opening, or browser is part of this observation.
    assert not DemoShell._starting(SimpleNamespace(_startup=startup))
    monkeypatch.setattr(learning_view, 'background_tasks', SimpleNamespace(
        create=lambda co, **_: asyncio.create_task(co)))
    view = object.__new__(learning_view.LearningView)
    view.services = service
    scope, entry = object(), SimpleNamespace(work_id='39100001')
    view._discovery_scope = scope
    def reraise(error):
        raise error
    view._remember_stop = reraise
    view.state = SimpleNamespace(closed=False, current_artwork=None, artworks=(), saving=False)
    async def initialize_once(_, *, is_current):
        assert is_current()
        return SimpleNamespace(failed=False)
    async def refill_snapshot():
        return SimpleNamespace(artworks=(entry,), frames={}), (entry,)
    view.discovery = SimpleNamespace(initialize_once=initialize_once, refill_snapshot=refill_snapshot)
    view.active = view._discovery_open_requested = view._storage_ready = True
    view._initial_done = view._storage_busy = False
    view._initial_task = None
    view._initial_epoch = view._refill_epoch = view._refill_merge_revision = 0
    view._refill = SimpleNamespace(armed=False, arm=lambda _: setattr(view._refill, 'armed', True))
    view._refill_clock = perf_counter
    view._current_discovery_open = lambda: scope
    view._discovery_scope_current = lambda x: x is scope
    view._discovery_frames = {}
    view._artworks = ()
    view._replace_discovery_media = lambda *_a, **_kw: None
    view.refresh = view._update_buttons = view._render_refill_status = lambda: None
    view._initial_discovery_title = view._initial_discovery_notice = lambda: ''
    view.title = view.status = SimpleNamespace(set_text=lambda _: None)
    view._start_initial_load()
    assert view._initial_task is not None
    await view._initial_task
    assert view._initial_done and tuple(a.work_id for a in view.state.artworks) == (entry.work_id,)
    return len(view.state.artworks)


@pytest.mark.parametrize("retained", [False, True])
async def test_synthetic_startup_visibility(tmp_path, monkeypatch, retained):
    def forbid(*_a, **_kw):
        raise AssertionError("non-loopback network is outside the benchmark")
    monkeypatch.setattr(socket, "getaddrinfo", forbid)
    monkeypatch.setattr(socket.socket, "connect", forbid)
    save = tmp_path / "save"
    save.mkdir()
    expected_gifs = fixture(save)
    previous = tmp_path / "previous"
    previous.mkdir()
    profile = tmp_path / "profile"
    scope = scope_for(profile, previous, save)
    open_writer(previous).close()
    evidence = Path(os.environ.get("PV_REV121_EVIDENCE", tmp_path))
    version = os.environ.get("PV_REV121_VERSION", "fixed")
    runs = []
    for ordinal in (1, 2):
        phases = []
        stack = []
        gate_entered = Event()
        gate_release = Event()
        writer = open_writer(save)
        service = ApplicationServices(1)
        service.managed_downloads = writer
        service._native_saved_artworks = NativeSavedArtworks(
            save, (previous,) if retained else (), profile_scope=scope)
        service.native_profile = SimpleNamespace(start_startup_auth_check=lambda: None,
                                                 automatic_requests_deferred=False)
        startup = service.media_startup = NativeMediaStartup()
        assert service.library_refresh_available
        def mark(label, **extra):
            phases.append({"phase": label, "ms": round((perf_counter() - started) * 1000, 3),
                           "works": len(service.library.works), "authors": len(service.library.authors), **extra})
        def wrap(obj, name, label):
            raw = getattr(obj, name)
            def measured(*a, **kw):
                start = perf_counter()
                try:
                    return raw(*a, **kw)
                finally:
                    stack.append({"phase": label, "ms": round((perf_counter() - start) * 1000, 3)})
            monkeypatch.setattr(obj, name, measured)
        wrap(writer.author_storage, "discover", "enumerate-external")
        wrap(service._native_saved_artworks, "build_startup", "build-priority")
        wrap(service._native_saved_artworks, "build", "build-final")
        def hold_background():
            def work(_stop):
                gate_entered.set()
                assert gate_release.wait(20), "controlled gate not released"
            return (work,)
        if retained:
            # Prove the order without sleeping. This is an explicitly injected
            # blocked background check, not a benchmark of real data or a 10-minute reproduction.
            startup.background_steps.append(hold_background)
        try:
            started = perf_counter()
            startup.start(service)
            await startup.drain()
            mark("priority-published")
            if retained:
                assert await asyncio.to_thread(gate_entered.wait, 10)
                mark("background-open-still-pending")
                # Observe the listing and verification state as separate signals.
                assert not startup.background_done
            count = await first_neutral_candidate(service, startup, monkeypatch)
            mark("first-synthetic-learning-candidate", candidates=count,
                 verification_done=startup.background_done)
            if retained:
                assert not startup.background_done
                assert startup.settings_block_reason(service) == 'verifying'
                gate_release.set()
            await startup.drain(include_background=True)
            mark("background-complete")
            assert startup.ready and startup.background_done and not startup.failed
            found = {w.work_id for w in service.library.works}
            assert len(found) == len(service.library.works)
            expected = N
            if version == "baseline":
                # The original NiceGUI comparison predates GIF and folders.
                expected = N - sum(N // NA + (i < N % NA) for i in (44, 45, 46))
                expected -= len(expected_gifs)
            assert len(found) == expected, (len(found), expected)
            if version != "baseline":
                assert set(expected_gifs) <= found
            runs.append({"run": ordinal, "phases": phases, "calls": stack,
                         "expected_works": expected, "expected_gif_ids_count": len(expected_gifs)})
        finally:
            gate_release.set()
            await startup.drain(include_background=True)
            service.native_profile = None
            service.close()
            writer.close()
    out = evidence / f"{version}-retained-{retained}.json"
    out.write_text(json.dumps(runs, indent=2), encoding="utf-8")
    # This captures the user-facing symptom, not an artificial time threshold:
    # all read-only folder/archive metadata should be listable while independent
    # background checks are blocked. Do not equate listability with media verification.
    if retained and version != "baseline":
        assert all(x["phases"][0]["works"] == N for x in runs), runs
