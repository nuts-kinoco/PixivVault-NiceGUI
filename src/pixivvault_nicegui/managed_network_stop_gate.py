"""Durable fail-closed managed GET gate.

Persist a status and revision, plus a comparison digest when the account
behind a durable denial is known. Never persist the raw UID or credential.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum
import errno
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import stat
from threading import Condition, RLock, local
from time import monotonic, sleep, time
from urllib.error import HTTPError
from weakref import WeakValueDictionary

from .gate_refusal_state import gate_refusal_scope, pending_refusal_check, record_gate_refusal
from .owned_https import STOP_STATUSES
from .pixiv_read_client import HTTPStatusRejected, PixivReadError, ResponseRejected
from .retry_after import _SHAFT, observe_retry_after, retry_owner


_APP_ID = 0x50564E53
_VERSION = 1
_RECOVERABLE_VERSION = 2
_ACCOUNT_VERSION = 3
_RETRY_VERSION = 4
_PIXIV_WAIT = ('retry_wall', 'retry_tick', 'retry_delay')
_SHAFT_WAIT = ('shaft_wall', 'shaft_tick', 'shaft_delay')
_RETRY_COLUMNS = _PIXIV_WAIT + _SHAFT_WAIT
_GATE_SCHEMA = (
    "CREATE TABLE gate (id INTEGER PRIMARY KEY CHECK(id=1),"
    " blocked INTEGER NOT NULL CHECK(blocked IN (0,1)),"
    " status INTEGER, revision INTEGER NOT NULL)"
)
_THREAD_LOCK = RLock()
_THREAD_LOCK_TIMEOUT_SECONDS = 0.5
_STOP_TURN = Condition()
_STOP_TURN_LOCAL = local()
_SERIAL_STOP_ENTRIES = 0
_DISPLAY_STOP_ACTIVE = False
_RESOURCE_AUTHORITY = ContextVar('gate_resource_authority', default=None)
_STOP_ACCOUNT = ContextVar('stop_account_tag', default=None)


def _account_tag(uid):
    return None if uid is None else sha256(b'pixivvault-stop-v1\0' + str(uid).encode('ascii')).digest()


@contextmanager
def _stop_account(tag):
    token = _STOP_ACCOUNT.set(tag)
    try:
        yield
    finally:
        _STOP_ACCOUNT.reset(token)


if os.name == 'nt':
    import ctypes
    from ctypes import wintypes
    import msvcrt

    class _Overlapped(ctypes.Structure):
        _fields_ = [('internal', ctypes.c_size_t), ('internal_high', ctypes.c_size_t),
                    ('offset', wintypes.DWORD), ('offset_high', wintypes.DWORD),
                    ('event', wintypes.HANDLE)]

    _kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    _create_file = _kernel.CreateFileW
    _create_file.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                             wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    _create_file.restype = wintypes.HANDLE
    _close_handle = _kernel.CloseHandle
    _close_handle.argtypes = (wintypes.HANDLE,)
    _close_handle.restype = wintypes.BOOL
    _read_file = _kernel.ReadFile
    _read_file.argtypes = (wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                           ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p)
    _read_file.restype = wintypes.BOOL
    _lock_file = _kernel.LockFileEx
    _lock_file.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                           wintypes.DWORD, ctypes.POINTER(_Overlapped))
    _lock_file.restype = wintypes.BOOL
    _unlock_file = _kernel.UnlockFileEx
    _unlock_file.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                             ctypes.POINTER(_Overlapped))
    _unlock_file.restype = wintypes.BOOL
else:
    import fcntl


def _open_existing_stop_lock(path):
    if os.name != 'nt':
        try:
            return path.open('r+b')
        except OSError:
            record_gate_refusal()
            raise
    # OPEN_EXISTING, read/write and normal read/write sharing. Open the link
    # itself if a reparse point raced the preceding path validation.
    handle = _create_file(str(path), 0xC0000000, 3, None, 3, 0x00200080, None)
    if handle == ctypes.c_void_p(-1).value:
        code = ctypes.get_last_error()
        record_gate_refusal()
        raise ctypes.WinError(code)
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY | os.O_NOINHERIT)
    except BaseException as error:
        record_gate_refusal()
        def close_handle():
            if not _close_handle(handle):
                raise ctypes.WinError(ctypes.get_last_error())
        _run_gate_cleanup(close_handle, "managed gate handle close failed", primary=error)
        raise
    try:
        return os.fdopen(fd, 'r+b')
    except BaseException as error:
        record_gate_refusal()
        _run_gate_cleanup(lambda: os.close(fd), "managed gate descriptor close failed",
                          primary=error)
        raise


def _lock_open_contended(error):
    return getattr(error, 'winerror', None) == 32  # ERROR_SHARING_VIOLATION


def _read_gate_probe_bytes(stream, length):
    if os.name != 'nt':
        return stream.read(length)
    # The CRT can flatten ERROR_LOCK_VIOLATION to EACCES. Keep the Win32
    # error so the notice can distinguish contention from access denial.
    data = ctypes.create_string_buffer(length)
    read = wintypes.DWORD()
    if not _read_file(msvcrt.get_osfhandle(stream.fileno()), data, length, ctypes.byref(read), None):
        raise ctypes.WinError(ctypes.get_last_error())
    return data.raw[:read.value]


def _probe_inflight_parent(path):
    if os.name != 'nt':
        return
    # FILE_ADD_FILE, normal read/write/delete sharing, OPEN_EXISTING,
    # FILE_FLAG_BACKUP_SEMANTICS (open directory) | FILE_FLAG_OPEN_REPARSE_POINT.
    handle = _create_file(str(path), 2, 7, None, 3, 0x02200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    if not _close_handle(handle):
        raise ctypes.WinError(ctypes.get_last_error())


def _set_stop_byte_lock(stream, *, lock):
    """Exclusively lock the first byte without waiting, or release that byte."""
    if os.name == 'nt':
        handle = msvcrt.get_osfhandle(stream.fileno())
        position = ctypes.byref(_Overlapped())
        if lock:
            # LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY
            success = _lock_file(handle, 3, 0, 1, 0, position)
        else:
            success = _unlock_file(handle, 0, 1, 0, position)
        if not success:
            code = ctypes.get_last_error()
            record_gate_refusal()
            raise ctypes.WinError(code)
    else:
        flags = (fcntl.LOCK_EX | fcntl.LOCK_NB) if lock else fcntl.LOCK_UN
        try:
            fcntl.flock(stream.fileno(), flags)
        except OSError:
            record_gate_refusal()
            raise


def _set_cdn_turn_byte(stream, offset, *, lock, shared=False):
    """Use Windows byte ranges beyond the sentinel without changing the file."""
    handle = msvcrt.get_osfhandle(stream.fileno())
    position = ctypes.byref(_Overlapped(offset=offset))
    if lock:
        if _lock_file(handle, 1 if shared else 3, 0, 1, 0, position):
            return True
        error = ctypes.WinError(ctypes.get_last_error())
        if _byte_lock_contended(error):
            return False
    else:
        if _unlock_file(handle, 0, 1, 0, position):
            return True
        error = ctypes.WinError(ctypes.get_last_error())
    record_gate_refusal()
    raise error


@contextmanager
def _stop_file_turn(stream, *, wait_for_cdn=True):
    """Prefer queued serial opens over the next Windows display batch."""
    if os.name != 'nt' or not wait_for_cdn:
        yield False
        return
    from .request_policy import serial_get_checkpoint

    # Neither range intersects the original sentinel or a buffered read of it.
    active, priority = 1 << 30, (1 << 30) + 1
    display = getattr(_STOP_TURN_LOCAL, 'kind', None) == 'display'
    waited = False
    while True:
        if _set_cdn_turn_byte(stream, priority, lock=True, shared=not display):
            with _gate_cleanup(lambda: _set_cdn_turn_byte(stream, priority, lock=False),
                               'managed gate turn unlock failed', recheckable=False):
                if not display:
                    while not _set_cdn_turn_byte(stream, active, lock=True, shared=True):
                        waited = True
                        serial_get_checkpoint()
                        sleep(.01)
                    with _gate_cleanup(lambda: _set_cdn_turn_byte(stream, active, lock=False),
                                       'managed gate admission unlock failed', recheckable=False):
                        yield waited
                    return
                if _set_cdn_turn_byte(stream, active, lock=True):
                    # The checked handle close drops the marker after durable
                    # intent cleanup, including on process exit.
                    yield waited
                    return
                # Let a serial contender register while this display batch waits.
        waited = True
        if not display:
            serial_get_checkpoint()
        sleep(.01)


def _acquire_stop_byte_after_turn(stream, waited):
    from .request_policy import explicit_gate_is_waiting, serial_get_checkpoint
    if waited or explicit_gate_is_waiting():

        # A peer that queued during the same display batch may already be
        # completing a serial GET. Retain priority so a new batch cannot cut in.
        def acquire():
            if os.name == 'nt':
                return _set_cdn_turn_byte(stream, 0, lock=True)
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except OSError as error:
                if _byte_lock_contended(error):
                    return False
                raise
        while not acquire():
            serial_get_checkpoint()
            sleep(.01)
    else:
        _set_stop_byte_lock(stream, lock=True)


class ManagedNetworkStopped(PixivReadError):
    def __init__(self, status_code: int, *, authority: str | None = None):
        record_gate_refusal(authority or _RESOURCE_AUTHORITY.get())
        self.status_code = status_code
        self.authority = authority
        # PixivReadError.__init__ takes no message; preserve a safe numeric
        # reason while allowing LivePixivReadClient._get_once to propagate the
        # stop instead of converting it to a generic TransportFailed.
        Exception.__init__(self, f"managed network stopped ({status_code})")


class ManagedNetworkGateStorageError(PixivReadError):
    # A rejected GET is evidence about this request, not a committed STOP.
    observed_http_stop: int | None = None

    def __init__(self, message: str = "managed gate state unavailable", *, authority: str | None = None):
        record_gate_refusal(authority or _RESOURCE_AUTHORITY.get())
        self.authority = authority
        # All callers supply fixed, non-sensitive messages. Propagate the
        # storage failure across the production GET boundary without fallback.
        Exception.__init__(self, message)


class ManagedNetworkGateBusy(ManagedNetworkGateStorageError):
    """A local lock is contended; the durable STOP state is still unknown."""

    _known_stop: ManagedNetworkStopped | None = None

    def __init__(self, message="managed gate state unavailable", *, authority=None, lock_contended=False):
        super().__init__(message, authority=authority)
        self._lock_contended = lock_contended


class RetryAfterPending(ManagedNetworkGateBusy):
    """A timed refusal before dispatch, independent of the durable STOP."""

    def __init__(self, remaining):
        super().__init__('HTTP 429 Retry-After pending')
        self.remaining = remaining


def _retry_clocks():
    return time(), monotonic()


def _retry_remaining(conn, columns):
    """Called only after checking the v4 schema and single gate row."""
    due, target, delay = conn.execute(f'SELECT {",".join(columns)} FROM gate WHERE id=1').fetchone()
    if (any(type(value) is not float or value < 0 for value in (due, target, delay))
            or bool(due) != bool(target) or bool(target) != bool(delay) or target < delay):
        raise ManagedNetworkGateStorageError('invalid Retry-After state')
    if not delay:
        return None
    wall, tick = _retry_clocks()
    # Both clocks survive an application restart. If uptime reset, count
    # only time since boot. A wall-clock jump alone cannot expire a wait.
    if tick < target - delay:
        target = delay
    return max(0., due - wall, target - tick)


@contextmanager
def _gate_storage_io(message="managed gate state unavailable"):
    """Classify local gate operations before they reach a transport boundary."""
    with pending_refusal_check(_RESOURCE_AUTHORITY.get()):
        try:
            yield
        except (OSError, ValueError, sqlite3.Error) as error:
            record_gate_refusal(_RESOURCE_AUTHORITY.get())
            raise _carry_gate_cleanup(error, ManagedNetworkGateStorageError(message)) from None


def _attach_gate_cleanup(primary, failure):
    primary.add_note(str(failure))
    primary.gate_cleanup_errors = (*getattr(primary, 'gate_cleanup_errors', ()), failure)


def _carry_gate_cleanup(source, target):
    for failure in getattr(source, 'gate_cleanup_errors', ()):
        _attach_gate_cleanup(target, failure)
    return target


def _gate_cleanup_failure(message, *, authority=None, recheckable=True, error=None):
    owner = authority or _RESOURCE_AUTHORITY.get()
    failure = (error if isinstance(error, ManagedNetworkGateStorageError)
               else ManagedNetworkGateStorageError(message, authority=owner))
    if failure.authority is None:
        failure.authority = owner
    failure.gate_cleanup_failure = True
    if not recheckable:
        failure.cleanup_unrecheckable = True
    return failure


def _run_gate_cleanup(action, message, *, primary=None, authority=None, recheckable=True):
    """Keep the primary outcome and attribute failure to the disposed resource."""
    with pending_refusal_check(authority or _RESOURCE_AUTHORITY.get()):
        try:
            action()
        except Exception as error:
            record_gate_refusal(authority or _RESOURCE_AUTHORITY.get())
            failure = _gate_cleanup_failure(message, authority=authority, recheckable=recheckable, error=error)
            if primary is None:
                if failure is error:
                    raise
                raise failure from None
            _attach_gate_cleanup(primary, failure)
            _carry_gate_cleanup(failure, primary)
            if isinstance(primary, HTTPStatusRejected) and primary.status_code == 429:
                # A close/unlock can make a bounded 429 terminal during unwind.
                # Publish it here, while the gate's thread exclusion is still held.
                from .request_policy import record_request_rate_stop
                record_request_rate_stop(429, cleanup_failed=True)
            if isinstance(primary, ManagedNetworkGateBusy) and primary._known_stop is not None:
                raise _carry_gate_cleanup(primary, primary._known_stop) from None


def _trip_before_admission(trip, stopped):
    """Retry transient transfer contention only before any teardown failure."""
    from .request_policy import known_stop_transfer
    with known_stop_transfer(), _stop_account(getattr(stopped, 'account_tag', _STOP_ACCOUNT.get())):
        return _trip_before_admission_guarded(trip, stopped)


def _trip_before_admission_guarded(trip, stopped):
    try:
        trip(stopped.status_code)
    except ManagedNetworkGateStorageError as failure:
        if (isinstance(failure, ManagedNetworkGateBusy)
                and not getattr(stopped, 'gate_cleanup_errors', ())
                and not getattr(failure, 'gate_cleanup_errors', ())):
            # Allow the existing bounded retry only if all outer cleanup
            # succeeds. A failed disposal must retain this known denial.
            failure._known_stop = stopped
            raise
        _attach_gate_cleanup(stopped, failure)
        _carry_gate_cleanup(failure, stopped)
    if getattr(stopped, 'gate_cleanup_errors', ()):
        raise stopped


def _http_gate_rejection(error: HTTPError):
    status = error.code
    primary = HTTPStatusRejected(status) if type(status) is int and 100 <= status <= 599 else ResponseRejected()
    _carry_gate_cleanup(error, primary)
    try:
        if status == 429:
            observe_retry_after(error.headers)
    except ManagedNetworkGateStorageError as failure:
        _attach_gate_cleanup(primary, failure)
    finally:
        _run_gate_cleanup(error.close, 'managed GET response close failed', primary=primary, recheckable=False)
    return primary


@contextmanager
def _gate_cleanup(action, message, *, authority=None, recheckable=True):
    owner = authority or _RESOURCE_AUTHORITY.get()
    try:
        yield
    except BaseException as primary:
        _run_gate_cleanup(action, message, primary=primary, authority=owner, recheckable=recheckable)
        raise
    else:
        _run_gate_cleanup(action, message, authority=owner, recheckable=recheckable)


@contextmanager
def _report_stop_authority(authority):
    """Bind an authority before acquiring resources in this scope."""
    token = _RESOURCE_AUTHORITY.set(authority)
    try:
        yield
    except BaseException as error:
        for failure in getattr(error, 'gate_cleanup_errors', ()):
            if failure.authority is None:
                failure.authority = authority
        if (isinstance(error, (ManagedNetworkStopped, ManagedNetworkGateStorageError))
                and error.authority is None):
            error.authority = authority
        raise
    finally:
        _RESOURCE_AUTHORITY.reset(token)


def _byte_lock_contended(error: OSError) -> bool:
    # Call only for the nonblocking lock syscall. Opening or reading a file
    # can also report EACCES and does not establish lock contention.
    if os.name == 'nt':
        return getattr(error, 'winerror', None) == 33  # ERROR_LOCK_VIOLATION
    return error.errno in (errno.EAGAIN, errno.EACCES)


@contextmanager
def _serial_stop_turn():
    """Queue before taking any gate lock that a display batch might hold."""
    from .request_policy import serial_get_checkpoint, serial_get_is_waiting

    global _SERIAL_STOP_ENTRIES
    if getattr(_STOP_TURN_LOCAL, 'kind', None) is not None:
        yield
        return
    with _STOP_TURN:
        _SERIAL_STOP_ENTRIES += 1
    try:
        waited = False
        poll = .05 if serial_get_is_waiting() else None
        while True:
            with _STOP_TURN:
                if not _DISPLAY_STOP_ACTIVE:
                    break
                waited = True
                _STOP_TURN.wait(poll)
            serial_get_checkpoint()
        _STOP_TURN_LOCAL.kind = 'drained' if waited else 'serial'
        yield
    finally:
        _STOP_TURN_LOCAL.kind = None
        with _STOP_TURN:
            _SERIAL_STOP_ENTRIES -= 1
            _STOP_TURN.notify_all()


def _serial_stop_pending():
    with _STOP_TURN:
        return _SERIAL_STOP_ENTRIES != 0


@contextmanager
def _display_stop_turn():
    global _DISPLAY_STOP_ACTIVE
    with _STOP_TURN:
        _STOP_TURN.wait_for(lambda: not (_DISPLAY_STOP_ACTIVE or _SERIAL_STOP_ENTRIES))
        _DISPLAY_STOP_ACTIVE = True
    _STOP_TURN_LOCAL.kind = 'display'
    try:
        yield
    finally:
        _STOP_TURN_LOCAL.kind = None
        with _STOP_TURN:
            _DISPLAY_STOP_ACTIVE = False
            _STOP_TURN.notify_all()


@contextmanager
def _bounded_thread_lock(*, wait_for_cdn=True):
    """Fail closed rather than freezing a job/control lock behind a slow GET.

    A fatal HTTP result remains serialized and durable before a later request
    can enter. Temporary contention never clears or changes the stored latch.
    """
    from .request_policy import (
        LOCAL_READ_GATE_WAIT_SECONDS, explicit_gate_is_waiting, local_read_gate_is_waiting,
        save_gate_is_waiting, serial_get_checkpoint, serial_get_is_waiting,
    )

    with _serial_stop_turn() if wait_for_cdn else nullcontext():
        with pending_refusal_check():
            # Every operation already waiting on this batch gets its serial
            # turn. Keep the existing refusal bound for ordinary contention.
            drained = wait_for_cdn and getattr(_STOP_TURN_LOCAL, 'kind', None) == 'drained'
            timeout = -1 if drained else _THREAD_LOCK_TIMEOUT_SECONDS
            if (drained and serial_get_is_waiting()) or (wait_for_cdn and explicit_gate_is_waiting()):
                while not _THREAD_LOCK.acquire(timeout=.05):
                    serial_get_checkpoint()
            elif wait_for_cdn and save_gate_is_waiting():
                end = monotonic() + timeout
                while not _THREAD_LOCK.acquire(timeout=max(0, min(.05, end - monotonic()))):
                    serial_get_checkpoint()
                    if monotonic() >= end:
                        raise ManagedNetworkGateBusy("managed gate thread lock unavailable", lock_contended=True)
            elif wait_for_cdn and local_read_gate_is_waiting():
                # Wait for an ordinary peer in this process before taking
                # the original OS lock/STOP path. Do not retry a request.
                end = monotonic() + LOCAL_READ_GATE_WAIT_SECONDS
                while not _THREAD_LOCK.acquire(timeout=max(0, min(.05, end - monotonic()))):
                    serial_get_checkpoint()
                    if monotonic() >= end:
                        raise ManagedNetworkGateBusy("managed gate thread lock unavailable", lock_contended=True)
            elif not _THREAD_LOCK.acquire(timeout=timeout):
                raise ManagedNetworkGateBusy("managed gate thread lock unavailable", lock_contended=True)
        with _gate_cleanup(_THREAD_LOCK.release, 'managed gate thread lock release failed', recheckable=False):
            if wait_for_cdn and (explicit_gate_is_waiting() or local_read_gate_is_waiting()):
                serial_get_checkpoint()
            yield


@dataclass(frozen=True, slots=True)
class NetworkStopState:
    blocked: bool
    status_code: int | None
    revision: int
    account_tag: bytes | None = field(default=None, repr=False)


def _reject_links(path: Path) -> None:
    for entry in (path, *path.parents):
        try:
            metadata = entry.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            record_gate_refusal()
            raise ManagedNetworkGateStorageError("managed gate path unavailable") from None
        if (stat.S_ISLNK(metadata.st_mode)
                or getattr(metadata, "st_file_attributes", 0)
                   & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
            raise ManagedNetworkGateStorageError("managed gate links forbidden")
        if entry == path and stat.S_ISREG(metadata.st_mode) and metadata.st_nlink != 1:
            raise ManagedNetworkGateStorageError("managed gate hard links forbidden")


def _file_identity(path: Path) -> tuple[int, int]:
    """Pin the OS file identity, not merely a replaceable pathname.

    A live gate must not silently adopt a newly created lock or an older
    unblocked SQLite copy after the name is replaced. Filesystems that cannot
    supply a stable inode/file-index are not safe to use for this boundary.
    """
    _reject_links(path)
    try:
        metadata = path.stat()
    except (OSError, ValueError):
        record_gate_refusal()
        raise ManagedNetworkGateStorageError("managed gate file unavailable") from None
    if (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
            or not metadata.st_ino):
        raise ManagedNetworkGateStorageError("managed gate file identity unavailable")
    return metadata.st_dev, metadata.st_ino


def _verify_open_stop_lock(path, stream, expected_identity, *, probe=False):
    """Check an open handle without acquiring or releasing a byte lock."""
    metadata = os.fstat(stream.fileno())
    identity = (metadata.st_dev, metadata.st_ino)
    if (identity != _file_identity(path)
            or (expected_identity is not None and identity != expected_identity)):
        raise ManagedNetworkGateStorageError("managed gate lock identity changed")
    stream.seek(0)
    if metadata.st_size != 1:
        raise ManagedNetworkGateStorageError("managed gate lock content changed")
    # Observation needs the Win32 error number for byte-lock contention.
    sentinel = _read_gate_probe_bytes(stream, 2) if probe else stream.read(2)
    if sentinel != b"0":
        raise ManagedNetworkGateStorageError("managed gate lock content changed")
    return metadata


def _gate_database_uri(path, *, immutable=False):
    from .fs_paths import sqlite_readonly_uri
    return sqlite_readonly_uri(path, immutable=immutable).replace('?mode=ro', '?mode=rw', 1)


@contextmanager
def _open_gate_database(path, *, create=False, immutable=False):
    """Open and close a gate connection at the storage-error boundary."""
    with _gate_storage_io():
        if create:
            conn = sqlite3.connect(path, timeout=0.1)
        else:
            conn = sqlite3.connect(_gate_database_uri(path, immutable=immutable), uri=True, timeout=0.1)
        with _gate_cleanup(conn.close, 'managed gate database close failed'):
            yield conn


def _configure_gate_connection(conn):
    conn.execute("PRAGMA synchronous=FULL")


def _verify_gate_schema(conn):
    objects = conn.execute("SELECT type,name,tbl_name,sql FROM sqlite_master LIMIT 2").fetchall()
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    schema = _GATE_SCHEMA
    if version in (_ACCOUNT_VERSION, _RETRY_VERSION):
        schema = schema[:-1] + ', account_tag BLOB)'
    if version == _RETRY_VERSION:
        schema = schema[:-1] + ''.join(f', {name} REAL NOT NULL DEFAULT 0' for name in _RETRY_COLUMNS) + ')'
    if (conn.execute("PRAGMA application_id").fetchone()[0] != _APP_ID
            or version not in (_VERSION, _RECOVERABLE_VERSION, _ACCOUNT_VERSION, _RETRY_VERSION)
            or objects != [("table", "gate", "gate", schema)]):
        raise ManagedNetworkGateStorageError("unmanaged gate database")


class _AcquisitionSqlCheck(Enum):
    CONFIGURE = 'configure'
    SCHEMA = 'schema'
    STATE = 'state'


@dataclass(eq=False, slots=True, weakref_slot=True)
class _AcquisitionSqlProof:
    stamp: tuple[int, _AcquisitionSqlCheck | None] = (0, None)


# Gate instances for the same physical files share the most recent R/W SQL
# diagnosis. The observer reads it without executing locking SQL.
_ACQUISITION_SQL_PROOFS = WeakValueDictionary()


class ManagedNetworkStopGate:
    """Synchronous cross-thread/process guard; async clients need a separate fence.

    All managed network entry points must use the same database path. A one-byte
    OS lock is held across the GET so a typed fatal status is persisted before
    any subsequent guarded GET begins. Lock contention fails closed, not open.
    """

    _prioritize_terminal_stop = False

    def __init__(self, path: Path, *, bind_account=False):
        self.path = Path(path)
        # Only the Native and shared recovery owners opt in. Legacy media
        # roots must remain readable by the strict v1 history inspector.
        self._bind_account = bind_account
        if not self.path.is_absolute():
            raise ManagedNetworkGateStorageError("absolute gate path required")
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self._database_identity: tuple[int, int] | None = None
        self._lock_identity: tuple[int, int] | None = None
        # A live gate cannot roll back an observed revision or forget a
        # STOP. Only a newer recovery-format revision can advance it.
        self._observed_stop_status: int | None = None
        self._observed_revision = 0
        self._observed_account_tag = None
        # Writers own the existing gate lock. The observer reads an immutable
        # snapshot of this memory-only proof, never SQL on the writable VFS.
        self._acquisition_sql = _AcquisitionSqlProof()
        _reject_links(self.path)
        _reject_links(self.lock_path)
        # A missing state file alongside a surviving lock/identity marker must
        # never silently reset a previously latched network stop.
        with _gate_storage_io():
            fresh = not self.path.exists() and not self.lock_path.exists()
            self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._exclusive(initializing=fresh):
            with self._connection_locked(allow_create=fresh) as conn:
                self._read_locked(conn)
            # Capture under the same OS lock used by every later request.
            self._database_identity = _file_identity(self.path)
            self._lock_identity = _file_identity(self.lock_path)
            physical_gate = self._database_identity, self._lock_identity
            self._acquisition_sql = _ACQUISITION_SQL_PROOFS.setdefault(physical_gate, self._acquisition_sql)

    @contextmanager
    def _exclusive(self, *, initializing: bool = False, wait_for_cdn: bool = True):
        thread_lock = _bounded_thread_lock() if wait_for_cdn else _bounded_thread_lock(wait_for_cdn=False)
        with gate_refusal_scope(self), thread_lock, ExitStack() as cleanup:
            with pending_refusal_check():
                _reject_links(self.path)
                _reject_links(self.lock_path)
                try:
                    # Only the first, explicit initialization may create a lock.
                    # On an established gate, a+b silently resurrects a deleted
                    # lock and permits a previously open reader to dispatch GET
                    # without the historical process-wide exclusion guarantee.
                    # x+b also refuses concurrent first creators, fail closed.
                    lock_file = (self.lock_path.open('x+b') if initializing
                                 else _open_existing_stop_lock(self.lock_path))
                except OSError as error:
                    record_gate_refusal()
                    if _lock_open_contended(error):
                        raise _carry_gate_cleanup(error, ManagedNetworkGateBusy(
                            "managed gate lock shared by another process", lock_contended=True)) from None
                    raise _carry_gate_cleanup(error, ManagedNetworkGateStorageError(
                        "managed gate lock unavailable")) from None
                except ValueError as error:
                    raise _carry_gate_cleanup(error, ManagedNetworkGateStorageError(
                        "managed gate lock unavailable")) from None
                cleanup.enter_context(_gate_cleanup(lock_file.close, 'managed gate lock close failed'))
                try:
                    if os.fstat(lock_file.fileno()).st_size == 0:
                        # Only the explicit first-use path may seed the sentinel.
                        if not initializing:
                            raise ManagedNetworkGateStorageError("managed gate lock truncated")
                        lock_file.write(b"0")
                        lock_file.flush()
                        os.fsync(lock_file.fileno())
                    lock_file.seek(0)
                    with _stop_file_turn(lock_file, wait_for_cdn=wait_for_cdn) as waited:
                        try:
                            _acquire_stop_byte_after_turn(lock_file, waited)
                        except OSError as error:
                            record_gate_refusal()
                            if _byte_lock_contended(error):
                                raise ManagedNetworkGateBusy("managed gate lock busy", lock_contended=True) from None
                            raise
                        cleanup.enter_context(_gate_cleanup(
                            lambda: _set_stop_byte_lock(lock_file, lock=False), 'managed gate unlock failed',
                            recheckable=False,
                        ))
                except (OSError, ValueError):
                    record_gate_refusal()
                    raise ManagedNetworkGateStorageError("managed gate lock unavailable") from None
                with _gate_storage_io("managed gate lock unavailable"):
                    _verify_open_stop_lock(self.lock_path, lock_file, self._lock_identity)
            yield

    @contextmanager
    def _acquisition_sql_check(self, check):
        try:
            with _gate_storage_io("managed gate SQL unavailable"):
                yield
        except ManagedNetworkGateStorageError as rejected:
            generation = self._acquisition_sql.stamp[0] + 1
            self._acquisition_sql.stamp = generation, check
            raise

    @contextmanager
    def _connection_locked(self, *, allow_create: bool = False):
        with ExitStack() as cleanup, _gate_storage_io():
            if self._database_identity is None:
                _reject_links(self.path)
                existed = self.path.exists()
                if not existed and not allow_create:
                    raise ManagedNetworkGateStorageError("managed gate state file missing")
            else:
                # Identity verification already checks links and file presence.
                if _file_identity(self.path) != self._database_identity:
                    raise ManagedNetworkGateStorageError("managed gate database identity changed")
                existed = True
            conn = cleanup.enter_context(_open_gate_database(self.path, create=not existed))
            with self._acquisition_sql_check(_AcquisitionSqlCheck.CONFIGURE):
                _configure_gate_connection(conn)
            if not existed:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(f"PRAGMA application_id={_APP_ID}")
                conn.execute(f"PRAGMA user_version={_VERSION}")
                conn.execute(_GATE_SCHEMA)
                conn.execute("INSERT INTO gate VALUES (1,0,NULL,0)")
                conn.commit()
            # Checking only table names is insufficient: a trigger can
            # silently suppress the irreversible STOP update while a changed
            # table declaration can remove its CHECK constraints. No views,
            # indexes or triggers are part of our explicitly sealed schema.
            with self._acquisition_sql_check(_AcquisitionSqlCheck.SCHEMA):
                _verify_gate_schema(conn)
            if self._database_identity is None:
                _reject_links(self.path)
            elif _file_identity(self.path) != self._database_identity:
                raise ManagedNetworkGateStorageError("managed gate database identity changed")
            yield conn

    def _read_state(self, conn, observed_stop=None) -> NetworkStopState:
        observed_revision = self._observed_revision
        # Never ignore an extra row: a corrupt history is not evidence that
        # the ordinary id=1 row still gives safe permission for another GET.
        # LIMIT 2 bounds work even if someone injected millions of rows.
        version = conn.execute('PRAGMA user_version').fetchone()[0]
        column = 'account_tag' if version in (_ACCOUNT_VERSION, _RETRY_VERSION) else 'NULL'
        rows = conn.execute(f"SELECT id,blocked,status,revision,{column} FROM gate LIMIT 2").fetchall()
        if len(rows) != 1 or type(rows[0][0]) is not int or rows[0][0] != 1:
            raise ManagedNetworkGateStorageError("invalid managed gate state")
        _, blocked, status, revision, tag = rows[0]
        recoverable = version in (_RECOVERABLE_VERSION, _ACCOUNT_VERSION, _RETRY_VERSION)
        if (type(blocked) is not int or blocked not in (0, 1)
                or type(revision) is not int or revision < 0
                or (blocked == 0 and status is not None)
                or (blocked == 1 and status not in STOP_STATUSES)
                or (recoverable and revision % 2 != blocked)
                or (version == _RECOVERABLE_VERSION and revision < 2)
                or (version == _ACCOUNT_VERSION and revision < 1)
                or (version == _ACCOUNT_VERSION and revision == 1 and tag is None)
                or (tag is not None and (status not in (403, 429) or type(tag) is not bytes or len(tag) != 32))
                or (revision == observed_revision and tag != self._observed_account_tag)
                or (not recoverable and revision != blocked)
                or revision < observed_revision):
            raise ManagedNetworkGateStorageError("invalid managed gate state")
        if (observed_stop is not None and status != observed_stop
                and not (recoverable and revision > observed_revision)):
            raise ManagedNetworkGateStorageError("observed managed stop state changed")
        return NetworkStopState(bool(blocked), status, revision, tag)

    def _record_retry_locked(self, delay, clocks):
        wall, tick = clocks
        first, second, duration = _SHAFT_WAIT if _SHAFT.get() else _PIXIV_WAIT
        with self._connection_locked() as conn:
            conn.execute('BEGIN IMMEDIATE')
            self._read_locked(conn)
            version = conn.execute('PRAGMA user_version').fetchone()[0]
            if version != _RETRY_VERSION:
                if version != _ACCOUNT_VERSION:
                    conn.execute('ALTER TABLE gate ADD COLUMN account_tag BLOB')
                for name in _RETRY_COLUMNS:
                    conn.execute(f'ALTER TABLE gate ADD COLUMN {name} REAL NOT NULL DEFAULT 0')
                conn.execute(f'PRAGMA user_version={_RETRY_VERSION}')
            conn.execute(f'UPDATE gate SET {first}=max({first},?), {second}=max({second},?), '
                         f'{duration}=max({duration},?) WHERE id=1', (wall + delay, tick + delay, delay))
            conn.commit()

    def _require_retry_elapsed(self, conn):
        if conn.execute('PRAGMA user_version').fetchone()[0] != _RETRY_VERSION:
            return
        columns = _SHAFT_WAIT if _SHAFT.get() else _PIXIV_WAIT
        left = _retry_remaining(conn, columns)
        if left:
            raise RetryAfterPending(left)
        if left == 0:
            conn.execute('UPDATE gate SET ' + ','.join(f'{name}=0' for name in columns) + ' WHERE id=1')
            conn.commit()

    def _read_locked(self, conn) -> NetworkStopState:
        with self._acquisition_sql_check(_AcquisitionSqlCheck.STATE):
            state = self._read_state(conn, self._observed_stop_status)
        self._observed_stop_status = state.status_code
        self._observed_revision = state.revision
        self._observed_account_tag = state.account_tag
        return state

    def _require_open_locked(self):
        with self._connection_locked() as conn:
            state = self._read_locked(conn)
            if state.blocked:
                stopped = ManagedNetworkStopped(state.status_code)
                stopped.gate_revision = state.revision
                stopped.account_tag = state.account_tag
                raise stopped
            self._require_retry_elapsed(conn)
        # Recover an actual acquisition refusal only after the same R/W SQL
        # path completed, closed its connection and admitted the request.
        generation, failed_check = self._acquisition_sql.stamp
        if failed_check is not None:
            self._acquisition_sql.stamp = generation + 1, None

    def _require_admission_extra_locked(self):
        pass

    @contextmanager
    def _permission(self):
        """Run admission with the normal lock and no request or intent."""
        with self._exclusive():
            self._require_open_locked()
            self._require_admission_extra_locked()
            yield

    def require_allowed(self):
        with self._permission():
            pass

    def _snapshot_locked(self) -> NetworkStopState:
        with self._connection_locked() as conn:
            return self._read_locked(conn)

    def snapshot(self) -> NetworkStopState:
        with self._exclusive():
            return self._snapshot_locked()

    def _advance_stop_locked(self, status):
        """Commit a manual confirmation outcome under the ordinary send lock."""
        if status not in (None, 403, 429):
            raise ValueError('unsupported recovery transition')
        with self._connection_locked() as conn:
            state = self._read_locked(conn)
            if not state.blocked:
                raise ManagedNetworkGateStorageError('expected a recorded stop')
            if state.status_code == status:
                return state
            self._write_stop_transition(conn, status, state)
            return self._read_locked(conn)

    def _write_stop_transition(self, conn, status, state):
        # A second denial during confirmation must not reassign the original
        # stop to the candidate. Upgrade legacy rows only on a real transition.
        tag = None
        if status in (403, 429) and self._bind_account:
            tag = state.account_tag if state.status_code in (403, 429) else _STOP_ACCOUNT.get()
        conn.execute("BEGIN IMMEDIATE")
        version = conn.execute('PRAGMA user_version').fetchone()[0]
        if tag is not None and version not in (_ACCOUNT_VERSION, _RETRY_VERSION):
            conn.execute('ALTER TABLE gate ADD COLUMN account_tag BLOB')
            conn.execute(f"PRAGMA user_version={_ACCOUNT_VERSION}")
            version = _ACCOUNT_VERSION
        if version in (_ACCOUNT_VERSION, _RETRY_VERSION):
            conn.execute('UPDATE gate SET account_tag=? WHERE id=1', (tag,))
        elif state.blocked:
            conn.execute(f"PRAGMA user_version={_RECOVERABLE_VERSION}")
        step = 2 if state.blocked and status is not None else 1
        conn.execute("UPDATE gate SET blocked=?,status=?,revision=revision+? WHERE id=1",
                     (int(status is not None), status, step))
        conn.commit()

    def _trip_locked(self, status_code: int) -> NetworkStopState:
        completed = None
        try:
            with self._connection_locked() as conn:
                state = self._read_locked(conn)
                if not state.blocked or (self._prioritize_terminal_stop and state.status_code == 401
                                         and status_code in (403, 429)):
                    record_gate_refusal()
                    self._write_stop_transition(conn, status_code, state)
                    state = self._read_locked(conn)
                completed = state
        except ManagedNetworkGateStorageError as error:
            # Only a failure after the STOP was read back is a cleanup error.
            if completed is not None:
                error.completed_stop = completed
            raise
        return completed

    def trip(self, status_code: int) -> NetworkStopState:
        if type(status_code) is not int or status_code not in STOP_STATUSES:
            raise ValueError("unsupported managed network stop status")
        with self._exclusive():
            return self._trip_locked(status_code)

    @contextmanager
    def request(self, *, after_stop=None):
        """Fence a synchronous GET, persisting fatal HTTP status before release."""
        with self._exclusive(), retry_owner(self):
            self._require_open_locked()
            try:
                yield
            except HTTPStatusRejected as error:
                from .request_policy import durable_stop_status, record_request_rate_stop
                record_request_rate_stop(error.status_code,
                                         cleanup_failed=bool(getattr(error, 'gate_cleanup_errors', ())),
                                         error=error)
                if durable_stop_status(error.status_code, error=error):
                    try:
                        self._trip_locked(error.status_code)
                    except ManagedNetworkGateStorageError as storage_error:
                        if getattr(storage_error, 'completed_stop', None) is None:
                            # An uncommitted STOP remains a failure. The shared
                            # in-flight fence and outer local latch still apply.
                            storage_error.observed_http_stop = error.status_code
                            _carry_gate_cleanup(error, storage_error)
                            raise
                        _attach_gate_cleanup(error, storage_error)
                    else:
                        if after_stop is not None:
                            after_stop(error)
                raise
