"""Normal first-use ownership, with selected legacy STOPs retained in place.

This is not a declaration that every historical folder has been migrated.
Each selected historical media gate remains locked around GET, and its STOP
is copied monotonically into the user gate. No source file is reset or moved.
"""
from contextlib import ExitStack, contextmanager
from functools import partial
import hashlib
import json
import os
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

from .managed_network_stop_gate import (
    ManagedNetworkGateBusy, ManagedNetworkGateStorageError,
    ManagedNetworkStopGate, ManagedNetworkStopped, _bounded_thread_lock, _carry_gate_cleanup, _file_identity,
    _gate_cleanup, _gate_storage_io, _reject_links, _report_stop_authority, _serial_stop_turn,
    _trip_before_admission,
)
from . import managed_network_stop_shared_scope as shared
from .fs_paths import logical_path, path_entry_exists, stop_history_path_key

_ANCHOR = '.pixivvault-user-stop-startup.v1.json'
_PROVENANCE = 'startup-record.json'
_LOCAL_GATE = '.pixivvault-network-stop.sqlite3'
_STARTUP_LOCK_RETRY_SECONDS = 8.0
_STARTUP_LOCK_POLL_SECONDS = 0.25


def _write_new(path, value):
    with path.open('xb') as stream:
        stream.write(value)
        stream.flush()
        os.fsync(stream.fileno())


