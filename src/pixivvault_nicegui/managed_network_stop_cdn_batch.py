"""Ship Cookie-free image headers under a guarded shared STOP batch.

The gate owner retains the existing profile, shared and legacy history locks
until every participant has settled. Within those locks, the batch mutex
orders the actual header send against early HTTP STOP observation. The
durable batch record is never settled by an individual successful request.
"""

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar, copy_context
from threading import Event, Thread
from time import monotonic
from urllib.error import HTTPError

from .gate_refusal_state import gate_refusal_scope
from .image_concurrency import CDN_PREPARATION_SLOTS, DisplayImageConcurrency
from .managed_network_stop_gate import (
    ManagedNetworkGateBusy, ManagedNetworkGateStorageError, ManagedNetworkStopped, RetryAfterPending,
    STOP_STATUSES, _attach_gate_cleanup, _carry_gate_cleanup, _http_gate_rejection,
    _display_stop_turn, _report_stop_authority, _run_gate_cleanup, _serial_stop_pending,
)
from .managed_network_stop_shared_scope import (
    _LIVE_GET_LEASES, _PENDING_CDN_BYTES, SharedGetOutcomeUncertain, _cleanup_unverified,
)
from .owned_https import _HTTP_STOP_OBSERVER
from .pixiv_read_client import (
    HTTPStatusRejected, PixivReadError, ReadDeadlineExceeded, _OwnedReadTransport, _validate_destination,
)
from .request_policy import request_checkpoint, request_send_checkpoint


_ACTIVE_CDN_EXCHANGE = ContextVar('pixivvault_cdn_exchange', default=None)
_BATCH_MAX_AGE = 15.0


class _DisplayCapacityChanged(PixivReadError):
    """An admitted exchange lost capacity before sending any HTTP bytes."""


class _OwnerCheck:
    def __init__(self):
        self.done = Event()
        self.verified = False


class _Exchange:
    def __init__(self, batch, *, joined):
        self.batch = batch
        self.joined = joined
        self.owner_check = None
        self.owner = None
        self.observed = None
        self.sending = False

    def attach(self, owner):
        with self.batch.changed:
            self.batch.require_open()
            self.owner = owner
            owner._send_guard = self.wire_guard

    @contextmanager
    def send_guard(self, *, claim=False):
        batch = self.batch
        with batch.changed:
            batch.require_open()
            if claim and not self.sending:
                capacity = batch.admission.concurrency
                if capacity.sending >= capacity.limit:
                    raise _DisplayCapacityChanged()
                capacity.sending += 1
                self.sending = True
            yield

    def wire_guard(self):
        return self.send_guard(claim=True)

    def observe(self, status, *, deferred=False):
        # Every CDN 401/403/429 is terminal, including a bounded job's 429.
        if status not in STOP_STATUSES:
            return
        self.observed = self.batch.observe(self, status)


