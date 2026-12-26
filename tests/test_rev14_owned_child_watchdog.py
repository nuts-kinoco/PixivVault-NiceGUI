from queue import Queue
from threading import Event
from types import SimpleNamespace
import sys

from pixivvault_nicegui import native_tray_exit as child


class _Closing:
    def __iadd__(self, callback):
        self.callback = callback
        return self


def _timer_probe(monkeypatch):
    pending = Queue()
    calls = []
    identity = [None]
    monkeypatch.setattr(child, '_owned_spawn_identity', lambda: identity[0])
    monkeypatch.setattr(child, '_exit_owned_native_child', lambda: calls.append('owned-exit'))

    class Timer:
        def __init__(self, delay, callback):
            assert delay == 1.0
            self.fire = callback
        def start(self):
            assert self.daemon
            pending.put(self)

    monkeypatch.setattr(child, 'Timer', Timer)
    return pending, calls, identity


def test_owned_closed_arms_single_watchdog_despite_duplicate_triggers(monkeypatch):
    timers, calls, identity = _timer_probe(monkeypatch)
    identity[0] = (871, 41)
    event = Event()
    arm = child._owned_child_exit_watchdog(event)
    assert timers.empty()
    event.set()
    watchdog = timers.get(timeout=1)
    arm()
    arm()
    assert timers.empty() and not calls
    watchdog.fire()
    assert calls == ['owned-exit']


def test_fallback_arms_before_success_or_failure_and_cannot_exit_other_identity(monkeypatch):
    timers, calls, identity = _timer_probe(monkeypatch)
    identity[0] = (871, 41)
    event = Event()
    arm = child._owned_child_exit_watchdog(event)
    arm()
    watchdog = timers.get(timeout=1)
    event.set()
    assert timers.empty()
    identity[0] = (872, 41)
    watchdog.fire()
    assert not calls


def test_main_or_unowned_process_cannot_arm(monkeypatch):
    timers, calls, _ = _timer_probe(monkeypatch)
    event = Event()
    arm = child._owned_child_exit_watchdog(event)
    arm()
    event.set()
    assert timers.empty() and not calls


def test_cancelled_fallback_cannot_arm_and_normal_destroy_failure_remains_retryable(monkeypatch):
    timers, calls, identity = _timer_probe(monkeypatch)
    identity[0] = (871, 41)
    closed = Event()
    window = SimpleNamespace(uid='master', title='PixivVault', confirm_close=True,
                             events=SimpleNamespace(closed=closed, closing=_Closing()))
    window.set_title = lambda title: setattr(window, 'title', title)
    window.show = lambda: None
    window.restore = lambda: None

    def fail():
        raise RuntimeError('inject normal form failure without closed event')

    window.destroy = fail
    notices = Queue()
    monkeypatch.setitem(sys.modules, 'webview', SimpleNamespace(windows=[window]))
    token = 'b' * 64
    monkeypatch.setattr(child, '_WINDOW_DISPATCH_TIMEOUT', 0.03)
    monkeypatch.setattr(child, '_confirm_exit', lambda *_a, **_kw: True)
    child.install_owned_tray_exit(token, SimpleNamespace(send=notices.put))
    assert notices.get(timeout=1) == 'ready'
    getattr(window, child._METHOD)(token, True)
    assert notices.get(timeout=1) == 'failed'
    assert window.confirm_close and not closed.is_set()
    assert timers.empty() and not calls
    monkeypatch.setattr(child, '_confirm_exit', lambda *_a, **_kw: False)
    assert window.events.closing.callback() is False
    assert notices.get(timeout=1) == ('close_request', 1, 0)
    assert notices.get(timeout=1) == ('window_fallback_result', 1, 'cancelled')
    assert timers.empty() and not calls

