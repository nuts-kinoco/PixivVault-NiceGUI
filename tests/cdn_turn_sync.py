"""Observe the real condition wait with a fixture worker identity."""
from threading import Event, current_thread


def observe_wait(monkeypatch, condition, prefix, *, when=lambda: True):
    waiting = Event()
    original = condition.wait

    def wait(*args, **kwargs):
        if current_thread().name.startswith(prefix) and when():
            waiting.set()
        return original(*args, **kwargs)

    monkeypatch.setattr(condition, 'wait', wait)
    return waiting
