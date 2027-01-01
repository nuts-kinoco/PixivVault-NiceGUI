"""HTTP 429 wait hints. Retain only durations, never response text."""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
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
# Legacy media is immutable. Keep the equivalent of a repaired deadline
# for this process only, scoped to the exact sidecar generation observed.
_readonly_waits: dict[Path, tuple[tuple, float]] = {}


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
        _readonly_waits.pop(path, None)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    if not delay:
        _targets.pop(path, None)
    elif rebase and path in _targets:
        _targets[path].rollback_limit = tick + delay
    else:
        _targets[path] = _LiveWait(tick, tick + delay, wall + delay)


def _read(path, *, identify):
    from .managed_network_stop_gate import _reject_links

    _reject_links(path)
    try:
        with path.open('rb') as stream:
            data = stream.read(1025)
            version = None
            if identify:
                info = os.fstat(stream.fileno())
                version = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size, sha256(data).digest())
    except FileNotFoundError:
        return None, None
    return data, version


def _parse_record(data):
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
    observed = _readonly_waits.get(path)
    data, version = _read(path, identify=readonly or observed is not None)
    if observed is not None:
        if version == observed[0]:
            left = max(live, observed[1] - tick)
            if not readonly:
                _write(path, clocks, left)
            return left
        _readonly_waits.pop(path, None)
    if data is None:
        return live
    try:
        written, due, delay = _parse_record(data)
    except (ValueError, OverflowError, RecursionError):
        delay, rebase = _CORRUPT_DELAY, False
    else:
        if not delay or wall >= written:
            left = max(live, due - wall if delay else 0.)
            if not readonly and not left and delay:
                # A later rollback must not resurrect a completed wait.
                _write(path, clocks, 0.)
            return left
        rebase = True
    # Neither corrupt data nor a clock rollback should restart the wait
    # on every poll. A longer local deadline always wins.
    left = max(delay, live)
    if readonly:
        _readonly_waits[path] = version, tick + left
    else:
        _write(path, clocks, left, rebase=rebase)
    return left


def record_retry(database, shaft, delay, clocks):
    """Merge concurrent observations while the owning gate still holds its lock."""
    path = _path(database, shaft)
    left = retry_remaining(database, shaft, clocks)
    _write(path, clocks, min(MAX_DELAY, max(left, delay)))


_OWNER = ContextVar('retry_after_owner', default=None)
_SHAFT = ContextVar('shaft_request', default=False)
_NATIVE_WAIT = ContextVar('native_rate_wait', default=0.)


@contextmanager
def native_retry_floor(preferences):
    """Carry only the selected wait into a native check, including sends without a GET policy."""
    # Read before acquiring the STOP/gate locks. Do not import retry counts, grant
    # a send or change auth recovery/selection. Keep the ordinary default if this
    # binding has no settings store; a failed/invalid read uses the supported max.
    try:
        wait = float(preferences.get_setting('api_retry_wait', '5.0')) if preferences is not None else 5.
    except Exception:
        wait = 30.
    if wait not in (3., 5., 10., 30.):
        wait = 30.
    token = _NATIVE_WAIT.set(max(_NATIVE_WAIT.get(), wait))
    try:
        yield
    finally:
        _NATIVE_WAIT.reset(token)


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
    active = _SEND_ATTEMPT.get()
    if delay is None:
        if _SHAFT.get() or (active is None and owner is None):
            return  # Other services retain their own rate policy.
        # Native manual confirmation does not necessarily own a GET attempt.
        delay = 5.0
        if active is not None:
            delay = active.rate_wait
            if not delay:  # a no-retry operation did not need to read settings on entry
                try:
                    _, delay = active.policy._settings()
                except Exception:
                    # Losing the settings store while parsing a real 429 must
                    # not lose its durable wait. 30s covers every configured choice.
                    delay = 30.
        delay = max(delay, _NATIVE_WAIT.get())
        if active is not None:
            active.policy._defer_fallback(delay)
    elif not delay:
        return  # A valid explicit zero is not a missing header.
    elif active is not None and not _SHAFT.get():
        active.policy._defer_rate_limit(delay)
    if owner is not None:
        gate, lock = owner
        # Parallel display responses share one OS lock and one STOP owner.
        with lock if lock is not None else nullcontext():
            gate._record_retry_locked(delay, clocks)
