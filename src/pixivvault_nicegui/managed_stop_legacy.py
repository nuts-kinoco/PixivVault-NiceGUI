"""Append-only evidence for selected media gates on an already sealed owner."""
from contextlib import ExitStack
import json
from pathlib import Path
from uuid import uuid4

from .fs_paths import path_entry_exists, stop_history_path_key
from .managed_network_stop_gate import (
    ManagedNetworkGateStorageError, RetryAfterPending, _file_identity, _gate_cleanup,
    _gate_storage_io, _reject_links,
)
from .managed_network_stop_shared_scope import _file_identity_directory
from .managed_stop_migration import (
    MigrationItemResult, MigrationPlan, MigrationRejected, MigrationResult, StopMigrationService,
    _GATE, _bytes, _collect, _fingerprint, _hash, _now, _rename_new, _write_new,
)


class LegacyStopMigrationRequired(ManagedNetworkGateStorageError):
    """An unreviewed media gate cannot authorize a Native reader."""


def evidence(owner, root, history, status):
    kind, root_id, db_id, lock_id = history
    try:
        _, actual, _, digest = _fingerprint(root / _GATE)
    except (OSError, MigrationRejected):
        raise ManagedNetworkGateStorageError('legacy STOP unreadable') from None
    if actual != db_id:
        raise ManagedNetworkGateStorageError('legacy STOP changed')
    return dict(owner=owner._root_identity, shared_gate=owner._gate_identity,
                proof=owner._history_proof, kind=kind, root=root_id, gate=db_id,
                lock=lock_id, sha256=digest, status=status)


def _enrollment(profile, root, record):
    return dict(record, profile=profile.profile_identity, profile_gate=profile.gate._database_identity,
                storage=_file_identity_directory(root.parent))


def _receipt(shared, action, record):
    path = shared.root / ('legacy-' + action + '-' + _hash(_bytes(record)) + '.v1')
    _reject_links(path)
    return path


@_gate_storage_io('legacy STOP receipt unreadable')
def _read(path):
    if not path_entry_exists(path):
        return None
    identity = _file_identity(path)
    with path.open('rb') as stream:
        data = stream.read(4097)
    if len(data) > 4096 or _file_identity(path) != identity:
        raise ManagedNetworkGateStorageError('legacy STOP receipt changed')
    return data


@_gate_storage_io('legacy STOP receipt not committed')
def _append(path, data):
    if not path_entry_exists(path):
        # Publish only a complete record: a cut-off write must not block every later retry.
        temporary = path.with_name(path.name + '-' + uuid4().hex)
        try:
            _write_new(temporary, data)
            try:
                _rename_new(temporary, path)  # never replaces an existing record
            except FileExistsError:
                pass  # published by another writer; checked below
        finally:
            temporary.unlink(missing_ok=True)
    if _read(path) != data:
        raise ManagedNetworkGateStorageError('legacy STOP receipt mismatch')


def enrolled(owner, profile, root, record):
    item = _enrollment(profile, root, record)
    return _read(_receipt(owner, 'enrolled', item)) == _bytes(item)


def reviewed(owner, profile, root, record):
    """The original formal migration is also an explicit, hash-bound review."""
    if enrolled(owner, profile, root, record):
        return True
    from .managed_stop_migration_binding import _association
    found = _association(profile, root.parent, strict=True)
    if not found or found[0]._root_identity != owner._root_identity:
        return False
    wanted = stop_history_path_key(root.resolve())
    for source in found[1]['sources']:
        if (stop_history_path_key(source['root']) == wanted and source['kind'] == record['kind']
                and tuple(source['root_identity']) == record['root']):
            files = {item['name']: item for item in source['files']}
            return (_GATE in files and _GATE + '.lock' in files
                    and tuple(files[_GATE]['identity']) == record['gate']
                    and tuple(files[_GATE + '.lock']['identity']) == record['lock']
                    and files[_GATE]['sha256'] == record['sha256'])
    return False


@_gate_storage_io('legacy STOP resolution unavailable')
def resolved(owner, record, *, observed_revision=None):
    data = _read(_receipt(owner, 'resolved', record))
    if data is None:
        return False
    value = json.loads(data)
    revision = value.get('cleared_revision') if isinstance(value, dict) else None
    if (type(revision) is not int or revision <= 0 or revision % 2
            or data != _bytes(dict(record, cleared_revision=revision))):
        raise ManagedNetworkGateStorageError('invalid legacy STOP resolution')
    if observed_revision is None:
        with owner.gate._exclusive():
            observed_revision = owner.gate._snapshot_locked().revision
    return observed_revision >= revision


def recheck_histories(owner, histories):
    from .managed_network_stop_startup import _reject_pending_history, _verify_selected_history
    for root, history, record in histories:
        kind, root_id, db_id, lock_id = history
        db = root / _GATE
        _verify_selected_history(root, kind, root_id, db, db_id, root / (_GATE + '.lock'), lock_id)
        _reject_pending_history(root)
        require_elapsed(db)
        if evidence(owner, root, history, record['status']) != record:
            raise ManagedNetworkGateStorageError('legacy STOP changed during confirmation')


