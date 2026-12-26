from inspect import signature
from threading import Event, Thread
from types import SimpleNamespace
import sys

import pytest

from pixivvault_nicegui import native_tray_exit as close


@pytest.mark.parametrize("from_window", [False, True])
def test_confirmed_native_close_waits_for_owned_get(monkeypatch, from_window):
    closed = Event()
    drain_requested = Event()
    holding_get = Event()
    holding_get.set()
    report = []
    marker_state = ["pending"]

    class Window:
        uid = "master"
        title = "PixivVault"
        confirm_close = True
        events = SimpleNamespace(closed=closed)

        def show(self): pass
        def restore(self): pass
        def set_title(self, title): self.title = title
        def destroy(self):
            # Model the native child disappearing before the owned GET can
            # settle. The command must not reach this while the GET is held.
            report.append(("destroy", marker_state[0]))
            closed.set()

    class Sender:
        def send(self, notice):
            report.append(notice)
            if isinstance(notice, tuple) and notice[0] == "prepare_network_close":
                drain_requested.serial = notice[1]
                drain_requested.set()

    token = "a" * 64
    window = Window()
    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(windows=[window]))
    monkeypatch.setattr(close, "_confirm_exit", lambda *_a, **_kw: True)
    close.install_owned_tray_exit(token, Sender())
    request = window._pixivvault_request_tray_exit
    kwargs = {"prepare_network": True} if "prepare_network" in signature(request).parameters else {}
    thread = Thread(target=request, args=(token, True, from_window), kwargs=kwargs)
    thread.start()
    try:
        assert drain_requested.wait(0.25), f"native window did not ask parent to drain: {report}"
        assert not closed.is_set() and holding_get.is_set()
        marker_state[0] = "settled"
        holding_get.clear()
        window._pixivvault_network_close_ready(token, drain_requested.serial, True)
        assert closed.wait(1.0)
        assert ("destroy", "settled") in report
    finally:
        if drain_requested.is_set() and not closed.is_set():
            window._pixivvault_network_close_ready(token, drain_requested.serial, False)
        thread.join(3.0)


def test_timeout_keeps_native_window_and_journal(monkeypatch):
    closed = Event()
    report = []

    class Window:
        uid = "master"
        title = "PixivVault"
        confirm_close = True
        events = SimpleNamespace(closed=closed)

        def show(self): pass
        def restore(self): pass
        def set_title(self, title): self.title = title
        def destroy(self): closed.set()

    class Sender:
        def send(self, notice):
            report.append(notice)
            if isinstance(notice, tuple) and notice[0] == "prepare_network_close":
                window._pixivvault_network_close_ready(token, notice[1], False)

    token = "a" * 64
    window = Window()
    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(windows=[window]))
    monkeypatch.setattr(close, "_confirm_exit", lambda *_a, **_kw: True)
    close.install_owned_tray_exit(token, Sender())
    request = window._pixivvault_request_tray_exit
    kwargs = {"prepare_network": True} if "prepare_network" in signature(request).parameters else {}
    request(token, True, **kwargs)
    assert not closed.is_set()
    assert report[-1] == "network_busy"
    assert "通信" in window.title




