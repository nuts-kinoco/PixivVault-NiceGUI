"""Original request pacing and bounded GET retries, scoped to one operation.

api_retry_count is the total number of HTTP tries (original range(count)), not
additional JobService attempts. Phase10 can suppress retries in a local scope.
No URL, response, Cookie, or exception text is persisted by this policy.
"""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
import math
import random
from threading import Event, Lock, RLock
import time
from typing import TYPE_CHECKING, Callable
from weakref import WeakKeyDictionary

if TYPE_CHECKING:
    from .pixiv_read_client import _ReadBudget

from .gate_refusal_state import (
    gate_file as _gate_file, gate_observation, gate_refusal_route,
    gate_request_route, record_gate_refusal, refusal_changed, refusal_snapshot,
)
from .preferences import valid_download_interval_seconds
from . import home_verification
from .request_notice_gates import GateNoticeState, GateObservationSnapshot, check_request_notice_gates


@dataclass(frozen=True)
class _Scope:
    checkpoints: tuple=()
    allow_retry: bool=True
    sends: tuple=()
    wait_for_save_gate: bool=False
    wait_for_local_read_gate: bool=False

_SCOPE=ContextVar('pixivvault_request_scope',default=_Scope())
# Control exits may use caller-specific exceptions. Compare by identity for
# this call only; no exception or text goes into a published or durable record.
_CHECKPOINT_EXIT = ContextVar('pixivvault_checkpoint_exit', default=None)
_READ_REQUEST = ContextVar('pixivvault_read_request', default=None)
_PAUSE_WAIT = ContextVar('pixivvault_request_pause_wait', default=None)
_BOUNDED_GET_RETRY=ContextVar('pixivvault_bounded_get_retry',default=False)
_FRESH_GET=ContextVar('pixivvault_fresh_get',default=False)
_SEND_ATTEMPT = ContextVar('pixivvault_send_attempt', default=None)
_LANE=ContextVar('pixivvault_request_lane',default='background')
_SERIAL_GET_WAIT = ContextVar('pixivvault_serial_get_wait', default=None)
_BOOKMARK_PAGE_PROGRESS = ContextVar('pixivvault_bookmark_page_progress', default=None)
_EXPLICIT_GATE_WAIT = ContextVar('pixivvault_explicit_gate_wait', default=False)
_KNOWN_STOP_TRANSFER = ContextVar('pixivvault_known_stop_transfer', default=False)
_SINGLE_WORK_403 = ContextVar('pixivvault_single_work_403', default=None)
EXPLICIT_GATE_WAIT_SECONDS = 15.0
LOCAL_READ_GATE_WAIT_SECONDS = 15.0
# Give a save several turns through the ordinary 0.5 s lock bound, including
# time for an in-flight request (10 s wire limit) and brief screen activity.
SAVE_GATE_WAIT_SECONDS = 15.0
_SAVE_GATE_POLL_SECONDS = 0.05
# Original rate_coordinator.py MAX_BACKGROUND_DEFER_SECONDS: background yields to a
# waiting interactive request, but never starves for longer than this.
MAX_BACKGROUND_DEFER_SECONDS=2.0
NOTICE_LIFETIME_SECONDS = 10 * 60
_GATE_NOTICE_CAUSES = {'gate_busy', 'gate_unverified', 'durable_gate'}
# 'retry_after' and 'verification_429' wait for a deadline or a settings check; they
# never close the process (see the release table in test_stop_release_20261225).
_RATE_STOP_CAUSES = {'own_limit', 'shared_limit', 'cleanup_429', 'shared_cleanup_429'}
# Any observed 429 disables only automatic metadata for this process. This
# observer does not authorize, reset, retry, or replace the shared STOP owners.
_METADATA_AUTO_RATE_OBSERVED = Event()


def metadata_auto_rate_stopped():
    return _METADATA_AUTO_RATE_OBSERVED.is_set()


def observe_metadata_auto_rate_stop(status):
    if status == 429:
        _METADATA_AUTO_RATE_OBSERVED.set()


def is_pinned_notice(record):
    return record.get('stop_cause') in _GATE_NOTICE_CAUSES or record.get('stop_cause') == 'verification_pending'


def is_rate_stop_notice(record):
    return (record['phase'] == 'stopped' and record['status'] == 429
            and (record.get('stop_cause') in _RATE_STOP_CAUSES or record.get('stop_cause') is None))


def _gate_notice_key(record):
    cause, problem = record.get('stop_cause'), record.get('gate_problem')
    owners = record.get('gate_owners', ()) if problem == 'storage' or cause == 'gate_busy' else ()
    return cause, record['status'], problem, owners


def _reported_owners(error):
    authority = getattr(error, 'authority', None)
    if authority == 'both':
        return ('local', 'shared')
    return (authority,) if authority in ('local', 'shared') else ()


def _gate_files(gates):
    return tuple(map(_gate_file, gates))


def _route_owners(route):
    return {owner for owner, path in zip(('local', 'shared'), route[0]) if path is not None}


def _confirmed_route(record, route):
    origin = record.get('notice_route')
    owners = _route_owners(route)
    if origin is not None:
        return origin == route and set(record.get('gate_owners', ())) <= owners
    observed = record.get('observed_files', ())
    return (bool(owners) and set(record.get('gate_owners', ()) or ('local', 'shared')) <= owners
            and all(route[0][slot] == files for slot, files in observed))


def reconcile_gate_notices(records, snapshot, now, serial, *, watched_request=None):
    """Add newly observed stops without removing an existing notice."""
    origin = next((record for record in records.values() if is_pinned_notice(record)), None)
    if origin is None and watched_request is None:
        return records, serial

    observations = []

    def observed(state, cause, status=None, problem=None, owners=None):
        if owners is None:
            owners = ('local', 'shared') if state.authority == 'both' else (state.authority,)
        files = frozenset()
        if state.owner_gate is not None:
            slot = 0 if state.authority == 'local' else 1
            files = frozenset(((slot, _gate_file(state.owner_gate)),))
        observations.append((cause, status, problem, owners, files))

    for state in snapshot.states:
        if state.status is not None:
            observed(state, 'durable_gate', state.status)
        if state.state == 'unverified' or state.cleanup_unverified:
            observed(state, 'gate_unverified', problem='storage', owners=() if state.authority == 'both' else None)
        if state.authority in ('shared', 'both') and (
                state.state == 'uncertain' or (state.state == 'stopped' and state.inflight)):
            observed(state, 'gate_unverified', problem='uncertain', owners=('shared',))
    # Lock activity and inconsistent samples can invalidate an in-flight
    # confirmation, but only a refused acquisition publishes a busy notice.
    if not observations:
        return records, serial

    result = records.copy()
    attempt, limit = (origin['attempt'], origin['limit']) if origin is not None else watched_request
    for cause, status, problem, owners, observed_files in observations:
        record = dict(phase='stopped', attempt=attempt, limit=limit, status=status,
                      wait_seconds=0, until=now, stop_cause=cause, gate_owners=owners)
        if problem is not None:
            record['gate_problem'] = problem
        if observed_files:
            record['observed_files'] = observed_files
        matches = [(key, previous) for key, previous in result.items()
                   if _gate_notice_key(previous) == _gate_notice_key(record)
                   and (cause == 'durable_gate' or previous.get('gate_owners', ()) == owners)
                   and (previous.get('notice_route') is None
                        or (set(owners) <= _route_owners(previous['notice_route'])
                            and all(previous['notice_route'][0][slot] == files
                                    for slot, files in observed_files))
                        or (not observed_files and problem == 'storage'
                            and previous.get('gate_owners') == owners
                            and not set(owners) & _route_owners(previous['notice_route'])))
                   and not any(slot == old_slot and files != old_files
                               for slot, files in observed_files
                               for old_slot, old_files in previous.get('observed_files', ()))]
        if not matches:
            serial += 1
            result[serial] = record
        else:
            for key, previous in matches:
                if cause == 'durable_gate':
                    combined = tuple(sorted(set(previous.get('gate_owners', ())) | set(owners)))
                    if combined != previous.get('gate_owners'):
                        result[key] = {**previous, 'gate_owners': combined}
                if previous.get('notice_route') is None and observed_files:
                    files = previous.get('observed_files', frozenset()) | observed_files
                    if files != previous.get('observed_files'):
                        result[key] = {**result[key], 'observed_files': files}
    return result, serial