def record_resolution(owner, histories, revision):
    for _, _, record in histories:
        _append(_receipt(owner, 'resolved', record), _bytes(dict(record, cleared_revision=revision)))


def require_elapsed(database):
    from .managed_network_stop_gate import _retry_clocks
    from .retry_after import retry_remaining

    with _gate_storage_io('legacy Retry-After unavailable'):
        left = max(retry_remaining(database, shaft, _retry_clocks(), readonly=True)
                   for shaft in (False, True))
    if left:
        raise RetryAfterPending(left)


class LegacyStopEnrollment(StopMigrationService):
    """Review only the configured media on the already bound Native profile."""

    def __init__(self, store, profile, shared):
        super().__init__(store, target_root=shared.root)
        self.profile, self.owner = profile, shared
        self.histories = shared._startup_histories

    def recover_pending(self):
        # This operation never changes or rolls back a formal migration journal.
        return MigrationResult('failed', 'preview_required')

    def _sources(self, locks):
        from .managed_network_stop_profile_scope import _require_native_stop_owner
        from .managed_network_stop_startup import (
            _acquire_file_lock, _reject_pending_history, require_ungated_history,
        )
        from .managed_network_stop_storage_binding import require_native_storage_binding

        self.owner._check_owner()
        self._require_no_pending()
        configured = {}
        for kind, root in self.configured_sources():
            if kind != 'native':
                if path_entry_exists(root / _GATE) or path_entry_exists(root / (_GATE + '.lock')):
                    configured[stop_history_path_key(root.absolute())] = kind, _file_identity_directory(root)
                else:
                    require_ungated_history(root)
        if len(configured) != len(self.histories):
            raise MigrationRejected('source_changed')
        sources = []
        for name, (kind, root_id, db_id, lock_id) in self.histories:
            root = Path(name)
            if configured.get(stop_history_path_key(name)) != (kind, root_id):
                raise MigrationRejected('source_changed')
            require_native_storage_binding(self.profile, root)
            lock = root / (_GATE + '.lock')
            ticket = _acquire_file_lock(lock)
            locks.enter_context(_gate_cleanup(ticket.close, 'legacy STOP lock close failed'))
            _reject_pending_history(root)
            require_elapsed(root / _GATE)
            source = _collect(kind, root, {lock: ticket})
            if (source.identity != root_id or _file_identity(root / _GATE) != db_id
                    or _file_identity(lock) != lock_id):
                raise MigrationRejected('source_changed')
            sources.append(source)
        # Same order as the manual confirmation. A wait on either live
        # authority also prevents publication, even after an earlier preview.
        for gate in (self.profile.gate, self.owner.gate):
            locks.enter_context(gate._exclusive())
            require_elapsed(gate.path)
        _require_native_stop_owner(self.profile.root, self.profile.profile_identity)
        self.owner._check_owner()
        return tuple(sources)

    def preview(self, additional=()):
        self._plan = None
        if additional:
            raise MigrationRejected('source_changed')
        try:
            with ExitStack() as locks:
                sources = self._sources(locks)
            self._plan = MigrationPlan(sources, uuid4().hex, _now())
            return self._plan
        except RetryAfterPending:
            raise MigrationRejected('retry_after') from None
        except MigrationRejected:
            raise
        except Exception:
            raise MigrationRejected('source_unverified') from None

    def execute(self, plan, *, confirmed=False, cancel=None, progress=None):
        if confirmed is not True:
            return MigrationResult('failed', 'confirmation_required')
        if plan is None or plan is not self._plan:
            return MigrationResult('failed', 'preview_required')
        self._plan = None
        try:
            with ExitStack() as locks:
                sources = self._sources(locks)
                if sources != plan.sources:
                    raise MigrationRejected('source_changed')
                with self.store.pinned_snapshot() as snapshot:
                    if any(snapshot.save_parent is None or
                           stop_history_path_key(s.root.parent.parent) != stop_history_path_key(snapshot.save_parent)
                           for s in sources):
                        raise MigrationRejected('source_changed')
                    additions = []
                    for source, (_, history) in zip(sources, self.histories, strict=True):
                        require_elapsed(source.root / _GATE)
                        item = evidence(self.owner, source.root, history, source.state[1])
                        if item['sha256'] != next(f[3] for f in source.files if f[0] == _GATE):
                            raise MigrationRejected('source_changed')
                        additions.append(item)
                    if cancel is not None and cancel.is_set():
                        raise MigrationRejected('cancelled')
                    state = self.owner.gate._snapshot_locked()
                    for item in additions:
                        if item['status'] and not resolved(self.owner, item, observed_revision=state.revision):
                            state = self.owner.gate._trip_locked(item['status'])
                    for source, item in zip(sources, additions, strict=True):
                        enrollment = _enrollment(self.profile, source.root, item)
                        _append(_receipt(self.owner, 'enrolled', enrollment), _bytes(enrollment))
                    items = [MigrationItemResult(s.kind, str(s.root), 'success') for s in sources]
                    return MigrationResult('completed', items=items, stopped=state.blocked)
        except RetryAfterPending:
            return MigrationResult('failed', 'retry_after')
        except MigrationRejected as error:
            return MigrationResult('failed', error.reason)
        except Exception:
            return MigrationResult('failed', 'source_unverified')
