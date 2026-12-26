from queue import Queue
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
import sys

import pytest

from pixivvault_nicegui import native_tray_exit as child
from pixivvault_nicegui.native_lifecycle import NativeTrayBridge


class Closing:
    def __iadd__(self, callback):
        self.callback = callback
        return self


class Native:
    def __init__(self):
        self.main_window = object()
        self.start_args = {}
        self.hooks = {}

    def on(self, name, callback):
        self.hooks[name] = callback


def wait_until(predicate, seconds=0.6):
    deadline = monotonic() + seconds
    while monotonic() < deadline:
        if predicate():
            return True
        sleep(0.002)
    return predicate()


@pytest.mark.parametrize('fault', (
    'parent-refuses', 'executor-stalled', 'tray-failed', 'tray-dispatch-stalled',
))
def test_persistent_fault_closes_owned_native_session(monkeypatch, fault):
    from multiprocessing.reduction import ForkingPickler
    from nicegui import core
    from nicegui.native import native

    confirmations = []
    native_closed = Event()
    listener_active = Event()
    listener_active.set()
    app = SimpleNamespace(native=Native())
    ordinary_commands = Queue()
    if fault == 'parent-refuses':
        app.native.main_window = None
    if fault == 'tray-dispatch-stalled':
        factory = lambda *_: SimpleNamespace(stop=lambda: None)
    elif fault == 'tray-failed':
        def factory(*_):
            raise RuntimeError('injected tray startup failure')
    else:
        factory = lambda *_: None
    monkeypatch.setattr(core, 'app', app)
    monkeypatch.setattr(native, 'method_queue', ordinary_commands)
    monkeypatch.setattr(child, '_WINDOW_DISPATCH_TIMEOUT', 0.04)
    preferences = SimpleNamespace(get_setting=lambda *args: '1')
    bridge = NativeTrayBridge(app, preferences, factory)

    destroyed = []
    def destroy():
        destroyed.append(1)
        native_closed.set()
        # Represents NiceGUI's local child closed → parent shutdown callback.
        app.native.hooks['closed']()
        listener_active.clear()
    window = SimpleNamespace(uid='master', title='PixivVault', confirm_close=True,
                             events=SimpleNamespace(closed=native_closed, closing=Closing()))
    window.destroy = destroy
    window.show = lambda: None
    window.restore = lambda: None
    window.set_title = lambda title: setattr(window, 'title', title)
    monkeypatch.setitem(sys.modules, 'webview', SimpleNamespace(windows=[window]))
    choices = [False, True] if fault == 'tray-dispatch-stalled' else [True]
    def confirm(*_a, **_kw):
        confirmations.append(1)
        return choices.pop(0)
    monkeypatch.setattr(child, '_confirm_exit', confirm)

    callback, args = app.native.start_args['func'], app.native.start_args['args']
    remote_args = ForkingPickler.loads(ForkingPickler.dumps(args))
    callback(*remote_args)
    try:
        assert wait_until(lambda: bridge._child_ready)
        if fault == 'tray-failed':
            bridge.shown()
        elif fault == 'tray-dispatch-stalled':
            bridge.shown()
            assert bridge.controller.exit_from_tray()
            assert bridge.controller.exit_pending
            stale_tray = ordinary_commands.get(timeout=0.5)
        assert window.events.closing.callback() is False
        if fault == 'tray-dispatch-stalled':
            assert wait_until(lambda: bridge.last_exit_result == 'cancelled' and not bridge.controller.exit_pending)
            # A delayed ticket must remain inert, not become a second prompt.
            method, args, kwargs = stale_tray
            getattr(window, method)(*args, **kwargs)
            assert len(confirmations) == 1 and not native_closed.is_set()
            assert window.events.closing.callback() is False
        assert native_closed.wait(0.65), (
            fault, len(confirmations), bridge.controller.exit_pending, ordinary_commands.qsize()
        )
        assert wait_until(lambda: not listener_active.is_set())
        assert destroyed == [1] and bridge.closed
        assert len(confirmations) == (2 if fault == 'tray-dispatch-stalled' else 1)
    finally:
        for item in remote_args[1:]:
            if hasattr(item, 'close'):
                item.close()
        if listener_active.is_set():
            native_closed.set()
            app.native.hooks['closed']()


def test_tray_claim_cancels_old_window_timeout_before_confirmation(monkeypatch):
    sent, confirmations = [], []
    entered, release = Event(), Event()
    window = SimpleNamespace(uid='master', title='PixivVault', confirm_close=True,
                             events=SimpleNamespace(closed=Event(), closing=Closing()))
    window.show = lambda: None
    window.restore = lambda: None
    window.set_title = lambda title: setattr(window, 'title', title)
    monkeypatch.setitem(sys.modules, 'webview', SimpleNamespace(windows=[window]))
    monkeypatch.setattr(child, '_WINDOW_DISPATCH_TIMEOUT', 0.12)

    def confirm(*_a, **_kw):
        confirmations.append(1)
        entered.set()
        assert release.wait(1)
        return False

    monkeypatch.setattr(child, '_confirm_exit', confirm)
    from threading import Thread
    token = 'b' * 64
    child.install_owned_tray_exit(token, SimpleNamespace(send=sent.append))
    assert window.events.closing.callback() is False
    original_tray = Thread(target=getattr(window, child._METHOD), args=(token, True))
    original_tray.start()
    try:
        assert entered.wait(0.6)
        # Leave the original confirmation open across the old timeout budget.
        sleep(0.2)
        assert confirmations == [1] and not window.events.closed.is_set()
    finally:
        release.set()
        original_tray.join(1)
    assert sent[-1] == 'cancelled' and window.title == 'PixivVault'
    assert window.events.closing.callback() is False
    assert wait_until(lambda: confirmations == [1, 1])
    assert wait_until(lambda: sent[-1] == ('window_fallback_result', 1, 'cancelled'))
    assert not window.events.closed.is_set()
