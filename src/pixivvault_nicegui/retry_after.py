"""HTTP 429 wait hints. Retain only durations, never response text."""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
import json
import math
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import time


MAX_DELAY = 24 * 60 * 60
_CORRUPT_DELAY = 5


# Gate owners can be reopened during one launch. Only process-local clocks
# belong here, never an uptime or a monotonic target from a previous process.
@dataclass
class _LiveWait:
    start: float
    target: float
    wall_due: float
    rollback_limit: float | None = None

    def remaining(self, wall, tick):
        # A process restart discards the whole object. If a live clock
        # itself discontinuously resets, count only the new uptime.
        target = self.target if tick >= self.start else self.target - self.start
        left = min(MAX_DELAY, max(0., target - tick))
        if self.rollback_limit is not None:
            # Preserve this launch's original deadline if the user corrects
            # the clock again. Never let a rollback add more than one delay.
            left = max(left, min(self.wall_due - wall, self.rollback_limit - tick))
        return left


_targets: dict[Path, _LiveWait] = {}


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
            delays.append(float(digits) if len(digits) <= 5 else MAX_DELAY)
        elif (stamp := _date(hint)) is not None:
            delays.append(max(0., stamp - base))
    return min(MAX_DELAY, max(delays)) if delays else None


def _path(database, shaft):
    service = 'shaft' if shaft else 'pixiv'
    return database.with_name(f'{database.name}.retry-after-{service}.json')


def _write(path, clocks, delay, *, rebase=False):
    from .managed_network_stop_gate import _reject_links

    wall, tick = clocks
    record = dict(written_wall=wall, due_wall=wall + delay, delay=delay)
    stream = NamedTemporaryFile(dir=path.parent, prefix=path.name + '.', delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            _reject_links(temporary)
            stream.write(json.dumps(record, allow_nan=False).encode('ascii'))
            stream.flush()
            os.fsync(stream.fileno())
        _reject_links(path)
        _reject_links(temporary)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    if not delay:
        _targets.pop(path, None)
    elif rebase and path in _targets:
        _targets[path].rollback_limit = tick + delay
    else:
        _targets[path] = _LiveWait(tick, tick + delay, wall + delay)


def _read(path):
    from .managed_network_stop_gate import _reject_links

    _reject_links(path)
    try:
        with path.open('rb') as stream:
            data = stream.read(1025)
    except FileNotFoundError:
        return None
    if len(data) > 1024:
        raise ValueError
    record = json.loads(data)
    if type(record) is not dict or record.keys() != {'written_wall', 'due_wall', 'delay'}:
        raise ValueError
    written, due, delay = record['written_wall'], record['due_wall'], record['delay']
    if (not all(type(v) in (float, int) and math.isfinite(v) for v in (written, due, delay))
            or not 0 <= delay <= MAX_DELAY or due != written + delay):
        raise ValueError
    return written, due, delay


def retry_remaining(database, shaft, clocks, *, readonly=False):
    """Under the gate lock, except for a non-authorizing immutable history check."""
    path = _path(database, shaft)
    wall, tick = clocks
    local = _targets.get(path)
    live = local.remaining(wall, tick) if local is not None else 0.
    try:
        record = _read(path)
    except (ValueError, OverflowError, RecursionError):
        # Replace a bad record once. A peer's untrusted bytes must neither
        # shorten this launch's known wait nor renew it on each admission.
        left = max(live, _CORRUPT_DELAY)
        if not readonly:
            _write(path, clocks, left)
        return left
    if not record:
        return live
    written, due, delay = record
    if delay and wall < written:
        left = max(delay, live)
        if not readonly:
            _write(path, clocks, left, rebase=True)
        return left
    left = max(live, due - wall if delay else 0.)
    if not readonly and not left and delay:
        # A later rollback must not resurrect a completed wait.
        _write(path, clocks, 0.)
    return left


def record_retry(database, shaft, delay, clocks):
    """Merge concurrent observations while the owning gate still holds its lock."""
    path = _path(database, shaft)
    left = retry_remaining(database, shaft, clocks)
    _write(path, clocks, min(MAX_DELAY, max(left, delay)))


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
