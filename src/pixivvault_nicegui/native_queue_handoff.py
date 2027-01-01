"""Owned, bounded provenance for managed illustration queue folder handoffs."""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from contextlib import contextmanager
from uuid import uuid4
import json
import os
import re
import sqlite3

from .managed_download_requests import ID, _intent_spec, ManagedAuthorIntent
from .native_profile import (PROFILE_MARKER, PROFILE_IDENTITY, ROOT_NAMES, STORAGE_FOLDER,
                             _assert_chain, _owned_marker)
from .fs_paths import native_io_path, path_entry_exists, sqlite_readonly_uri
from .managed_downloads import _fsync_dir
from .test_owner_runtime import require_inside

_TOKEN = re.compile(r'[a-f0-9]{32}')
_LIMIT = 256 * 1024


class NativeQueueHandoffError(ValueError):
    pass


def _identity(path):
    if not isinstance(path, Path) or not path.is_absolute() or path == path.parent or '..' in path.parts:
        raise NativeQueueHandoffError('invalid queue handoff location')
    require_inside(path)
    _assert_chain(path, kind='directory')


def _journal_dir(profile_root):
    _identity(profile_root)
    _owned_marker(profile_root, PROFILE_MARKER, PROFILE_IDENTITY)
    folder = profile_root / 'queue-folder-handoffs'
    _assert_chain(folder, kind='directory')
    if folder.exists() and not folder.is_dir():
        raise NativeQueueHandoffError('invalid queue handoff journal')
    return folder


def _file(profile_root, token, phase):
    if type(token) is not str or _TOKEN.fullmatch(token) is None:
        raise NativeQueueHandoffError('invalid queue handoff token')
    if phase not in ('plan', 'sealed', 'installed', 'restored'):
        raise NativeQueueHandoffError('invalid queue handoff phase')
    path = _journal_dir(profile_root) / f'{token}-{phase}.json'
    _assert_chain(path, kind='file')
    return path


def _write_new(path, payload):
    data = (json.dumps(payload, ensure_ascii=True, sort_keys=True) + '\n').encode()
    if len(data) > _LIMIT:
        raise NativeQueueHandoffError('queue handoff evidence exceeds storage limit')
    _assert_chain(path, kind='file')
    temporary = path.with_name(f'.{path.name}.{uuid4().hex}.stage')
    _assert_chain(temporary, kind='file')
    # Stage entirely in the owned directory. Publish exclusively in one
    # rename/link operation; an existing (even invalid) final is untouched.
    claimed = False
    try:
        with native_io_path(temporary).open('xb') as stream:
            claimed = True
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == 'nt':
            os.rename(native_io_path(temporary), native_io_path(path))  # No replacement on Windows.
        else:
            os.link(temporary, path)   # POSIX rename would replace.
        _fsync_dir(path.parent)
    finally:
        # Only our own exclusive staging name may be cleaned up.
        if claimed:
            native_io_path(temporary).unlink(missing_ok=True)


def _load_bytes(path):
    _assert_chain(path, kind='file')
    with native_io_path(path).open('rb') as stream:
        payload = stream.read(_LIMIT + 1)
    if len(payload) > _LIMIT:
        raise NativeQueueHandoffError('queue handoff evidence exceeds storage limit')
    return payload


def _read(path):
    value = json.loads(_load_bytes(path), object_pairs_hook=_unambiguous)
    if type(value) is not dict:
        raise NativeQueueHandoffError('queue handoff evidence is not a record')
    return value