def interactive(function):
    """Wrap a callable so its requests are admitted in the interactive lane."""
    @wraps(function)
    def run(*args,**kwargs):
        with interactive_lane():return function(*args,**kwargs)
    return run


@contextmanager
def lane_scope(lane):
    """Run requests inside the named lane. None keeps the enclosing lane; an explicit lane overrides it."""
    if lane is None:
        yield
        return
    token=_LANE.set('interactive' if lane == 'interactive' else 'background')
    try:yield
    finally:_LANE.reset(token)


def current_lane():
    return _LANE.get()


@contextmanager
def interactive_lane():
    """Mark requests issued inside as screen-driven (admitted ahead of background)."""
    token=_LANE.set('interactive')
    try:yield
    finally:_LANE.reset(token)


class _SingleWork403Breaker:
    """Outcomes for one verified reader epoch, recorded under the shared GET gate."""

    def __init__(self):
        self._recent = deque(maxlen=10)
        self._consecutive = 0
        self.escalated = False

    def record(self, status):
        self._recent.append(status == 403)
        if status == 200:
            self._consecutive = 0
        elif status == 403:
            self._consecutive += 1
            self.escalated = self._consecutive >= 3 or self._recent.count(True) >= 5
        return self.escalated


@contextmanager
def single_work_403_scope(candidate):
    token = _SINGLE_WORK_403.set(candidate)
    try:
        yield
    finally:
        _SINGLE_WORK_403.reset(token)


def is_single_work_denial(error):
    """Only a clean decision finalized by the shared GET gate can bypass STOP."""
    return (getattr(error, '_single_work_403_allowed', False)
            and not getattr(error, 'cleanup_failed', False)
            and not getattr(error, 'gate_cleanup_errors', ())
            and not getattr(error, 'stop_status_unverified', False))


def single_work_403_was_allowed(error):
    breaker = _SINGLE_WORK_403.get()
    return breaker is not None and getattr(error, '_single_work_403_allowed', None) is breaker


@contextmanager
def borrowed_app_terminal_429():
    """A borrowed App API response must not inherit an ordinary GET retry."""
    token = _BOUNDED_GET_RETRY.set(False)
    try:
        yield
    finally:
        _BOUNDED_GET_RETRY.reset(token)


def durable_stop_status(status, *, error=None):
    """An admitted bounded GET owns its 429 retry."""
    if status == 403:
        return not (single_work_403_was_allowed(error) and is_single_work_denial(error))
    return status == 401 or status == 429 and not _BOUNDED_GET_RETRY.get()


class ReadWaitOwnerRequired(RuntimeError):
    """An extended GET wait cannot run without a current operation owner."""


class ReadOperationCancelled(RuntimeError):
    """The operation that requested the GET was cancelled or superseded."""


@contextmanager
def read_operation_owner(is_current, *, cancelled=ReadOperationCancelled):
    """Bind view/application ownership at the async caller, before worker dispatch."""
    if not callable(is_current) or not callable(cancelled):
        raise TypeError('read owner requires a current predicate and cancellation exception')
    finished = Event()

    def checkpoint():
        if finished.is_set() or not is_current():
            raise cancelled()

    with request_scope(checkpoint=checkpoint, before_send=checkpoint):
        try:
            checkpoint()
            yield checkpoint
        finally:
            # to_thread does not stop its worker when the waiting Task is cancelled.
            finished.set()


def _require_read_wait_owner(checkpoints):
    if not checkpoints:
        raise ReadWaitOwnerRequired('read wait requires a current operation checkpoint')


@contextmanager
def request_scope(*,checkpoint=None,allow_retry=True,before_send=None,wait_checkpoint=None,
                  wait_for_save_gate=False,wait_for_local_read_gate=False):
    """Compose pause/stop guards; a nested scope cannot override no-retry."""
    if checkpoint is not None and not callable(checkpoint):raise TypeError('checkpoint must be callable')
    if before_send is not None and not callable(before_send):raise TypeError('before_send must be callable')
    if type(allow_retry) is not bool:raise TypeError('allow_retry must be boolean')
    if type(wait_for_local_read_gate) is not bool:raise TypeError('local gate wait must be boolean')
    if wait_checkpoint is not None and (checkpoint is None or not callable(wait_checkpoint)):
        raise TypeError('wait checkpoint requires a normal checkpoint')
    parent=_SCOPE.get()
    checkpoints = parent.checkpoints
    if checkpoint is not None:
        checkpoints += ((checkpoint, checkpoint if wait_checkpoint is None else wait_checkpoint),)
    if wait_for_local_read_gate:
        _require_read_wait_owner(checkpoints)
    sends=parent.sends+((before_send,) if before_send is not None else ())
    token=_SCOPE.set(_Scope(checkpoints,parent.allow_retry and allow_retry,sends,
                            parent.wait_for_save_gate or wait_for_save_gate,
                            parent.wait_for_local_read_gate or wait_for_local_read_gate))
    try:yield
    finally:_SCOPE.reset(token)


def _run_checkpoint(callback):
    try:
        callback()
    except Exception as error:
        signal = _CHECKPOINT_EXIT.get()
        if signal is not None:
            signal[0] = error
        raise


def _read_exit_code(error):
    """None means a control exit; other exits carry only a safe failure code."""
    from concurrent.futures import CancelledError
    from .job_failure import read_failure_code
    from .job_service import JobCancelled, JobRequestPaused
    from .pixiv_read_client import ClientClosed

    code = read_failure_code(error)
    if code:
        return code
    signal = _CHECKPOINT_EXIT.get()
    if (not isinstance(error, Exception) or (signal is not None and signal[0] is error)
            or isinstance(error, (CancelledError, JobCancelled, JobRequestPaused, ClientClosed))):
        return None
    return 'runner_failed'


@dataclass
class _ReadRequest:
    budget: _ReadBudget
    clock: Callable[[], float]
    hard_deadline: float | None
    gates: tuple
    policy: RequestRetryPolicy | None
    dispatched_until: float | None = None

    def __call__(self):
        if self.dispatched_until is not None:
            return self.dispatched_until
        until = self.budget.until
        return until if self.hard_deadline is None else min(until, self.hard_deadline)

    def check_pause(self):
        from .acquisition_stop import is_gate_lock_contention
        from .job_service import JobRequestPaused
        from .managed_network_stop_gate import ManagedNetworkGateBusy, ManagedNetworkStopped, _report_stop_authority
        from .pixiv_read_client import HTTPStatusRejected

        for _, probe in _SCOPE.get().checkpoints:
            try:
                probe()
            except JobRequestPaused:
                pass
        active = _SEND_ATTEMPT.get()
        if active is not None:
            active.policy._require_rate_open(active.generation)
        elif self.policy is not None and self.policy._rate_stopped:
            stopped = HTTPStatusRejected(429)
            stopped.process_rate_stopped = True
            raise stopped
        # The blocking checkpoint runs outside the GET intent and gate locks.
        # Check the existing permission path without starting another GET.
        for authority, gate in zip(('local', 'shared'), self.gates):
            if gate is not None:
                try:
                    with _report_stop_authority(authority):
                        gate.require_allowed()
                except ManagedNetworkGateBusy as error:
                    if not is_gate_lock_contention(error):
                        raise
                except ManagedNetworkStopped as stopped:
                    if all(self.gates):
                        from .managed_network_stop_shared_transport import _transfer_known_stop
                        _transfer_known_stop(*self.gates, stopped)
                    raise
        if self.hard_deadline is not None:
            _check_deadline(self.hard_deadline, self.clock)


