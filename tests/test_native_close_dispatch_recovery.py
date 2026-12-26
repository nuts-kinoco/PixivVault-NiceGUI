from queue import Empty, Queue
from threading import Event, RLock
from types import SimpleNamespace
import sys

import pytest

from pixivvault_nicegui import native_tray_exit as child
from pixivvault_nicegui.desktop_integration import TrayController
from pixivvault_nicegui.native_lifecycle import NativeTrayBridge


class _Drained(Exception):
    pass


class _Closing:
    def __iadd__(self, handler):
        self.handler = handler
        return self


@pytest.mark.parametrize("first_rejected", (True, False), ids=("queue-refused", "executor-stalled"))
def test_window_close_recovers_after_dispatch_loss(monkeypatch, first_rejected):
    from nicegui import core
    from nicegui.native import native

    timers = []
    shown = []
    commands = Queue()
    notices = Queue()
    events = SimpleNamespace(closed=Event(), closing=_Closing())
    window = SimpleNamespace(uid="master", title="PixivVault", events=events, confirm_close=True)
    window.set_title = lambda title: setattr(window, "title", title)
    window.destroy = events.closed.set

    class Timer:
        def __init__(self, timeout, callback, args=()):
            assert 0 < timeout <= 5
            self.callback, self.args = callback, args
            self.cancelled = False
        def start(self):
            timers.append(self)
        def cancel(self):
            self.cancelled = True
        def expire(self):
            if not self.cancelled:
                self.callback(*self.args)

    def recv():
        try:
            return notices.get_nowait()
        except Empty:
            raise _Drained from None

    bridge = NativeTrayBridge.__new__(NativeTrayBridge)
    bridge.app = SimpleNamespace(native=SimpleNamespace(start_args={}, main_window=None if first_rejected else object()))
    bridge._exit_token = "b" * 64
    bridge._exit_lock = RLock()
    bridge.closed = bridge.failed = bridge._from_window = bridge.exit_unconfirmed = False
    bridge._child_ready = False
    bridge._window_close_serial = None
    bridge._last_window_serial = 0
    bridge._idle_lease = ()
    bridge._network_fence = None
    bridge.services = None
    bridge._receiver = SimpleNamespace(recv=recv)
    bridge._sender = SimpleNamespace(close=lambda: None)
    bridge.controller = TrayController(
        SimpleNamespace(), show=lambda: None, hide=lambda: None,
        request_shutdown=bridge.request_exit, factory=lambda *_: None,
    )
    assert child.configure_owned_tray_exit(bridge.app.native, bridge._exit_token)
    monkeypatch.setattr(core, "app", bridge.app)
    monkeypatch.setattr(native, "method_queue", commands)
    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(windows=[window]))
    monkeypatch.setattr(child, "Timer", Timer, raising=False)
    monkeypatch.setattr(child, "_confirm_exit", lambda *_a, **_kw: shown.append(1) or True)
    child.install_owned_tray_exit(bridge._exit_token, SimpleNamespace(send=notices.put))

    def drain_notices():
        with pytest.raises(_Drained):
            bridge._receive_results()

    def execute(command):
        method, args, kwargs = command
        getattr(window, method)(*args, **kwargs)

    drain_notices()
    assert events.closing.handler() is False
    drain_notices()
    old_command = None if first_rejected else commands.get_nowait()
    assert bridge.controller.exit_pending is not first_rejected
    # In either failure the listener is alive, but the window receives no dispatch.
    assert len(timers) == 1
    timers[0].expire()
    drain_notices()
    assert "もう一度" in window.title and not shown and not events.closed.is_set()
    assert not bridge.controller.exit_pending

    bridge.app.native.main_window = object()
    assert events.closing.handler() is False
    drain_notices()
    assert bridge.controller.exit_pending
    new_command = commands.get_nowait()
    assert events.closing.handler() is False  # Coalesce a second click before dispatch.
    notices.put(('window_close_expired', 1))  # Replay an old expiry on the parent side.
    notices.put(('close_request', 1))
    drain_notices()
    assert commands.empty() and bridge.controller.exit_pending
    if old_command is not None:
        execute(old_command)
        drain_notices()
        assert bridge.controller.exit_pending and not shown and not events.closed.is_set()
    execute(new_command)
    drain_notices()
    assert shown == [1] and events.closed.is_set()
    assert timers[-1].cancelled




@pytest.mark.parametrize("published_before_retry", (True, False), ids=("clear-old-hint", "drop-late-hint"))
def test_expiry_hint_cannot_outlive_an_accepted_cancelled_retry(monkeypatch, published_before_retry):
    timers, callbacks, notices = [], [], []
    events = SimpleNamespace(closed=Event(), closing=_Closing())
    window = SimpleNamespace(uid="master", title="PixivVault", events=events, confirm_close=True)
    window.set_title = lambda title: setattr(window, "title", title)

    class Timer:
        def __init__(self, timeout, callback, args=()):
            self.fire = lambda: callback(*args)
        def start(self):
            timers.append(self)
        def cancel(self):
            pass

    def ui_call(_window, fn):
        if not callbacks and not published_before_retry:
            callbacks.append(fn)
        else:
            fn()

    def confirm(*_args, **_kwargs):
        if callbacks:
            callbacks.pop(0)()
        assert window.title == "PixivVault"
        return False

    monkeypatch.setattr(child, "Timer", Timer)
    monkeypatch.setattr(child, "_run_owned_ui", ui_call, raising=False)
    monkeypatch.setattr(child, "_confirm_exit", confirm)
    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(windows=[window]))
    token = "b" * 64
    child.install_owned_tray_exit(token, SimpleNamespace(send=notices.append))
    assert not events.closing.handler()
    timers[0].fire()
    assert window.title == ("PixivVault" if not published_before_retry else 'PixivVault（終了操作に応答がありません。もう一度×を押してください）')
    assert not events.closing.handler()
    getattr(window, child._METHOD)(token, "idle", True, window_serial=2)
    assert notices[-1] == "cancelled" and not events.closed.is_set()
    assert window.title == "PixivVault"
