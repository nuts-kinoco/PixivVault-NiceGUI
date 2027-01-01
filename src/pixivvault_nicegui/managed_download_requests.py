"""Durable opaque operation intents for accepted managed Pixiv downloads."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
import re
from threading import Lock
from uuid import uuid4

from .fs_paths import native_io_path, logical_path
from .bookmark_remote_adapter import RemoteBookmark
from .managed_downloads import (MARKER, IDENTITY, ManagedDownloadError,
                                _safe_path, _read_bounded, _write, _json_unique, _fsync_dir)

LIMIT = 128 * 1024
MAX_INTENTS = 100_000
# Every store used to read every saved intent (O(N) file reads per accepted work). The whole folder is
# read once; afterwards stores count entries from a cached number, re-listing names only every
# RESCAN_EVERY stores. Intents are read, and so verified, whenever a job loads one.
RESCAN_EVERY = 500
ID = re.compile(r'[1-9][0-9]{0,19}\Z')
SHA = re.compile(r'[a-f0-9]{64}\Z')
_GEN_REL = re.compile(r'generations/work-[1-9][0-9]{0,19}-[a-f0-9]{32}/receipt\.json\Z')
KEYS = frozenset({'remote_id', 'kind', 'visibility', 'title', 'author_id',
                  'author_name', 'tags', 'created_at', 'page_count',
                  'illustration_type', 'x_restrict', 'page_count_known'})


class ManagedRequestError(ValueError):
    """Fixed error text independent of credentials and operation contents."""


def _failure(message: str, error: Exception, operation: str) -> ManagedRequestError:
    failure = ManagedRequestError(message)
    # The diagnostic contains neither filename nor exception message/object.
    failure.io_failure = {'operation': operation, 'error_type': type(error).__name__,
                          'errno': getattr(error, 'errno', None),
                          'winerror': getattr(error, 'winerror', None)}
    return failure


@dataclass(frozen=True, slots=True)
class ManagedAuthorIntent:
    """Immutable v2 accepted author selection, distinct from bookmark provenance.

    `expected_receipt_sha256` pins the generation visible at acceptance.
    New works have no predecessor; updated works always name one.
    """

    record: RemoteBookmark
    origin: str
    update_date: str
    expected_receipt_sha256: str | None
    mode: str
    expected_relative_receipt: str | None = None

    @property
    def work_id(self) -> str:
        return self.record.work_id

    @property
    def title(self) -> str:
        return self.record.title


V2_KEYS = frozenset({'version', 'source', 'record', 'origin', 'update_date',
                     'expected_receipt_sha256', 'expected_relative_receipt', 'mode'})


def _text(value, cap, nonempty=False):
    if (type(value) is not str or len(value) > cap or (nonempty and not value)
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)):
        raise ManagedRequestError('managed intent rejected')
    return value


def _spec(value: RemoteBookmark) -> dict:
    if not isinstance(value, RemoteBookmark):
        raise ManagedRequestError('managed intent rejected')
    if (type(value.remote_id) is not str or not ID.fullmatch(value.remote_id)
            or type(value.author_id) is not str or not ID.fullmatch(value.author_id)
            or value.kind != 'illustration' or value.visibility not in ('show', 'hide')
            or type(value.page_count) is not int or not 1 <= value.page_count <= 1000
            or value.page_count_known is not True
            or type(value.illustration_type) is not int or value.illustration_type not in (0, 1)
            or type(value.x_restrict) is not int or value.x_restrict not in (0, 1, 2)
            or type(value.tags) is not tuple or len(value.tags) > 100
            or (value.bookmark_count is not None
                and (type(value.bookmark_count) is not int or value.bookmark_count < 0))):
        raise ManagedRequestError('managed intent rejected')
    _text(value.title, 256)
    _text(value.author_name, 256)
    _text(value.created_at, 128)
    for tag in value.tags:
        _text(tag, 128)
    spec = {'remote_id': value.remote_id, 'kind': value.kind,
            'visibility': value.visibility, 'title': value.title,
            'author_id': value.author_id, 'author_name': value.author_name,
            'tags': list(value.tags), 'created_at': value.created_at,
            'page_count': value.page_count, 'illustration_type': value.illustration_type,
            'x_restrict': value.x_restrict, 'page_count_known': True}
    # Keep old unknown-count intents and their accepted fingerprints identical.
    if value.bookmark_count is not None:
        spec['bookmark_count'] = value.bookmark_count
    return spec


def _intent_spec(value: RemoteBookmark | ManagedAuthorIntent) -> dict:
    if isinstance(value, ManagedAuthorIntent):
        record = _spec(value.record)
        if value.origin not in ('id', 'follow') or value.mode not in ('new', 'updated'):
            raise ManagedRequestError('managed author intent rejected')
        # A new work with a missing remote updateDate is still downloadable,
        # but it remains UNKNOWN on later runs. Never invent a timestamp.
        _text(value.update_date, 128, nonempty=value.mode == 'updated')
        digest = value.expected_receipt_sha256
        expected_path = value.expected_relative_receipt
        if (digest is not None and (type(digest) is not str or SHA.fullmatch(digest) is None)):
            raise ManagedRequestError('managed author intent rejected')
        if (value.mode == 'new' and (digest is not None or expected_path is not None)
                or value.mode == 'updated' and (digest is None or
                    type(expected_path) is not str or _GEN_REL.fullmatch(expected_path) is None or
                    expected_path.split('/')[1].split('-')[1] != value.record.remote_id)):
            raise ManagedRequestError('managed author intent rejected')
        return {'version': 2, 'source': 'author', 'record': record,
                'origin': value.origin, 'update_date': value.update_date,
                'expected_receipt_sha256': digest,
                'expected_relative_receipt': expected_path, 'mode': value.mode}
    return _spec(value)


def accepted_author_fingerprint(intent: ManagedAuthorIntent, job_id: str) -> str:
    """Stable identity of one accepted job, not merely an artwork updateDate.

    JobService keeps job_id across interruption/retry. Two accepted jobs may
    observe the same remote date, so the date alone cannot authorize replay
    after a generation CAS has changed the active pointer.
    """
    if (not isinstance(intent, ManagedAuthorIntent) or type(job_id) is not str
            or re.fullmatch(r'[a-f0-9]{32}', job_id) is None):
        raise ManagedRequestError('managed author job identity rejected')
    payload = json.dumps(_intent_spec(intent), sort_keys=True, ensure_ascii=True,
                         separators=(',', ':')).encode('ascii')
    return hashlib.sha256(job_id.encode('ascii') + b'\0' + payload).hexdigest()


def _decode(data: bytes) -> dict:
    try:
        payload = json.loads(data, object_pairs_hook=_json_unique)
        if type(payload) is not dict:
            raise ValueError()
        if KEYS <= payload.keys() <= KEYS | {'bookmark_count'}:
            if type(payload['tags']) is not list:
                raise ValueError()
            restored = RemoteBookmark(**{**payload, 'tags': tuple(payload['tags']), 'thumbnail': ''})
        elif payload.keys() == V2_KEYS:
            if type(payload['version']) is not int or payload['version'] != 2:
                raise ValueError()
            inner = payload['record']
            if (type(inner) is not dict or not KEYS <= inner.keys() <= KEYS | {'bookmark_count'}
                    or type(inner.get('tags')) is not list):
                raise ValueError()
            restored = ManagedAuthorIntent(
                RemoteBookmark(**{**inner, 'tags': tuple(inner['tags']), 'thumbnail': ''}),
                payload['origin'], payload['update_date'],
                payload['expected_receipt_sha256'], payload['mode'],
                payload['expected_relative_receipt'])
        else:
            raise ValueError()
        if _intent_spec(restored) != payload:
            raise ValueError()
        return payload
    except (ValueError, TypeError, KeyError, UnicodeError, RecursionError, OverflowError):
        raise ManagedRequestError('saved intent rejected') from None


class ManagedDownloadRequests:
    _counted = None       # entries in the folder after the first full pass; None until then
    _since_scan = 0

    def __init__(self, root: Path, *, readonly=False):
        # Public paths and operation identities stay logical; only filesystem
        # boundaries receive the native spelling (including ownership checks).
        self.root = logical_path(root)
        operation = 'validate_root'
        try:
            if not self.root.is_absolute() or self.root.parent == self.root:
                raise ValueError()
            root_io = native_io_path(self.root)
            _safe_path(root_io)
            if not root_io.is_dir():
                raise ValueError()
            self.root = logical_path(root_io.resolve())
            operation = 'read_marker'
            raw = _read_bounded(native_io_path(self.root / MARKER), 4096)
            if json.loads(raw, object_pairs_hook=_json_unique) != IDENTITY:
                raise ValueError()
            self.folder = self.root / 'requests'
            self.incomplete = self.root / 'request-incomplete'
            for operation, folder in (('prepare_requests', self.folder),
                                      ('prepare_incomplete', self.incomplete)):
                folder_io = native_io_path(folder)
                _safe_path(folder_io)
                if not readonly:
                    folder_io.mkdir(exist_ok=True)
                _safe_path(folder_io)
            self._lock = Lock()
        except Exception as error:
            raise _failure('managed intent root rejected', error, operation) from None

    @classmethod
    def portable_reader(cls, folder, metadata_root):
        """Manifest entries have already passed the backup reader's identity and path checks."""
        reader=cls.__new__(cls)
        reader.folder=Path(folder)
        reader.root=Path(metadata_root)
        reader._lock=Lock()
        return reader

    def accepted_records(self, rows, operation_ids):
        accepted = {}
        for job in rows:
            if job.kind != 'pixiv-illust':
                raise ValueError('foreign job in managed download history')
            ids = operation_ids(job.job_id)
            if not ids: raise ValueError('managed job has no durable accepted request')
            values = [self.load(key) for key in ids]
            first = values[0]
            if (first.work_id != job.target_id or first.title != job.title or
                    any(not self.equivalent(first, item) for item in values)):
                raise ValueError('managed job request identity mismatch')
            accepted[job.job_id] = first
        return accepted

    @staticmethod
    def equivalent(a: RemoteBookmark, b: RemoteBookmark) -> bool:
        return _intent_spec(a) == _intent_spec(b)

    def _path(self, operation_id: str) -> Path:
        _text(operation_id, 128, nonempty=True)
        return self.folder / (hashlib.sha256(operation_id.encode('utf-8')).hexdigest() + '.json')

    def _read(self, path: Path) -> dict:
        try:
            return _decode(_read_bounded(native_io_path(path), LIMIT))
        except ManagedRequestError:
            raise
        except Exception as error:
            raise _failure('saved intent rejected', error, 'read_intent') from None

    def load(self, operation_id: str) -> RemoteBookmark | ManagedAuthorIntent:
        with self._lock:
            try:
                _safe_path(native_io_path(self.folder))
                payload = self._read(self._path(operation_id))
                from .saved_ai_metadata import read_intent_ai
                inner = payload['record'] if payload.keys() == V2_KEYS else payload
                flag = read_intent_ai(self, operation_id, payload, inner['remote_id'])
                restored = RemoteBookmark(**{**inner, 'tags': tuple(inner['tags']), 'thumbnail': '', 'ai_type': flag})
                if payload.keys() == V2_KEYS:
                    return ManagedAuthorIntent(restored, payload['origin'], payload['update_date'],
                                               payload['expected_receipt_sha256'], payload['mode'],
                                               payload['expected_relative_receipt'])
                return restored
            except ManagedRequestError:
                raise
            except Exception as error:
                raise _failure('saved intent rejected', error, 'read_intent') from None

    def release(self, operation_ids) -> int:
        """Delete the saved intents of operations whose jobs were retired; return how many.

        Only call after JobService no longer lists the operation: startup reloads the
        intent of every job it still holds, and this folder is capped at MAX_INTENTS.
        """
        removed = 0
        with self._lock:
            try:
                folder_io = native_io_path(self.folder)
                _safe_path(folder_io)
                for operation_id in operation_ids:
                    target = native_io_path(self._path(operation_id))
                    if target.is_symlink():
                        raise ManagedRequestError('managed intent directory rejected')
                    if target.exists():
                        target.unlink()
                        removed += 1
                if removed:
                    self._counted = None if self._counted is None else max(0, self._counted - removed)
                    _fsync_dir(folder_io)
            except ManagedRequestError:
                raise
            except Exception as error:
                raise _failure('managed intent release failed', error, 'release') from None
        return removed

    def store(self, operation_id: str, record: RemoteBookmark | ManagedAuthorIntent) -> None:
        spec = _intent_spec(record)
        def note_ai():
            src = record.record if isinstance(record, ManagedAuthorIntent) else record
            if src.ai_type is not None:
                from .saved_ai_metadata import record_intent_ai
                record_intent_ai(self, operation_id, spec, src.remote_id, src.ai_type)
        data = json.dumps(spec, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('ascii')
        if len(data) > LIMIT:
            raise ManagedRequestError('managed intent rejected')
        with self._lock:
            operation = 'scan_intents'
            try:
                folder_io = native_io_path(self.folder)
                _safe_path(folder_io)
                target = native_io_path(self._path(operation_id))
                if target.exists() or target.is_symlink():
                    if self._read(target) != spec:
                        raise ManagedRequestError('operation intent collision')
                    note_ai()
                    return
                count = self._counted
                if count is None or self._since_scan >= RESCAN_EVERY:
                    count = 0
                    for item in folder_io.iterdir():
                        count += 1
                        if count >= MAX_INTENTS or not re.fullmatch(r'[0-9a-f]{64}\.json', item.name):
                            raise ManagedRequestError('managed intent directory rejected')
                        if self._counted is None:
                            self._read(item)  # the first pass proves every file; later ones only list
                    self._since_scan = 0
                elif count >= MAX_INTENTS:
                    raise ManagedRequestError('managed intent directory rejected')
                incomplete_io = native_io_path(self.incomplete)
                _safe_path(incomplete_io)
                temporary = incomplete_io / ('staging-' + uuid4().hex)
                operation = 'stage_write'
                _write(temporary, data)
                operation = 'stage_fsync'
                _fsync_dir(incomplete_io)
                operation = 'publish'
                if target.exists() or target.is_symlink():
                    raise ManagedRequestError('operation intent collision')
                temporary.rename(target)
                self._counted = count + 1
                self._since_scan += 1
                operation = 'requests_fsync'
                _fsync_dir(folder_io)
                note_ai()
                # Successful publication consumes only this operation's temp.
                # Interrupted temps remain inert, never promoted or deleted on
                # restart: there is no durable ownership proof for other files.
            except ManagedRequestError:
                raise
            except Exception as error:
                raise _failure('managed intent save failed', error, operation) from None