@contextmanager
def read_request_scope(budget, *, clock, hard_deadline, gates, policy, account_pause):
    read = _ReadRequest(budget, clock, hard_deadline, gates or (), policy)
    token = _READ_REQUEST.set(read if account_pause else None)
    try:
        yield read
    finally:
        _READ_REQUEST.reset(token)


def freeze_read_deadline(deadline):
    until = _deadline_value(deadline)
    if isinstance(deadline, _ReadRequest):
        deadline.dispatched_until = until
    return until


def read_attempt_pending(deadline):
    """Only a proven unsent preparation or an already authorized retry reopens the budget."""
    read = _READ_REQUEST.get()
    if read is not None and deadline is read:
        read.dispatched_until = None


def read_request_accounts_for_pause():
    return _READ_REQUEST.get() is not None


@dataclass
class _PauseWait:
    read: _ReadRequest
    elapsed: float = 0.0


def wait_on_request_pause(condition, is_paused, *, timeout=None):
    """Wait for one tick while actually paused, without holding a control lock during STOP checks."""
    pause = _PAUSE_WAIT.get()
    with condition:
        if not is_paused():
            return False
        if pause is None:
            condition.wait(timeout)
            return True
        started = pause.read.clock()
        condition.wait(0.1)
        pause.elapsed += pause.read.clock() - started
    pause.read.check_pause()
    return True


def request_checkpoint():
    read = _READ_REQUEST.get()
    pause = _PauseWait(read) if read is not None else None
    token = _PAUSE_WAIT.set(pause)
    try:
        for checkpoint, _ in _SCOPE.get().checkpoints:
            _run_checkpoint(checkpoint)
    finally:
        _PAUSE_WAIT.reset(token)
    if pause is not None and pause.elapsed and read.dispatched_until is None:
        read.budget.until += pause.elapsed


def job_request_runner(runner):
    """Keep request waits and retries inside the job/attempt and receipt CAS fences."""
    if not callable(runner):raise TypeError('runner must be callable')
    @wraps(runner)
    def run(job,context):
        with request_scope(checkpoint=context.checkpoint, wait_checkpoint=context.request_wait_checkpoint,
                           wait_for_save_gate=True):
            return runner(job,context)
    return run


@dataclass(frozen=True, slots=True, eq=False)
class _SendAttempt:
    policy: RequestRetryPolicy
    attempt: int
    limit: int
    generation: int
    rate_wait: float


@contextmanager
def request_gate_preflight(policy, gates, *, checks_selection=False):
    """Record the same admission denial before a reader has been registered."""
    from .managed_network_stop_gate import ManagedNetworkGateStorageError, ManagedNetworkStopped, RetryAfterPending

    with gate_request_route(gates):
        try:
            yield
        except (ManagedNetworkGateStorageError, ManagedNetworkStopped, RetryAfterPending) as error:
            policy.report_preflight_refusal(error, gates, checks_selection)
            raise


def request_send_checkpoint():
    """Authorize this attempt against the current stop generation."""
    home_verification.require_open(confirmation=True)
    active = _SEND_ATTEMPT.get()
    if active is not None:
        active.policy._require_rate_open(active.generation)
    for callback in _SCOPE.get().sends:
        _run_checkpoint(callback)


class _SerialGetNotSent(Exception):
    """A checkpoint failed before the raw transport was entered."""

    def __init__(self, error):
        super().__init__('serial GET cancelled before dispatch')
        self.error = error


@dataclass
class _SerialGetAdmission:
    deadline: float | Callable[[], float] | None
    ensure_open: Callable[[], None] | None
    waiting: bool = True
    save_wait_until: float | None = None


@contextmanager
def bookmark_page_scope(callback):
    token = _BOOKMARK_PAGE_PROGRESS.set(callback)
    try:
        yield
    finally:
        _BOOKMARK_PAGE_PROGRESS.reset(token)


def bookmark_page_is_monitored():
    return _BOOKMARK_PAGE_PROGRESS.get() is not None


def bookmark_page_completed():
    callback = _BOOKMARK_PAGE_PROGRESS.get()
    if callback is not None:
        callback()


@contextmanager
def explicit_gate_wait():
    """Allow a checkpoint-bound explicit operation to await gate contention."""
    _require_read_wait_owner(_SCOPE.get().checkpoints)
    token = _EXPLICIT_GATE_WAIT.set(True)
    try:
        yield
    finally:
        _EXPLICIT_GATE_WAIT.reset(token)


def explicit_gate_is_waiting():
    return _EXPLICIT_GATE_WAIT.get() and serial_get_is_waiting()


@contextmanager
def known_stop_transfer():
    """Finish durable propagation of an observed STOP before honoring cancellation."""
    token = _KNOWN_STOP_TRANSFER.set(True)
    try:
        yield
    finally:
        _KNOWN_STOP_TRANSFER.reset(token)


@contextmanager
def serial_get_wait(deadline, ensure_open):
    if _EXPLICIT_GATE_WAIT.get():
        explicit_deadline = time.monotonic() + EXPLICIT_GATE_WAIT_SECONDS
        if deadline is not None:
            read_deadline = deadline
            deadline = lambda: min(_deadline_value(read_deadline), explicit_deadline)
        else:
            deadline = explicit_deadline
    admission = _SerialGetAdmission(deadline, ensure_open)
    token = _SERIAL_GET_WAIT.set(admission)
    try:
        yield admission
    finally:
        _SERIAL_GET_WAIT.reset(token)


def dispatch_serial_get(operation, *, deadline, ensure_open):
    from .acquisition_stop import is_gate_lock_contention
    from .managed_network_stop_gate import ManagedNetworkGateBusy

    with serial_get_wait(deadline, ensure_open) as admission:
        if not _SCOPE.get().wait_for_save_gate:
            return operation()

        admission.save_wait_until = time.monotonic() + SAVE_GATE_WAIT_SECONDS
        if admission.deadline is None:
            admission.deadline = admission.save_wait_until
        while True:
            serial_get_checkpoint()
            try:
                return operation()
            except ManagedNetworkGateBusy as error:
                # The transport flips waiting at dispatch. A plain busy from
                # any other source, including cleanup, provides no retry proof.
                if not (admission.waiting and is_gate_lock_contention(error)):
                    raise
            # All gate locks and any GET intent from this refusal have unwound.
            serial_get_checkpoint()
            remaining = min(admission.save_wait_until, _deadline_value(admission.deadline)) - time.monotonic()
            if remaining > 0:
                time.sleep(min(_SAVE_GATE_POLL_SECONDS, remaining))


def check_read_gate(operation, *, ensure_open=None, explicit=False):
    """Check permission before a save or an explicit list read. No wire is entered."""
    from .job_service import JobRequestPaused
    from .managed_network_stop_gate import _carry_gate_cleanup

    scope = _SCOPE.get()
    local_wait = scope.wait_for_local_read_gate
    if explicit or local_wait:
        _require_read_wait_owner(scope.checkpoints)
    if not (scope.wait_for_save_gate or explicit or local_wait):
        return operation()
    while True:
        try:
            if _SCOPE.get().wait_for_save_gate:
                return dispatch_serial_get(operation, deadline=None, ensure_open=ensure_open)
            wait_seconds = EXPLICIT_GATE_WAIT_SECONDS if explicit else LOCAL_READ_GATE_WAIT_SECONDS
            deadline = time.monotonic() + wait_seconds
            with serial_get_wait(deadline, ensure_open):
                return operation()
        except _SerialGetNotSent as refusal:
            error = _carry_gate_cleanup(refusal, refusal.error)
            if (not _SCOPE.get().wait_for_save_gate or not isinstance(error, JobRequestPaused)
                    or getattr(error, 'gate_cleanup_errors', ())
                    or getattr(error, 'cleanup_failed', False)
                    or getattr(error, 'stop_status_unverified', False)):
                raise error from None
            request_checkpoint()