def test_process_owned_fence_waits_until_gate_settlement(monkeypatch, tmp_path):
    from pixivvault_nicegui import native_get_drain as drain
    from pixivvault_nicegui.managed_network_stop_shared_scope import ManagedUserNetworkStopGate
    from pixivvault_nicegui.pixiv_read_client import PixivReadError

    gate = ManagedUserNetworkStopGate(tmp_path / "gate.sqlite3")
    started = Event()
    settle = Event()
    fenced = Event()
    finished = Event()
    values = []
    errors = []

    def active():
        try:
            with gate.request():
                assert gate.inflight_path.is_file()
                started.set()
                assert settle.wait(3)
        except Exception as e:
            errors.append(e)
        finally:
            finished.set()

    # Observe actual fence establishment, not a timing-based sleep. The
    # Condition keeps this hook synchronized with reservation/admission.
    old_wait_for = drain._changed.wait_for
    def noticed(pred, timeout=None):
        fenced.set()
        return old_wait_for(pred, timeout)
    monkeypatch.setattr(drain._changed, "wait_for", noticed)
    active_thread = Thread(target=active)
    close_thread = Thread(target=lambda: values.append(drain.freeze_and_drain(3)))
    active_thread.start()
    try:
        assert started.wait(2)
        close_thread.start()
        assert fenced.wait(2)
        with pytest.raises(PixivReadError, match="draining"):
            with gate.request():
                pytest.fail("no second operation can enter the fence")
        assert gate.inflight_path.is_file() and not values
        settle.set()
        assert finished.wait(2)
        close_thread.join(2)
        assert not errors and values and values[0] is not None
        assert not gate.inflight_path.exists()
    finally:
        settle.set()
        active_thread.join(3)
        if close_thread.ident is not None:
            close_thread.join(3)
        if values:
            drain.release(values[0])


def test_busy_fence_releases_and_does_not_touch_unowned_pending(tmp_path):
    from pixivvault_nicegui import native_get_drain as drain
    from pixivvault_nicegui.managed_network_stop_shared_scope import ManagedUserNetworkStopGate, SharedGetOutcomeUncertain

    gate = ManagedUserNetworkStopGate(tmp_path / "gate.sqlite3")
    pending = gate.inflight_path
    pending.write_bytes(b"unknown journal state")
    before = pending.read_bytes()
    with drain.owns_shared_get():
        assert drain.freeze_and_drain(0) is None
    token = drain.freeze_and_drain(0)
    assert token is not None
    drain.release(token)
    with pytest.raises(SharedGetOutcomeUncertain):
        with gate.request():
            pytest.fail("real shared gate still refuses after the local fence")
    assert pending.read_bytes() == before


def test_active_stop_is_durable_before_close_ack(tmp_path):
    from pixivvault_nicegui import native_get_drain as drain
    from pixivvault_nicegui.managed_network_stop_shared_scope import ManagedUserNetworkStopGate
    from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected

    gate = ManagedUserNetworkStopGate(tmp_path / "gate.sqlite3")
    started = Event()
    respond = Event()
    result = []
    detail = []

    def request():
        try:
            with gate.request():
                started.set()
                assert respond.wait(3)
                raise HTTPStatusRejected(429)
        except HTTPStatusRejected as error:
            detail.append(error.status_code)

    active = Thread(target=request)
    closer = Thread(target=lambda: result.append(drain.freeze_and_drain(3)))
    active.start()
    try:
        assert started.wait(2)
        closer.start()
        respond.set()
        active.join(3)
        closer.join(3)
        assert result and result[0] is not None and detail == [429]
        assert gate.snapshot().blocked and gate.snapshot().status_code == 429
    finally:
        respond.set()
        active.join(3)
        if closer.ident is not None:
            closer.join(3)
        if result:
            drain.release(result[0])