def _json_bytes(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode('ascii')


def check_startup_provenance(scope):
    """A missing/replaced normal-start owner must never become a fresh gate."""
    anchor = scope.root.parent / _ANCHOR
    record = scope.root / _PROVENANCE
    try:
        if (scope._owner_schema != shared._STARTUP_OWNER_SCHEMA
                and not path_entry_exists(anchor) and not path_entry_exists(record)):
            return  # Existing migration-format owners keep their original contract.
        _reject_links(anchor)
        _reject_links(record)
        if anchor.stat().st_size > 4096 or record.stat().st_size > 4096:
            raise ValueError()
        payload = record.read_bytes()
        seal = shared._readonly_owner_json(scope.root / shared._OWNER_FILE)
        expected = json.loads(anchor.read_bytes())
        if (hashlib.sha256(payload).hexdigest() != seal['history_proof']
                or expected != {'schema': 1, 'root_identity': list(scope._root_identity),
                                'history_proof': seal['history_proof']}
                or json.loads(payload) != {'schema': 'pixivvault-normal-start-v1',
                                          'operation': 'initialize-user-stop'}):
            raise ValueError()
    except (OSError, ValueError, TypeError):
        raise ManagedNetworkGateStorageError('shared STOP startup record unavailable') from None


def _acquire_file_lock(path, *, wait_for_cdn=False):
    from .gate_refusal_state import pending_refusal_check, record_gate_refusal
    from .managed_stop_migration import _FileLock, _FileLockBusy, MigrationRejected
    with pending_refusal_check():
        try:
            return _FileLock(path, wait_for_cdn=wait_for_cdn)
        except _FileLockBusy as error:
            record_gate_refusal()
            raise _carry_gate_cleanup(error, ManagedNetworkGateBusy(
                'startup STOP lock is busy', lock_contended=True)) from None
        except (OSError, MigrationRejected) as error:
            record_gate_refusal()
            raise _carry_gate_cleanup(error, ManagedNetworkGateStorageError('startup STOP lock unavailable')) from None


def _seed_startup_lock(path):
    """Publish a complete sentinel; a competing launcher never sees it empty."""
    from .managed_stop_migration import MigrationRejected, _rename_atomic_new
    _reject_links(path)
    if path.exists():
        return
    stage = path.with_name(path.name + '.' + uuid4().hex)
    try:
        stream = stage.open('xb')
        try:
            with stream:
                stream.write(b'0')
                stream.flush()
                os.fsync(stream.fileno())
            try:
                _rename_atomic_new(stage, path)
            except FileExistsError:
                pass  # Another launcher published a complete sentinel first.
        finally:
            stage.unlink(missing_ok=True)  # Only the unpublished sentinel.
    except (OSError, MigrationRejected):
        raise ManagedNetworkGateStorageError('shared STOP setup lock unavailable') from None


def startup_lock_deadline():
    return monotonic() + _STARTUP_LOCK_RETRY_SECONDS


class StartupStopCancelled(Exception):
    """The local startup probe was cancelled before its next operation."""


class StartupStopProfileChanged(Exception):
    """The profile saved another configuration during an offline probe."""


def check_startup_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise StartupStopCancelled()


def retry_startup_lock(operation, *, deadline, cancel=None):
    """Retry local lock contention within this startup's shared time budget."""
    check_startup_cancel(cancel)
    while True:
        try:
            return operation()
        except ManagedNetworkGateBusy as error:
            if getattr(error, 'gate_cleanup_errors', ()):
                raise
            check_startup_cancel(cancel)
            remaining = 0 if deadline is None else deadline - monotonic()
            if remaining <= 0:
                raise
            pause = min(_STARTUP_LOCK_POLL_SECONDS, remaining)
            if cancel is None:
                sleep(pause)
            else:
                cancel.wait(pause)
                check_startup_cancel(cancel)


def shared_startup_ticket(parent):
    lock = parent / '.pixivvault-user-stop-startup.lock'
    _seed_startup_lock(lock)
    return _acquire_file_lock(lock)


def open_or_initialize_windows_user_stop(*, selected_roots=(), profile_scope=None,
                                         deadline=None, cancel=None, previous_scope=None,
                                         on_open=None, validate_profile=None, review_legacy=False):
    """Product startup only: serialize first creation; never replace an owner.

    The durable parent anchor is written before publication. Interruption or
    disappearance is a repair condition, never permission to clear history.
    Selected-root validation occurs before reader/service construction.
    """
    if deadline is None:
        deadline = startup_lock_deadline()
    retry_lock = partial(retry_startup_lock, deadline=deadline, cancel=cancel)

    def validate_startup():
        check_startup_cancel(cancel)
        if validate_profile is not None:
            validate_profile()

    def prepare(scope):
        if type(scope) is shared.ManagedUserNetworkStopScope:
            if on_open is not None:
                on_open(scope)
            validate_startup()
            retry_lock(lambda: attach_selected_histories(
                scope, selected_roots, review_profile=profile_scope if review_legacy else None))
            if profile_scope is not None:
                from .managed_network_stop_shared_transport import transfer_current_local_stop
                retry_lock(lambda: transfer_current_local_stop(profile_scope.gate, scope.gate))
            validate_startup()
            # Recovery does not replay anything; active owners keep the fence.
            try:
                scope.archive_abandoned_presend_read()
            except ManagedNetworkGateBusy:
                pass
        return scope

    if previous_scope is not None:
        # Re-confirm the same sealed owner and retain previously observed STOP
        # evidence even when no scope was published to the offline binding.
        check_startup_cancel(cancel)
        previous_scope._check_owner()
        return prepare(previous_scope)
    try:
        return prepare(retry_lock(shared.open_existing_windows_user_stop))
    except shared.SharedStopOwnerAbsent:
        pass
    from .managed_stop_migration import MigrationRejected, _rename_new
    root = shared.shared_owner_root()
    from .test_owner_runtime import require_inside
    require_inside(root)
    _reject_links(root)
    parent = root.parent
    _reject_links(parent)
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise ManagedNetworkGateStorageError('shared STOP setup directory unavailable') from None
    ticket = retry_lock(lambda: shared_startup_ticket(parent))
    with (_gate_storage_io('shared STOP setup incomplete; preserve setup records'),
          _gate_cleanup(ticket.close, 'shared STOP startup ticket close failed', authority='shared')):
        # A competing launcher may have published while we were waiting.
        try:
            return prepare(retry_lock(shared.open_existing_windows_user_stop))
        except shared.SharedStopOwnerAbsent:
            pass
        anchor = parent / _ANCHOR

        def require_no_prior_setup():
            _reject_links(anchor)
            # A prior lifecycle or formal-migration journal proves this isn't a
            # virgin owner. Preserve it for repair instead of inventing a new one.
            if (anchor.exists() or (parent / '.pixivvault-stop-migrations').exists()
                    or (parent / '.pixivvault-stop-migration.lock').exists()):
                raise ManagedNetworkGateStorageError('shared STOP owner missing after prior setup')

        require_no_prior_setup()
        # Acquire selected legacy locks before publishing ANY first-use intent.
        # A temporary busy writer must remain a retryable condition.
        from types import SimpleNamespace
        statuses = []
        history = SimpleNamespace(gate=SimpleNamespace(trip=statuses.append))
        retry_lock(lambda: attach_selected_histories(history, selected_roots))
        if profile_scope is not None:
            state = retry_lock(profile_scope.gate.snapshot)
            if state.blocked:
                statuses.append(state.status_code)
        with ExitStack() as histories:
            retry_lock(lambda: histories.enter_context(selected_history_guard(history, setup=True)))
            check_startup_cancel(cancel)
            stage = parent / ('.pv-stop-' + uuid4().hex)
            stage.mkdir()
            payload = _json_bytes({'schema': 'pixivvault-normal-start-v1',
                                   'operation': 'initialize-user-stop'})
            proof = hashlib.sha256(payload).hexdigest()
            _write_new(stage / _PROVENANCE, payload)
            # Keep earlier records even when written by a pre-update launcher.
            require_no_prior_setup()
            validate_startup()
            # This intent survives crashes even before gate initialization.
            _write_new(anchor, _json_bytes({'schema': 1,
                        'root_identity': list(shared._file_identity_directory(stage)),
                        'history_proof': proof}))
            try:
                # Finish the durable commit after the anchor is written. The
                # shared publication ticket still excludes formal migration.
                finish_lock = partial(retry_startup_lock, deadline=deadline)
                gate = finish_lock(lambda: ManagedNetworkStopGate(stage / shared._GATE_FILE))
                if statuses:
                    finish_lock(lambda: gate.trip(statuses[0]))
            except ManagedNetworkGateBusy:
                # First-use intent is already durable. Exhausting the lock
                # budget here requires repair of the interrupted setup.
                raise ManagedNetworkGateStorageError(
                    'shared STOP setup incomplete; preserve setup records') from None
            _write_new(stage / shared._OWNER_FILE, _json_bytes({
                'schema': shared._STARTUP_OWNER_SCHEMA, 'state': 'sealed',
                'root_identity': list(shared._file_identity_directory(stage)),
                'gate_identity': list(_file_identity(gate.path)),
                'lock_identity': list(_file_identity(gate.lock_path)),
                'history_proof': proof,
            }))
            try:
                _rename_new(stage, root, directory=True)
            except MigrationRejected:
                raise ManagedNetworkGateStorageError(
                    'shared STOP setup incomplete; preserve setup records') from None
        return prepare(retry_lock(shared.open_existing_windows_user_stop))


def attach_selected_histories(scope, roots, *, review_profile=None):
    """Validate explicit media roots before writers open them, without mutation.

    Missing local gates are ordinary first-use roots. Partial/corrupt gates
    are local repair conditions. Valid legacy gates stay present and active.
    """
    from .gate_refusal_state import gate_refusal_scope

    with gate_refusal_scope(scope.gate), _report_stop_authority('shared'), _gate_storage_io():
        selected = dict(getattr(scope, '_startup_histories', ()))
        from .managed_network_stop_history_readonly import _check_marker
        for kind, root in roots:
            if root is None:
                continue
            root = Path(root)
            _reject_links(root)
            database = root / _LOCAL_GATE
            lock = root / (_LOCAL_GATE + '.lock')
            _reject_links(database)
            _reject_links(lock)
            if not database.exists() and not lock.exists():
                require_ungated_history(root)
                continue
            if not database.is_file() or not lock.is_file():
                raise ManagedNetworkGateStorageError('selected STOP history incomplete')
            try:
                _check_marker(root, kind)
                name = str(logical_path(root.absolute()))
                wanted = stop_history_path_key(name)
                key = next((key for key in selected if stop_history_path_key(key) == wanted), name)
                value = (kind, shared._file_identity_directory(root),
                         _file_identity(database), _file_identity(lock))
                if key in selected and selected[key] != value:
                    raise ValueError()
                selected[key] = value
            except Exception as error:
                raise _carry_gate_cleanup(error, ManagedNetworkGateStorageError('selected STOP ownership unavailable')) from None
        scope._startup_histories = tuple(sorted(selected.items()))
        with selected_history_guard(scope, setup=True, review_profile=review_profile):
            pass


@_gate_storage_io('selected STOP history incomplete')
def require_ungated_history(root):
    """No gate is ordinary only when no trace of a wait or pending write remains."""
    from .retry_after import _path
    if path_entry_exists(root / _LOCAL_GATE) or path_entry_exists(root / (_LOCAL_GATE + '.lock')):
        raise ManagedNetworkGateStorageError('selected STOP history present')
    _reject_pending_history(root)
    if any(path_entry_exists(_path(root / _LOCAL_GATE, shaft)) for shaft in (False, True)):
        raise ManagedNetworkGateStorageError('selected STOP history incomplete')


@_gate_storage_io('selected STOP history unavailable')
def _reject_pending_history(root):
    for suffix in ('-journal', '-wal', '-shm'):
        sidecar = root / (_LOCAL_GATE + suffix)
        _reject_links(sidecar)
        if path_entry_exists(sidecar):
            raise ManagedNetworkGateStorageError('selected STOP history is pending')


def _verify_selected_history(root, kind, root_id, database, database_id, lock, lock_id):
    from .managed_network_stop_history_readonly import _check_marker
    try:
        _check_marker(root, kind)
    except Exception as error:
        raise _carry_gate_cleanup(error, ManagedNetworkGateStorageError('selected STOP owner changed')) from None
    if (shared._file_identity_directory(root) != root_id
            or _file_identity(database) != database_id or _file_identity(lock) != lock_id):
        raise ManagedNetworkGateStorageError('selected STOP identity changed')


@contextmanager
def selected_history_guard(scope, *, transfer_stop=True, setup=False, review_profile=None,
                           auth_profile=None):
    """Lock selected old writers until this GET completes. Keep legacy DBs immutable."""
    from .managed_network_stop_gate import RetryAfterPending, _retry_clocks
    from .managed_network_stop_history_readonly import _read_gate_immutable
    from .retry_after import _SHAFT, retry_remaining
    from .request_policy import durable_stop_status
    from .gate_refusal_state import gate_refusal_scope, pending_refusal_check, record_gate_refusal

    histories = getattr(scope, '_startup_histories', ())
    unresolved = []
    if not histories:
        yield unresolved
        return
    with (gate_refusal_scope(scope.gate), _report_stop_authority('shared'),
          _serial_stop_turn(), ExitStack() as locks):
        for name, (kind, root_id, database_id, lock_id) in histories:
            with pending_refusal_check("shared"):
                root = Path(name)
                database, lock = root / _LOCAL_GATE, root / (_LOCAL_GATE + '.lock')
                ticket = _acquire_file_lock(lock, wait_for_cdn=True)
                locks.enter_context(_gate_cleanup(ticket.close, 'selected STOP lock close failed', authority='shared'))
                _verify_selected_history(root, kind, root_id, database, database_id, lock, lock_id)
                _reject_pending_history(root)
                try:
                    _read_gate_immutable(database, deny_stopped=True)
                except ManagedNetworkStopped as stopped:
                    stopped.authority = 'shared'
                    if getattr(stopped, 'gate_cleanup_errors', ()):
                        # Never use an incomplete read to exempt an old STOP.
                        # Ordinary admission still mirrors the known refusal
                        # before propagating the original cleanup failure.
                        if review_profile is not None or not transfer_stop:
                            raise
                    elif isinstance(scope, shared.ManagedUserNetworkStopScope):
                        from . import managed_stop_legacy as legacy
                        history = kind, root_id, database_id, lock_id
                        record = legacy.evidence(scope, root, history, stopped.status_code)
                        profile = review_profile or auth_profile
                        if profile is not None and not legacy.reviewed(scope, profile, root, record):
                            raise legacy.LegacyStopMigrationRequired('selected legacy STOP requires review')
                        if legacy.resolved(scope, record):
                            stopped = None
                        elif auth_profile is not None:
                            unresolved.append((root, history, record))
                            stopped = None
                    if stopped is not None:
                        if not transfer_stop:
                            raise
                        with _report_stop_authority('shared'):
                            _trip_before_admission(scope.gate.trip, stopped)
                except Exception as error:
                    record_gate_refusal('shared')
                    raise _carry_gate_cleanup(error, ManagedNetworkGateStorageError(
                        'selected STOP state unavailable')) from None
                if auth_profile is not None:
                    from .managed_stop_legacy import require_elapsed
                    require_elapsed(database)
                elif not setup:
                    with _gate_storage_io('selected Retry-After record unavailable'):
                        left = retry_remaining(database, _SHAFT.get(), _retry_clocks(), readonly=True)
                    if left:
                        raise RetryAfterPending(left)
        if histories and not durable_stop_status(429):
            # Use the live gates' existing process exclusion through the old
            # history cleanup. The order remains history before live gates.
            # Even if the old byte unlocks before its close fails, a peer
            # cannot send until the terminal 429 is latched.
            with _bounded_thread_lock(), locks.pop_all():
                yield unresolved
        else:
            yield unresolved
