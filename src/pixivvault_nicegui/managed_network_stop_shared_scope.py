"""Opening and enforcing a sealed Windows-user-wide Pixiv GET stop owner.

Normal first-use publication belongs to managed_network_stop_startup. Existing
historical STOPs are retained, and formal migration owners remain readable.

The anchor comes from the Windows Known Folder API, not an environment
variable, CLI switch, Cookie path, profile root, current directory or media
root. No secrets, URLs, account IDs or Cookie contents are written here.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
from typing import BinaryIO
import sys
from urllib.error import HTTPError
from uuid import uuid4

from .managed_network_stop_gate import (
    ManagedNetworkGateBusy,
    ManagedNetworkGateStorageError,
    ManagedNetworkStopGate,
    ManagedNetworkStopped,
    _report_stop_authority,
    _run_gate_cleanup,
    _http_gate_rejection,
    _gate_storage_io,
    _gate_cleanup,
    _gate_cleanup_failure,
    _carry_gate_cleanup,
    _attach_gate_cleanup,
    STOP_STATUSES,
    _byte_lock_contended,
    _file_identity,
    _reject_links,
    _set_stop_byte_lock,
)
from .managed_network_stop_transport import StaleCredentialReader, _GatedReadTransport
from .owned_https import _HTTP_STOP_OBSERVER
from .pixiv_read_client import HTTPStatusRejected, PixivReadError
from .gate_refusal_state import gate_refusal_scope, pending_refusal_check, record_gate_refusal
from .request_policy import (
    _SINGLE_WORK_403, durable_stop_status, is_single_work_denial, record_request_rate_stop,
    single_work_403_was_allowed,
)


_OWNER_FILE = ".pixivvault-user-stop-owner.v1.json"
_GATE_FILE = ".pixivvault-user-stop.sqlite3"
_OWNER_SCHEMA = "pixivvault-managed-get-user-owner-v1"
_STARTUP_OWNER_SCHEMA = "pixivvault-managed-get-user-startup-owner-v1"
_INFLIGHT_FILE = ".pixivvault-user-stop-inflight.v1"
_INFLIGHT_BYTES = b"pixivvault-user-pixiv-get-inflight-v1\n"
_PENDING_GET_BYTES = b"pixivvault-user-pixiv-get-pending-v2\n"
# This exact, whole record is written exclusively by the explicitly read-only
# entrance. It is replaced and flushed before dispatch is possible. The v2
# pending record can represent a POST or an unrecorded STOP: never auto-retire.
_PRE_SEND_READ_PREFIX = b"pixivvault-v3-read-pre-dispatch-only:"
_PRE_SEND_READ_MARKER_SIZE = len(_PRE_SEND_READ_PREFIX) + 32 + 1
_PRE_SEND_RECEIPT_SIZE = 512


def _presend_nonce(marker):
    if (len(marker) != _PRE_SEND_READ_MARKER_SIZE or
            not marker.startswith(_PRE_SEND_READ_PREFIX) or not marker.endswith(b'\n')):
        return None
    nonce = marker[len(_PRE_SEND_READ_PREFIX):-1]
    if any(c not in b'0123456789abcdef' for c in nonce):
        return None
    return nonce.decode('ascii')


def _sealed_presend_receipt(gate, nonce, marker_identity, revision):
    return (json.dumps({
        'schema': 1, 'phase': 'read-verified-before-dispatch', 'nonce': nonce,
        'owner': _file_identity_directory(gate.path.parent),
        'gate': _file_identity(gate.path), 'lock': _file_identity(gate.lock_path),
        'marker': marker_identity, 'revision': revision,
    }, sort_keys=True, separators=(',', ':')) + '\n').encode('ascii')


def _presend_receipt_path(root, nonce):
    return root / ('presend-read-receipt-' + nonce + '.v1')


def _read_bound_presend_receipt(gate, nonce, marker_identity, revision):
    path = _presend_receipt_path(gate.path.parent, nonce)
    _reject_links(path)
    with _gate_storage_io('pre-dispatch producer receipt unavailable'):
        try:
            path.lstat()
            actual = _file_identity(path)
            with path.open('rb') as stream:
                info = os.fstat(stream.fileno())
                raw = stream.read(_PRE_SEND_RECEIPT_SIZE + 1)
        except FileNotFoundError:
            return None
        if (actual != (info.st_dev, info.st_ino) or _file_identity(path) != actual
                or path.stat().st_mtime_ns != info.st_mtime_ns
                or raw != _sealed_presend_receipt(gate, nonce, marker_identity, revision)):
            return None
        return actual, info.st_mtime_ns
_PENDING_CDN_BYTES = b"pixivvault-user-pixiv-cdn-batch-v3\n"
_UNANSWERED_GET_BYTES = b"pixivvault-user-pixiv-get-unanswered-v2\n"
# One byte is enough to distinguish all current STOP statuses. A short
# append writes zero bytes and leaves the complete pending record intact.
_STOP_SUFFIXES = {401: b'1', 403: b'3', 429: b'9'}
_OBSERVED_STOP_RECORDS = {
    header + suffix: status
    for header in (_PENDING_GET_BYTES, _PENDING_CDN_BYTES)
    for status, suffix in _STOP_SUFFIXES.items()
}
# A legacy append lacking only the newline still identifies the STOP.
_OBSERVED_STOP_RECORDS.update({
    _PENDING_GET_BYTES + f"observed-stop={status}".encode('ascii') + ending: status
    for status in STOP_STATUSES
    for ending in (b'', b'\n')
})
_DEFERRED_STOP_SUFFIXES = {403: b'c', 429: b'q'}
_DEFERRED_STOP_RECORDS = {
    _PENDING_GET_BYTES + suffix: status for status, suffix in _DEFERRED_STOP_SUFFIXES.items()
}
# Only these exact inactive records may be archived. An incomplete base
# header could only have been written before dispatch, including by v2.
_ACKNOWLEDGEABLE_GET_RECORDS = frozenset((
    _INFLIGHT_BYTES, _UNANSWERED_GET_BYTES,
    *(_PENDING_GET_BYTES[:size] for size in range(len(_PENDING_GET_BYTES) + 1)),
    *(_PENDING_CDN_BYTES[:size] for size in range(len(_PENDING_CDN_BYTES) + 1)),
    *_DEFERRED_STOP_RECORDS,
    *(record for record, status in _OBSERVED_STOP_RECORDS.items() if status == 401),
))
_MAX_GET_RECORD_BYTES = max(_PRE_SEND_READ_MARKER_SIZE,
                            max(map(len, (*_ACKNOWLEDGEABLE_GET_RECORDS, *_OBSERVED_STOP_RECORDS))))


@dataclass
class _InflightLease:
    stream: BinaryIO
    header: bytes = _PENDING_GET_BYTES
    status: int | None = None
    suffix: bytes = b''
    retain: bool = False
    pending_single_work_403: bool = False


# Keep the actual OS handle alive when teardown was unverified. Recovery also
# checks the byte lock, so the exclusion is visible to every process.
_LIVE_GET_LEASES: dict[tuple[Path, tuple[int, int]], _InflightLease] = {}


class SharedGetOutcomeUncertain(ManagedNetworkGateStorageError):
    code = 'shared-get-outcome-uncertain'

    def __init__(self):
        super().__init__('prior shared GET outcome uncertain')


class SharedStopOwnerAbsent(ManagedNetworkGateStorageError):
    """No shared owner directory exists; this grants no network authority."""


@dataclass(frozen=True)
class SharedGetRecoveryPlan:
    marker_identity: tuple[int, int]
    marker_mtime_ns: int
    gate_revision: int
    stop_status: int | None = None
    marker: bytes = b''
    producer_identity: tuple[tuple[int, int], int] | None = None

    @property
    def deferred_status(self):
        return _DEFERRED_STOP_RECORDS.get(self.marker)

    @property
    def observed_status(self):
        return _OBSERVED_STOP_RECORDS.get(self.marker)


def _cleanup_unverified(error):
    return bool(getattr(error, 'gate_cleanup_errors', ()) or getattr(error, 'cleanup_failed', False))


class ManagedUserNetworkStopGate(ManagedNetworkStopGate):
    """A durable pre-GET uncertainty fence atop the ordinary stopped gate.

    A fatal HTTP response may arrive while the shared SQLite commit fails.
    Before EVERY guarded GET, persist a no-secret in-flight marker under the
    same process/thread lock. A failed commit or interrupted GET preserves the
    marker, and every later CLI/Native admission refuses it after restart.
    Ordinary failures remove their own markers. An observed STOP is recorded
    before the SQLite write, so recovery can distinguish it from abandonment.
    """

    _prioritize_terminal_stop = True

    def __init__(self, path: Path):
        super().__init__(path, bind_account=True)
        self.inflight_path = self.path.with_name(_INFLIGHT_FILE)

    def _has_inflight(self) -> bool:
        _reject_links(self.inflight_path)
        try:
            self.inflight_path.lstat()
        except FileNotFoundError:
            return False
        except OSError:
            record_gate_refusal()
            raise ManagedNetworkGateStorageError("shared GET history unavailable") from None
        return True

    def _no_inflight(self) -> None:
        with pending_refusal_check("shared"):
            if self._has_inflight():
                raise SharedGetOutcomeUncertain()

    def _require_admission_extra_locked(self):
        self._no_inflight()

    def _begin_inflight(self, *, header=_PENDING_GET_BYTES, recoverable_read=False):
        if recoverable_read and header != _PENDING_GET_BYTES:
            raise ValueError("pre-dispatch recovery is limited to plain reads")
        with pending_refusal_check("shared"):
            self._no_inflight()
            stream = None
            identity = None
            try:
                stream = self.inflight_path.open("x+b", buffering=0)
                info = os.fstat(stream.fileno())
                identity = (info.st_dev, info.st_ino)
                if _file_identity(self.inflight_path) != identity:
                    raise ManagedNetworkGateStorageError("shared GET intent replaced")
                # Acquire the lease before dispatch. No teardown path needs
                # to reopen the intent or compete for its byte lock.
                _set_stop_byte_lock(stream, lock=True)
                if recoverable_read:
                    nonce = uuid4().hex
                    staged = _PRE_SEND_READ_PREFIX + nonce.encode('ascii') + b'\n'
                    if stream.write(staged) != len(staged):
                        raise OSError('pre-dispatch read intent short write')
                    os.fsync(stream.fileno())
                    proof = _presend_receipt_path(self.path.parent, nonce)
                    _reject_links(proof)
                    revision = self._observed_revision
                    proof_identity = _publish_presend_record(
                        proof, _sealed_presend_receipt(self, nonce, identity, revision),
                    )
                    stream.seek(0)
                if stream.write(header) != len(header):
                    raise OSError('shared GET intent short write')
                if recoverable_read:
                    stream.truncate(len(header))
                # Nothing may be dispatched while a valid pre-dispatch
                # marker and its producer receipt still coexist.
                os.fsync(stream.fileno())
                if recoverable_read:
                    if _file_identity(proof) != proof_identity:
                        raise ManagedNetworkGateStorageError('pre-dispatch producer receipt changed')
                    proof.unlink()
                _LIVE_GET_LEASES[self.inflight_path, identity] = _InflightLease(stream, header)
                return identity
            except (OSError, ValueError, ManagedNetworkGateStorageError) as error:
                record_gate_refusal()
                failure = _carry_gate_cleanup(error, ManagedNetworkGateStorageError(
                    "shared GET intent not durable"))
                if stream is not None:
                    _run_gate_cleanup(stream.close, 'shared GET intent close failed', primary=failure)
                    if identity is not None and not _cleanup_unverified(failure):
                        # No bytes could have gone on the wire. If unlink also
                        # fails, the exact initial record is recoverable.
                        self._finish_failed_get(identity, failure)
                raise failure from None

    def _release_lease(self, identity):
        key = self.inflight_path, identity
        lease = _LIVE_GET_LEASES.get(key)
        if lease is not None:
            lease.stream.close()
            del _LIVE_GET_LEASES[key]

    def _finish_inflight(self, identity):
        with pending_refusal_check("shared"):
            try:
                if _file_identity(self.inflight_path) != identity:
                    raise ManagedNetworkGateStorageError("shared GET intent replaced")
                self._release_lease(identity)
                self.inflight_path.unlink()
            except (OSError, ManagedNetworkGateStorageError) as error:
                record_gate_refusal()
                failure = _gate_cleanup_failure("shared GET completion not durable", authority='shared', error=error)
                if failure is error:
                    raise
                raise failure from None

    def snapshot(self):
        state = super().snapshot()
        if not state.blocked:
            self._no_inflight()
        return state

    def _write_response_evidence(self, identity, suffix, error):
        lease = _LIVE_GET_LEASES[self.inflight_path, identity]

        def record():
            if lease.suffix == suffix:
                return
            if _file_identity(self.inflight_path) != identity:
                raise ManagedNetworkGateStorageError('shared GET intent replaced')
            # An optional body classification replaces one byte. A short
            # write leaves the previous complete record intact.
            stream = lease.stream
            stream.seek(len(lease.header))
            if stream.write(suffix) != 1:
                raise OSError('observed STOP record short write')
            os.fsync(stream.fileno())
            lease.suffix = suffix

        _run_gate_cleanup(record, 'observed shared STOP record unavailable', primary=error)
        if _cleanup_unverified(error):
            lease.retain = True

    def _record_observed_stop(self, identity, error):
        lease = _LIVE_GET_LEASES[self.inflight_path, identity]
        lease.status = error.status_code
        self._write_response_evidence(identity, _STOP_SUFFIXES[error.status_code], error)

    @contextmanager
    def _inflight(self, *, confirming=False, recoverable_read=False):
        from .native_get_drain import owns_shared_get
        with owns_shared_get(), self._owned_inflight(
                confirming=confirming, recoverable_read=recoverable_read) as identity:
            yield identity

    @contextmanager
    def _owned_inflight(self, *, confirming=False, recoverable_read=False):
        identity = (self._begin_inflight(recoverable_read=True) if recoverable_read else self._begin_inflight())
        lease = _LIVE_GET_LEASES[self.inflight_path, identity]

        def observe(status, *, deferred):
            if deferred:
                uncertain = SharedGetOutcomeUncertain()
                self._write_response_evidence(identity, _DEFERRED_STOP_SUFFIXES[status], uncertain)
                if _cleanup_unverified(uncertain):
                    raise uncertain
            elif confirming or durable_stop_status(status):
                rejected = HTTPStatusRejected(status)
                self._record_observed_stop(identity, rejected)
                if _cleanup_unverified(rejected):
                    # Do not wait for headers if the SQLite fallback is needed.
                    raise rejected

        token = _HTTP_STOP_OBSERVER.set(observe)
        def release():
            if not (lease.retain or lease.pending_single_work_403):
                self._release_lease(identity)

        with _gate_cleanup(release, 'shared GET intent close failed', authority='shared'):
            try:
                yield identity
            finally:
                _HTTP_STOP_OBSERVER.reset(token)

    def _finish_failed_get(self, identity, error):
        _run_gate_cleanup(lambda: self._finish_inflight(identity),
                          'shared GET completion not durable', primary=error)

    def _settle_failed_get(self, identity, error):
        lease = _LIVE_GET_LEASES[self.inflight_path, identity]
        if _cleanup_unverified(error):
            lease.retain = True
        if lease.retain or (isinstance(error, ManagedNetworkGateStorageError)
                            and not isinstance(error, StaleCredentialReader)):
            return None
        if (getattr(error, 'stop_status_unverified', False)
                or (isinstance(error, HTTPStatusRejected) and not 200 <= error.status_code <= 599)):
            uncertain = SharedGetOutcomeUncertain()
            _attach_gate_cleanup(error, uncertain)
            return uncertain
        self._finish_failed_get(identity, error)
        return None

    def _classify_single_work_403(self, identity, lease, error, breaker):
        if (breaker is None or lease.suffix != _DEFERRED_STOP_SUFFIXES[403]
                or lease.status is not None or _cleanup_unverified(error)
                or getattr(error, 'stop_status_unverified', False)):
            return
        if getattr(error, '_single_work_403_incomplete', False):
            # The status was durable but the body outcome is unknown. Release
            # the lease and leave its deferred record for restart recovery.
            raise SharedGetOutcomeUncertain() from None
        if not error.single_work_denied or breaker.record(403):
            error.single_work_denied = False
            return
        # Keep the durable fence and its lease across both gate unlocks
        # and the outer transport's owner cleanup.
        lease.pending_single_work_403 = True
        error._single_work_403_intent = identity
        error._single_work_403_allowed = breaker

    def _settle_single_work_403(self, error):
        identity = error._single_work_403_intent
        with _report_stop_authority('shared'), gate_refusal_scope(self):
            if is_single_work_denial(error):
                completed = False
                try:
                    with self._exclusive():
                        self._finish_inflight(identity)
                        completed = True
                except ManagedNetworkGateStorageError as failure:
                    if completed:
                        # The GET was settled before this separate lock's
                        # teardown. Report the storage fault to its caller.
                        raise
                    _attach_gate_cleanup(error, failure)
                else:
                    return

            lease = _LIVE_GET_LEASES.get((self.inflight_path, identity))
            if lease is not None:
                # Publish confirmed 403 evidence before releasing the lease,
                # even if the subsequent SQLite STOP cannot be written.
                observed = HTTPStatusRejected(403)
                self._record_observed_stop(identity, observed)
                _carry_gate_cleanup(observed, error)
                if not lease.retain:
                    _run_gate_cleanup(lambda: self._release_lease(identity),
                                      'shared GET intent close failed', primary=error)

    def request(self):
        # Existing callers include POST and must never get the read-only proof.
        return self._request()

    def _plain_read_request(self):
        return self._request(recoverable_read=True)

    @contextmanager
    def _request(self, *, recoverable_read=False):
        def settled_stop(error):
            # Keep the intent until the observed STOP has been committed.
            if error.status_code == 401 and not _cleanup_unverified(error):
                self._finish_failed_get(identity, error)

        from .native_get_drain import owns_shared_get
        with (owns_shared_get(), super().request(after_stop=settled_stop),
              self._inflight(recoverable_read=recoverable_read) as identity):
            lease = _LIVE_GET_LEASES[self.inflight_path, identity]
            breaker = _SINGLE_WORK_403.get()
            try:
                yield
                if lease.status is not None:
                    raise HTTPStatusRejected(lease.status)
            except BaseException as error:
                rejected = error
                if isinstance(error, HTTPError):
                    rejected = _http_gate_rejection(error)
                elif isinstance(error, ManagedNetworkStopped):
                    if error.status_code not in STOP_STATUSES:
                        raise ManagedNetworkGateStorageError("unknown raw shared STOP") from None
                    rejected = _carry_gate_cleanup(error, HTTPStatusRejected(error.status_code))
                if lease.status is not None and lease.status != getattr(rejected, 'status_code', None):
                    primary = _carry_gate_cleanup(rejected, HTTPStatusRejected(lease.status))
                    primary.cleanup_failed = _cleanup_unverified(rejected)
                    rejected = primary
                if isinstance(rejected, HTTPStatusRejected):
                    status = rejected.status_code
                    if status == 403:
                        self._classify_single_work_403(identity, lease, rejected, breaker)
                    elif breaker is not None:
                        breaker.record(status)
                    record_request_rate_stop(status, cleanup_failed=_cleanup_unverified(rejected), error=rejected)
                elif breaker is not None and getattr(rejected, '_single_work_get_sent', False):
                    # A send with no HTTP outcome still occupies the rolling
                    # window. It cannot establish the 200 that resets the streak.
                    breaker.record(None)
                if isinstance(rejected, HTTPStatusRejected) and durable_stop_status(rejected.status_code, error=rejected):
                    if (self.inflight_path, identity) in _LIVE_GET_LEASES:
                        self._record_observed_stop(identity, rejected)
                elif not single_work_403_was_allowed(rejected):
                    from .pixiv_write_client import WriteValidationError
                    from .request_policy import _SerialGetNotSent
                    if (isinstance(rejected, (PixivReadError, TimeoutError, WriteValidationError, _SerialGetNotSent))
                            or _cleanup_unverified(rejected)):
                        self._settle_failed_get(identity, rejected)
                if rejected is error:
                    raise
                raise rejected from None
            else:
                self._finish_inflight(identity)
                if breaker is not None:
                    breaker.record(200)


def _validate_presend_archive(archive, expected):
    _reject_links(archive)
    old = _file_identity(archive)
    with archive.open('r+b', buffering=0) as stream:
        info = os.fstat(stream.fileno())
        body = stream.read(len(expected) + 1)
        if (old != (info.st_dev, info.st_ino) or _file_identity(archive) != old
                or archive.stat().st_mtime_ns != info.st_mtime_ns or body != expected):
            raise ManagedNetworkGateStorageError('pre-dispatch read archive not verified')
        os.fsync(stream.fileno())
    return old


def _publish_presend_record(destination, data):
    # A short write/failed rename leaves only a staging file, not a valid
    # producer receipt or a reason to remove the active marker.
    stage = destination.with_name('.presend-stage-' + uuid4().hex)
    _reject_links(stage)
    _reject_links(destination)
    with stage.open('xb', buffering=0) as stream:
        if stream.write(data) != len(data):
            raise OSError('pre-dispatch durable record short write')
        os.fsync(stream.fileno())
    _archive_presend_atomic(stage, destination)
    return _validate_presend_archive(destination, data)


def _archive_presend_atomic(source, archive):
    # Same sealed directory, never replace a prior record.
    if os.name == 'nt':
        move = ctypes.WinDLL('kernel32', use_last_error=True).MoveFileExW
        move.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
        move.restype = wintypes.BOOL
        if not move(str(source), str(archive), 0x8):  # MOVEFILE_WRITE_THROUGH
            raise OSError(ctypes.get_last_error(), 'pre-dispatch archive rename failed')
    else:
        from .managed_stop_migration import _rename_atomic_new
        _rename_atomic_new(source, archive)
        fd = os.open(archive.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _file_pair(value):
    if (type(value) is not list or len(value) != 2
            or any(type(i) is not int or i < 0 for i in value)):
        raise ManagedNetworkGateStorageError("shared owner file identity invalid")
    return tuple(value)


def _readonly_owner_json(path: Path) -> dict:
    _reject_links(path)
    try:
        if not path.is_file() or path.stat().st_size > 4096:
            raise ManagedNetworkGateStorageError("shared owner marker unavailable")
        stream = path.open("rb")
        with _gate_cleanup(stream.close, 'shared STOP owner marker close failed', authority='shared'):
            data = stream.read(4097)
        if len(data) > 4096:
            raise ManagedNetworkGateStorageError("shared owner marker too large")
        def unique_pairs(pairs):
            result = {}
            for k, v in pairs:
                if k in result:
                    raise ManagedNetworkGateStorageError("duplicate shared owner marker key")
                result[k] = v
            return result
        marker = json.loads(data.decode("utf-8"), object_pairs_hook=unique_pairs)
        if (type(marker) is not dict
                or set(marker) != {"schema", "state", "root_identity", "gate_identity", "lock_identity", "history_proof"}
                or marker["schema"] not in (_OWNER_SCHEMA, _STARTUP_OWNER_SCHEMA)
                or marker["state"] != "sealed"
                or type(marker["history_proof"]) is not str
                or len(marker["history_proof"]) != 64
                or any(c not in "0123456789abcdef" for c in marker["history_proof"])):
            raise ManagedNetworkGateStorageError("shared owner migration proof missing")
        return marker
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError) as error:
        record_gate_refusal("shared")
        raise _carry_gate_cleanup(error, ManagedNetworkGateStorageError(
            "shared owner marker unreadable")) from None


class ManagedUserNetworkStopScope:
    """Open an existing sealed owner; never create or reset its STOP database."""

    def __init__(self, owner_root: Path):
        root = Path(owner_root)
        from .test_owner_runtime import require_inside
        require_inside(root)
        if not root.is_absolute() or root == root.parent:
            raise ManagedNetworkGateStorageError("absolute shared owner required")
        _reject_links(root)
        if not root.is_dir():
            raise ManagedNetworkGateStorageError("shared owner migration required")
        marker = _readonly_owner_json(root / _OWNER_FILE)
        database = root / _GATE_FILE
        lock = root / (_GATE_FILE + ".lock")
        # Check the sealed identities BEFORE constructing ManagedNetworkStopGate:
        # its legacy standalone constructor can initialize an absent DB+lock.
        # A seal that remains after loss of both files must not be reset.
        if (_file_pair(marker["root_identity"]) != _file_identity_directory(root)
                or _file_pair(marker["gate_identity"]) != _file_identity(database)
                or _file_pair(marker["lock_identity"]) != _file_identity(lock)):
            raise ManagedNetworkGateStorageError("shared STOP owner identity changed")
        gate = ManagedUserNetworkStopGate(database)
        if (gate._database_identity != _file_pair(marker["gate_identity"])
                or gate._lock_identity != _file_pair(marker["lock_identity"])):
            raise ManagedNetworkGateStorageError("shared STOP gate replaced")
        self.root = root
        self.gate = gate
        self._root_identity = _file_pair(marker["root_identity"])
        self._gate_identity = _file_pair(marker["gate_identity"])
        self._lock_identity = _file_pair(marker["lock_identity"])
        self._owner_schema = marker['schema']
        self._history_proof = marker['history_proof']
        from .managed_network_stop_startup import check_startup_provenance
        check_startup_provenance(self)

    @_report_stop_authority('shared')
    def _check_owner(self):
        with gate_refusal_scope(self.gate), _gate_storage_io("shared STOP owner unavailable"):
            from .managed_network_stop_startup import check_startup_provenance
            check_startup_provenance(self)
            marker = _readonly_owner_json(self.root / _OWNER_FILE)
            if (marker['schema'] != self._owner_schema
                    or marker['history_proof'] != self._history_proof
                    or _file_pair(marker["root_identity"]) != self._root_identity
                    or _file_identity_directory(self.root) != self._root_identity
                    or _file_pair(marker["gate_identity"]) != self._gate_identity
                    or _file_pair(marker["lock_identity"]) != self._lock_identity
                    or _file_identity(self.gate.path) != self._gate_identity
                    or _file_identity(self.gate.lock_path) != self._lock_identity):
                raise ManagedNetworkGateStorageError("shared STOP owner changed")

    def create_reader(self, cookie_path, *, transport=None):
        from .managed_network_stop_reader import create_exact_managed_read_client
        self._check_owner()
        generation = ManagedNetworkStopGate.snapshot(self.gate).revision // 2
        client = create_exact_managed_read_client(cookie_path, self.gate, transport=transport)
        try:
            # The transport must be checked at every GET, not just creation.
            original = client._transport
            original.shared_generation = generation
            sealed = _SealedOwnerTransport(self, original)
            from .managed_network_stop_cdn_batch import ParallelCdnRequests
            sealed.cdn = ParallelCdnRequests(sealed, original.transport, self.gate,
                                             validate_owner=self._check_owner)
            client._transport = sealed
            return client
        except BaseException as error:
            _run_gate_cleanup(client.close, 'managed reader close failed', primary=error, authority='shared')
            raise

    def require_allowed(self):
        with _report_stop_authority('shared'), gate_refusal_scope(self.gate):
            self._check_owner()
            self.gate.require_allowed()

    def _recovery_plan_locked(self, *, require_presend=False, include_stopped=False):
        """Inspect an abandoned intent only while holding the ordinary GET lock."""
        self._check_owner()
        with self.gate._connection_locked() as conn:
            state = self.gate._read_locked(conn)
            def stopped():
                error = ManagedNetworkStopped(state.status_code)
                error.gate_revision = state.revision
                return error
            if require_presend and state.blocked:
                return None
            if not include_stopped and state.status_code in (403, 429):
                raise stopped()
        plan = self._inspect_inflight_locked(state, require_presend=require_presend,
                                             include_stopped=include_stopped)
        if plan is None and state.blocked:
            raise stopped()
        return plan

    def _inspect_inflight_locked(self, state, *, require_presend=False, for_auth=False,
                                 include_stopped=False):
        path = self.gate.inflight_path
        _reject_links(path)
        with _gate_storage_io('shared GET intent unavailable'):
            try:
                path.lstat()
            except FileNotFoundError:
                return None
        try:
            identity = _file_identity(path)
            if (path, identity) in _LIVE_GET_LEASES:
                raise ManagedNetworkGateBusy('shared GET cleanup still owned by a live process')
            with path.open('rb') as stream:
                try:
                    _set_stop_byte_lock(stream, lock=True)
                except OSError as error:
                    if _byte_lock_contended(error):
                        raise ManagedNetworkGateBusy('shared GET cleanup still owned by a live process') from None
                    raise
                info = os.fstat(stream.fileno())
                marker = stream.read(_MAX_GET_RECORD_BYTES + 1)
                if (info.st_dev, info.st_ino) != identity:
                    raise ManagedNetworkGateStorageError('shared GET intent changed')
                observed = _OBSERVED_STOP_RECORDS.get(marker)
                producer = None
                if for_auth:
                    # Only a complete response matching the committed STOP is
                    # known. Pending, deferred and failed commits stay fenced.
                    if observed not in (403, 429) or observed != state.status_code:
                        raise SharedGetOutcomeUncertain()
                elif require_presend:
                    nonce = _presend_nonce(marker)
                    if nonce is None:
                        return None
                    producer = _read_bound_presend_receipt(self.gate, nonce, identity, state.revision)
                    if producer is None:
                        return None
                else:
                    if observed in (403, 429):
                        # Matching committed responses already have an auth path.
                        if not include_stopped or observed == state.status_code:
                            raise ManagedNetworkStopped(observed, authority='shared')
                    elif marker not in _ACKNOWLEDGEABLE_GET_RECORDS:
                        raise ManagedNetworkGateStorageError('shared GET outcome was not classified')
            if (_file_identity(path) != identity or path.stat().st_mtime_ns != info.st_mtime_ns):
                raise ManagedNetworkGateStorageError('shared GET intent changed')
            status = state.status_code if state.status_code in (403, 429) else observed or state.status_code
            return SharedGetRecoveryPlan(identity, info.st_mtime_ns, state.revision,
                                         status, marker, producer)
        except OSError:
            raise ManagedNetworkGateStorageError('shared GET intent unavailable') from None

    def archive_abandoned_presend_read(self):
        """Startup-only retirement of one proven unsent read. Never dispatch."""
        if not self.gate._has_inflight():
            return False
        with self.gate._exclusive(wait_for_cdn=False):
            plan = self._recovery_plan_locked(require_presend=True)
            if plan is None:
                return False
            nonce = _presend_nonce(plan.marker)
            archive = self.root / ('abandoned-presend-read-' + nonce + '.v1')
            _reject_links(archive)
            with _gate_storage_io('pre-dispatch read archive unavailable'):
                # Keep the active marker throughout archive publication and
                # readback, including across a process crash or old startup.
                if not archive.exists():
                    _publish_presend_record(archive, plan.marker)
                _validate_presend_archive(archive, plan.marker)
                if self._recovery_plan_locked(require_presend=True) != plan:
                    raise ManagedNetworkGateStorageError('pre-dispatch read evidence changed')
                # The durable producer receipt and verified archive survive.
                # This is the only operation that retires the active fence.
                self.gate.inflight_path.unlink()
            return True

    def preview_uncertain_get_recovery(self, *, include_stopped=False):
        # An active GET holds this same cross-process lock: it cannot be
        # mistaken for an abandoned intent, even by a second app instance.
        with self.gate._exclusive(wait_for_cdn=False):
            return self._recovery_plan_locked(include_stopped=include_stopped)

    def auth_stop_available(self):
        """Read-only settings hint. Confirmation repeats this check under both locks."""
        with self.gate._exclusive(wait_for_cdn=False):
            self._check_owner()
            state = self.gate._snapshot_locked()
            self._inspect_inflight_locked(state, for_auth=True)
            return state.blocked

    def recover_uncertain_get(self, plan, *, confirmed=False):
        if type(plan) is not SharedGetRecoveryPlan or confirmed is not True:
            raise ValueError('explicit shared GET recovery confirmation required')
        with self.gate._exclusive(wait_for_cdn=False):
            if self._recovery_plan_locked(include_stopped=plan.stop_status in (403, 429)) != plan:
                raise ManagedNetworkGateStorageError('shared GET recovery preview changed')
            self._check_owner()
            if plan.observed_status is not None:
                # Commit only a recorded response. A pending/deferred marker
                # says nothing about the outcome and cannot change the latch.
                self.gate._trip_locked(plan.observed_status)
            self._archive_get_locked()

    def _archive_get_locked(self):
        # Retain the no-secret evidence. No sends and no clearing STOP here.
        archive = self.root / ('acknowledged-get-' + uuid4().hex + '.v1')
        _reject_links(archive)
        with _gate_storage_io('shared GET recovery destination unavailable'):
            if archive.exists():
                raise ManagedNetworkGateStorageError('shared GET recovery destination exists')
        try:
            os.rename(self.gate.inflight_path, archive)
        except OSError:
            raise ManagedNetworkGateStorageError('shared GET recovery not completed') from None
        self.gate._no_inflight()

    def admit_job(self, job) -> bool:
        from .job_service import JobAdmissionDeferred
        from .home_verification import require_open
        require_open()
        try:
            self.require_allowed()
            return True
        except ManagedNetworkStopped:
            return False
        except ManagedNetworkGateBusy:
            raise JobAdmissionDeferred("shared stop admission pending") from None


class _SealedOwnerTransport(_GatedReadTransport):
    __slots__ = ("scope", "transport", "cdn")
    resource_authority = 'shared'

    def __init__(self, scope, transport):
        self.scope, self.transport = scope, transport
        self.cdn = None

    @property
    def _notice_gates(self):
        return None, self.scope.gate

    @contextmanager
    def _admission_owner_checks(self, *, confirming=False):
        from .managed_network_stop_startup import selected_history_guard
        with _report_stop_authority('shared'):
            self.scope._check_owner()
            with selected_history_guard(self.scope, transfer_stop=not confirming):
                yield

    def _require_generation(self, local_revision, shared_revision=None):
        self.transport._require_generation(local_revision, shared_revision)

    def __call__(self, request, timeout, limit, deadline):
        from .managed_network_stop_gate import _serial_stop_turn

        with _serial_stop_turn(), self._admission_owner_checks():
            return self.transport(request, timeout, limit, deadline)


@_gate_storage_io("shared owner directory unavailable")
def _file_identity_directory(root: Path):
    _reject_links(root)
    stat = root.stat()
    if not root.is_dir() or not stat.st_ino:
        raise ManagedNetworkGateStorageError("shared owner directory identity invalid")
    return (stat.st_dev, stat.st_ino)


def _windows_local_app_data() -> Path:
    if sys.platform != "win32":
        raise ManagedNetworkGateStorageError("Windows shared STOP owner unavailable")

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8),
        ]

    # FOLDERID_LocalAppData = F1B32785-6FBA-4FCF-9D55-7B8E7F157091
    guid = GUID(0xF1B32785, 0x6FBA, 0x4FCF,
                (ctypes.c_ubyte * 8)(0x9D, 0x55, 0x7B, 0x8E, 0x7F, 0x15, 0x70, 0x91))
    value = ctypes.c_wchar_p()
    shell = ctypes.windll.shell32
    shell.SHGetKnownFolderPath.argtypes = [ctypes.POINTER(GUID), wintypes.DWORD,
                                          wintypes.HANDLE, ctypes.POINTER(ctypes.c_wchar_p)]
    shell.SHGetKnownFolderPath.restype = ctypes.c_long
    hr = shell.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(value))
    if hr != 0 or not value.value:
        raise ManagedNetworkGateStorageError("Windows shared STOP owner unavailable")
    try:
        path = Path(value.value)
        _reject_links(path)
        return path
    finally:
        ctypes.windll.ole32.CoTaskMemFree(ctypes.cast(value, ctypes.c_void_p))


def shared_owner_root() -> Path:
    from .test_owner_runtime import owner_root
    selected = owner_root()
    return selected if selected is not None else (_windows_local_app_data() / "PixivVault-NiceGUI" / "managed-pixiv-get-stop-v1")


def open_existing_windows_user_stop() -> ManagedUserNetworkStopScope:
    """Only product entry; no path input, auto-initialize or auto-unlock."""
    root = shared_owner_root()
    try:
        _reject_links(root)
        root.lstat()
    except FileNotFoundError:
        raise SharedStopOwnerAbsent('shared STOP owner absent') from None
    except OSError:
        raise ManagedNetworkGateStorageError('shared STOP owner unavailable') from None
    return ManagedUserNetworkStopScope(root)
