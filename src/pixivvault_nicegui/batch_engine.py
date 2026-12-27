"""Batch run engine: the original's "実行 1 回" over the existing managed pipeline.

For every selected author, one after another: list the whole inventory, compare
update dates (new / updated / restored / missing), save through the existing
durable jobs, observe deletions, record the author in the run ledger, then wait
4-6 seconds before the next author. Differences from the original that are on
purpose: the wait wakes up at once on stop/pause, a closed network gate pauses
the run (never "fails" it), and work is handed to JobService a few at a time.

The engine never talks to the network itself. Everything it touches is behind a
`port` (see `ServicesPort`): the gate, the full author listing, the enqueue and
the job states. Tests supply a fake port; the app supplies `ServicesPort`.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from threading import Condition, RLock, Thread
from types import MappingProxyType
from typing import Mapping
import random
import time
from uuid import uuid4

from .account_scope import AccountMismatch, AccountScope, OwnedListing, require_same_account
from .author_download import Difference
from .retained_save import RetainedAlreadySaved, retained_save
from .batch_runs import COUNTERS, BatchRunError, RunHandle
from .acquisition_stop import is_gate_lock_contention, stop_code
from .request_policy import SAVE_GATE_WAIT_SECONDS, check_read_gate, request_scope, wait_on_request_pause

BETWEEN_AUTHORS = (4.0, 6.0)          # original core.py:2269 random.uniform(4.0, 6.0)
MAX_IN_FLIGHT = 16                    # unfinished jobs the engine itself keeps queued
RETIRE_EVERY = 500                    # finished jobs after which the capped ledgers are freed
RETIRE_WAIT_SECONDS = 60.0            # how long to hold back new work for that, at most
SETTLE_EVERY = 16                     # finished jobs between proof-binding passes (job window is 50)
_ADMISSION_PAUSES = {'verification_pending': 'verification_pending', 'retry_pending': 'retry_pending',
                     'admission_blocked': 'network_stopped',
                     'admission_unavailable': 'network_gate_unavailable'}
POLL_SECONDS = 0.25
_TERMINAL_JOBS = ('done', 'error', 'stopped')
_ACCOUNT_UNSET = object()


class RunStopped(Exception):
    """Internal unwind: the user (or app shutdown) asked the run to stop."""


class GateClosed(Exception):
    """Internal unwind: the network stop gate is closed; the run pauses, never fails."""

    def __init__(self, code='network_stopped'):
        super().__init__(code)
        self.code = code


class RunFailed(Exception):
    """Internal unwind: a run-level fault (not one author's) ends the whole run."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class RunNeedsConfirmation(Exception):
    """Stop a resumable run until its identity can be confirmed."""


def capacity_code(error):
    """Name a hard storage-capacity refusal; None for any other error."""
    text = str(error)
    if getattr(error, 'reason_code', None) == 'storage_capacity':
        return 'storage_capacity'  # saved-works ceiling or a novel ledger that is full
    if 'job operation history is full' in text:
        return 'job_operation_history_full'
    if type(error).__name__ == 'ManagedRequestError' and 'directory rejected' in text:
        return 'intent_store_full'
    return None


def _queue_full(error):
    """Nothing was accepted because the queue is at capacity: wait, do not fail the work."""
    if type(error).__name__ == 'DownloadQueueCapacityReached':
        return True
    text = str(error)
    return 'queue capacity reached' in text or text == 'job queue is full'


def _propagate_stop(error):
    if isinstance(error, GateClosed):
        raise
    code = stop_code(error)
    if code:
        raise GateClosed(code) from None


@dataclass(frozen=True, slots=True)
class JobRef:
    kind: str
    job_id: str
    operation_id: str


@dataclass(frozen=True, slots=True)
class RunResult:
    handle: RunHandle
    state: str
    error_code: str
    totals: Mapping[str, int]


@dataclass(frozen=True, slots=True)
class BookmarkRunInput:
    scope: AccountScope | None
    records: tuple
    scoped: bool = False


class ServicesPort:
    """Adapter over ApplicationServices (or anything shaped like it)."""

    def __init__(self, services):
        self.s = services

    @property
    def closing(self):
        return bool(getattr(self.s, 'closing', False))

    def require_allowed(self):
        from .home_verification import require_open
        require_open()
        integration = getattr(self.s, 'managed_network_stop', None)
        if integration is not None:
            integration.require_allowed()
        if getattr(self.s, 'process_rate_stopped', False):
            raise GateClosed('process_rate_stopped')

    def author_target(self, author_id):
        media = getattr(self.s, 'author_media', None)
        return None if media is None else media.author_target(author_id).target_type

    def verified_author_account(self) -> str:
        reader = self.s.live_client
        if reader is None:
            raise AccountMismatch()
        return AccountScope(reader.verify_identity(), reader).verify_current(self.s)

    def verify_run_account(self, account_id: str) -> None:
        AccountScope(account_id, self.s.live_client).verify_current(self.s)

    def list_author(self, author_id, target_type, *, expected_account: str) -> OwnedListing:
        AccountScope(expected_account)
        return self.s.author_media_preview_owned(author_id, target_type, expected_account=expected_account)

    def verify_author_scope(self, scope: AccountScope) -> None:
        scope.verify_current(self.s)

    def enqueue(self, candidate, operation_id):
        record = getattr(candidate, 'record', None)
        if record is not None:
            storage = getattr(self.s.managed_downloads, 'author_storage', None)
            scope = candidate.scope
            if scope is not None:
                self.verify_author_scope(scope)
            from .bookmark_run import media_format
            fmt = media_format(self.s, candidate.kind) if candidate.kind != 'illustration' else None
            from .retained_save import has_accepted_operation
            accepted = has_accepted_operation(getattr(self.s, 'jobs', None), operation_id)
            if not accepted and retained_save(self.s, candidate.kind, candidate.work_id, candidate.author_id,
                    page_count=getattr(candidate, 'page_count', None),
                    illustration_type=getattr(candidate, 'work_type', None), output_format=fmt) is not None:
                raise RetainedAlreadySaved()
            if storage or candidate.kind != 'illustration':
                if scope is None:
                    scope = AccountScope(self.s.save_exports.account, self.s.live_client)
                    self.verify_author_scope(scope)
                if storage:
                    require_same_account(scope.account_id, self.s.save_exports.account)
                    storage.remember_bookmark(operation_id, candidate.author_id, candidate.kind, candidate.work_id)
                if candidate.kind != 'illustration':
                    with request_scope(checkpoint=self.s._save_read_checkpoint, wait_for_save_gate=True):
                        if candidate.kind == 'novel':
                            from .novel_save_presentation import NovelSavePresentation
                            presentation = NovelSavePresentation(self.s)
                            presentation.select(candidate.work_id, candidate.author_id)
                            selection = presentation.preview(candidate.work_id, fmt)
                            self.verify_author_scope(scope)
                            if not accepted and getattr(selection, 'saved', None) is not None:
                                raise RetainedAlreadySaved()
                            job = self.s.enqueue_novel_export(selection.intent, operation_id)
                        else:
                            selection = self.s.ugoira.preview(candidate.work_id, candidate.author_id, fmt)
                            self.verify_author_scope(scope)
                            if not accepted and getattr(selection, 'saved', None) is not None:
                                raise RetainedAlreadySaved()
                            job = self.s.enqueue_ugoira_selection(selection, operation_id)
                    return job.job_id, True
            if candidate.scope is not None:
                # A scoped listing is not a full cache refresh. Bind only the
                # selected work for the duration of admission.
                owner = uuid4().hex
                self.s.remember_managed_work_id(owner, record)
                try:
                    job, created = self.s.enqueue_managed_download(record, operation_id, owner=owner, return_created=True)
                finally:
                    self.s.release_managed_owner(owner)
            else:
                job, created = self.s.enqueue_managed_download(record, operation_id, return_created=True)
            return job.job_id, bool(created)
        job, created, _ = self.s.enqueue_author_media(candidate, operation_id, origin='follow')
        return job.job_id, bool(created)

    def list_bookmarks(self, visibility, records):
        """Classify one visibility of this execution’s frozen bookmark input."""
        from .bookmark_run import classify
        owner = self.s.managed_downloads
        if (getattr(owner, 'author_storage', None) or
                getattr(self.s, 'author_media', None)):
            from .bookmark_run import classify_native
            return classify_native((r for r in records if r.visibility == visibility), self.s)

        def saved(work_id):
            try:
                return owner.verified_saved_receipt(work_id, verify_pages=False) is not None
            except Exception:
                return False
        return classify((r for r in records if r.visibility == visibility), is_saved=saved)

    def project_local_bookmark(self, candidate, scope, check):
        from .bookmark_local import project
        storage = getattr(self.s.managed_downloads, 'author_storage', None)
        if storage is None:
            raise ValueError('bookmark storage unavailable')
        scope = scope or AccountScope(self.s.save_exports.account, self.s.live_client)

        def checkpoint():
            check()
            self.verify_author_scope(scope)
            require_same_account(scope.account_id, self.s.save_exports.account)

        checkpoint()
        project(storage, account=scope.account_id, aid=candidate.author_id, wid=candidate.work_id,
                count=candidate.page_count, layout=candidate.local_projection, check=checkpoint)

    def _owner(self, kind):
        media = getattr(self.s, 'author_media', None)
        return media.owner_jobs(kind) if media is not None else self.s.jobs

    def job_states(self, refs):
        """{job_id: (state, error_code)}; an unknown id is reported as ('lost', '')."""
        result = {}
        owners = {}
        for ref in refs:
            owner = owners.setdefault(ref.kind, self._owner(ref.kind))
            job = next((j for j in owner.snapshot() if j.job_id == ref.job_id), None)
            if job is None and hasattr(owner, 'retained_job'):
                job = owner.retained_job(ref.job_id)
            result[ref.job_id] = ('lost', '') if job is None else (job.state, job.error_code)
        return result

    def stop_jobs(self, refs):
        for ref in refs:
            try:
                self._owner(ref.kind).control(ref.job_id, 'stop')
            except Exception:
                pass

    def pause_jobs(self, refs):
        """Hold the run's queued / running jobs while the run is paused by the user."""
        for ref in refs:
            try:
                self._owner(ref.kind).control(ref.job_id, 'pause')
            except Exception:
                pass

    def resume_jobs(self, refs):
        """Release only jobs this run paused. A job the network gate paused stays for recovery."""
        for ref in refs:
            try:
                owner = self._owner(ref.kind)
                job = next((j for j in owner.snapshot() if j.job_id == ref.job_id), None)
                if job is not None and job.state == 'paused' and job.error_code not in _ADMISSION_PAUSES:
                    owner.control(ref.job_id, 'resume')
            except Exception:
                pass

    def observe_deletion(self, author_id, remote, scan_id):
        """(pending, confirmed) from one recorded complete crawl; None without a legacy bridge."""
        bridge = getattr(self.s, 'legacy_author_bridge', None)
        if bridge is None:
            return None
        bridge.assert_source_unchanged()
        scan = bridge.observe_author(author_id, remote, scan_id=scan_id)
        return scan.remote_missing_pending, scan.remote_missing_confirmed

    def saved_headroom(self):
        """How many more works the managed store can hold, None if unknown.

        The smaller of the entry-count ceiling and what still fits in the index file. The
        engine refuses before queueing instead of discovering the wall one work at a time.
        """
        generations = getattr(getattr(self.s, 'managed_downloads', None), '_generations', None)
        if generations is None:
            return None
        try:
            return generations.capacity()['headroom']
        except Exception as error:
            return 0 if 'limit exceeded' in str(error) else None

    def settle(self, author_id, *, scope):
        """Bind finished jobs to their proofs before the bounded job window forgets them."""
        media = getattr(self.s, 'author_media', None)
        if media is not None:
            media.reconcile(author_id=author_id, scope=scope)

    def retire(self, refs):
        """Free the capped ledgers: int = retired, None = not safe yet, 'unsupported' = never."""
        hook = getattr(self.s, 'retire_settled_author_jobs', None)
        return 'unsupported' if hook is None else hook(tuple(refs))


class BatchRunEngine:
    def __init__(self, port, ledger, *, following=None, account_id=None, on_progress=None,
                 between_authors=BETWEEN_AUTHORS, uniform=random.uniform, wait=None,
                 max_in_flight=MAX_IN_FLIGHT, poll_seconds=POLL_SECONDS, monotonic=time.monotonic,
                 retire_every=RETIRE_EVERY, retire_wait_seconds=RETIRE_WAIT_SECONDS):
        if type(max_in_flight) is not int or not 1 <= max_in_flight <= 40:
            raise ValueError('invalid in-flight limit')
        self.port, self.ledger = port, ledger
        self.following, self._default_account = following, account_id
        self.on_progress = on_progress
        self.between_authors, self._uniform = between_authors, uniform
        self._external_wait = wait
        self.max_in_flight, self.poll_seconds = max_in_flight, poll_seconds
        self.retire_every, self.retire_wait_seconds = retire_every, retire_wait_seconds
        self._settled = []
        self._retire_disabled = False
        self._next_drain_at = retire_every
        self._monotonic = monotonic
        self._cond = Condition(RLock())
        self._pause_generation = 0
        self._profile_transition = False
        self._profile_admission_sealed = False
        self._profile_shutdown = False
        self._download_state = None
        self._stop = False
        self._paused = False
        self._current = None
        self._thread = None
        self._handle = None
        self.state = 'idle'
        self.pause_reason = ''
        self._totals = {name: 0 for name in COUNTERS}

    # -- control -----------------------------------------------------------
    @property
    def active(self):
        return self.state in ('running', 'paused', 'stopping')

    @contextmanager
    def reserve_idle_for_profile(self, *, allow_active=False):
        """Reserve batch admission while native settings switch, including empty-queue waits."""
        with self._cond:
            reserved = (allow_active or not self.active) and not self._profile_transition
            if reserved:
                self._profile_transition = True
        try:
            yield reserved
        finally:
            if reserved:
                with self._cond:
                    self._profile_transition = False

    @property
    def run_id(self):
        return self._handle.run_id if self._handle is not None else None

    def seal_profile_admission(self):
        # Called while a profile reservation already excludes another _begin.
        self._profile_admission_sealed = True

    def active_run(self, account_id):
        with self._cond:
            if self.active and self._handle.account_id == account_id:
                return self._handle
            return None

    def status(self, handle: RunHandle):
        """Live status of the specified execution, or None after it finishes."""
        with self._cond:
            if self.active and handle == self._handle:
                return self.state, self.pause_reason
            return None

    def _verify_owner(self, handle):
        if type(handle) is not RunHandle:
            raise AccountMismatch()
        self.port.verify_run_account(handle.account_id)

    def _require_active_handle(self, handle):
        self._verify_owner(handle)
        if handle != self._handle:
            raise AccountMismatch()

    def pause(self, handle: RunHandle, reason='user'):
        with self._cond:
            self._require_active_handle(handle)
            return self._pause_run(handle, reason)

    def _pause_run(self, handle, reason):
        with self._cond:
            if handle != self._handle or not self.active or self._stop:
                return False
            self._set_run(handle, 'paused', reason if reason != 'user' else '')
            self._paused, self.pause_reason, self.state = True, reason, 'paused'
            self._pause_generation += 1
            self._cond.notify_all()
            return True

    def resume(self, handle: RunHandle):
        with self._cond:
            self._require_active_handle(handle)
            if self.state == 'paused':
                self._set_run(handle, 'running')
                self._paused, self.pause_reason, self.state = False, '', 'running'
                self._cond.notify_all()
                return True
            return False

    def stop(self, handle: RunHandle):
        with self._cond:
            self._require_active_handle(handle)
            return self._stop_run(handle)

    def _stop_run(self, handle):
        """Stop the specified execution during a scheduler cancellation or shutdown."""
        with self._cond:
            if handle != self._handle or not self.active or self._stop:
                return False
            self._set_run(handle, 'stopping')
            self._stop, self._paused, self.state = True, False, 'stopping'
            self._cond.notify_all()
            return True

    def _shutdown(self, timeout):
        with self._cond:
            handle = self._handle
            if handle is not None:
                self._profile_shutdown = self._profile_admission_sealed and self.active
                self._stop_run(handle)
        return self.join(timeout)

    # -- after a stop or a restart ------------------------------------------
    def _recover_on_startup(self):
        """Mark orphaned runs interrupted while holding the ledger's process lock."""
        with self._cond:
            if self.active:
                return ()
            return self.ledger._recover_interrupted()

    def resumable_run(self, account_id):
        """Offer only the unfinished run belonging to the displayed account."""
        with self._cond:
            if not self.active:
                return self.ledger.resumable_run(account_id=account_id)
            return None

    def _displayed_resume(self, handle):
        self._verify_owner(handle)
        run = self.resumable_run(handle.account_id)
        if run is None or run.run_id != handle.run_id:
            raise AccountMismatch()
        return run

    def discard_resumable(self, handle: RunHandle):
        with self._cond:
            run = self._displayed_resume(handle)
            self.ledger.discard_run(handle)
            return run

    def start_unfinished(self, handle: RunHandle, *, bookmark_refresh=None):
        """Resume the exact displayed run over its unfinished rows."""
        with self._cond:
            run = self._displayed_resume(handle)
            verified = run.kind == 'bookmarks' and self.ledger.has_verified_bookmark_account(handle.run_id)
            if run.kind == 'bookmarks' and not verified:
                raise RunNeedsConfirmation('account_unknown')
            authors = self.ledger.unfinished_authors(handle.run_id)
            return self.start(authors, kind=run.kind, origin=run.origin, target_type=run.target_type or None,
                              preflight=bookmark_refresh, account_id=handle.account_id,
                              verified_bookmark_account=verified, resume_from=handle)

    def restore_save_drain(self, run):
        """Continue the original durable acceptance under the old root owner."""
        with self._cond:
            if self.active or self._handle is not None:
                raise BatchRunError()
            handle = run.handle
            self._verify_owner(handle)
            authors = self.ledger.reopen_save_drain(handle)
            self._handle = handle
            self.kind, self.target_type = run.kind, run.target_type
            self.state = 'running'
            self._started = self._monotonic()
            self._dispatch = None
            self._profile_admission_sealed = True
            self._thread = Thread(target=self._execute, args=(handle, authors),
                                  name='pixivvault-batch', daemon=True)
            self._thread.start()

    def join(self, timeout=None, *, handle: RunHandle | None = None):
        with self._cond:
            thread = self._thread if handle is None or self._handle == handle else None
        if thread is not None:
            thread.join(timeout)
        return thread is None or not thread.is_alive()

    def _set_run(self, handle, state, error_code=''):
        self.ledger.set_run_state(handle, state, error_code)

    def _check_state(self, *, inflight=None):
        """Wait for resume and hold this run's jobs if the user paused it."""
        def is_paused():
            if self._stop or self.port.closing:
                raise RunStopped()
            return self._paused

        jobs_held = False
        while True:
            with self._cond:
                if not is_paused():
                    return jobs_held
                hold_jobs = not jobs_held and inflight and self.pause_reason == 'user'
            if not hold_jobs:
                wait_on_request_pause(self._cond, is_paused, timeout=0.5)
                continue
            # Job controls use their own locks, so release the engine condition first.
            self._hold_jobs([ref for ref, _ in inflight.values()])
            jobs_held = True

    def _sleep(self, seconds, *, between_authors=False):
        """Wait up to `seconds`; return early on stop or pause (the original could not)."""
        if between_authors and self._external_wait is not None:
            self._external_wait(seconds)
            return
        deadline = self._monotonic() + seconds
        with self._cond:
            while not self._stop and not self._paused and not self.port.closing:
                left = deadline - self._monotonic()
                if left <= 0:
                    return
                self._cond.wait(min(left, 0.5))

    def _emit(self, handle, event, **values):
        if self.on_progress is not None:
            try:
                self.on_progress(dict(event=event, handle=handle, run_id=handle.run_id,
                                      totals=dict(self._totals), **values))
            except Exception:
                pass

    # -- entry points ------------------------------------------------------
    def start(self, author_ids, *, kind='authors', origin='manual', target_type=None, preflight=None,
              account_id=_ACCOUNT_UNSET, verified_bookmark_account=False, resume_from=None, on_finish=None,
              stamp_following=True, bookmarks=None, dispatch=None):
        """Begin a run on its own thread and return its bound handle."""
        with self._cond:
            handle, authors = self._begin(author_ids, kind, origin, target_type, account_id=account_id,
                                          verified_bookmark_account=verified_bookmark_account,
                                          resume_from=resume_from, stamp_following=stamp_following)
            self._dispatch = dispatch
            try:
                self._thread = Thread(target=self._execute, args=(handle, authors, preflight, on_finish, bookmarks),
                                      name='pixivvault-batch', daemon=True)
                self._thread.start()
            except BaseException as error:
                self._thread = None
                self._dispatch = None
                self._paused = False
                self.state = 'failed'
                try:
                    self._set_run(handle, 'failed', type(error).__name__)
                except Exception:
                    pass
                raise
            return handle

    def run(self, author_ids, *, kind='authors', origin='manual', target_type=None):
        """Same execution on the calling thread (tests, scripts)."""
        with self._cond:
            handle, authors = self._begin(author_ids, kind, origin, target_type)
            self._thread = None
            self._dispatch = None
        self._execute(handle, authors)
        return handle.run_id

    def _begin(self, author_ids, kind, origin, target_type, *, account_id=_ACCOUNT_UNSET,
               verified_bookmark_account=False, resume_from=None, stamp_following=True):
        if kind not in ('authors', 'bookmarks'):
            raise ValueError('invalid run kind')
        if kind == 'bookmarks':
            from .bookmark_run import ROW_VISIBILITY, VISIBILITY_ROWS
            author_ids = tuple(VISIBILITY_ROWS.get(v, v) for v in author_ids)
            if not author_ids or any(v not in ROW_VISIBILITY for v in author_ids):
                raise ValueError('invalid bookmark visibility')
        if self.port.closing:
            raise RuntimeError('application services are closed')
        if self._profile_transition or self._profile_admission_sealed:
            raise RuntimeError('save destination is changing')
        if self.active:
            raise RuntimeError('a batch run is already active')
        owner = self._default_account if account_id is _ACCOUNT_UNSET else account_id
        if owner is not None:
            self.port.verify_run_account(owner)
        if resume_from is None:
            self.ledger._recover_interrupted(account_id=owner)
        else:
            self._verify_owner(resume_from)
            require_same_account(owner, resume_from.account_id)
        authors = tuple(dict.fromkeys(author_ids))
        handle = self.ledger.begin_run(kind, origin, target_type or 'both', authors, account_id=owner,
                                       verified_bookmark_account=verified_bookmark_account,
                                       resume_from=resume_from,
                                       stamp_following=stamp_following)
        self._handle = handle
        self._stop = self._paused = False
        self.state, self.pause_reason = 'running', ''
        self._settled, self._retire_disabled = [], False
        self._next_drain_at = self.retire_every
        self._totals = {name: 0 for name in COUNTERS}
        self.kind, self.target_type = kind, target_type
        self._started = self._monotonic()
        return handle, authors

    # -- the run -----------------------------------------------------------
    def _request_checkpoint(self):
        from .job_service import JobCancelled
        try:
            if self._download_state is None:
                self._check_state()
            else:
                self._check_download_state(*self._download_state)
        except RunStopped:
            raise JobCancelled('batch stopped') from None

    def _request_stop_checkpoint(self):
        from .job_service import JobCancelled
        if self._stop or self.port.closing:
            raise JobCancelled('batch stopped')

    def _request_wait_checkpoint(self):
        from .job_service import JobRequestPaused
        self._request_stop_checkpoint()
        if self._paused:
            raise JobRequestPaused()

    def _execute(self, handle, authors, preflight=None, on_finish=None, bookmarks=None):
        self._execute_run(handle, authors, preflight, on_finish, bookmarks)

    def _execute_run(self, handle, authors, preflight, on_finish, bookmarks):
        from .job_service import JobCancelled
        run_id = handle.run_id
        total = len(authors)
        outcome, code = 'failed', 'unexpected'
        author_account = handle.account_id
        try:
            with request_scope(checkpoint=self._request_checkpoint, wait_checkpoint=self._request_wait_checkpoint,
                               wait_for_save_gate=True):
                self._emit(handle, 'run_start', total=total)
                if preflight is not None:
                    while True:
                        self._check_state()
                        try:
                            self._wait_for_gate()
                            try:
                                bookmarks = preflight()
                            except Exception as error:
                                self._check_stop(error)
                                raise
                            break
                        except GateClosed as closed:
                            self._pause_run(handle, closed.code)
                            self._emit(handle, 'run_paused', reason=closed.code, index=0, total=total,
                                       author_id=None)
                for index, author_id in enumerate(authors, 1):
                    self._current = None
                    if index > 1:
                        self._between_authors()
                    while True:
                        self._check_state()
                        self._current = author_id
                        try:
                            if self.kind == 'bookmarks':
                                self._process_bookmarks(handle, index, total, author_id, bookmarks)
                            else:
                                if author_account is None:
                                    self._wait_for_gate()
                                    try:
                                        author_account = self.port.verified_author_account()
                                    except Exception as error:
                                        self._check_stop(error)
                                        raise
                                self._process_author(handle, index, total, author_id, author_account)
                            break
                        except GateClosed as closed:
                            self._reset_author(handle, author_id)
                            self._pause_run(handle, closed.code)
                            self._emit(handle, 'run_paused', reason=closed.code, index=index, total=total,
                                       author_id=author_id)
                        except (RunStopped, JobCancelled, RunFailed, AccountMismatch):
                            raise
                        except Exception as error:
                            self._author_failed(handle, index, total, author_id, error)
                            break
                outcome, code = 'done', ''
        except (RunStopped, JobCancelled):
            outcome = 'interrupted' if self._profile_shutdown else 'stopped'
            self._close_author(handle, 'stopped', '')
        except AccountMismatch as error:
            outcome, code = 'failed', error.code
            if self._current is not None:
                self._reset_author(handle, self._current)
                self._current = None
        except RunNeedsConfirmation:
            outcome, code = 'interrupted', 'bookmark_account_mismatch'
            self._close_author(handle, 'stopped', code)
        except RunFailed as failed:
            outcome, code = 'failed', failed.code
            self._close_author(handle, 'failed', failed.code)
        except Exception as error:  # a ledger fault etc.: end the run, never hang the thread
            outcome, code = 'failed', type(error).__name__
            self._close_author(handle, 'failed', code)
        finally:
            result = RunResult(handle, outcome, code, MappingProxyType(dict(self._totals)))
            try:
                if on_finish is not None:
                    on_finish(result)
            finally:
                with self._cond:
                    try:
                        self._set_run(handle, outcome, code)
                    except BatchRunError:
                        pass
                    finally:
                        self.state = outcome
                        self._paused = False
                    end_event = dict(event='run_end', handle=handle, run_id=run_id,
                                     totals=dict(result.totals), outcome=outcome, error_code=code,
                                     total=total, elapsed=self._monotonic() - self._started)
                if self.on_progress is not None:
                    try:
                        self.on_progress(end_event)
                    except Exception:
                        pass

    def _close_author(self, handle, state, code):
        """The author that was mid-step when the run ended: never `done`, never stamped."""
        run_id = handle.run_id
        author_id, self._current = self._current, None
        if author_id is not None:
            try:
                self.ledger.finish_author(run_id, author_id, state, error_code=code, account_id=handle.account_id)
            except BatchRunError:
                pass  # already settled

    def _between_authors(self):
        low, high = self.between_authors
        self._sleep(self._uniform(low, high), between_authors=True)
        self._check_state()

    def _reset_author(self, handle, author_id):
        run_id = handle.run_id
        try:
            self.ledger.update_author(run_id, author_id, state='pending', account_id=handle.account_id)
        except BatchRunError:
            pass

    def _author_failed(self, handle, index, total, author_id, error):
        run_id = handle.run_id
        from .pixiv_read_client import AuthorNotFound
        code = 'author_not_found' if isinstance(error, AuthorNotFound) else type(error).__name__
        try:
            self.ledger.finish_author(run_id, author_id, 'failed', error_code=code, account_id=handle.account_id)
        except BatchRunError:
            pass
        self._emit(handle, 'author_failed', index=index, total=total, author_id=author_id, error_code=code)

    def _check_stop(self, error):
        # Ports can sanitize a remote error. Check the actual gate before
        # interpreting a generic error as a failed individual item.
        from .job_service import JobCancelled
        if isinstance(error, (JobCancelled, RunStopped)):
            raise error
        _propagate_stop(error)
        self._gate()

    def _gate(self, *, defer_busy=False):
        try:
            self.port.require_allowed()
        except Exception as error:
            if defer_busy and is_gate_lock_contention(error):
                return False
            _propagate_stop(error)
            raise
        return True

    def _wait_for_gate(self):
        # This local admission check can repeat without replaying author reads.
        self._check_state()
        try:
            check_read_gate(self.port.require_allowed, ensure_open=self._request_stop_checkpoint)
        except Exception as error:
            _propagate_stop(error)
            raise

    def _target_for(self, author_id):
        # Original core.py:1185-1189: an author's own setting beats the run's toggle.
        own = self.port.author_target(author_id)
        return own or self.target_type

    def _process_author(self, handle, index, total, author_id, expected_account):
        run_id = handle.run_id
        self._wait_for_gate()
        self.ledger.update_author(run_id, author_id, state='listing', account_id=handle.account_id)
        self._emit(handle, 'author_start', index=index, total=total, author_id=author_id)
        target = self._target_for(author_id)
        try:
            listing = self.port.list_author(author_id, target, expected_account=expected_account)
        except Exception as error:
            self._check_stop(error)
            raise
        self._check_state()
        if type(listing) is not OwnedListing or listing.author_id != author_id:
            raise AccountMismatch()
        require_same_account(expected_account, listing.account_id)
        self.port.verify_author_scope(listing.scope)
        rows = listing.rows
        keys = [(c.kind, c.work_id) for c in rows]
        if any(c.author_id != author_id for c in rows) or len(set(keys)) != len(keys):
            raise ValueError('author inventory identity changed')
        counters = {name: 0 for name in COUNTERS}
        names = {Difference.NEW: 'n_new', Difference.UPDATED: 'n_updated', Difference.RESTORED: 'n_restored',
                 Difference.MISSING: 'n_missing', Difference.SKIPPED: 'n_skipped', Difference.UNKNOWN: 'n_unknown'}
        for candidate in rows:
            counters[names[candidate.difference]] += 1
        self.port.verify_author_scope(listing.scope)
        self._observe_deletion(handle, author_id, target, rows, counters)
        self._check_saved_capacity(rows)
        self.ledger.update_author(run_id, author_id, state='downloading', counters=counters, account_id=handle.account_id)
        self._emit(handle, 'author_listed', index=index, total=total, author_id=author_id, counters=dict(counters))
        queue = sorted((c for c in rows if c.eligible), key=lambda c: (-int(c.work_id), c.kind))
        failed = self._download(handle, index, total, author_id, queue, scope=listing.scope, settle_author=True)
        counters['n_failed'] = failed
        # Keep this listing through local contention. Never hold the control lock
        # while waiting for admission. A pause invalidates the check even if
        # the user already resumed by the time the gate returned.
        while True:
            with self._cond:
                generation = self._pause_generation
            self._wait_for_gate()
            with self._cond:
                if self._paused or generation != self._pause_generation:
                    continue
                self._check_state()
                self.port.verify_author_scope(listing.scope)
                self.ledger.complete_author(run_id, author_id, counters, listing=listing, following=self.following)
                break
        for name in COUNTERS:
            self._totals[name] += counters[name]
        self._emit(handle, 'author_done', index=index, total=total, author_id=author_id, counters=dict(counters))

    def _process_bookmarks(self, handle, index, total, row_id, bookmarks):
        """One visibility of the bookmark run: list, save what is new, done. Never stamps."""
        from .bookmark_run import ROW_VISIBILITY
        self._wait_for_gate()
        run_id = handle.run_id
        scope = bookmarks.scope if bookmarks is not None else None
        if bookmarks is not None:
            require_same_account(handle.account_id, None if scope is None else scope.account_id)
        if scope is not None:
            self.port.verify_author_scope(scope)
        self.ledger.update_author(run_id, row_id, state='listing', account_id=handle.account_id)
        self._emit(handle, 'author_start', index=index, total=total, author_id=row_id)
        try:
            records = None if bookmarks is None else bookmarks.records
            if records is not None and self.target_type in ('illust', 'novel'):
                records = tuple(row for row in records if (row.kind == 'novel') == (self.target_type == 'novel'))
            rows = self.port.list_bookmarks(ROW_VISIBILITY[row_id], records)
            if bookmarks is not None and bookmarks.scoped:
                from dataclasses import replace
                rows = tuple(replace(row, scope=scope) for row in rows)
        except Exception as error:
            self._check_stop(error)
            raise
        self._check_state()
        keys = [c.key for c in rows]
        if len(set(keys)) != len(keys):
            raise ValueError('bookmark listing identity changed')
        counters = {name: 0 for name in COUNTERS}
        names = {Difference.NEW: 'n_new', Difference.UPDATED: 'n_updated', Difference.RESTORED: 'n_restored',
                 Difference.MISSING: 'n_missing', Difference.SKIPPED: 'n_skipped', Difference.UNKNOWN: 'n_unknown'}
        for candidate in rows:
            counters[names[candidate.difference]] += 1
        self._check_saved_capacity(rows)
        self.ledger.update_author(run_id, row_id, state='downloading', counters=counters, account_id=handle.account_id)
        self._emit(handle, 'author_listed', index=index, total=total, author_id=row_id, counters=dict(counters))
        queue = sorted((c for c in rows if c.eligible), key=lambda c: (-int(c.work_id), c.kind))
        failure_count = 0
        for candidate in rows:
            if getattr(candidate, 'local_projection', None) is None:
                continue
            self._check_state()
            self._wait_for_gate()
            try:
                self.port.project_local_bookmark(candidate, scope, self._check_state)
            except (ValueError, OSError, RuntimeError) as error:
                self._check_stop(error)
                failure_count += 1
        failed = self._download(handle, index, total, row_id, queue, scope=scope)
        counters['n_failed'] = failed + failure_count
        self._check_state()
        if scope is not None:
            self.port.verify_author_scope(scope)
        self._wait_for_gate()
        self.ledger.complete_bookmark_row(run_id, row_id, counters, account_id=handle.account_id)
        for name in COUNTERS:
            self._totals[name] += counters[name]
        self._emit(handle, 'author_done', index=index, total=total, author_id=row_id, counters=dict(counters))

    def _check_saved_capacity(self, rows):
        """Refuse an author whose new works cannot fit the managed store (no partial, stamped run)."""
        headroom = getattr(self.port, 'saved_headroom', None)
        if headroom is None:
            return
        room = headroom()
        new = sum(1 for c in rows if c.eligible and c.kind == 'illustration' and c.prior_token is None)
        if room is not None and new > room:
            raise RunFailed('saved_works_limit')

    def _observe_deletion(self, handle, author_id, target, rows, counters):
        """Original phase B. Skipped (never guessed) unless a full illustration list was read."""
        run_id = handle.run_id
        illust = [c for c in rows if c.kind in ('illustration', 'ugoira')]
        if target == 'novel':
            check = 'skipped_novel_only'
        elif not illust:
            check = 'skipped_no_illustration_list'
        elif any(getattr(c, 'unavailable', False) for c in illust):
            # A masked work must never advance a remote deletion streak.
            check = 'skipped_unavailable_work'
        else:
            scan_id = uuid4().hex
            remote = tuple(dict(id=c.work_id, user_id=c.author_id, type=c.work_type,
                                page_count=c.page_count, update_date=c.update_date) for c in illust)
            self.ledger.update_author(run_id, author_id, scan_id=scan_id, deletion_check='pending', account_id=handle.account_id)
            try:
                result = self.port.observe_deletion(author_id, remote, scan_id)
            except Exception:
                result = False  # the download goes on; only the deletion check is skipped
            if result is None:
                check = 'skipped_no_legacy_db'
            elif result is False:
                check = 'failed'
            else:
                check = 'done'
                counters['n_absent_pending'], counters['n_absent_confirmed'] = result
        self.ledger.update_author(run_id, author_id, deletion_check=check, account_id=handle.account_id)

    def _hold_jobs(self, refs):
        hook = getattr(self.port, 'pause_jobs', None)
        if hook is not None:
            hook(refs)

    def _release_jobs(self, refs):
        hook = getattr(self.port, 'resume_jobs', None)
        if hook is not None and refs:
            hook(refs)

    def _check_download_state(self, inflight, scope):
        jobs_held = self._check_state(inflight=inflight)
        if scope is not None:
            self.port.verify_author_scope(scope)
        if jobs_held:
            self._release_jobs([ref for ref, _ in inflight.values()])

    def _retire(self):
        """Ask the port to free finished jobs; True when done (or never going to be possible)."""
        if not self._settled or self._retire_disabled:
            return True
        result = self.port.retire(tuple(self._settled))
        if result == 'unsupported':
            self._retire_disabled = True
            self._settled = []
            return True
        if result is None:
            return False
        self._settled = []
        self._next_drain_at = self.retire_every
        return True

    def _download(self, handle, index, total, author_id, queue, *, scope, settle_author=False):
        """Hand work to the durable jobs a few at a time; return how many did not save.

        The job ledger caps at 10,000 operations (job_service.MAX_OPERATION_IDS), so after
        `retire_every` finished jobs new work is held back until the port can free them.
        """
        from .job_service import JobCancelled

        run_id = handle.run_id
        inflight, failed, done_count, unsettled = {}, 0, 0, 0
        positions = {}  # Only in-flight jobs. Completion order can differ from queue order.
        pending = list(queue)
        drain_since = pending_operation = gate_busy_since = None
        generation = self._pause_generation
        self._download_state = inflight, scope
        try:
            while pending or inflight:
                self._check_download_state(inflight, scope)
                progressed = False
                draining = len(self._settled) >= self._next_drain_at and not self._retire_disabled
                if draining and drain_since is None:
                    drain_since = self._monotonic()
                if draining and not inflight and self._retire():
                    drain_since, draining = None, False
                holding = draining and self._monotonic() - drain_since <= self.retire_wait_seconds
                if draining and not holding:
                    # Gave up waiting: carry on, and try again after the next `retire_every` works.
                    drain_since, draining = None, False
                    self._next_drain_at = len(self._settled) + self.retire_every
                while pending and not holding and len(inflight) < self.max_in_flight:
                    if generation != self._pause_generation:
                        generation = self._pause_generation
                        gate_busy_since = None
                    # An accepted author's worker may be inside a guarded GET.
                    # Recheck admission before dispatch, while still polling it.
                    if not self._gate(defer_busy=True):
                        now = self._monotonic()
                        if gate_busy_since is None:
                            gate_busy_since = now
                        elif now - gate_busy_since >= SAVE_GATE_WAIT_SECONDS:
                            raise GateClosed('network_gate_busy')
                        break
                    gate_busy_since = None
                    if scope is not None:
                        self.port.verify_author_scope(scope)
                    candidate = pending[0]
                    if pending_operation is None:
                        pending_operation = uuid4().hex
                        if self._dispatch is not None:
                            pending_operation = self._dispatch.prepare(handle, candidate, pending_operation)
                    operation_id = pending_operation
                    try:
                        from .native_save_drain import accepted_save_parent
                        with accepted_save_parent(getattr(self.port, 's', self.port), run_id):
                            job_id, _created = self.port.enqueue(candidate, operation_id)
                    except RetainedAlreadySaved:
                        if self._dispatch is not None:
                            if scope is not None:
                                self.port.verify_author_scope(scope)
                            self._dispatch.skip(handle, candidate, operation_id)
                        pending.pop(0)
                        pending_operation = None
                        progressed = True
                        continue
                    except (AccountMismatch, JobCancelled):
                        raise
                    except Exception as error:
                        self._check_stop(error)
                        code = capacity_code(error)
                        if code is not None:
                            raise RunFailed(code) from None
                        if _queue_full(error):
                            break  # wait for jobs to finish, then offer it again
                        if self._dispatch is not None:
                            self.port.verify_author_scope(scope)
                            self._dispatch.fail(handle, candidate, operation_id)
                        pending.pop(0)
                        pending_operation = None
                        failed += 1
                        self.ledger.record_items(run_id, author_id, (
                            (candidate.key, candidate.kind, operation_id, None, 'error'),), account_id=handle.account_id)
                        continue
                    pending.pop(0)
                    pending_operation = None
                    progressed = True
                    positions[job_id] = len(queue) - len(pending)
                    self._emit(handle, 'work_info', index=index, total=total, author_id=author_id,
                               position=positions[job_id], queued=len(queue), title=getattr(candidate, 'title', '') or '')
                    ref = JobRef(candidate.kind, job_id, operation_id)
                    inflight[job_id] = (ref, candidate)
                    self.ledger.record_items(run_id, author_id, (
                        (candidate.key, candidate.kind, operation_id, job_id, 'queued'),), account_id=handle.account_id)
                if inflight:
                    states = self.port.job_states([ref for ref, _ in inflight.values()])
                    if scope is not None:
                        self.port.verify_author_scope(scope)
                    finished = []
                    for job_id, (ref, candidate) in tuple(inflight.items()):
                        state, error_code = states.get(job_id, ('lost', ''))
                        if state == 'paused' and error_code in _ADMISSION_PAUSES:
                            if error_code == 'admission_blocked':
                                self._gate()  # shared admission code; recover the actual reason
                            raise GateClosed(_ADMISSION_PAUSES[error_code])
                        if state == 'error' and error_code in (
                                'verification_pending', 'retry_pending',
                                'process_rate_stopped', 'network_stopped', 'network_gate_unavailable', 'network_gate_busy'):
                            raise GateClosed(error_code)
                        if state == 'error' and error_code == 'storage_capacity':
                            raise RunFailed('saved_works_limit')  # the store is full: never a per-work failure
                        if state in _TERMINAL_JOBS or state == 'lost':
                            finished.append((ref, candidate, state))
                            last_position = positions.pop(job_id)
                            del inflight[job_id]
                    if finished:
                        progressed = True
                        unsettled += len(finished)
                        if settle_author and unsettled >= SETTLE_EVERY:
                            self.port.settle(author_id, scope=scope)
                            unsettled = 0
                        rows = []
                        for ref, candidate, state in finished:
                            done_count += 1
                            if state != 'done':
                                failed += 1
                            rows.append((candidate.key, candidate.kind, ref.operation_id, ref.job_id,
                                         {'done': 'done', 'error': 'error', 'stopped': 'stopped'}.get(state, 'lost')))
                            self._settled.append(ref)
                        self.ledger.record_items(run_id, author_id, rows, account_id=handle.account_id)
                        self.ledger.update_author(run_id, author_id, counters={'n_failed': failed}, account_id=handle.account_id)
                        current = next(reversed(positions.values()), last_position)
                        self._emit(handle, 'work_progress', index=index, total=total, author_id=author_id,
                                   done=done_count, queued=len(queue), failed=failed,
                                   position=current, title=getattr(queue[current - 1], 'title', '') or '')
                if not progressed and (pending or inflight):
                    self._sleep(self.poll_seconds)
        except (RunStopped, JobCancelled, RunFailed, AccountMismatch):
            if inflight:
                self.port.stop_jobs([ref for ref, _ in inflight.values()])
            raise
        finally:
            self._download_state = None
        if settle_author and unsettled:
            self.port.settle(author_id, scope=scope)
        self._retire()  # best effort at the author boundary; carried over when not yet safe
        return failed
