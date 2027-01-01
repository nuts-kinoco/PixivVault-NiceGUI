"""In-process scheduling and cooperative release for CUDA inference."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from collections.abc import Callable
from dataclasses import dataclass
import json
import logging
import os
import re
from math import isfinite
from pathlib import Path
import subprocess
import sys
from time import time
from threading import Condition, Event, Thread, current_thread, get_ident
from weakref import WeakSet


class GpuInferenceStopped(Exception):
    """The GPU job was cancelled at a cooperative boundary."""


def check_gpu_stop(stop):
    if stop is not None and stop.is_set():
        raise GpuInferenceStopped('GPU inference stopped')


_LEASE_CALL_TIMEOUT = 8
_LEASE_RETRY_SECONDS = 2
_LEASE_RENEW_MARGIN = 120
_LEASE_MAINTENANCE_INTERVAL = 1
_LEASE_FILE = 'gpu-lease.json'
_LOG = logging.getLogger(__name__)


def _absolute_local(path):
    return path.is_absolute() and (os.name != 'nt' or len(path.drive) == 2 and path.drive.endswith(':'))


def load_profile_gpu_lease(profile_root):
    """Opt in only with two present, absolute, local paths. Default is off."""
    from .managed_downloads import _json_unique, _read_bounded, _safe_path
    from .test_owner_runtime import require_inside
    try:
        path = Path(profile_root) / _LEASE_FILE
        if not _absolute_local(path):
            return None
        require_inside(path)
        _safe_path(path, file=True)
        data = json.loads(_read_bounded(path, 4096), object_pairs_hook=_json_unique)
        if type(data) is not dict or set(data) != {'python', 'script'}:
            return None
        if any(type(value) is not str for value in data.values()):
            return None
        python, script = (Path(data[key]) for key in ('python', 'script'))
        if (not _absolute_local(python) or not _absolute_local(script) or script.suffix.lower() != '.py'
                or not re.fullmatch(r'python(?:w|[0-9.]+)?(?:\.exe)?', python.name.lower())):
            return None
        for target in (python, script):
            _safe_path(target, file=True)
            if not target.is_file():
                return None
        if getattr(sys, 'frozen', False) and python.samefile(sys.executable):
            return None
        return SharedGpuLease(python, script)
    except (OSError, ValueError, TypeError, RuntimeError):
        return None


def cuda_memory_pressure(error):
    message = str(error).lower()
    return isinstance(error, MemoryError) or any(marker in message for marker in (
        'out of memory', 'cuda_error_out_of_memory', 'cudaerrormemoryallocation',
        'cudnn_status_alloc_failed',
        'cublas_status_alloc_failed', 'failed to allocate memory for requested buffer of size',
        'failed to find a free memory block despite calling extend',
    )) or ('available memory of ' in message and ' is smaller than requested bytes of ' in message)


class SharedGpuLeaseError(RuntimeError):
    """The shared lease helper failed or returned an invalid response."""


class _SharedGpuLeaseCallTimedOut(SharedGpuLeaseError):
    """The bounded helper invocation timed out before a usable reply."""


class SharedGpuLeaseReleaseError(SharedGpuLeaseError):
    """A granted lease's final release could not be confirmed."""


