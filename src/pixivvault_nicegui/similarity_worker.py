"""Single-thread, event-driven Egara similarity analysis over owned saved pages.

The caller owns page enumeration, read-only inputs, model and storage. This
module imports no DB, has no network or filesystem operations and does not
start a thread until explicitly asked. Page numbers are 1-based.
"""
from __future__ import annotations

import logging
import math
import os
from threading import Event, RLock, Thread, current_thread
from time import monotonic
from typing import Callable

from .egara_inference import EgaraInferenceError, EgaraInvalidImage
from .gpu_arbiter import DEFAULT_GPU_ARBITER, GpuInferenceStopped
from .local_tag_view import _gpu_stop_generation
from .local_media_adapter import MediaAmbiguous, MediaMissing, MediaUnavailable


_LOG = logging.getLogger(__name__)
_IDLE_RELEASE_RETRY_SECONDS = 1.0
_YIELD_POLL_SECONDS = 0.25

_ERROR_CODES = frozenset(('analysis_error', 'iterator_error', 'invalid_page',
                          'model_error', 'invalid_image', 'missing_input'))
# These fixed diagnostics come from the local read-only media catalog. Unlike
# a corrupt page, a closed/obsolete catalog or missing index is a shared source
# failure and must retain the existing five-error fail-stop protection.
_SYSTEMIC_MEDIA_FAILURES = frozenset((
    'catalog closed', 'library index not yet prepared', 'obsolete library index',
    'saved snapshot changed', 'obsolete image request',
))