def _unambiguous(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise NativeQueueHandoffError('duplicate queue handoff proof field')
        result[name] = value
    return result


def _fingerprint(record):
    if isinstance(record, ManagedAuthorIntent):
        # Existing generation proofs cannot be adopted under a different root.
        raise NativeQueueHandoffError('author-generation intent is location-bound')
    return sha256(json.dumps(_intent_spec(record), sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def create(profile_root, origin, destination, rows, records, account):
    _identity(origin)
    _identity(destination)
    if origin == destination or not rows or len(rows) != len(records) or not ID.fullmatch(account or ''):
        raise NativeQueueHandoffError('queue handoff ownership is unconfirmed')
    token = uuid4().hex
    folder = _journal_dir(profile_root)
    folder.mkdir(exist_ok=True)
    path = _file(profile_root, token, 'plan')
    jobs = []
    for (job, operations), record in zip(rows, records, strict=True):
        jobs.append({'job': job.job_id, 'target': job.target_id, 'revision': job.revision,
                     'state': job.state, 'paused_from': job.paused_from,
                     'operations': [operation for operation, _ in operations], 'request': _fingerprint(record)})
    _write_new(path, {
        'version': 1, 'source': str(origin), 'destination': str(destination),
        'account': account, 'jobs': jobs,
    })
    return token


def verify(profile_root, token, origin, destination, rows, records, account):
    path = _file(profile_root, token, 'plan')
    sealed = _read(_file(profile_root, token, 'sealed'))
    raw = _load_bytes(path)
    if len(raw) > _LIMIT or sealed != {'plan_sha256': sha256(raw).hexdigest()}:
        raise NativeQueueHandoffError('source queue handoff was not durably sealed')
    value = json.loads(raw, object_pairs_hook=_unambiguous)
    jobs = [{'job': job.job_id, 'target': job.target_id, 'revision': job.revision,
             'state': job.state, 'paused_from': job.paused_from,
             'operations': [operation for operation, _ in operations], 'request': _fingerprint(record)}
            for (job, operations), record in zip(rows, records, strict=True)]
    if value != {'version': 1, 'source': str(origin), 'destination': str(destination),
                 'account': account, 'jobs': jobs}:
        raise NativeQueueHandoffError('queue handoff evidence does not match')


def mark(profile_root, token, phase):
    if phase == 'plan':
        raise NativeQueueHandoffError('invalid queue handoff phase')
    plan = _file(profile_root, token, 'plan')
    data = _load_bytes(plan)
    if len(data) > _LIMIT:
        raise NativeQueueHandoffError('queue handoff evidence exceeds storage limit')
    path = _file(profile_root, token, phase)
    proof = {'plan_sha256': sha256(data).hexdigest()}
    if phase == 'restored' and path_entry_exists(path) and _read(path) == proof:
        return
    _write_new(path, proof)


def gate_state(profile_root, token, destination):
    """(known pending targets, forbid all managed jobs if evidence is ambiguous)."""
    try:
        return unresolved_targets(profile_root, token, destination), False
    except (OSError, ValueError, TypeError, AttributeError):
        return frozenset(), True


def recovery_plan(profile_root, token, source, user_id):
    old, new, rows, sealed = explicit_recovery_plan(profile_root, token, source, user_id)
    if old != source or not sealed:
        raise NativeQueueHandoffError('old folder or seal does not match the recovery record')
    return new, rows


def explicit_recovery_plan(profile_root, token, selected, user_id):
    path = _file(profile_root, token, 'plan')
    raw = _load_bytes(path)
    value = json.loads(raw, object_pairs_hook=_unambiguous)
    if type(value) is not dict:
        raise NativeQueueHandoffError('queue handoff evidence is not a record')
    source, destination = Path(value.get('source', '')), Path(value.get('destination', ''))
    if (value.get('version') != 1 or selected not in (source, destination)
            or value.get('account') != user_id or not ID.fullmatch(user_id or '')):
        raise NativeQueueHandoffError('selected folder/account does not match the recovery record')
    # Even a damaged completion proof precludes restoring to the old owner.
    if path_entry_exists(_file(profile_root, token, 'installed')):
        raise NativeQueueHandoffError('new ownership receipt exists or is damaged')
    digest = {'plan_sha256': sha256(raw).hexdigest()}
    seal_path = _file(profile_root, token, 'sealed')
    sealed = path_entry_exists(seal_path)
    if sealed and _read(seal_path) != digest:
        raise NativeQueueHandoffError('source queue seal cannot be proved')
    restored = _file(profile_root, token, 'restored')
    if path_entry_exists(restored) and _read(restored) != digest:
        raise NativeQueueHandoffError('old queue restoration receipt is damaged')
    _identity(source)
    _identity(destination)
    rows = value.get('jobs')
    if (source == destination or type(rows) is not list or not 1 <= len(rows) <= 50
            or any(type(item) is not dict or _TOKEN.fullmatch(item.get('job', '')) is None
                   or not ID.fullmatch(item.get('target',''))
                   or type(item.get('revision')) is not int or item['revision'] < 1
                   or (item.get('state'), item.get('paused_from')) not in (('queued', None), ('paused', 'queued'))
                   or type(item.get('request')) is not str
                   or type(item.get('operations')) is not list
                   or not item['operations'] or any(type(op) is not str or not op or len(op) > 128
                       for op in item['operations'])
                   for item in rows)
            or len({item['job'] for item in rows}) != len(rows)
            or len({op for item in rows for op in item['operations']}) != sum(len(item['operations']) for item in rows)):
        raise NativeQueueHandoffError('old queue recovery rows cannot be identified')
    return source, destination, tuple(rows), sealed


def queue_path(parent):
    return parent / STORAGE_FOLDER / ROOT_NAMES['pixiv_download_root'] / 'jobs.sqlite3'


def assert_db_has_no_claims(connection, rows):
    for row in rows:
        for table in ('jobs', 'job_history'):
            if connection.execute(
                f"SELECT 1 FROM {table} WHERE job_id=? OR json_extract(payload,'$.target_id')=? LIMIT 1",
                (row['job'], row['target'])).fetchone() is not None:
                raise NativeQueueHandoffError('new folder already has a record of this job or target')
        if connection.execute(
            "SELECT 1 FROM operations WHERE job_id=? OR json_extract(fingerprint,'$[1]')=? LIMIT 1",
            (row['job'], row['target'])).fetchone() is not None:
            raise NativeQueueHandoffError('new folder already has an operation for this job or target')
        for identifier in row['operations']:
            if connection.execute('SELECT 1 FROM operations WHERE operation_id=?',(identifier,)).fetchone():
                raise NativeQueueHandoffError('new folder already has this operation')


def verify_old_intents(root, rows):
    from .managed_download_requests import ManagedDownloadRequests
    requests = ManagedDownloadRequests(root, readonly=True)
    for row in rows:
        if any(_fingerprint(requests.load(identifier)) != row['request'] for identifier in row['operations']):
            raise NativeQueueHandoffError('old accepted operation contents changed')


@contextmanager
def exclusive_old_queue_restore(source, profile_scope, rows, *, account, sealed):
    from .job_service import _Store, _folder_recovery_rows, _job_payload, _regular_unlinked
    from .managed_network_stop_storage_binding import require_native_storage_binding

    path = queue_path(source)
    _regular_unlinked(path)
    require_native_storage_binding(profile_scope, path.parent)
    # No JobService is constructed or started here. In particular, do not
    # perform the normal startup-wide rewrite of interrupted/unrelated rows.
    from .portable_record_cut import record_scope
    with record_scope(path.parent):
        store = _Store(path, recovery_only=True)
        try:
            jobs, operations = store.load()
            updated = _folder_recovery_rows(jobs, store.history, operations, rows,
                                            account=account, allow_unsealed=not sealed)
            if len(updated) > 50:
                raise NativeQueueHandoffError('old queue has no room to restore exact rows')
            verify_old_intents(path.parent, rows)
            def commit():
                _regular_unlinked(path)
                info = native_io_path(path).stat()
                if store.identity != (info.st_dev, info.st_ino):
                    raise NativeQueueHandoffError('old queue database identity changed')
                with store.connection:
                    store.connection.execute('BEGIN IMMEDIATE')
                    for row in rows:
                        key = row['job']
                        if updated[key] == jobs.get(key):
                            continue
                        payload = _job_payload(updated[key])
                        if key in jobs:
                            store.connection.execute('UPDATE jobs SET payload=? WHERE job_id=?', (payload, key))
                        else:
                            store.connection.execute(
                                'INSERT INTO jobs SELECT ?, COALESCE(MAX(ordinal), -1)+1, ? FROM jobs', (key, payload))
            yield commit
        finally:
            store.close()


@contextmanager
def current_new_queue_has_no_claims(queue, destination, profile_scope, rows):
    from .job_service import _regular_unlinked
    from .managed_network_stop_storage_binding import require_native_storage_binding

    path = queue_path(destination)
    require_native_storage_binding(profile_scope, path.parent)
    with queue._condition:
        store = queue._store
        _regular_unlinked(path)
        info = native_io_path(path).stat()
        if (not queue._native_exit_freeze or queue._active is not None or queue._closed or queue._closing
                or queue._fatal or store is None or store.path != path
                or store.lock_file is None or store.lock_file.closed
                or store.identity != (info.st_dev, info.st_ino)
                or store.connection.in_transaction):
            raise NativeQueueHandoffError('new queue ownership cannot be established')
        if store.connection.execute('PRAGMA quick_check(1)').fetchone() != ('ok',):
            raise NativeQueueHandoffError('new queue is damaged')
        assert_db_has_no_claims(store.connection, rows)
        yield


@contextmanager
def new_queue_has_no_claims(destination, profile_scope, rows):
    """Hold an existing destination owner lock while proving absence read-only."""
    from .job_service import APPLICATION_ID, SCHEMA_VERSION, _regular_unlinked

    _identity(destination)
    if not native_io_path(destination).is_dir():
        raise NativeQueueHandoffError('destination parent is unavailable')
    path = queue_path(destination)
    _regular_unlinked(path)
    if path_entry_exists(destination / STORAGE_FOLDER):
        from .managed_network_stop_storage_binding import require_native_storage_binding
        require_native_storage_binding(profile_scope, path.parent)
    lock = path.with_name(path.name + '.lock')
    _regular_unlinked(lock)
    def reject_sidecars():
        if any(path_entry_exists(path.with_name(path.name + suffix)) for suffix in ('-wal','-shm','-journal')):
            raise NativeQueueHandoffError('destination queue has an unsettled database transaction')

    reject_sidecars()
    if not path_entry_exists(path):
        if path_entry_exists(lock):
            raise NativeQueueHandoffError('destination queue owner has no verifiable database')
        # The native profile is exclusively owned by the caller; a foreign
        # owner cannot initialize a second writer in an owned storage root.
        yield
        return
    if not path.is_file() or not lock.is_file() or path.stat().st_size > 256 * 1024 * 1024:
        raise NativeQueueHandoffError('destination queue cannot be inspected')
    with native_io_path(lock).open('r+b') as descriptor:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(descriptor.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        reject_sidecars()
        connection = sqlite3.connect(sqlite_readonly_uri(path, immutable=True), uri=True)
        try:
            identity = connection.execute('PRAGMA application_id').fetchone()[0]
            version = connection.execute('PRAGMA user_version').fetchone()[0]
            if identity != APPLICATION_ID or version != SCHEMA_VERSION:
                raise NativeQueueHandoffError('unverified destination queue format')
            if connection.execute('PRAGMA quick_check(1)').fetchone() != ('ok',):
                raise NativeQueueHandoffError('damaged destination queue')
            assert_db_has_no_claims(connection, rows)
            yield
        finally:
            connection.close()


def unresolved_targets(profile_root, token, destination):
    if token is None:
        return frozenset()
    plan = _file(profile_root, token, 'plan')
    archive = _read(plan)
    new_parent = Path(archive.get('destination', ''))
    old_parent = Path(archive.get('source', ''))
    if archive.get('version') != 1 or destination not in (new_parent, old_parent):
        raise NativeQueueHandoffError('queue handoff destination does not match')
    installed = _file(profile_root, token, 'installed')
    if installed.exists() and destination == new_parent:
        data = _load_bytes(plan)
        if len(data) > _LIMIT or _read(installed) != {'plan_sha256': sha256(data).hexdigest()}:
            raise NativeQueueHandoffError('queue handoff completion proof does not match')
        return frozenset()
    identities = tuple(item.get('target') for item in archive.get('jobs', ()))
    if not identities or len(identities) > 50 or any(type(item) is not str or not ID.fullmatch(item) for item in identities):
        raise NativeQueueHandoffError('queue handoff target identities do not match')
    return frozenset(identities)
