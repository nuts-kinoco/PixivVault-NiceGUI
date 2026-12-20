"""Owned, bounded provenance for managed illustration queue folder handoffs."""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from uuid import uuid4
import json
import os
import re

from .managed_download_requests import ID, _intent_spec, ManagedAuthorIntent
from .native_profile import PROFILE_MARKER, PROFILE_IDENTITY, _assert_chain, _owned_marker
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
    if phase not in ('plan', 'sealed', 'installed'):
        raise NativeQueueHandoffError('invalid queue handoff phase')
    path = _journal_dir(profile_root) / f'{token}-{phase}.json'
    _assert_chain(path, kind='file')
    return path


def _write_new(path, payload):
    data = (json.dumps(payload, ensure_ascii=True, sort_keys=True) + '\n').encode()
    if len(data) > _LIMIT:
        raise NativeQueueHandoffError('queue handoff evidence exceeds storage limit')
    with path.open('xb') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _read(path):
    with path.open('rb') as stream:
        payload = stream.read(_LIMIT + 1)
    if len(payload) > _LIMIT:
        raise NativeQueueHandoffError('queue handoff evidence exceeds storage limit')
    return json.loads(payload)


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
    raw = path.read_bytes()
    if len(raw) > _LIMIT or sealed != {'plan_sha256': sha256(raw).hexdigest()}:
        raise NativeQueueHandoffError('source queue handoff was not durably sealed')
    value = json.loads(raw)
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
    data = plan.read_bytes()
    if len(data) > _LIMIT:
        raise NativeQueueHandoffError('queue handoff evidence exceeds storage limit')
    _write_new(_file(profile_root, token, phase), {'plan_sha256': sha256(data).hexdigest()})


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
        data = plan.read_bytes()
        if len(data) > _LIMIT or _read(installed) != {'plan_sha256': sha256(data).hexdigest()}:
            raise NativeQueueHandoffError('queue handoff completion proof does not match')
        return frozenset()
    identities = tuple(item.get('target') for item in archive.get('jobs', ()))
    if not identities or len(identities) > 50 or any(type(item) is not str or not ID.fullmatch(item) for item in identities):
        raise NativeQueueHandoffError('queue handoff target identities do not match')
    return frozenset(identities)