@pytest.mark.parametrize("from_window", [False, True])
def test_parent_bridge_drains_real_journal_before_native_destroy(monkeypatch, tmp_path, from_window):
    from multiprocessing.reduction import ForkingPickler
    from queue import Queue
    from nicegui import core
    from nicegui.native import native, native_mode
    from pixivvault_nicegui import native_get_drain as drain
    from pixivvault_nicegui.managed_network_stop_shared_scope import ManagedUserNetworkStopGate
    from pixivvault_nicegui.native_lifecycle import NativeTrayBridge

    gate = ManagedUserNetworkStopGate(tmp_path / "gate.sqlite3")
    commands, responses = Queue(), Queue()
    window_closed = Event()
    entered_get = Event()
    allow_get_to_finish = Event()
    started_drain = Event()
    destroyed_with_marker = []

    class Native:
        def __init__(self):
            self.start_args = {}
            self.main_window = object()
            self.hooks = {}
        def on(self, name, callback):
            self.hooks[name] = callback

    class Closing:
        handler = None
        def __iadd__(self, handler):
            self.handler = handler
            return self

    class Window:
        uid = "master"
        title = "PixivVault"
        confirm_close = True
        events = SimpleNamespace(closed=window_closed, closing=Closing())

        def show(self): pass
        def restore(self): pass
        def set_title(self, title): self.title = title
        def destroy(self):
            destroyed_with_marker.append(gate.inflight_path.exists())
            window_closed.set()

    app = SimpleNamespace(native=Native())
    window = Window()
    monkeypatch.setattr(core, "app", app)
    monkeypatch.setattr(native, "method_queue", commands)
    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(windows=[window]))
    monkeypatch.setattr(close, "_confirm_exit", lambda *_a, **_kw: True)
    bridge = NativeTrayBridge(app, SimpleNamespace(get_setting=lambda *_: "1"),
                              lambda *a: SimpleNamespace(stop=lambda: None),
                              SimpleNamespace(jobs=None, managed_network_stop=gate))
    real_drain = drain.freeze_and_drain
    def notice_drain():
        started_drain.set()
        return real_drain(2)
    monkeypatch.setattr(drain, "freeze_and_drain", notice_drain)
    bridge.shown()
    remote = ForkingPickler.loads(ForkingPickler.dumps(bridge._sender))
    close.install_owned_tray_exit(bridge._exit_token, remote)
    from time import monotonic, sleep
    deadline = monotonic() + 2
    while not bridge._child_ready and monotonic() < deadline:
        sleep(0.001)
    assert bridge._child_ready
    native_mode._start_window_method_executor(window, commands, responses, window_closed)

    def hold_get():
        with gate.request():
            entered_get.set()
            assert allow_get_to_finish.wait(3)

    get_thread = Thread(target=hold_get)
    get_thread.start()
    try:
        assert entered_get.wait(2)
        if from_window:
            assert window.events.closing.handler() is False
        else:
            assert bridge.controller.exit_from_tray()
        assert started_drain.wait(2)
        assert gate.inflight_path.exists() and not window_closed.is_set()
        allow_get_to_finish.set()
        assert window_closed.wait(2)
        assert destroyed_with_marker == [False]
        assert responses.empty()
    finally:
        allow_get_to_finish.set()
        get_thread.join(3)
        drain.release(bridge._network_fence)  # this test process stays alive
        window_closed.set()
        bridge.app.native.hooks["closed"]()
        remote.close()




def test_reader_fence_covers_post_transport_403_settlement(monkeypatch, tmp_path):
    from pixivvault_nicegui import native_get_drain as drain, pixiv_read_client
    from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected
    from test_uc050_single_work_403 import DENIED, get, session

    # This branch is disabled in production at 4c859872. Exercise its existing
    # settlement path under a generated response, with no wire requests.
    monkeypatch.setattr(pixiv_read_client, "_SINGLE_WORK_KINDS", frozenset(("pages",)))
    settling = Event()
    allow_settle = Event()
    errors = []
    with session(tmp_path, monkeypatch, lambda path: (403, "application/json", DENIED, {})) as (
            reader, local, shared, requests, _):
        real_settle = shared._settle_single_work_403

        def hold_settlement(error):
            settling.set()
            assert allow_settle.wait(3)
            return real_settle(error)

        monkeypatch.setattr(shared, "_settle_single_work_403", hold_settlement)

        def read():
            try:
                get(reader)
            except Exception as error:
                errors.append(error)

        thread = Thread(target=read)
        thread.start()
        try:
            assert settling.wait(2), errors
            assert shared.inflight_path.exists()
            premature = drain.freeze_and_drain(0)
            try:
                assert premature is None
            finally:
                drain.release(premature)
        finally:
            allow_settle.set()
            thread.join(3)
        assert len(errors) == 1 and isinstance(errors[0], HTTPStatusRejected)
        assert not shared.inflight_path.exists()
        assert len(requests) == 1




