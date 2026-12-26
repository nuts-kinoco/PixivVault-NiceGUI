"""Rev14 isolated acceptance cases; real NiceGUI 3.18 executor, fake windows."""
from contextlib import ExitStack
import multiprocessing as mp
from pathlib import Path
from queue import Queue
import socket
import sys
from threading import Event, current_thread
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

from pixivvault_nicegui import native_tray_exit as close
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


def _wait_until(predicate, seconds=3):
    end = monotonic() + seconds
    while monotonic() < end:
        if predicate():
            return True
        sleep(0.01)
    return predicate()


def _probe(port):
    with socket.socket() as conn:
        conn.settimeout(0.25)
        return conn.connect_ex(('127.0.0.1', port))


def _start_stalled_child(owned_args, ordinary_commands, click, release, running, joined, closed):
    from nicegui.native import native_mode

    destroyed = Event()
    window = SimpleNamespace(uid='master', title='PixivVault', confirm_close=True,
                             events=SimpleNamespace(closed=destroyed, closing=Closing()))

    def hang():
        # Check actual pinned executor thread, not a lookalike.
        assert current_thread().name.endswith('(execute)')
        assert not current_thread().daemon
        running.set()
        # Raw shared flag: an intentionally killed child must not strand an
        # inter-process Condition semaphore in the harness cleanup.
        assert _wait_until(lambda: bool(release.value), 12), 'harness cleanup signal not received'

    def destroy():
        # Successful native destroy / real closed notification boundary.
        destroyed.set()
        closed.set()

    class ProbeQueue:
        def get(self, **kw):
            item = ordinary_commands.get(**kw)
            if item[0] == 'signal_server_shutdown':
                assert current_thread().name.endswith('(window_method_executor)')
                assert not current_thread().daemon
                joined.set()
            return item

    sys.modules['webview'] = SimpleNamespace(windows=[window])
    window.synthetic_blocking_method = hang
    window.destroy = destroy
    window.set_title = lambda title: setattr(window, 'title', title)

    def confirm(owned, *, active):
        assert owned is window and active is None
        return True

    close._confirm_exit = confirm
    close._WINDOW_DISPATCH_TIMEOUT = 0.12
    close.install_owned_tray_exit(*owned_args)
    native_mode._start_window_method_executor(window, ProbeQueue(), Queue(), destroyed)
    assert click.wait(9), 'harness did not send close'
    assert window.events.closing.callback() is False
    assert destroyed.wait(4), 'fallback did not close the fake native form'
    # Returning from the main function is insufficient when the real
    # executor is joining a blocked non-daemon method thread.


def _parent_with_stalled_executor(profile, lifetimes, click, release, running, joined, closed):
    from nicegui import core
    from nicegui.native import native
    from pixivvault_nicegui.native_instance import NativeInstance

    ctx = mp.get_context('spawn')
    owner = NativeInstance(Path(profile))
    assert owner.acquire()
    try:
        with ExitStack() as stack:
            ports = []
            for _ in range(2):
                listener = stack.enter_context(socket.socket())
                listener.bind(('127.0.0.1', 0))
                listener.listen(2)
                ports.append(listener.getsockname()[1])
            app = SimpleNamespace(native=Native())
            core.app = app
            commands = ctx.Queue()
            native.method_queue = commands
            bridge = NativeTrayBridge(app, SimpleNamespace(get_setting=lambda *_: '1'), lambda *_: None)
            process = ctx.Process(target=_start_stalled_child,
                                  args=(app.native.start_args['args'], commands, click, release, running, joined, closed))
            process.start()
            lifetimes.send((process.pid, ports))
            try:
                commands.put(('synthetic_blocking_method', (), {}))
                assert running.wait(8), 'real execute did not start'
                commands.put(('signal_server_shutdown', (), {}))
                assert joined.wait(8), 'real executor did not consume join'
                assert closed.wait(8)
                # Emulate the owner's event pipe notification independently
                # of detecting OS child exit. Bridge.close is not host shutdown.
                app.native.hooks['closed']()
                process.join(10)
                assert process.exitcode == 0
            finally:
                process.join(8)
                commands.cancel_join_thread()
                commands.close()
    finally:
        owner.close()
        lifetimes.close()


@pytest.mark.skipif(sys.platform != 'win32', reason='NativeInstance is a Windows lock')
def test_successful_destroy_clears_processes_listeners_and_owner_even_with_nondaemon_executor_stuck(tmp_path):
    from pixivvault_nicegui.native_instance import NativeInstance
    from pixivvault_nicegui.native_profile import PROFILE_IDENTITY, PROFILE_MARKER

    (tmp_path / PROFILE_MARKER).write_bytes(PROFILE_IDENTITY)
    ctx = mp.get_context('spawn')
    receive, send = ctx.Pipe(duplex=False)
    click, running, joined, closed = (ctx.Event() for _ in range(4))
    release = ctx.RawValue('b', 0)
    parent = ctx.Process(target=_parent_with_stalled_executor,
                         args=(str(tmp_path), send, click, release, running, joined, closed))
    parent.start()
    send.close()
    child_pid = None
    ports = []
    contender = NativeInstance(tmp_path)
    assessment = None
    try:
        assert receive.poll(8)
        child_pid, ports = receive.recv()
        assert running.wait(8) and joined.wait(8)
        assert len(set(ports)) == 2 and all(_probe(port) == 0 for port in ports)
        click.set()
        assert closed.wait(5), 'successful destroy and closed event required for this case'
        parent.join(1.4)
        assert not release.value, 'fault must stay active during verdict'
        restart = contender.acquire()
        if restart:
            contender.close()
        assessment = (contender.backend.process(parent.pid) is not None,
                      contender.backend.process(child_pid) is not None,
                      tuple(_probe(port) == 0 for port in ports), restart)
        print('AT_VERDICT', dict(parent_owned_pid=parent.pid, child_owned_pid=child_pid,
                                 parent_alive=assessment[0], child_alive=assessment[1],
                                 listeners_open=assessment[2], owner_reacquired=restart,
                                 destroyed_closed=True, release_not_set=True))
    finally:
        release.value = 1  # Test cleanup only, after the pre-cleanup assessment.
        click.set()
        receive.close()
        parent.join(9)
        assert parent.exitcode == 0
        if child_pid is not None:
            assert contender.backend.process(child_pid) is None
        assert contender.backend.process(parent.pid) is None
        assert all(_probe(port) != 0 for port in ports)
        assert contender.acquire()
        contender.close()
        print('AFTER_HARNESS_CLEANUP', dict(parent_owned_pid=parent.pid, child_owned_pid=child_pid,
                                            processes_left=0, listeners_left=0, owner_reacquired=True))
    assert assessment == (False, False, (False, False), True)