class _Batch:
    def __init__(self, admission):
        self.admission = admission
        self.changed = admission.changed
        self.ready, self.empty, self.done = Event(), Event(), Event()
        self.exchanges = set()
        self.preparing = set()
        self.owner_check = None
        self.stop = None
        self.failure = None
        self.final_error = None
        self.start_until = monotonic() + _BATCH_MAX_AGE
        self.identity = None
        self.retain = False

    def check_joined_owner(self, exchange, validate, deadline):
        while True:
            with self.changed:
                self.require_open()
                check = exchange.owner_check
                if check is not None:
                    leader = False
                    break
                previous = self.owner_check
                if previous is None:
                    check = self.owner_check = _OwnerCheck()
                    for peer in self.exchanges | self.preparing:
                        if peer.joined and peer.owner_check is None:
                            peer.owner_check = check
                    leader = True
                    break
            # A new join cannot use the earlier proof. Wait for the next
            # check to cover all joins accumulated during this one.
            if not previous.done.wait(max(0, deadline - monotonic())):
                raise ReadDeadlineExceeded()
        if leader:
            try:
                validate()
                check.verified = True
            finally:
                with self.changed:
                    self.owner_check = None
                    check.done.set()
        else:
            if not check.done.wait(max(0, deadline - monotonic())):
                raise ReadDeadlineExceeded()
            if not check.verified:
                # Recheck a denial in this request's context so its refusal
                # provenance and cleanup evidence reach the right caller.
                validate()

    def require_open(self):
        self.require_storage()
        if self.stop is not None:
            raise ManagedNetworkStopped(self.stop, authority=self.admission.authority)

    def require_storage(self):
        if self.failure is not None:
            error = self.failure
            if isinstance(error, RetryAfterPending):
                failure = RetryAfterPending(error.remaining)
            elif isinstance(error, (ManagedNetworkGateBusy, ManagedNetworkStopped)):
                failure = (ManagedNetworkStopped(error.status_code, authority=error.authority)
                           if isinstance(error, ManagedNetworkStopped) else
                           ManagedNetworkGateBusy(str(error), authority=error.authority))
            elif isinstance(error, SharedGetOutcomeUncertain):
                failure = SharedGetOutcomeUncertain()
            else:
                failure = (type(error)(str(error), authority=error.authority)
                           if isinstance(error, ManagedNetworkGateStorageError)
                           else ManagedNetworkGateStorageError('CDN STOP batch unavailable', authority='shared'))
            if hasattr(error, 'gate_revision'):
                failure.gate_revision = error.gate_revision
            raise _carry_gate_cleanup(error, failure) from None

    def _record_stop(self, status):
        shared, local = self.admission.shared, self.admission.local
        rejection = HTTPStatusRejected(status)
        with _report_stop_authority('shared'), gate_refusal_scope(shared):
            shared._record_observed_stop(self.identity, rejection)
            try:
                self.stop = shared._trip_locked(status).status_code
            except ManagedNetworkGateStorageError as error:
                self.retain = True
                if getattr(error, 'completed_stop', None) is None:
                    self.failure = _carry_gate_cleanup(rejection, error)
                else:
                    _attach_gate_cleanup(rejection, error)
        if local is not None:
            with _report_stop_authority('local'), gate_refusal_scope(local):
                try:
                    local._trip_locked(status)
                except ManagedNetworkGateStorageError as error:
                    self.retain = True
                    if getattr(error, 'completed_stop', None) is None and self.failure is None:
                        self.failure = error
                    _attach_gate_cleanup(rejection, error)
        return rejection

    def observe(self, exchange, status):
        with self.changed:
            first = self.stop is None
            upgrade = self.stop == 401 and status in (403, 429)
            if first or upgrade:
                # Set the in-memory refusal before touching storage. No
                # participant can pass the send guard while this runs.
                self.stop = status
                rejection = self._record_stop(status)
            else:
                rejection = HTTPStatusRejected(status)
            peers = tuple(item.owner for item in self.exchanges
                          if item is not exchange and item.owner is not None)
        if first or upgrade:
            for owner in peers:
                owner.abort()
        return rejection

    def settle_error(self, exchange, error):
        from .job_service import JobCancelled, JobRequestPaused
        from .request_policy import _SerialGetNotSent

        cleanup = _cleanup_unverified(error)
        # Only the actual owned request can attest that a local checkpoint
        # stopped it before the socket send boundary. An opaque callback, a
        # possibly-sent request or any teardown/STOP evidence stays fenced.
        owner = exchange.owner
        cause = error.error if isinstance(error, _SerialGetNotSent) else error
        known_unsent = (self.admission._owned_wire and owner is not None
                        and not owner.send_started and not owner.response_started
                        and isinstance(cause, (JobCancelled, JobRequestPaused)))
        unknown = (getattr(error, 'stop_status_unverified', False)
                   or (not known_unsent and not isinstance(error, (PixivReadError, TimeoutError))))
        with self.changed:
            if cleanup or unknown:
                self.retain = True
                self.failure = self.failure or SharedGetOutcomeUncertain()
                shared = self.admission.shared
                lease = _LIVE_GET_LEASES[shared.inflight_path, self.identity]
                lease.retain |= cleanup

    def hold(self):
        entry_finished = False
        try:
            with _display_stop_turn(), self.admission.owner_context(self):
                with self.changed:
                    self.ready.set()
                    self.changed.notify_all()
                entry_finished = True
                self.empty.wait()
        except BaseException as error:
            if entry_finished:
                self.final_error = error
            else:
                self.failure = error
        finally:
            self.ready.set()
            self.done.set()
            with self.changed:
                if self.empty.is_set() and self.admission.batch is self:
                    self.admission.batch = None
                self.changed.notify_all()