class SharedGpuLease:
    """Use the v2 helper off the UI thread. Never log the helper's output."""

    def __init__(self, python, script):
        self._python = str(python)
        self._script = script

    @contextmanager
    def _owner_pid(self):
        # The v2 helper can publish a grant before stdout delivers its token.
        # Use a lease-lifetime PID so a lost receipt cannot leave a live lease
        # owned by the long-running app. Parent death also closes stdin.
        try:
            process = subprocess.Popen(
                [self._python, '-B', '-c', 'import sys; sys.stdin.buffer.read()'],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
        except OSError:
            raise SharedGpuLeaseError('shared GPU lease owner unavailable') from None
        try:
            yield process.pid
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)

    def _call(self, *arguments, timeout, owner_pid):
        try:
            return subprocess.run(
                [self._python, '-B', '-X', 'utf8', str(self._script), *arguments,
                 '--owner', 'PV', '--pid', str(owner_pid)],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                encoding='utf-8', errors='replace', timeout=timeout,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
        except subprocess.TimeoutExpired:
            raise _SharedGpuLeaseCallTimedOut('shared GPU lease helper timed out') from None
        except (OSError, subprocess.SubprocessError):
            raise SharedGpuLeaseError('shared GPU lease helper unavailable') from None

    @contextmanager
    def acquire(self, cancel):
        check_gpu_stop(cancel)
        with self._owner_pid() as owner_pid:
            while True:
                check_gpu_stop(cancel)
                result = self._call('acquire', '--vram-gib', '6', '--minutes', '30',
                                    '--wait', '0', timeout=_LEASE_CALL_TIMEOUT, owner_pid=owner_pid)
                # argparse also exits 2. Retry only the helper's real busy reply.
                if result.returncode == 2 and result.stdout.startswith('busy '):
                    cancel.wait(_LEASE_RETRY_SECONDS)
                    continue
                with self._granted(result, owner_pid, cancel) as grant:
                    yield grant
                return

    @staticmethod
    def _record(result, prefix):
        if result.returncode != 0 or not result.stdout.startswith(prefix):
            raise SharedGpuLeaseError('shared GPU lease helper failed')
        try:
            record = json.loads(result.stdout[len(prefix):])
            token, expires = record['token'], record['expires']
            if (type(token) is not str or not 0 < len(token) <= 128 or
                    not re.fullmatch(r'[a-zA-Z0-9_-]+', token) or
                    type(expires) not in (int, float) or not isfinite(expires) or expires <= time()):
                raise ValueError()
            return token, expires
        except (ValueError, KeyError, TypeError):
            raise SharedGpuLeaseError('invalid shared GPU lease response') from None

    @contextmanager
    def _granted(self, result, owner_pid, cancel):
        token, expires = self._record(result, 'acquired ')

        def renew():
            response = self._call('renew', '--token', token, '--minutes', '30',
                                  timeout=_LEASE_CALL_TIMEOUT, owner_pid=owner_pid)
            renewed_token, new_expiry = self._record(response, 'renewed ')
            if renewed_token != token:
                raise SharedGpuLeaseError('shared GPU lease renewal changed owner')
            return new_expiry

        try:
            check_gpu_stop(cancel)
            yield _SharedGrant(expires, renew)
        finally:
            try:
                released = self._call('release', '--token', token, timeout=_LEASE_CALL_TIMEOUT,
                                      owner_pid=owner_pid)
            except SharedGpuLeaseError:
                raise SharedGpuLeaseReleaseError('shared GPU lease release unconfirmed') from None
            if not ((released.returncode == 0 and released.stdout.strip() == 'released') or
                    (released.returncode == 1 and released.stdout.startswith(('token mismatch', 'not holder')))):
                raise SharedGpuLeaseReleaseError('shared GPU lease release unconfirmed')


@dataclass
class _SharedGrant:
    expires: float
    renew: Callable[[], float]


@dataclass
class _HeldLease:
    scope: object
    grant: _SharedGrant
    halt: Event
    worker: Thread | None = None
    failed: bool = False


def cuda_available(ort):
    """Probe an optional CUDA build before requesting an inference lease."""
    get_device = getattr(ort, 'get_device', None)
    if get_device is not None and get_device() == 'CPU':
        return False
    if hasattr(ort, 'preload_dlls'):
        ort.preload_dlls(directory='')
    return 'CUDAExecutionProvider' in ort.get_available_providers()


@dataclass
class _Operation:
    generation: int | None
    acquired: bool = False
    cancel: Event | None = None
    checkpoint: Callable[[], None] | None = None


@dataclass(eq=False)
class _Waiter:
    priority: int
    arrival: int
    stop: Event


class GpuInferenceArbiter:
    """One lease at a time, normally by priority and FIFO on ties.

    After eight other grants, the oldest waiter goes next.
    Hold a lease around CUDA session creation and execution. The yielded event
    is set by release_all(); check it before starting another indivisible step.
    A native call already in progress drains before its session can be released.
    """

    def __init__(self, *, shared_lease=None):
        self._condition = Condition()
        self._waiting = []
        self._active = None
        self._active_thread = None
        self._releasing = False
        self._stopping = False
        self._generation = 0
        self._grants = 0
        self._retaining = 0
        self._operation = ContextVar('gpu_inference_operation', default=None)
        self._sessions = WeakSet()
        self._stop_listeners = set()
        self._lease_helper = shared_lease
        self._held_lease = None
        self._shared_waiting = False

    def configure_shared_lease(self, helper):
        with self._condition:
            if self._active or self._waiting or self._sessions or self._held_lease or self._releasing:
                raise RuntimeError('GPU lease configuration requires an unused arbiter')
            self._lease_helper = helper

    @property
    def waiting_for_shared_lease(self):
        with self._condition:
            return self._shared_waiting

    def _ensure_shared_lease(self, stop):
        # Only the active local ticket enters the external helper. Never run
        # subprocesses while holding the arbiter condition or the UI thread.
        with self._condition:
            helper, held = self._lease_helper, self._held_lease
            if held is not None and (held.failed or time() >= held.grant.expires):
                raise SharedGpuLeaseError('shared GPU lease unavailable')
            if helper is None or held is not None:
                return
            self._shared_waiting = True
        try:
            scope = helper.acquire(stop)
            grant = scope.__enter__()
        finally:
            with self._condition:
                self._shared_waiting = False
        try:
            check_gpu_stop(stop)
            held = _HeldLease(scope, grant, Event())
            held.worker = Thread(target=self._maintain_shared_lease, args=(held,),
                                 name='pv-gpu-lease-renewal', daemon=True)
            with self._condition:
                self._held_lease = held
                try:
                    held.worker.start()
                except BaseException:
                    self._held_lease = None
                    raise
        except BaseException:
            scope.__exit__(*sys.exc_info())
            raise

    def _maintain_shared_lease(self, held):
        while not held.halt.wait(_LEASE_MAINTENANCE_INTERVAL):
            with self._condition:
                if self._held_lease is not held:
                    return
                if self._releasing:
                    continue
                empty = not (self._sessions or self._active or self._waiting or self._retaining)
            if empty:
                try:
                    if self._release(stop=False, expected_lease=held, only_if_empty=True):
                        return
                except ExceptionGroup:
                    _LOG.warning('Shared GPU lease release did not complete')
                    return
            if time() + _LEASE_RENEW_MARGIN < held.grant.expires:
                continue
            try:
                held.grant.expires = held.grant.renew()
            except Exception:
                with self._condition:
                    if self._held_lease is not held or held.halt.is_set():
                        return
                    held.failed = True
                    if self._active is not None:
                        self._active[1].set()
                    self._condition.notify_all()
                # Native CUDA already in a call drains before being unloaded.
                # The renewal thread must exit before the release can join it.
                Thread(target=self._retire_failed_lease, args=(held,),
                       name='pv-gpu-lease-retirement', daemon=True).start()
                return

    def _retire_failed_lease(self, held):
        try:
            self._release(stop=True, expected_lease=held)
        except ExceptionGroup:
            _LOG.warning('Shared GPU lease renewal cleanup did not complete')

    def _return_shared_lease(self):
        with self._condition:
            held = self._held_lease
            if self._sessions or held is None:
                return
            self._held_lease = None
        held.halt.set()
        if held.worker is not current_thread():
            held.worker.join()
        held.scope.__exit__(None, None, None)

    @contextmanager
    def stop_scope(self, *, cancel=None, checkpoint=None):
        """Keep separate leases in one request within the same stop generation."""
        if self._operation.get() is not None:
            yield
            return
        with self._condition:
            operation = _Operation(None if self._stopping else self._generation, cancel=cancel, checkpoint=checkpoint)
        token = self._operation.set(operation)
        try:
            yield
            self.check_scope()
        finally:
            self._operation.reset(token)

    def check_scope(self):
        with self._condition:
            operation = self._operation.get()
            if operation is not None:
                check_gpu_stop(operation.cancel)
            if operation is not None and operation.acquired and operation.generation != self._generation:
                raise GpuInferenceStopped('GPU inference stopped')
        if operation is not None and operation.checkpoint is not None:
            operation.checkpoint()

    @contextmanager
    def keep_sessions(self):
        """Prevent idle eviction while a CUDA session is being verified."""
        with self._condition:
            self._retaining += 1
        try:
            yield
        finally:
            with self._condition:
                self._retaining -= 1

    @contextmanager
    def acquire(self, owner, *, priority: int = 0):
        if type(priority) is not int:
            raise ValueError('GPU job priority must be an integer')
        with self._condition:
            if self._active_thread == get_ident():
                raise RuntimeError('GPU leases cannot be nested')
            operation = self._operation.get()
            stop = operation.cancel if operation is not None and operation.cancel is not None else Event()
            check_gpu_stop(stop)
            if self._stopping or (operation is not None and operation.generation != self._generation):
                raise GpuInferenceStopped('GPU inference stopped')
            waiter = _Waiter(priority, self._grants, stop)
            self._waiting.append(waiter)
            self._condition.notify_all()
        # A shared lease can approach its deadline while a local engine
        # holds this arbiter. Evaluate the checkpoint outside this lock.
        check_interval = 1 if operation is not None and operation.checkpoint is not None else None
        try:
            while True:
                self.check_scope()
                with self._condition:
                    check_gpu_stop(stop)
                    if self._active is None and not self._releasing and self._next_waiter() is waiter:
                        self._active = (owner, stop)
                        self._active_thread = get_ident()
                        self._grants += 1
                        break
                    self._condition.wait(check_interval)
        finally:
            with self._condition:
                self._waiting.remove(waiter)
                self._condition.notify_all()
        completed = False
        try:
            self.check_scope()
            self._ensure_shared_lease(stop)
            self.check_scope()
            yield stop
            completed = True
        finally:
            with self._condition:
                self._active = None
                self._active_thread = None
                self._condition.notify_all()
                check_gpu_stop(stop)
                if completed and operation is not None:
                    operation.acquired = True

    def _next_waiter(self):
        oldest = self._waiting[0]
        if self._grants - oldest.arrival >= 8:
            return oldest
        return max(self._waiting, key=lambda waiter: waiter.priority)

    def retain_session(self, owner):
        """Remember a loaded CUDA session without keeping its owner alive."""
        with self._condition:
            if (self._active is None or self._active[0] is not owner or
                    self._active_thread != get_ident()):
                raise RuntimeError('CUDA session requires a GPU lease')
            self._sessions.add(owner)

    def forget_session(self, owner):
        with self._condition:
            self._sessions.discard(owner)

    def cancel(self, stop):
        """Cancel a single owner's scope and wake it if waiting for a lease."""
        with self._condition:
            stop.set()
            self._condition.notify_all()

    def subscribe_stop(self, callback, *, generation):
        """Run a synchronous fence callback on shared stop, outside the lease lock."""
        with self._condition:
            if self._stopping or generation != self._generation:
                raise GpuInferenceStopped('GPU inference stopped')
            self._stop_listeners.add(callback)

        def unsubscribe():
            with self._condition:
                self._stop_listeners.discard(callback)

        return unsubscribe

    def return_unused_shared_lease(self):
        """Return an unused external token without evicting another engine's model."""
        with self._condition:
            held = self._held_lease
            if held is None:
                return True
        try:
            return self._release(stop=False, expected_lease=held, only_if_empty=True)
        except ExceptionGroup:
            raise SharedGpuLeaseReleaseError('shared GPU lease release unconfirmed') from None

    def release_idle(self):
        """Release retained sessions if neither a job nor a waiter needs them."""
        return self._release(stop=False)

    def release_all(self):
        """Cancel waiters, drain the executing job and release retained sessions.

        Call from the control thread, outside any GPU lease. New acquisitions
        may resume after this call returns.
        """
        self._release(stop=True)

    def _release(self, *, stop, expected_lease=None, only_if_empty=False):
        with self._condition:
            if not stop and (self._active or self._waiting or self._releasing or self._retaining
                             or only_if_empty and self._sessions):
                return False
            if stop and self._active_thread == get_ident():
                raise RuntimeError('cannot stop GPU inference from its lease')
            self._condition.wait_for(lambda: not self._releasing)
            if expected_lease is not None and self._held_lease is not expected_lease:
                return False
            self._releasing = True
            self._stopping = stop
            listeners = tuple(self._stop_listeners) if stop else ()
            if stop:
                self._generation += 1
                if self._active is not None:
                    self._active[1].set()
                for waiter in self._waiting:
                    waiter.stop.set()
                self._condition.notify_all()
        try:
            failures = []
            for fence in listeners:
                try:
                    fence()
                except Exception as error:
                    failures.append(error)
            with self._condition:
                if stop:
                    self._condition.wait_for(lambda: self._active is None and not self._waiting)
                sessions = tuple(self._sessions)
            for owner in sessions:
                try:
                    owner.release_session()
                except Exception as error:
                    failures.append(error)
                else:
                    self.forget_session(owner)
            try:
                self._return_shared_lease()
            except SharedGpuLeaseError as error:
                failures.append(error)
            if failures:
                raise ExceptionGroup('GPU session release failed', failures)
        finally:
            with self._condition:
                self._stopping = self._releasing = False
                self._condition.notify_all()
        return True


DEFAULT_GPU_ARBITER = GpuInferenceArbiter()