class SimilarityWorker:
    """One instance owns exactly one worker thread for its whole lifetime.

    A scan visits the finite page_iterator() stream once and then waits on an
    Event for idle_seconds, or for wake(). True from analyze_page means newly
    indexed, False means previously indexed. Other results are failures.

    pause()/stop() immediately invalidate the in-flight is_current callback.
    In-flight computation is cooperative; it must use this callback to avoid
    publishing output after a pause, stop or a superseding resume generation.
    """

    def __init__(self, page_iterator: Callable, analyze_page: Callable, *, idle_seconds=60,
                 auto: Callable[[], bool] | None = None,
                 yield_when: Callable[[], bool] | None = None):
        if not callable(page_iterator) or not callable(analyze_page):
            raise TypeError('page iterator and analyzer must be callable')
        if (type(idle_seconds) not in (int, float) or not math.isfinite(idle_seconds)
                or idle_seconds <= 0):
            raise ValueError('positive finite idle interval required')
        self._page_iterator = page_iterator
        self._analyze_page = analyze_page
        self._idle_seconds = float(idle_seconds)
        # None は従来どおり（一定間隔で再走査）。callable が False を返すあいだは、
        # 走査が終わったら wake()/resume() まで待つ（元の「自動実行 OFF」＝勝手に動かない）。
        if auto is not None and not callable(auto):
            raise TypeError('auto must be callable')
        if yield_when is not None and not callable(yield_when):
            raise TypeError('yield_when must be callable')
        self._auto = auto
        self._yield_when = yield_when
        self._lock = RLock()
        self._signal = Event()
        self._yield_wake = Event()
        self._gpu_cancel = Event()
        self._thread: Thread | None = None
        self._started = False
        self._stop_requested = False
        self._phase = 'idle'
        self._generation = 0
        self._resume_request = None
        self._resume_scan_generation = None
        self._indexed = 0
        self._resumed = 0
        self._errors = 0
        self._examined = 0
        self._consecutive_failures = 0
        self._error_code: str | None = None
        self._last_stopped_reason: str | None = None

    def status(self) -> dict:
        """Only bounded counters and fixed status codes; no IDs or exceptions."""
        with self._lock:
            return {
                'phase': self._phase,
                'indexed': self._indexed,
                'resumed': self._resumed,
                'errors': self._errors,
                'examined': self._examined,
                'error_code': self._error_code,
                'last_stopped_reason': self._last_stopped_reason,
            }

    def start(self) -> None:
        """Start once. Repeated calls never spawn an additional worker."""
        with self._lock:
            if self._stop_requested or self._phase == 'stopped':
                raise RuntimeError('similarity worker already stopped')
            if self._started:
                return
            self._started = True
            self._thread = Thread(target=self._run, name='pixivvault-similarity', daemon=True)
            self._thread.start()

    def wake(self) -> None:
        with self._lock:
            if (not self._stop_requested and self._phase == 'failed'
                    and self._auto is not None and self._timed_rescan()):
                self._phase = 'idle'
                self._generation += 1
                self._consecutive_failures = 0
            if not self._stop_requested and self._phase not in ('stopped', 'failed'):
                self._signal.set()

    def notify_yield_changed(self) -> None:
        self._yield_wake.set()

    def pause(self) -> None:
        with self._lock:
            if not self._stop_requested and self._phase in ('running', 'idle'):
                self._phase = 'paused'
                self._generation += 1
                self._signal.set()
                self._yield_wake.set()

    def resume(self) -> None:
        with self._lock:
            if self._stop_requested:
                return
            gpu_generation = _gpu_stop_generation(DEFAULT_GPU_ARBITER)
            if self._phase == 'running':
                # release_all() can finish before this scan handles cancellation.
                self._resume_request = gpu_generation
            elif self._phase == 'idle' and gpu_generation is not None:
                self._resume_scan_generation = gpu_generation
                self._signal.set()
            elif self._phase in ('paused', 'failed') and gpu_generation is not None:
                self._phase = 'idle'
                self._resume_scan_generation = gpu_generation
                self._generation += 1
                self._consecutive_failures = 0
                self._signal.set()

    def stop(self, timeout=150) -> None:
        """Cooperative stop plus verified join; a timeout is NEVER success."""
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout < 0:
            raise ValueError('invalid worker stop timeout')
        with self._lock:
            thread = self._thread
            if thread is current_thread():
                raise RuntimeError('worker cannot join itself')
            self._stop_requested = True
            DEFAULT_GPU_ARBITER.cancel(self._gpu_cancel)
            self._generation += 1
            self._signal.set()
            self._yield_wake.set()
            if thread is None:
                self._phase = 'stopped'
                return
        thread.join(timeout=timeout)
        if thread.is_alive():
            raise TimeoutError('similarity worker shutdown not confirmed')
        with self._lock:
            self._phase = 'stopped'

    def _is_current(self, generation: int) -> bool:
        with self._lock:
            return (not self._stop_requested and self._phase == 'running'
                    and self._generation == generation)

    def _record_failure(self, code: str, generation: int, *, page_error: bool = False) -> None:
        assert code in _ERROR_CODES
        with self._lock:
            if not self._is_current(generation):
                return
            self._errors += 1
            self._error_code = code
            if page_error:
                # A corrupt/missing *individual* input must not turn a finite
                # scan into a failed worker. The next valid page is still
                # actionable; these failures do not count toward the guard
                # against repeated, unclassified/systemic errors.
                self._consecutive_failures = 0
            else:
                self._consecutive_failures += 1
            if code == 'model_error' or (not page_error and self._consecutive_failures >= 5):
                self._last_stopped_reason = code
                self._phase = 'failed'
                self._generation += 1
                self._signal.set()

    def _scan_once(self, generation: int) -> None:
        with self._lock:
            if self._stop_requested:
                return
            # A shared GPU release can set this event too. Resume needs a
            # fresh scope, while stop must wake the exact pending acquisition.
            self._gpu_cancel = Event()
            gpu_generation = self._resume_scan_generation
            self._resume_scan_generation = None
        if gpu_generation is None:
            gpu_generation = _gpu_stop_generation(DEFAULT_GPU_ARBITER)
        try:
            with DEFAULT_GPU_ARBITER.stop_scope(cancel=self._gpu_cancel):
                if gpu_generation is None or gpu_generation != _gpu_stop_generation(DEFAULT_GPU_ARBITER):
                    raise GpuInferenceStopped()
                self._scan_pages(generation)
        except GpuInferenceStopped:
            with self._lock:
                if self._is_current(generation):
                    resume = self._resume_request
                    if resume not in (None, gpu_generation) and resume == _gpu_stop_generation(DEFAULT_GPU_ARBITER):
                        self._resume_scan_generation = resume
                        self._signal.set()
                    else:
                        self.pause()

    def _should_yield(self) -> bool:
        if self._yield_when is None:
            return False
        try:
            return bool(self._yield_when())
        except Exception:
            return False

    def _try_release_idle(self, warned: bool) -> tuple[bool, bool]:
        try:
            return DEFAULT_GPU_ARBITER.release_idle(), warned
        except ExceptionGroup:
            if not warned:
                _LOG.warning('Similarity GPU idle release did not complete')
                warned = True
            return False, warned

    def _wait_while_yielding(self, generation: int) -> bool:
        release_at = None
        released = False
        warned = False
        while self._is_current(generation):
            DEFAULT_GPU_ARBITER.check_scope()
            self._yield_wake.clear()
            if not self._should_yield():
                return True
            now = monotonic()
            if release_at is None:
                release_at = now + self._idle_seconds
            if not released and now >= release_at:
                released, warned = self._try_release_idle(warned)
                if not released:
                    release_at = monotonic() + _IDLE_RELEASE_RETRY_SECONDS
            wait_seconds = (_YIELD_POLL_SECONDS if released else
                            min(_YIELD_POLL_SECONDS, max(0.0, release_at - monotonic())))
            self._yield_wake.wait(wait_seconds)
        return False

    def _scan_pages(self, generation: int) -> None:
        pages = None
        cancelled = False
        try:
            if not self._wait_while_yielding(generation):
                return
            pages = self._page_iterator()
            for entry in pages:
                if not self._wait_while_yielding(generation):
                    return
                DEFAULT_GPU_ARBITER.check_scope()
                if not self._is_current(generation):
                    return
                if (type(entry) not in (tuple, list) or len(entry) != 2
                        or type(entry[0]) is not str or not entry[0]
                        or type(entry[1]) is not int or entry[1] < 1):
                    self._record_failure('invalid_page', generation)
                    continue
                work_id, page = entry
                with self._lock:
                    if not self._is_current(generation):
                        return
                    self._examined += 1

                def current() -> bool:
                    DEFAULT_GPU_ARBITER.check_scope()
                    return self._is_current(generation)

                try:
                    result = self._analyze_page(work_id, page, is_current=current)
                    DEFAULT_GPU_ARBITER.check_scope()
                    if type(result) is not bool:
                        raise ValueError('analyzer must return boolean')
                except EgaraInvalidImage:
                    # EgaraInvalidImage subclasses EgaraInferenceError but is
                    # specific to this one image, not a broken model/backend.
                    self._record_failure('invalid_image', generation, page_error=True)
                    continue
                except (MediaMissing, MediaAmbiguous):
                    # A particular legacy image may be missing or ambiguous.
                    self._record_failure('missing_input', generation, page_error=True)
                    continue
                except MediaUnavailable as error:
                    # Image read/size/ZIP failures are page-local. A shared
                    # catalog/index failure is not: five persistent failures
                    # still park the worker instead of scanning indefinitely.
                    systemic = str(error) in _SYSTEMIC_MEDIA_FAILURES
                    self._record_failure('analysis_error' if systemic else 'missing_input',
                                         generation, page_error=not systemic)
                    continue
                except EgaraInferenceError:
                    self._record_failure('model_error', generation)
                    return
                except GpuInferenceStopped:
                    raise
                except Exception:
                    self._record_failure('analysis_error', generation)
                    continue
                with self._lock:
                    if not self._is_current(generation):
                        return
                    if result:
                        self._indexed += 1
                        self._last_stopped_reason = None
                    else:
                        self._resumed += 1
                    self._consecutive_failures = 0
                    self._error_code = None
        except GpuInferenceStopped:
            cancelled = True
            raise
        except EgaraInferenceError:
            self._record_failure('model_error', generation)
        except Exception:
            self._record_failure('iterator_error', generation)
        finally:
            # A generator page iterator can pin a read-only source for the
            # entire scan. Close it on pause/stop/failure as well as EOF.
            close = getattr(pages, 'close', None)
            if callable(close):
                try:
                    close()
                except Exception:
                    if not cancelled:
                        self._record_failure('iterator_error', generation)

    def _timed_rescan(self) -> bool:
        if self._auto is None:
            return True
        try:
            return bool(self._auto())
        except Exception:
            return False

    def _wait_while_idle(self, timeout=None) -> None:
        # No worker lock, GPU lease, or pinned iterator is held here. If
        # another engine is using the GPU, retry release without rescanning.
        deadline = None if timeout is None else monotonic() + timeout
        warned = False
        while not self._signal.is_set():
            released, warned = self._try_release_idle(warned)
            remaining = None if deadline is None else max(0, deadline - monotonic())
            if released or remaining == 0:
                self._signal.wait(remaining)
                return
            self._signal.wait(_IDLE_RELEASE_RETRY_SECONDS if remaining is None else
                              min(_IDLE_RELEASE_RETRY_SECONDS, remaining))

    def _run(self) -> None:
        if os.name == 'nt':
            try:
                import ctypes
                kernel = ctypes.WinDLL('kernel32', use_last_error=True)
                kernel.GetCurrentThread.restype = ctypes.c_void_p
                kernel.SetThreadPriority.argtypes = (ctypes.c_void_p, ctypes.c_int)
                kernel.SetThreadPriority(kernel.GetCurrentThread(), -1)
            except (OSError, AttributeError):
                pass
        try:
            while True:
                with self._lock:
                    if self._stop_requested:
                        return
                    if self._phase in ('paused', 'failed'):
                        self._signal.clear()
                        can_scan = False
                    else:
                        self._phase = 'running'
                        generation = self._generation
                        self._signal.clear()
                        can_scan = True
                if not can_scan:
                    self._wait_while_idle()
                    continue

                self._scan_once(generation)
                with self._lock:
                    if self._stop_requested:
                        return
                    if self._phase == 'running':
                        self._phase = 'idle'
                    # An explicit wake during enumeration must not be lost;
                    # the Event is only cleared at the beginning of a scan.
                    signaled = self._signal.is_set()
                if signaled:
                    continue
                self._wait_while_idle(self._idle_seconds if self._timed_rescan() else None)
        finally:
            with self._lock:
                self._phase = 'stopped'
