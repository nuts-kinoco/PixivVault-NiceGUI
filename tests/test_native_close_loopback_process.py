"""Owned spawn/loopback harness for the fallback, not a WinForms acceptance test."""
from contextlib import ExitStack
import multiprocessing as mp
from pathlib import Path
from queue import Queue
import socket
import sys
from threading import Event
from types import SimpleNamespace

import pytest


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


def _owned_window_child(args, published, click_now, force_exit):
    from pixivvault_nicegui import native_tray_exit

    ended = Event()
    window = SimpleNamespace(uid='master', title='PixivVault', confirm_close=True,
                             events=SimpleNamespace(closed=ended, closing=_Closing()))
    window.set_title = lambda title: setattr(window, 'title', title)
    def destroy():
        if force_exit == 'blocked-destroy':
            assert ended.wait(10), 'child watchdog must end a blocked destroy first'
        elif force_exit:
            if force_exit == 'removed-before-closed':
                # pywebview can have unregistered the only owned form without
                # having published closed yet. No later membership check may
                # disable the already authorized child watchdog.
                sys.modules['webview'].windows.clear()
            raise OSError('injected own window destroy failure')
        ended.set()
    window.destroy = destroy
    sys.modules['webview'] = SimpleNamespace(windows=[window])
    def confirm(owned, *, active):
        assert owned is window and active is None
        published.send('confirmed-owned-unknown')
        return True
    native_tray_exit._confirm_exit = confirm
    native_tray_exit._WINDOW_DISPATCH_TIMEOUT = 0.1
    native_tray_exit.install_owned_tray_exit(*args)
    if not click_now.wait(8):
        raise RuntimeError('harness never asked its own child to close')
    assert window.events.closing.callback() is False
    assert ended.wait(8), 'child did not close or self-exit'


def _owner_with_loopback(root, published, click_now, force_exit):
    from nicegui import core
    from nicegui.native import native
    from pixivvault_nicegui.native_instance import NativeInstance
    from pixivvault_nicegui.native_lifecycle import NativeTrayBridge

    ctx = mp.get_context('spawn')
    owner = NativeInstance(Path(root))
    assert owner.acquire()
    try:
        with ExitStack() as stack:
            listeners = []
            for _ in range(2):
                listener = stack.enter_context(socket.socket())
                listener.bind(('127.0.0.1', 0))
                listener.listen(2)
                listeners.append(listener)
            app = SimpleNamespace(native=_Native())
            core.app = app
            # Ordinary executor is deliberately unavailable for the whole run.
            native.method_queue = Queue()
            bridge = NativeTrayBridge(app, SimpleNamespace(get_setting=lambda *args: '1'), lambda *_: None)
            child = ctx.Process(target=_owned_window_child,
                                args=(app.native.start_args['args'], published, click_now, force_exit))
            child.start()
            published.send(('owners', child.pid, tuple(sock.getsockname()[1] for sock in listeners)))
            child.join(12)
            assert child.exitcode == 0
            # The real NiceGUI watchdog calls shutdown when its owned child
            # exits; this isolated harness simulates that notification only.
            app.native.hooks['closed']()
    finally:
        owner.close()


def _local_probe(port):
    with socket.socket() as connection:
        connection.settimeout(0.25)
        return connection.connect_ex(('127.0.0.1', port))


@pytest.mark.skipif(sys.platform != 'win32', reason='NativeInstance is a Windows lock')
@pytest.mark.parametrize('force_exit', (
    False, True, 'removed-before-closed', 'blocked-destroy',
), ids=('owned-destroy', 'owned-child-self-exit', 'removed-before-closed', 'blocked-destroy'))
def test_child_owner_listeners_exit_and_same_profile_can_reopen(tmp_path, force_exit):
    from pixivvault_nicegui.native_instance import NativeInstance
    from pixivvault_nicegui.native_profile import PROFILE_IDENTITY, PROFILE_MARKER

    (tmp_path / PROFILE_MARKER).write_bytes(PROFILE_IDENTITY)
    ctx = mp.get_context('spawn')
    rx, tx = ctx.Pipe(duplex=False)
    click_now = ctx.Event()
    parent = ctx.Process(target=_owner_with_loopback,
                         args=(str(tmp_path), tx, click_now, force_exit))
    parent.start()
    tx.close()
    try:
        assert rx.poll(10)
        kind, child_pid, ports = rx.recv()
        assert kind == 'owners' and child_pid not in (parent.pid, 0)
        assert len(set(ports)) == 2 and all(_local_probe(port) == 0 for port in ports)
        click_now.set()
        assert rx.poll(10) and rx.recv() == 'confirmed-owned-unknown'
        parent.join(12)
        assert parent.exitcode == 0
        assert all(_local_probe(port) != 0 for port in ports)
        next_owner = NativeInstance(tmp_path)
        assert next_owner.backend.process(parent.pid) is None
        assert next_owner.backend.process(child_pid) is None
        assert next_owner.acquire()
        next_owner.close()
    finally:
        click_now.set()
        rx.close()
        parent.join(15)

