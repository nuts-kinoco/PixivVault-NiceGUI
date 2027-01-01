"""Tray startup failure must not route a healthy native executor through fallback."""
from multiprocessing.reduction import ForkingPickler
from queue import Queue
from threading import Event
from types import SimpleNamespace
import sys
from time import monotonic, sleep

from pixivvault_nicegui import native_get_drain as drain
from pixivvault_nicegui import native_tray_exit as close
from pixivvault_nicegui.native_lifecycle import NativeTrayBridge


class _Closing:
    def __iadd__(self, callback):
        self.callback = callback
        return self


class _Native:
    def __init__(self):
        self.main_window = object()
        self.start_args = {}
        self.hooks = {}

    def on(self, name, callback):
        self.hooks[name] = callback


def _run_scenario(monkeypatch, inject_old_failure):
    from nicegui import core
    from nicegui.native import native, native_mode

    window_closed, from_parent = Event(), Event()
    events = SimpleNamespace(closed=window_closed, closing=_Closing())
    commands, responses = Queue(), Queue()
    trace = []
    window = SimpleNamespace(uid='master', title='PixivVault', confirm_close=True, events=events)
    window.set_title = lambda title: setattr(window, 'title', title)

    def destroy():
        trace.append('closed')
        window_closed.set()
    window.destroy = destroy

    app = SimpleNamespace(native=_Native())
    def tray_factory_fails(*_):
        raise RuntimeError('synthetic tray startup failure')

    def begin_vault():
        trace.append('vault-begin')

    def await_vault():
        trace.append('vault-ack')

    services = SimpleNamespace(jobs=None, managed_network_stop=object(),
        external_vault=SimpleNamespace(begin_shutdown=begin_vault, wait_for_shutdown=await_vault))
    bridge = NativeTrayBridge(app, SimpleNamespace(get_setting=lambda *_: '1'), tray_factory_fails, services)
    if inject_old_failure:
        # Mutation models blocking window requests on the public failed flag.
        # Rev14 retains that flag and makes only the window request independent.
        actual_request = bridge.request_exit
        bridge.controller.request_shutdown = lambda: not bridge.failed and actual_request()

    real_drain = drain.freeze_and_drain
    def freeze():
        trace.append('network-drain')
        from_parent.set()
        return real_drain(0.6)

    def confirm(_window, *, active):
        trace.append('confirm')
        return True

    monkeypatch.setattr(close, '_confirm_exit', confirm)
    monkeypatch.setattr(close, '_WINDOW_DISPATCH_TIMEOUT', 0.15)
    monkeypatch.setattr(drain, 'freeze_and_drain', freeze)
    monkeypatch.setattr(core, 'app', app)
    monkeypatch.setattr(native, 'method_queue', commands)
    monkeypatch.setitem(sys.modules, 'webview', SimpleNamespace(windows=[window]))
    remote_args = ForkingPickler.loads(ForkingPickler.dumps(app.native.start_args['args']))
    close.install_owned_tray_exit(*remote_args)
    native_mode._start_window_method_executor(window, commands, responses, window_closed)
    try:
        deadline = monotonic() + 1
        while not bridge._child_ready and monotonic() < deadline:
            sleep(0.001)
        assert bridge._child_ready
        bridge.shown()
        assert bridge.failed and not bridge.available
        assert window.events.closing.callback() is False
        assert window_closed.wait(1.4)
        assert responses.empty()
        return trace, from_parent.is_set()
    finally:
        window_closed.set()
        app.native.hooks['closed']()
        drain.release(bridge._network_fence)
        remote_args[1].close()


COMMON = ['confirm', 'network-drain', 'vault-begin', 'vault-ack', 'closed']


def test_healthy_executor_after_tray_factory_failure_uses_normal_get_drain_and_vault_wait(monkeypatch):
    trace, from_parent = _run_scenario(monkeypatch, inject_old_failure=False)
    print('TRAY_NORMAL_EXECUTOR', trace)
    assert from_parent and trace == COMMON


def test_tray_normal_acceptance_detects_conflating_tray_and_transport_failure(monkeypatch):
    trace, from_parent = _run_scenario(monkeypatch, inject_old_failure=True)
    print('TRAY_FAULT_MUTATION', trace)
    assert not from_parent and trace == ['confirm', 'closed'] and trace != COMMON

