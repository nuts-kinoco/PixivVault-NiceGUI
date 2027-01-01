from threading import Event
from types import SimpleNamespace
import sys
from hashlib import sha256

import pytest

from pixivvault_nicegui import native_tray_exit as child


class _Closing:
    def __iadd__(self, handler):
        self.handler = handler
        return self


def _fake_window(monkeypatch, failed_destroy=False):
    events = SimpleNamespace(closed=Event(), closing=_Closing())
    window = SimpleNamespace(uid='master', title='PixivVault', events=events, confirm_close=True)
    window.set_title = lambda title: setattr(window, 'title', title)
    def destroy():
        if failed_destroy:
            raise OSError('mock owned form destruction failed')
        events.closed.set()
    window.destroy = destroy
    monkeypatch.setitem(sys.modules, 'webview', SimpleNamespace(windows=[window]))
    return window


@pytest.mark.parametrize('approved', (False, True), ids=('cancel', 'approve'))
def test_no_parent_response_uses_existing_confirmation_and_preserves_records(tmp_path, monkeypatch, approved):
    from pixivvault_nicegui.managed_network_stop_shared_scope import (
        ManagedUserNetworkStopGate, _LIVE_GET_LEASES, _file_identity,
    )

    gate = ManagedUserNetworkStopGate(tmp_path / 'stop.sqlite3')
    window = _fake_window(monkeypatch)
    confirmation_done = Event()
    seen = []
    finished = Event()

    def confirm(owned, *, active):
        assert owned is window
        seen.append(active)
        confirmation_done.set()
        return approved

    def parent_that_never_replies(message):
        if type(message) is tuple and message[0] == 'window_fallback_result':
            finished.set()

    monkeypatch.setattr(child, '_WINDOW_DISPATCH_TIMEOUT', 0.02)
    monkeypatch.setattr(child, '_confirm_exit', confirm)
    child.install_owned_tray_exit('b' * 64, SimpleNamespace(send=parent_that_never_replies))
    with gate.request():
        assert gate.inflight_path.exists()
        identity = _file_identity(gate.inflight_path)
        stream = _LIVE_GET_LEASES[(gate.inflight_path, identity)].stream
        def bytes_at_same_position():
            previous = stream.tell()
            try:
                stream.seek(0)
                return stream.read()
            finally:
                stream.seek(previous)
        marker = bytes_at_same_position()
        stop_paths = {p: sha256(p.read_bytes()).hexdigest()
                      for p in tmp_path.iterdir() if p.is_file() and p.name in ('stop.sqlite3', 'stop.sqlite3-wal', 'stop.sqlite3-shm')}
        assert gate.path in stop_paths
        assert window.events.closing.handler() is False
        assert confirmation_done.wait(1) and finished.wait(1)
        assert seen == [None] and window.events.closed.is_set() == approved
        assert _file_identity(gate.inflight_path) == identity
        assert bytes_at_same_position() == marker
        assert {p: sha256(p.read_bytes()).hexdigest() for p in stop_paths} == stop_paths


def test_owned_native_self_exit_is_only_after_approved_failed_destroy(monkeypatch):
    window = _fake_window(monkeypatch, failed_destroy=True)
    called = Event()
    monkeypatch.setattr(child, '_WINDOW_DISPATCH_TIMEOUT', 0.02)
    monkeypatch.setattr(child, '_confirm_exit', lambda owned, *, active: active is None and owned is window)
    monkeypatch.setattr(child, '_owned_spawn_identity', lambda: (123, 1))
    monkeypatch.setattr(child, '_OWNED_CHILD_EXIT_GRACE', 0.04)
    monkeypatch.setattr(child, '_exit_owned_native_child', called.set)
    child.install_owned_tray_exit('b' * 64, SimpleNamespace(send=lambda _: None))
    assert window.events.closing.handler() is False
    assert called.wait(1)