def serial_get_is_waiting():
    admission = _SERIAL_GET_WAIT.get()
    return admission is not None and admission.waiting


def local_read_gate_is_waiting():
    """Only a managed serial read still before dispatch can extend the local wait."""
    return _SCOPE.get().wait_for_local_read_gate and serial_get_is_waiting()


def save_gate_is_waiting():
    admission = _SERIAL_GET_WAIT.get()
    return admission is not None and admission.waiting and admission.save_wait_until is not None


def serial_get_is_managed():
    return _SERIAL_GET_WAIT.get() is not None


def serial_get_checkpoint(deadline=None):
    """Poll during gate waits, and recheck send permission at actual dispatch."""
    if _KNOWN_STOP_TRANSFER.get():
        return
    admission = _SERIAL_GET_WAIT.get()
    if deadline is None and (admission is None or not admission.waiting):
        return
    try:
        for _, wait_checkpoint in _SCOPE.get().checkpoints:
            wait_checkpoint()
        if deadline is not None:
            request_send_checkpoint()
        if admission is not None and admission.ensure_open is not None:
            admission.ensure_open()
    except Exception as error:
        from .managed_network_stop_gate import _carry_gate_cleanup
        raise _carry_gate_cleanup(error, _SerialGetNotSent(error)) from None
    if (admission is not None and admission.waiting and admission.save_wait_until is not None
            and time.monotonic() >= admission.save_wait_until):
        from .managed_network_stop_gate import ManagedNetworkGateBusy
        busy = ManagedNetworkGateBusy('managed save gate wait expired')
        if deadline is not None:
            raise _SerialGetNotSent(busy)
        raise busy
    try:
        if admission is not None:
            _check_deadline(admission.deadline, time.monotonic)
        _check_deadline(admission.deadline if deadline is None else deadline, time.monotonic)
        if deadline is not None and admission is not None:
            # Response handling and STOP publication must finish independently.
            admission.waiting = False
    except Exception as error:
        from .managed_network_stop_gate import _carry_gate_cleanup
        raise _carry_gate_cleanup(error, _SerialGetNotSent(error)) from None


def record_request_rate_stop(status, *, cleanup_failed=False, error=None):
    """Record confirmed stops at the protected response or cleanup boundary."""
    observe_metadata_auto_rate_stop(status)
    active = _SEND_ATTEMPT.get()
    ambiguous = getattr(error, 'verification_pending', False)
    terminal_rate = (status == 429 and active is not None and _BOUNDED_GET_RETRY.get()
                     and (active.attempt >= active.limit or cleanup_failed or ambiguous))
    if durable_stop_status(status, error=error) or terminal_rate:
        record_gate_refusal(stop=True)
    # The single fresh recovery already commits a durable STOP. Keep that
    # path owned by its gate so peers continue to see its durable authority.
    if terminal_rate:
        policy = active.policy
        with policy._status_lock:
            if error is None and not cleanup_failed:
                # The status line precedes both Retry-After and the home body.
                # Block peers immediately, without committing a permanent stop yet.
                policy._rate_stop.classifying.add(active)
            elif cleanup_failed or not (ambiguous or policy._rate_wait_remaining()):
                policy._latch_rate_stop(by_cleanup=cleanup_failed and active.attempt < active.limit)


def _deadline_value(deadline):
    return deadline() if callable(deadline) else deadline


def _check_deadline(deadline,clock):
    deadline = _deadline_value(deadline)
    if type(deadline) not in (int,float) or not math.isfinite(deadline) or clock()>=deadline:
        from .pixiv_read_client import ReadDeadlineExceeded
        raise ReadDeadlineExceeded()


def _wait(seconds,deadline,*,clock,sleep):
    """Interruptible waits never consume the deadline and then issue another GET."""
    request_checkpoint();_check_deadline(deadline,clock)
    if type(seconds) not in (int,float) or not math.isfinite(seconds) or seconds<0:raise ValueError('invalid wait')
    end=clock()+seconds
    if end >= _deadline_value(deadline):
        from .pixiv_read_client import ReadDeadlineExceeded
        raise ReadDeadlineExceeded()
    if not _SCOPE.get().checkpoints:
        if seconds:sleep(seconds)
        _check_deadline(deadline,clock)
        return
    while True:
        request_checkpoint();_check_deadline(deadline,clock)
        left=end-clock()
        if left<=0:return
        sleep(min(left,0.1))


class RequestAdmission:
    """Shared minimum-interval gate: the original rate_coordinator.py algorithm.

    The next issue slot is reserved at call time under a short lock and the wait happens
    outside it, so a request that arrived earlier owns an earlier slot and a later
    background request cannot overtake it. An interactive request reserves immediately;
    a background request first yields while an interactive one is still waiting for its
    slot, for at most MAX_BACKGROUND_DEFER_SECONDS counted from its own call, so it is
    never starved. Pause/cancel checkpoints and the deadline are honoured outside the lock.
    A request that fails before issuing gives its slot back when nothing was queued behind it.
    """
    def __init__(self,interval,*,clock=time.monotonic,sleep=time.sleep,jitter=random.uniform):
        self.interval=interval;self.clock=clock;self.sleep=sleep;self.jitter=jitter
        self._lock=Lock();self._next=None;self._issued=None;self._spacing=0;self._interactive_waiting=0
    def wait_for_saved_image(self, deadline):
        """Wait before every saved image attempt, independently of API slots."""
        _wait(self._jitter_interval(self._interval_seconds()), deadline,
              clock=self.clock, sleep=self.sleep)

    def _interval_seconds(self):
        seconds = float(self.interval())
        if not valid_download_interval_seconds(seconds):
            raise ValueError('invalid request interval')
        return seconds

    @staticmethod
    def minimum_spacing(seconds):
        return seconds * 0.8

    def _jitter_interval(self, seconds):
        minimum = self.minimum_spacing(seconds)
        spacing = self.jitter(minimum, seconds * 1.2)
        if not math.isfinite(spacing) or not minimum <= spacing <= seconds * 1.2:
            raise ValueError('invalid interval jitter')
        return spacing
    def _defer_for_interactive(self,deadline,start):
        while True:
            with self._lock:
                if self._interactive_waiting==0:return
            if self.clock()-start>=MAX_BACKGROUND_DEFER_SECONDS:return
            request_checkpoint();_check_deadline(deadline,self.clock)
            request_send_checkpoint()
            self.sleep(0.05)
    def _reserve(self,deadline,called=None,interactive=True):
        seconds = self._interval_seconds()
        request_checkpoint();_check_deadline(deadline,self.clock)       # cancelled/expired during the settings read: reserve nothing
        request_send_checkpoint()
        with self._lock:
            now=self.clock()
            if (not interactive and self._interactive_waiting and now-called<MAX_BACKGROUND_DEFER_SECONDS):
                return None                                            # an interactive request queued meanwhile: keep yielding (original order)
            start=now if self._next is None else max(now,self._next)
            if start>=_deadline_value(deadline):
                from .pixiv_read_client import ReadDeadlineExceeded
                raise ReadDeadlineExceeded()                           # the slot cannot be used before the deadline: do not take it
            spacing = self._jitter_interval(seconds)
            gap=self._spacing                                          # the spacing the previous request assigned: the real distance it must keep from that issue
            self._spacing=spacing
            self._next=start+spacing
            return start,start+spacing,gap
    def _release(self,start,end):
        with self._lock:
            if self._next==end:self._next=start
    def __call__(self,deadline):
        called=self.clock()
        request_checkpoint();_check_deadline(deadline,self.clock)
        interactive=_LANE.get()=='interactive'
        if interactive:
            with self._lock:self._interactive_waiting+=1
        try:
            while True:
                if not interactive:self._defer_for_interactive(deadline,called)
                reserved=self._reserve(deadline,called,interactive)
                if reserved is not None:break
            start,end,seconds=reserved
            try:
                while True:
                    request_checkpoint();_check_deadline(deadline,self.clock)
                    request_send_checkpoint()
                    with self._lock:
                        now=self.clock()
                        # the reserved slot AND the real spacing since the previous actual issue (e.g. after a long pause)
                        left=max(start-now,0 if self._issued is None else self._issued+seconds-now)
                        if left<=0:
                            self._issued=now
                            return
                    self.sleep(min(left,0.1))
            except BaseException:
                self._release(start,end);raise
        finally:
            if interactive:
                with self._lock:self._interactive_waiting-=1


