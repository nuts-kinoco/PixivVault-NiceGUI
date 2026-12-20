"""Process-owned shared read drain for an orderly Native close.

A fence is not a STOP override. It owns no persistent state and never opens
a shared journal. Existing GET contexts keep responsibility for settlement.
"""
from contextlib import contextmanager
from threading import Condition, local

from .managed_network_stop_gate import ManagedNetworkGateBusy
from .pixiv_read_client import MAX_REQUEST_SECONDS

# Give a normal wire operation its full bounded budget plus cleanup time.
NETWORK_DRAIN_TIMEOUT = MAX_REQUEST_SECONDS + 2.0
_changed = Condition()
_thread = local()
_active = 0
_fence = None


class NativeGetDrainInProgress(ManagedNetworkGateBusy):
    def __init__(self):
        super().__init__('Native close is draining the active operation',
                         authority='shared', lock_contended=False)


@contextmanager
def owns_shared_get():
    """Register admission once per thread; let entered owners finish cleanup."""
    global _active
    if getattr(_thread, "entered", False):
        yield
        return
    with _changed:
        if _fence is not None:
            raise NativeGetDrainInProgress()
        _active += 1
        _thread.entered = True
    try:
        yield
    finally:
        with _changed:
            _thread.entered = False
            _active -= 1
            _changed.notify_all()


def freeze_and_drain(timeout=NETWORK_DRAIN_TIMEOUT):
    """Return an exclusive process-local fencing token, or leave it open."""
    global _fence
    with _changed:
        if _fence is not None:
            return None
        token = object()
        _fence = token
        try:
            if _changed.wait_for(lambda: _active == 0, timeout):
                return token
        except BaseException:
            _fence = None
            _changed.notify_all()
            raise
        _fence = None
        _changed.notify_all()
        return None


def release(token):
    global _fence
    if token is None:
        return
    with _changed:
        if _fence is token:
            _fence = None
            _changed.notify_all()