def test_lost_parent_pipe_confirms_owned_close_without_queue(monkeypatch):
    class Closing:
        handler = None
        def __iadd__(self, handler):
            self.handler = handler
            return self

    class Window:
        uid = "master"
        title = "PixivVault"
        confirm_close = True
        events = SimpleNamespace(closed=Event(), closing=Closing())

        def set_title(self, title): self.title = title
        def destroy(self): self.events.closed.set()

    class Sender:
        def send(self, notice):
            if notice != "ready":
                raise BrokenPipeError()

    window = Window()
    confirmations = []
    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(windows=[window]))
    monkeypatch.setattr(close, "_confirm_exit", lambda _window, *, active: confirmations.append(active) or True)
    close.install_owned_tray_exit("b" * 64, Sender())
    assert window.events.closing.handler() is False
    assert window.events.closed.wait(1) and confirmations == [None]


def test_result_from_an_older_close_does_not_authorize_destruction(monkeypatch):
    closed = Event()
    report = []

    class Window:
        uid = "master"
        title = "PixivVault"
        confirm_close = True
        events = SimpleNamespace(closed=closed)

        def show(self): pass
        def restore(self): pass
        def set_title(self, title): self.title = title
        def destroy(self): closed.set()

    class Sender:
        def send(self, notice):
            report.append(notice)
            if isinstance(notice, tuple):
                serial = notice[1]
                if serial > 1:
                    window._pixivvault_network_close_ready(token, serial - 1, True)
                window._pixivvault_network_close_ready(token, serial, False)

    window = Window()
    token = "a" * 64
    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(windows=[window]))
    monkeypatch.setattr(close, "_confirm_exit", lambda *_a, **_kw: True)
    close.install_owned_tray_exit(token, Sender())
    for _ in range(2):
        window._pixivvault_request_tray_exit(token, True, prepare_network=True)
        assert report[-1] == "network_busy"
        assert not closed.is_set()




def test_reader_fence_covers_late_403_stop_transfer(monkeypatch, tmp_path):
    from pixivvault_nicegui import (
        native_get_drain as drain, managed_network_stop_shared_transport as dual, pixiv_read_client,
    )
    from pixivvault_nicegui.managed_network_stop_gate import (
        ManagedNetworkGateStorageError, ManagedNetworkStopped, _attach_gate_cleanup,
    )
    from test_uc050_single_work_403 import DENIED, get, session

    monkeypatch.setattr(pixiv_read_client, "_SINGLE_WORK_KINDS", frozenset(("pages",)))
    publishing = Event()
    allow_publish = Event()
    errors = []

    with session(tmp_path, monkeypatch, lambda path: (403, "application/json", DENIED, {})) as (
            reader, local, shared, requests, _):
        real_settle = shared._settle_single_work_403
        real_transfer = dual._transfer_known_stop

        def uncertain_cleanup(error):
            _attach_gate_cleanup(error, ManagedNetworkGateStorageError("test cleanup failure"))
            return real_settle(error)

        def hold_transfer(local_gate, shared_gate, error):
            publishing.set()
            assert allow_publish.wait(3)
            return real_transfer(local_gate, shared_gate, error)

        monkeypatch.setattr(shared, "_settle_single_work_403", uncertain_cleanup)
        monkeypatch.setattr(dual, "_transfer_known_stop", hold_transfer)

        def read():
            try:
                get(reader)
            except Exception as error:
                errors.append(error)

        thread = Thread(target=read)
        thread.start()
        try:
            assert publishing.wait(2), errors
            assert shared.inflight_path.exists()
            premature = drain.freeze_and_drain(0)
            try:
                assert premature is None
            finally:
                drain.release(premature)
        finally:
            allow_publish.set()
            thread.join(3)

        assert len(errors) == 1 and isinstance(errors[0], ManagedNetworkStopped)
        assert local.snapshot().status_code == shared.snapshot().status_code == 403
        assert len(requests) == 1