_DEFAULT_SAVED_IMAGE_ADMISSION = RequestAdmission(lambda: 0.6)


def _recover_on_fresh_connection(operation, deadline, *, clock=time.monotonic):
    """Re-enter the complete read once, with fresh admission and connection."""
    read_attempt_pending(deadline)
    request_checkpoint()
    _check_deadline(deadline, clock)
    request_send_checkpoint()
    fresh = _FRESH_GET.set(True)
    # The recovery is a single GET. A 429 now goes to the durable gate.
    bounded = _BOUNDED_GET_RETRY.set(False)
    try:
        return operation()
    finally:
        _BOUNDED_GET_RETRY.reset(bounded)
        _FRESH_GET.reset(fresh)


def execute_single_get(operation, *, deadline):
    from .pixiv_read_client import _PooledConnectionLost
    try:
        return operation()
    except _PooledConnectionLost as error:
        if getattr(error, '_serial_get_unsent', False):
            raise
        if not _SCOPE.get().allow_retry or getattr(error, 'gate_cleanup_errors', ()):
            raise
        return _recover_on_fresh_connection(operation, deadline)


class _ProcessRateStop:
    def __init__(self, clock):
        self.lock = RLock()
        self.clock = clock
        self.not_before = 0.
        self.fallback_not_before = 0.
        self.classifying = set()
        self.generation = 0
        self.stopped = False
        self.by_cleanup = False