class ParallelCdnRequests:
    def __init__(self, adapter, transport, shared, *, local=None, validate_owner=None,
                 concurrency=None):
        self.adapter, self.transport = adapter, transport
        self.shared, self.local = shared, local
        self.validate_owner = validate_owner
        self.authority = 'both' if local is not None else 'shared'
        self.concurrency = concurrency if concurrency is not None else DisplayImageConcurrency()
        self.changed = self.concurrency.changed
        self.batch = None
        self._owned_wire = isinstance(transport, _OwnedReadTransport)

    @contextmanager
    def owner_context(self, batch):
        from .native_get_drain import owns_shared_get
        with owns_shared_get(), self._drain_owned_context(batch):
            yield

    @contextmanager
    def _drain_owned_context(self, batch):
        from .managed_network_stop_shared_transport import _transfer_known_stop

        shared, local = self.shared, self.local
        try:
            with self.adapter._admission_owner_checks():
                with _report_stop_authority('local'), (local._exclusive() if local else nullcontext()):
                    if local is not None:
                        local._require_open_locked()
                    with _report_stop_authority('shared'), shared._exclusive():
                        shared._require_open_locked()
                        self.adapter._require_generation(
                            local._observed_revision if local is not None else None,
                            shared._observed_revision)
                        identity = shared._begin_inflight(header=_PENDING_CDN_BYTES)
                        batch.identity = identity
                        try:
                            yield
                        finally:
                            lease = _LIVE_GET_LEASES[shared.inflight_path, identity]
                            if not (batch.retain or lease.retain or batch.stop in (403, 429)):
                                shared._finish_inflight(identity)
                            elif not lease.retain:
                                _run_gate_cleanup(lambda: shared._release_lease(identity),
                                                  'CDN batch journal close failed')
        except ManagedNetworkStopped as stopped:
            if local is not None:
                _transfer_known_stop(local, shared, stopped)
            raise

    def _join(self, deadline):
        prepared = None
        try:
            while True:
                with self.changed:
                    batch = self.batch
                    if prepared is not None and prepared.batch is not batch:
                        prepared.batch.preparing.discard(prepared)
                        prepared = None
                    now = monotonic()
                    if now >= deadline:
                        raise ReadDeadlineExceeded()
                    if batch is None:
                        return self._start_batch()
                    available = (not batch.empty.is_set() and now < batch.start_until
                                 and not (batch.ready.is_set() and _serial_stop_pending()))
                    if available and len(batch.exchanges) < self.concurrency.limit:
                        exchange = prepared or _Exchange(batch, joined=True)
                        batch.exchanges.add(exchange)
                        return exchange
                    if (available and batch.ready.is_set() and prepared is None
                            and self.validate_owner is not None and len(batch.preparing) < CDN_PREPARATION_SLOTS):
                        prepared = _Exchange(batch, joined=True)
                        batch.preparing.add(prepared)
                    else:
                        self.changed.wait(deadline - now)
                        continue
                # Check a waiting request while all wire slots are busy. It
                # cannot send or keep the batch open. A new batch requires
                # its own proof and serial contenders keep admission priority.
                batch.check_joined_owner(prepared, self.validate_owner, deadline)
        finally:
            if prepared is not None:
                with self.changed:
                    prepared.batch.preparing.discard(prepared)

    def _start_batch(self):
        batch = self.batch = _Batch(self)
        try:
            Thread(target=copy_context().run, args=(batch.hold,),
                   name='pixiv-cdn-stop-batch', daemon=True).start()
        except BaseException:
            self.batch = None
            self.changed.notify_all()
            raise
        exchange = _Exchange(batch, joined=False)
        batch.exchanges.add(exchange)
        return exchange

    def _leave(self, exchange, primary):
        batch = exchange.batch
        with self.changed:
            batch.exchanges.remove(exchange)
            self.concurrency.sending -= exchange.sending
            last = not batch.exchanges
            if last:
                batch.empty.set()
                if batch.done.is_set() and self.batch is batch:
                    self.batch = None
            self.changed.notify_all()
        if last:
            batch.done.wait()
            if batch.final_error is not None:
                if primary is None:
                    raise batch.final_error
                _attach_gate_cleanup(primary, batch.final_error)

    def __call__(self, request, timeout, limit, deadline):
        from .native_get_drain import owns_shared_get
        with owns_shared_get():
            return self._owned_call(request, timeout, limit, deadline)

    def _owned_call(self, request, timeout, limit, deadline):
        _validate_destination(request.full_url, 'image')
        if (request.get_method() != 'GET' or request.data is not None
                or request.has_header('Cookie') or request.has_header('Authorization')):
            raise ValueError('parallel CDN accepts only Cookie-free image GET')
        while True:
            try:
                return self._dispatch(request, timeout, limit, deadline)
            except _DisplayCapacityChanged as error:
                if _cleanup_unverified(error):
                    raise _carry_gate_cleanup(error, SharedGetOutcomeUncertain()) from None
                # Rejoin with a fresh owner check. An unsent exchange cannot
                # keep the current batch open ahead of a waiting serial GET.

    def _dispatch(self, request, timeout, limit, deadline):
        from .retry_after import retry_owner
        exchange = self._join(deadline)
        batch = exchange.batch
        primary = None
        try:
            if not batch.ready.wait(max(0, deadline - monotonic())):
                raise ReadDeadlineExceeded()
            if exchange.joined and self.validate_owner is not None:
                batch.check_joined_owner(exchange, self.validate_owner, deadline)
            with exchange.send_guard(claim=not self._owned_wire):
                request_checkpoint()
                request_send_checkpoint()
            observe_token = _HTTP_STOP_OBSERVER.set(exchange.observe)
            exchange_token = _ACTIVE_CDN_EXCHANGE.set(exchange)
            try:
                with retry_owner(self.shared, lock=batch.changed):
                    return self._read(exchange, request, timeout, limit, deadline)
            finally:
                _ACTIVE_CDN_EXCHANGE.reset(exchange_token)
                _HTTP_STOP_OBSERVER.reset(observe_token)
        except BaseException as error:
            primary = error
            raise
        finally:
            self._leave(exchange, primary)

    def _read(self, exchange, request, timeout, limit, deadline):
        batch = exchange.batch
        try:
            try:
                result = self.transport(request, timeout, limit, deadline)
            except HTTPError as error:
                if error.code in STOP_STATUSES:
                    exchange.observe(error.code)
                raise _http_gate_rejection(error) from None
            except (HTTPStatusRejected, ManagedNetworkStopped) as error:
                if exchange.observed is None and error.status_code in STOP_STATUSES:
                    if isinstance(error, HTTPStatusRejected) or batch.stop is None:
                        exchange.observe(error.status_code)
                raise
        except BaseException as error:
            batch.settle_error(exchange, error)
            if exchange.observed is None:
                raise
            with batch.changed:
                batch.require_storage()
            raise self._stopped_error(exchange, error) from None
        with batch.changed:
            if exchange.observed is not None:
                batch.require_storage()
                raise self._stopped_error(exchange, exchange.observed) from None
            batch.require_open()
        return result

    def _stopped_error(self, exchange, error):
        stopped = ManagedNetworkStopped(exchange.observed.status_code, authority=self.authority)
        stopped.observed_response = True
        _carry_gate_cleanup(exchange.observed, stopped)
        if error is not exchange.observed:
            _carry_gate_cleanup(error, stopped)
        return stopped
