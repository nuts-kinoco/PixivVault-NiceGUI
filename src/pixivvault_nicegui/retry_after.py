"""HTTP 429 wait hints. Retain only durations, never response text."""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from datetime import timezone
from email.utils import parsedate_to_datetime
import math
import time


def _date(value):
    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:  # The obsolete asctime HTTP-date is UTC.
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (TypeError, ValueError, OverflowError, OSError, IndexError):
        return None


def retry_after_seconds(headers, now=None):
    if not headers:
        return None
    dates, hints = [], []
    for key, value in headers.items():
        if key.lower() == 'date':
            stamp = _date(value)
            if stamp is not None:
                dates.append(stamp)
        elif key.lower() == 'retry-after':
            hints.append(str(value).strip())
    # Compare server dates on the same clock, including on a skewed client.
    base = min(dates) if dates else (time.time() if now is None else now)
    delays = []
    for hint in hints:
        if hint.isascii() and hint.isdecimal():
            digits = hint.lstrip('0') or '0'
            # Never truncate an unrepresentable wait to a shorter retry.
            delays.append(float(digits) if len(digits) <= 12 else math.inf)
        elif (stamp := _date(hint)) is not None:
            delays.append(max(0., stamp - base))
    return max(delays, default=None)


_OWNER = ContextVar('retry_after_owner', default=None)
_SHAFT = ContextVar('shaft_request', default=False)


@contextmanager
def retry_owner(gate, *, lock=None):
    token = _OWNER.set((gate, lock))
    try:
        yield
    finally:
        _OWNER.reset(token)


@contextmanager
def shaft_request():
    token = _SHAFT.set(True)
    try:
        yield
    finally:
        _SHAFT.reset(token)


def observe_retry_after(headers):
    """Run inside the send lock as soon as the headers have been parsed."""
    from .managed_network_stop_gate import _retry_clocks
    from .request_policy import _SEND_ATTEMPT

    owner = _OWNER.get()
    clocks = _retry_clocks()
    delay = retry_after_seconds(headers, clocks[0])
    if not delay:
        return
    active = _SEND_ATTEMPT.get()
    if active is not None and not _SHAFT.get():
        active.policy._defer_rate_limit(delay)
    if owner is not None:
        gate, lock = owner
        # Parallel display responses share one OS lock and one STOP owner.
        with lock if lock is not None else nullcontext():
            gate._record_retry_locked(delay, clocks)