class RequestRetryPolicy:
    """Read configured values once per GET; share no retry counters across calls.

    settings() returns RequestPreferences (retry_limit, rate_limit_wait_seconds).
    Transient transport failures, 408/425, 429 and 5xx use the configured
    budget. A disconnected pooled GET without response bytes can spend one
    remaining attempt on a fresh connection, with no further retries. Identity,
    auth 401/403, 404, redirects, invalid payload/destination/limits, operation
    deadlines and checkpoint cancellation escape immediately. A 404 is raised
    to the caller without a shared progress record. The last original
    typed failure escapes when the configured total HTTP tries are exhausted.
    """
    def __init__(self,settings,*,clock=time.monotonic,sleep=time.sleep,jitter=random.uniform,
                 check_gate=None, confirm_routes=None, share_rate_stop_with=None):
        if not all(callable(x) for x in (settings,clock,sleep,jitter)):raise TypeError('retry inputs must be callable')
        self.settings=settings;self.clock=clock;self.sleep=sleep;self.jitter=jitter
        # Native auth and service readers have separate settings and notices,
        # but a terminal GET 429 stops both until process restart.
        self._rate_stop = (_ProcessRateStop(clock) if share_rate_stop_with is None
                           else share_rate_stop_with._rate_stop)
        self._status_lock = self._rate_stop.lock
        self._serial = 0
        self._records = {}
        # Optional local observation of the existing owners. Never used to admit a GET.
        self._check_gate = check_gate
        self._gate_watch_context = None
        self._observation_denials = 0
        self._route_revision = 0
        self._observation_revision = 0
        self._notice_readers = WeakKeyDictionary()
        self._confirm_routes = confirm_routes
        self._recheck_running = False
        self._recheck_again = False

    @property
    def _rate_stopped(self):
        return self._rate_stop.stopped or bool(self._rate_stop.classifying)

    def rebind(self, settings, *, check_gate):
        """Install the replacement store and observer without resetting request state."""
        with self._status_lock:
            self.settings = settings
            self._check_gate = check_gate
            self._route_revision += 1
            self._observation_revision += 1

    def require_new_send_open(self):
        """Refuse a new exchange locally, without reporting an HTTP response."""
        from .pixiv_read_client import _PeerRateStopped

        home_verification.require_open()
        with self._status_lock:
            if self._rate_stopped or self._admission_wait_remaining():
                raise _PeerRateStopped()

    def _defer_rate_limit(self, delay):
        with self._status_lock:
            state = self._rate_stop
            state.not_before = max(state.not_before, state.clock() + delay)

    def _defer_fallback(self, delay):
        # This is an additional lower bound, not a server deadline that may
        # supersede the normal terminal 429 stop after exhausting attempts.
        with self._status_lock:
            state = self._rate_stop
            state.fallback_not_before = max(state.fallback_not_before, state.clock() + delay)

    def _admission_wait_remaining(self):
        with self._status_lock:
            state = self._rate_stop
            return max(self._rate_wait_remaining(), state.fallback_not_before - state.clock())

    def _rate_wait_remaining(self):
        with self._status_lock:
            state = self._rate_stop
            return max(0., state.not_before - state.clock()) if state.not_before else 0.

    def observe_borrowed_app_rate_stop(self):
        """Close process-wide new-send admission on a parsed borrowed App 429."""
        self._latch_rate_stop(by_cleanup=False)

    def require_rate_open(self):
        """Apply the process stop before an authentication recovery can send."""
        from .pixiv_read_client import HTTPStatusRejected

        with self._status_lock:
            if self._rate_stopped:
                error = HTTPStatusRejected(429)
                error.process_rate_stopped = True
                raise error

    def _replace_notice_route(self, old, new, *, completed=False):
        old_owners, new_owners = _route_owners(old), _route_owners(new)
        if old != new and (old_owners == new_owners or completed and old_owners < new_owners):
            for key, record in self._records.items():
                if record.get('notice_route') == old:
                    self._records[key] = {**record, 'notice_route': new}
                observed = record.get('observed_files')
                if observed and all(old[0][slot] == files for slot, files in observed):
                    files = frozenset((slot, new[0][slot]) for slot, _ in observed)
                    self._records[key] = {**self._records[key], 'observed_files': files}

    def forget_recovered_stops(self, gates):
        """Retire only durable STOP notices tied to these successfully opened gates."""
        files = _gate_files(gates)
        observed = frozenset((slot, file) for slot, file in enumerate(files) if file is not None)
        with self._status_lock:
            self._observation_revision += 1
            for key, record in tuple(self._records.items()):
                if record.get('stop_cause') != 'durable_gate' or record.get('status') not in (401, 403, 429):
                    continue
                route = record.get('notice_route')
                recorded = (frozenset((slot, file) for slot, file in enumerate(route[0]) if file is not None)
                            if route is not None else record.get('observed_files', frozenset()))
                if recorded and recorded <= observed:
                    del self._records[key]

    def replace_notice_gates(self, old_gates, new_gates):
        """An owner explicitly installed a new gate for the same route."""
        with self._status_lock:
            for selected in (False, True):
                self._replace_notice_route((_gate_files(old_gates), selected),
                                           (_gate_files(new_gates), selected), completed=True)
            self._route_revision += 1
            self._observation_revision += 1

    def register_notice_reader(self, reader, *, replaces=None):
        gates = getattr(reader._transport, '_notice_gates', None)
        with self._status_lock:
            if replaces is not None and (replaces._retry_policy is not self or not replaces._closed):
                raise ValueError('the replaced notice reader must belong to this policy and be closed')
            old = (self._notice_readers.get(reader) if replaces is None else
                   getattr(replaces, '_registered_notice_route', None))
            if gates is None or not any(gates):
                reader._registered_notice_route = None
                self._notice_readers.pop(reader, None)
            else:
                route = _gate_files(gates), reader._transport._checks_notice_selection
                if (old is not None and old[1] == route[1]
                        and all(other is reader or other_route != old
                                for other, other_route in tuple(self._notice_readers.items()))):
                    self._replace_notice_route(old, route)
                if replaces is not None:
                    self._notice_readers.pop(replaces, None)
                reader._registered_notice_route = route
                self._notice_readers[reader] = route
                if self._check_gate is not None and self._gate_watch_context is None:
                    self._gate_watch_context = (1, 1)
            self._route_revision += 1
            self._observation_revision += 1

    def unregister_notice_reader(self, reader):
        with self._status_lock:
            if self._notice_readers.pop(reader, None) is not None:
                self._route_revision += 1

    def _confirmation_plan(self):
        if self._rate_stopped:
            return {}
        checks = {}
        # The Native profile supplies current routes even for per-run readers
        # already closed by the time the user opens the notice.
        if self._confirm_routes is not None:
            for gates, selected, check in self._confirm_routes():
                checks.setdefault((_gate_files(gates), selected), []).append(check)
        else:
            for reader, route in tuple(self._notice_readers.items()):
                if not reader._closed and reader._retry_policy is self:
                    checks.setdefault(route, []).append(reader._confirm_gate_admission)
        plan = {}
        for key, record in self._records.items():
            if not is_pinned_notice(record) or record.get('cleanup_unrecheckable'):
                continue
            # Native exposes two admission paths for the same gates. A
            # route-less observation has no saved credential requirement.
            gate_only = self._confirm_routes is not None and record.get('notice_route') is None
            plan[key] = tuple((route, check) for route, options in checks.items()
                              if (not gate_only or not route[1]) and _confirmed_route(record, route)
                              for check in options)
        return plan

    def can_confirm_gate_notices(self):
        with self._status_lock:
            return any(self._confirmation_plan().values())

    def confirm_gate_notices(self, *, recovered_shared_get=None, busy_only=False):
        """Confirm notices locally. GET recovery can confirm only the archived intent's gate."""
        from .pixiv_read_client import PixivReadError

        with self._status_lock:
            plan = self._confirmation_plan()
            if busy_only:
                plan = {key: options for key, options in plan.items()
                        if self._records[key].get('stop_cause') == 'gate_busy'}
            if recovered_shared_get is not None:
                shared_file = _gate_file(recovered_shared_get)
                plan = {key: options for key, options in plan.items()
                        if shared_file is not None and self._records[key].get('gate_problem') == 'uncertain'
                        and options and all(route[0][1] == shared_file for route, _ in options)}
            observations = self._observation_denials
            revision = self._route_revision
            checks = dict.fromkeys(check for options in plan.values() for check in options)
            start = refusal_snapshot()
            physical_gates = {files for route, _ in checks for files in route[0] if files is not None}

        passed, failures = set(), []
        for evidence in checks:
            route, check = evidence
            with gate_refusal_route(route[0]):
                try:
                    result = check()
                except (PixivReadError, OSError) as error:
                    failures.append((route, error))
                    continue
            if result is not None and (_gate_files(result[0]), result[1]) == route:
                passed.add(evidence)

        with self._status_lock:
            for route, error in failures:
                self._remember_confirmation_failure(route, error, plan)
            if (not checks or len(passed) != len(checks)
                    or self._rate_stopped or observations != self._observation_denials
                    or revision != self._route_revision):
                return False
            current = self._confirmation_plan()
            cleared = [key for key, options in plan.items()
                       if options and all(any(candidate == route for candidate, _ in current.get(key, ()))
                                          for route, _ in options)]
            if not cleared:
                return False
            preserved = self._records.copy()
            for key in cleared:
                del self._records[key]
            # Readers of the notice map also hold this lock. The final check
            # validates the tentative deletion before any reader can see it.
            commit = refusal_snapshot()
            if any(refusal_changed(files, start, commit) for files in physical_gates):
                self._records = preserved
                return False
            return True

    def _remember_confirmation_failure(self, route, error, plan):
        from .managed_network_stop_gate import ManagedNetworkGateStorageError, ManagedNetworkStopped, RetryAfterPending

        for failure in (error, *getattr(error, 'gate_cleanup_errors', ())):
            if getattr(failure, 'cleanup_unrecheckable', False):
                for key, options in plan.items():
                    if (key in self._records and _confirmed_route(self._records[key], route)
                            and any(candidate == route for candidate, _ in options)):
                        self._records[key] = {**self._records[key], 'cleanup_unrecheckable': True}
            if getattr(failure, 'gate_cleanup_failure', False):
                self._publish_cleanup_notice(failure, 1, 1, notice_route=route)
            elif isinstance(failure, (ManagedNetworkGateStorageError, ManagedNetworkStopped, RetryAfterPending)):
                self._serial += 1
                self._publish_gate_failure(self._serial, failure, 1, 1, notice_route=route)
            elif isinstance(failure, OSError):
                self._publish_cleanup_notice(failure, 1, 1, notice_route=route)

    def _is_transient_notice(self, record):
        return (record['phase'] in ('cancelled', 'stopped')
                and not is_pinned_notice(record)
                and not is_rate_stop_notice(record))

    def progress_snapshot(self):
        with self._status_lock:
            now = self.clock()
            self._records = {
                key: record for key, record in self._records.items()
                if not self._is_transient_notice(record) or now < record['until'] + NOTICE_LIFETIME_SECONDS
            }
            records = tuple({**{field: value for field, value in record.items()
                             if field not in ('cleanup_unrecheckable', 'notice_route', 'observed_files')},
                          'notice_id': key,
                          'remaining_seconds': max(0, math.ceil(record['until'] - now))}
                         for key, record in self._records.items())
            # This process-wide reason belongs to every policy. Never retire
            # it on a successful local gate recheck, a timer or dismissal.
            if home_verification.pending():
                # A 429 hold first waits for its Retry-After; then the settings check is offered.
                records += (dict(phase='stopped', attempt=1, limit=1, status=None, wait_seconds=0,
                                 remaining_seconds=math.ceil(self._rate_wait_remaining()),
                                 notice_id='verification_pending',
                                 stop_cause='verification_pending'),)
            return records

    def has_gate_notices(self):
        with self._status_lock:
            return home_verification.pending() or any(is_pinned_notice(record) for record in self._records.values())

    def should_watch_gate(self):
        """Keep an activated watch running through the lifetime of its view."""
        with self._status_lock:
            return self._gate_watch_context is not None

    def recheck_gate_notices(self):
        with self._status_lock:
            if self._gate_watch_context is None:
                return
            if self._recheck_running:
                self._recheck_again = True
                return
            self._recheck_running = True
        try:
            # One follow-up is enough to coalesce a parallel request or
            # retry a fenced result. Further work can use the next UI poll.
            for _ in range(2):
                with self._status_lock:
                    revision = self._observation_revision
                    self._recheck_again = False
                snapshot = self._observe_gate_notices()
                with self._status_lock:
                    current = revision == self._observation_revision
                    if current:
                        if not snapshot.consistent or any(state.status is not None or state.state in ('unverified', 'uncertain', 'busy', 'changed')
                               or state.inflight or state.admission_refused for state in snapshot.states):
                            self._observation_denials += 1
                        self._records, self._serial = reconcile_gate_notices(
                            self._records, snapshot, self.clock(), self._serial,
                            watched_request=self._gate_watch_context)
                    done = current and not self._recheck_again
                if done:
                    # A busy refusal is transient. Retire it only after the
                    # original admission route passes its local, fenced check.
                    if (snapshot.consistent and snapshot.states and all(
                            state.state == 'open' and state.status is None
                            and not state.inflight and not state.admission_refused
                            and not state.cleanup_unverified for state in snapshot.states)):
                        self.confirm_gate_notices(busy_only=True)
                    return
        finally:
            with self._status_lock:
                self._recheck_running = self._recheck_again = False

    def _observe_gate_notices(self):
        from .managed_network_stop_gate import (
            ManagedNetworkGateBusy, ManagedNetworkGateStorageError, ManagedNetworkStopped,
        )
        from .managed_network_stop_shared_scope import SharedGetOutcomeUncertain

        try:
            with gate_observation():
                observed = self._check_gate()
            if isinstance(observed, GateObservationSnapshot):
                return observed
            states = ((GateNoticeState('both', 'open'),) if observed is None
                      else tuple(observed))
        except ManagedNetworkStopped as error:
            states = (GateNoticeState(getattr(error, 'authority', None) or 'both',
                                      'stopped', error.status_code, inflight=None),)
        except ManagedNetworkGateBusy:
            states = (GateNoticeState('both', 'busy'),)
        except SharedGetOutcomeUncertain:
            states = (GateNoticeState('shared', 'uncertain'),)
        except (ManagedNetworkGateStorageError, OSError) as error:
            states = (GateNoticeState(getattr(error, 'authority', None) or 'both',
                                      'unverified', inflight=None),)
        return GateObservationSnapshot(states or (GateNoticeState('both', 'unverified'),))


    def _finish_success(self, token):
        with self._status_lock:
            self._records = {key: record for key, record in self._records.items()
                             if key != token and not self._is_transient_notice(record)}

    def _publish(self,token,phase,attempt,limit,*,status=None,delay=0,stop_cause=None,
                 gate_problem=None,gate_owners=(),cleanup_unrecheckable=False,
                 notice_gates=None,checks_selection=False,notice_route=None,failure_code=None):
        with self._status_lock:
            record = dict(phase=phase, attempt=attempt, limit=limit, status=status,
                          wait_seconds=delay, until=self.clock()+delay)
            if stop_cause is not None:
                record['stop_cause'] = stop_cause
            if failure_code is not None:
                record['failure_code'] = failure_code
            if gate_problem is not None:
                record['gate_problem'] = gate_problem
            if gate_owners:
                record['gate_owners'] = gate_owners
            if cleanup_unrecheckable:
                record['cleanup_unrecheckable'] = True
            if is_pinned_notice(record):
                if notice_route is not None:
                    record['notice_route'] = notice_route
                elif notice_gates is not None:
                    record['notice_route'] = _gate_files(notice_gates), checks_selection
                if self._check_gate is not None:
                    self._gate_watch_context = (attempt, limit)
                # Let the active sweep publish its evidence before it samples again.
                if self._recheck_running:
                    self._recheck_again = True
                for key, previous in tuple(self._records.items()):
                    if (_gate_notice_key(previous) != _gate_notice_key(record)
                            or previous.get('notice_route') != record.get('notice_route')):
                        continue
                    if previous.get('cleanup_unrecheckable') != record.get('cleanup_unrecheckable'):
                        continue
                    if stop_cause in ('durable_gate', 'gate_busy'):
                        record['gate_owners'] = tuple(sorted(set(record.get('gate_owners', ()))
                                                             | set(previous.get('gate_owners', ()))))
                    if key != token:
                        del self._records[key]
                    break
            self._records[token] = record
            if phase == 'cancelled' and self._is_transient_notice(record):
                cancelled = [key for key, record in self._records.items()
                             if record['phase'] == 'cancelled' and self._is_transient_notice(record)]
                if len(cancelled) > 32:
                    del self._records[cancelled[0]]

    def _publish_cleanup_notice(self, failure, attempt, limit, *, notice_gates=None,
                                checks_selection=False, notice_route=None):
        self._serial += 1
        self._publish(self._serial, 'stopped', attempt, limit, stop_cause='gate_unverified',
                      gate_problem='storage', gate_owners=_reported_owners(failure),
                      cleanup_unrecheckable=getattr(failure, 'cleanup_unrecheckable', False),
                      notice_gates=notice_gates, checks_selection=checks_selection, notice_route=notice_route)

    def report_preflight_refusal(self, failure, gates, checks_selection):
        with self._status_lock:
            self._serial += 1
            self._publish_gate_failure(self._serial, failure, 1, 1,
                                       notice_gates=gates, checks_selection=checks_selection)
            for cleanup in getattr(failure, 'gate_cleanup_errors', ()):
                self._publish_cleanup_notice(cleanup, 1, 1, notice_gates=gates,
                                             checks_selection=checks_selection)

    def _publish_gate_failure(self, token, failure, attempt, limit, *, notice_gates=None,
                              checks_selection=False, notice_route=None):
        from .managed_network_stop_gate import (
            ManagedNetworkGateBusy, ManagedNetworkGateStorageError, ManagedNetworkStopped, RetryAfterPending,
        )
        from .managed_network_stop_shared_scope import SharedGetOutcomeUncertain

        owners, status, problem = _reported_owners(failure), None, None
        if isinstance(failure, RetryAfterPending):
            phase, status, cause = 'stopped', 429, 'retry_pending'
        elif isinstance(failure, ManagedNetworkStopped):
            phase, status, cause = 'stopped', failure.status_code, 'durable_gate'
        elif isinstance(failure, ManagedNetworkGateBusy):
            phase, cause = 'cancelled', 'gate_busy'
        elif isinstance(failure, ManagedNetworkGateStorageError):
            phase, cause = 'stopped', 'gate_unverified'
            if isinstance(failure, SharedGetOutcomeUncertain):
                problem, owners = 'uncertain', ('shared',)
            else:
                problem = 'storage'
        else:
            return False
        self._publish(token, phase, attempt, limit, status=status, stop_cause=cause,
                      gate_problem=problem, gate_owners=owners,
                      cleanup_unrecheckable=getattr(failure, 'cleanup_unrecheckable', False),
                      notice_gates=notice_gates, checks_selection=checks_selection, notice_route=notice_route)
        return True

    def report_preflight_cleanup(self, failure, *, notice_gates=None, checks_selection=False):
        """A failed lifetime check can occur before a retry record exists."""
        with self._status_lock:
            self._publish_cleanup_notice(failure, 1, 1, notice_gates=notice_gates, checks_selection=checks_selection)

    def _require_rate_open(self, generation):
        from .managed_network_stop_gate import RetryAfterPending
        from .pixiv_read_client import _PeerRateStopped
        with self._status_lock:
            if self._rate_stopped or generation != self._rate_stop.generation:
                raise _PeerRateStopped()
            remaining = self._admission_wait_remaining()
            if remaining:
                raise RetryAfterPending(remaining)

    def _latch_rate_stop(self, *, by_cleanup):
        with self._status_lock:
            if not self._rate_stop.stopped:
                self._rate_stop.by_cleanup = by_cleanup
                self._rate_stop.generation += 1
                self._rate_stop.stopped = True

    def _call_attempt(self, operation, *, attempt, limit, generation, rate_wait):
        active = _SendAttempt(self, attempt, limit, generation, rate_wait)
        token = _SEND_ATTEMPT.set(active)
        try:
            return operation()
        except BaseException as error:
            with self._status_lock:
                if active in self._rate_stop.classifying and not (
                        getattr(error, 'verification_pending', False) or self._rate_wait_remaining()):
                    self._latch_rate_stop(by_cleanup=False)
            raise
        finally:
            with self._status_lock:
                self._rate_stop.classifying.discard(active)
            _SEND_ATTEMPT.reset(token)

    def _settings(self):
        value=self.settings();count=value.retry_limit;wait=value.rate_limit_wait_seconds
        if type(count) is not int or count not in (1,3,5,10):raise ValueError('invalid retry count')
        if type(wait) not in (int,float) or wait not in (3.0,5.0,10.0,30.0):raise ValueError('invalid retry wait')
        return count,float(wait)
    def execute(self,operation,*,deadline,notice_gates=None,checks_selection=False):
        token=_BOUNDED_GET_RETRY.set(True)
        signal = [None]
        checkpoint_token = _CHECKPOINT_EXIT.set(signal)
        try:
            with gate_request_route(notice_gates):
                return self._execute(operation, deadline=deadline, notice_gates=notice_gates,
                                     checks_selection=checks_selection)
        finally:
            signal[0] = None
            _CHECKPOINT_EXIT.reset(checkpoint_token)
            _BOUNDED_GET_RETRY.reset(token)

    def _execute(self,operation,*,deadline,notice_gates,checks_selection):
        from .managed_network_stop_gate import _carry_gate_cleanup
        from .pixiv_read_client import HomeVerificationPending, HTTPStatusRejected, _PeerRateStopped
        if not callable(operation):raise TypeError('operation must be callable')
        request_checkpoint();_check_deadline(deadline,self.clock)
        count,rate_wait=self._settings() if _SCOPE.get().allow_retry else (1,0)
        with self._status_lock:
            if self._rate_stopped:
                error = HTTPStatusRejected(429)
                error.process_rate_stopped = True
                raise error
            self._records={k:v for k,v in self._records.items() if v['phase'] != 'failed'}
            self._serial+=1;token=self._serial
        try:
            return self._attempts(operation, deadline, token, count, rate_wait)
        except BaseException as error:
            with self._status_lock:
                value = self._records.get(token)
                attempt = value['attempt'] if value else 1
                if isinstance(error, _PeerRateStopped):
                    self._publish_peer_rate_stop(token, attempt, count)
                elif isinstance(error, HomeVerificationPending) or (
                        isinstance(error, HTTPStatusRejected) and getattr(error, 'verification_pending', False)):
                    self._records.pop(token, None)  # The shared reason outlives this attempt.
                elif getattr(error, '_serial_get_unsent', False):
                    self._records.pop(token, None)
                elif value and value['phase'] in ('requesting','waiting'):
                    if not self._publish_gate_failure(token, error, attempt, count,
                                                      notice_gates=notice_gates, checks_selection=checks_selection):
                        # Keep the existing transient notice lifetime, cap and
                        # success-clearing rules. A failed GET is not a cancel;
                        # an earlier wait status is not its HTTP response.
                        code = _read_exit_code(error)
                        self._publish(token, 'cancelled', attempt, count, failure_code=code,
                                      status=None if code else value['status'])
                for failure in getattr(error, 'gate_cleanup_errors', ()):
                    self._publish_cleanup_notice(failure, attempt, count,
                                                 notice_gates=notice_gates, checks_selection=checks_selection)
            if isinstance(error, _PeerRateStopped):
                stopped = HTTPStatusRejected(429)
                stopped.process_rate_stopped = True
                raise _carry_gate_cleanup(error, stopped) from None
            if isinstance(error, HTTPStatusRejected) and error.status_code == 429 and self._rate_stopped:
                error.process_rate_stopped = True
            raise

    def _stop_on_rate_limit(self, token, attempt, count):
        early = attempt < count
        with self._status_lock:
            self._latch_rate_stop(by_cleanup=early)
            self._publish(token, 'stopped', attempt, count, status=429,
                          stop_cause='cleanup_429' if early else 'own_limit')

    def _publish_peer_rate_stop(self, token, attempt, count):
        self._publish(token, 'stopped', attempt, count, status=429,
                      stop_cause='shared_cleanup_429' if self._rate_stop.by_cleanup else 'shared_limit')

    def _attempts(self, operation, deadline, token, count, rate_wait):
        from .pixiv_read_client import HTTPStatusRejected,TransportFailed,_PooledConnectionLost
        for attempt in range(count):
            request_checkpoint();_check_deadline(deadline,self.clock)
            with self._status_lock:
                if self._rate_stopped:
                    self._publish_peer_rate_stop(token, attempt+1, count)
                    raise HTTPStatusRejected(429)
                generation = self._rate_stop.generation
                self._publish(token,'requesting',attempt+1,count)
            try:
                remaining = self._admission_wait_remaining()
                if remaining:
                    from .managed_network_stop_gate import RetryAfterPending
                    raise RetryAfterPending(remaining)
                result = self._call_attempt(operation, attempt=attempt+1, limit=count, generation=generation,
                                            rate_wait=rate_wait)
                self._finish_success(token)
                return result
            except _PooledConnectionLost as error:
                if getattr(error, '_serial_get_unsent', False):
                    raise
                if attempt+1>=count or getattr(error, 'gate_cleanup_errors', ()):
                    self._publish(token,'failed',attempt+1,count)
                    raise
                with self._status_lock:
                    if self._rate_stopped:
                        self._publish_peer_rate_stop(token, attempt+2, count)
                        raise HTTPStatusRejected(429)
                    generation = self._rate_stop.generation
                    self._publish(token,'requesting',attempt+2,count)
                try:
                    result = self._call_attempt(
                        lambda: _recover_on_fresh_connection(operation, deadline, clock=self.clock),
                        attempt=attempt+2, limit=count, generation=generation, rate_wait=rate_wait,
                    )
                except HTTPStatusRejected as error:
                    if error.status_code == 429 and getattr(error, 'gate_cleanup_errors', ()):
                        self._stop_on_rate_limit(token, attempt+2, count)
                    elif error.status_code == 404 or is_single_work_denial(error):
                        with self._status_lock:self._records.pop(token,None)
                    else:
                        self._publish(token,'failed',attempt+2,count,status=error.status_code)
                    raise
                except TransportFailed:
                    self._publish(token,'failed',attempt+2,count)
                    raise
                self._finish_success(token)
                return result
            except (HTTPStatusRejected,TransportFailed) as error:
                if getattr(error, '_serial_get_unsent', False):
                    raise
                if isinstance(error,HTTPStatusRejected):
                    status=error.status_code
                    if getattr(error, 'verification_pending', False):
                        # progress_snapshot reports the shared hold until manual verification succeeds.
                        raise
                    if status not in (408,425,429) and status<500:
                        if status == 404 or is_single_work_denial(error):
                            with self._status_lock:
                                self._records.pop(token, None)
                        else:
                            self._publish(token,'failed',attempt+1,count,status=status)
                        raise
                else:
                    if not error.retryable:
                        self._publish(token,'failed',attempt+1,count)
                        raise
                    status=None
                if status == 429 and not getattr(error, 'gate_cleanup_errors', ()):
                    remaining = self._rate_wait_remaining()
                    # Only a wait beyond this operation's budget supersedes the
                    # retry limit. Exhausting ordinary short retries still stops peers.
                    if remaining and self.clock() + remaining >= _deadline_value(deadline):
                        from .managed_network_stop_gate import RetryAfterPending
                        self._publish(token, 'stopped', attempt+1, count, status=429,
                                      stop_cause='retry_after')
                        raise RetryAfterPending(remaining) from None
                if attempt+1>=count or getattr(error, 'gate_cleanup_errors', ()):
                    if status == 429:
                        self._stop_on_rate_limit(token, attempt+1, count)
                    else:
                        self._publish(token, 'stopped', attempt+1, count, status=status)
                    raise
                read_attempt_pending(deadline)
                request_checkpoint();_check_deadline(deadline,self.clock)
                if status == 429:
                    remaining = self._rate_wait_remaining()
                    delay = max(rate_wait, remaining)
                else:
                    noise=self.jitter(0,1)
                    if type(noise) not in (int,float) or not math.isfinite(noise) or not 0<=noise<=1:raise ValueError('invalid retry jitter')
                    delay=2**attempt+noise
                self._publish(token,'waiting',attempt+1,count,status=status,delay=delay)
                _wait(delay,deadline,clock=self.clock,sleep=self.sleep)
