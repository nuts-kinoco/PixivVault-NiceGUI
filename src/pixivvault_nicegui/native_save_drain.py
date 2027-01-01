"""Native save-root lifetime ownership and the durable drain witness."""

from dataclasses import dataclass
from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from types import SimpleNamespace

from .fs_paths import native_io_path
from .native_profile import STORAGE_FOLDER, _assert_chain


class SaveDrainError(ValueError):
    """The old writer or the saved handoff cannot be verified."""


class SaveRootLeaseUnavailable(SaveDrainError):
    """Initial writer ownership could not be acquired or verified."""


class SaveRootLease:
    """An open OS lock on the owned directory's physical lock file."""

    def __init__(self, parent, profile_scope, *, existing=False):
        from .native_saved_artworks import assert_native_saved_parent
        from .ugoira_storage import _acquire_owner_lock

        parent = assert_native_saved_parent(parent, profile_scope)
        self.path = native_io_path(parent / STORAGE_FOLDER / '.native-save-writer.lock')
        self.scope = profile_scope
        self.parent = parent
        _assert_chain(self.path, kind='file')
        self._handle = None
        try:
            self._handle = self.path.open('r+b' if existing else 'a+b', buffering=0)
            self.check()
            _acquire_owner_lock(self._handle.fileno())
            self.check()
        except (ValueError, OSError):
            self.close()
            raise SaveRootLeaseUnavailable('保存先の書き込み所有を確認できません。') from None

    def check(self):
        if self._handle is None:
            raise SaveDrainError('保存先の書き込み所有を確認できません。')
        _assert_chain(self.path, kind='file')
        info = self.path.stat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not os.path.samestat(info, os.fstat(self._handle.fileno()))):
            raise SaveDrainError('保存先の書き込み所有を確認できません。')

    @property
    def identity(self):
        self.check()
        info = self.path.parent.stat()
        return (info.st_dev, info.st_ino)

    def close(self):
        if self._handle is not None:
            self._handle.close()
            self._handle = None


@dataclass(frozen=True)
class SaveDrain:
    parent: Path
    generation: int
    identity: tuple[int, int]
    jobs: tuple[tuple[str, str, int], ...]
    batch: str | None
    account: str | None = None
    origin_generation: int = 0

    def encode(self):
        return json.dumps([str(self.parent), self.generation, self.identity, self.jobs, self.batch, self.account,
                           self.origin_generation],
                          ensure_ascii=True, separators=(',', ':'))

    @staticmethod
    def _identifier(value):
        return isinstance(value, str) and re.fullmatch('[0-9a-f]{32}', value)

    @classmethod
    def checked_jobs(cls, jobs):
        try:
            rows = tuple((kind, job, attempt) for kind, job, attempt in jobs)
            if (len({(kind, job) for kind, job, _ in rows}) != len(rows) or any(
                    kind not in ('image', 'novel', 'ugoira', 'extension') or not cls._identifier(job)
                    or type(attempt) is not int or attempt < 1 for kind, job, attempt in rows)):
                raise ValueError()
            return rows
        except (TypeError, ValueError):
            raise SaveDrainError('旧保存先の受理記録が一致しません。') from None

    @classmethod
    def decode_evidence(cls, raw):
        try:
            parent, generation, identity, jobs, batch, account, origin_generation = json.loads(raw)
            parent = Path(parent)
            if (not parent.is_absolute() or type(generation) is not int or generation <= 0
                    or type(origin_generation) is not int or not 0 <= origin_generation < generation
                    or not isinstance(identity, list) or len(identity) != 2
                    or any(type(part) is not int or part < 0 for part in identity)
                    or not isinstance(jobs, list) or (batch is not None and not cls._identifier(batch))
                    or (account is not None and (not isinstance(account, str)
                        or not re.fullmatch('[1-9][0-9]{0,19}', account)))):
                raise ValueError()
            return cls(parent, generation, tuple(identity), cls.checked_jobs(jobs), batch, account, origin_generation)
        except (TypeError, ValueError, RecursionError):
            raise SaveDrainError('旧保存先の引継ぎ記録を確認できません。') from None

    @classmethod
    def decode(cls, raw, snapshot):
        drain = cls.decode_evidence(raw)
        if (drain.parent not in snapshot.previous_save_parents or drain.parent == snapshot.save_parent
                or drain.generation != snapshot.save_generation or drain.generation > snapshot.revision):
            raise SaveDrainError('旧保存先の引継ぎ記録を確認できません。')
        return drain


_accepted_parent = ContextVar('native_save_accepted_parent', default=None)
confirmed_queued_jobs = ContextVar('native_save_confirmed_queued_jobs', default=None)


def recovery_queue_records(lease, witness):
    """Read exact accepted rows while the old root is exclusively claimed."""
    from contextlib import closing
    from .fs_paths import sqlite_readonly_uri
    from .job_service import _Store, UNFINISHED
    from .native_profile import ROOT_NAMES

    if lease.identity != witness.identity:
        raise SaveDrainError('旧保存先の実体が変更されました。')
    base = witness.parent / STORAGE_FOLDER
    roots = {'image': base / ROOT_NAMES['pixiv_download_root'],
             'novel': base / ROOT_NAMES['novel_download_root'],
             'ugoira': base / ROOT_NAMES['ugoira_root'],
             'extension': base / ROOT_NAMES['pixiv_download_root'] / 'extension-commands'}
    queued, uncertain = {}, set()
    for kind, root in roots.items():
        path = root / 'jobs.sqlite3'
        expected = {job: attempt for media, job, attempt in witness.jobs if media == kind}
        if not expected and not native_io_path(path).exists():
            continue
        _assert_chain(path, kind='file')
        if not native_io_path(path).is_file():
            raise SaveDrainError('旧保存先のジョブ記録がありません。')
        with closing(sqlite3.connect(sqlite_readonly_uri(path, immutable=False), uri=True)) as connection:
            connection.execute('PRAGMA query_only=ON')
            connection.execute('PRAGMA trusted_schema=OFF')
            reader = SimpleNamespace(connection=connection, path=path)
            _Store._verify(reader)
            jobs, operations = _Store.load(reader)
        bound = {job for job, _ in operations.values()}
        for job_id, attempt in expected.items():
            job = jobs.get(job_id) or reader.history.get(job_id)
            if job is None or job.attempt != attempt or job_id not in bound:
                raise SaveDrainError('旧保存先の受理記録が一致しません。')
            if job.state == 'queued' and not (job.done or job.total or job.result):
                queued.setdefault(os.path.normcase(str(path)), {})[job_id] = job
            elif job.state in UNFINISHED or job.error_code == 'interrupted':
                uncertain.add((kind, job_id))
        if any(job.state in UNFINISHED and job.job_id not in expected for job in jobs.values()):
            raise SaveDrainError('旧保存先に世代を確認できないジョブがあります。')
    return queued, uncertain


@contextmanager
def accepted_save_parent(owner, identifier):
    token = _accepted_parent.set((owner, identifier))
    try:
        yield
    finally:
        _accepted_parent.reset(token)


class DrainAdmission:
    def __init__(self, services, store, witness, owners):
        self.services, self.store, self.witness = services, store, witness
        self.owners = owners
        self.lease = services._native_save_lease
        self.jobs = set(witness.jobs)

    def allows_new(self):
        parent = _accepted_parent.get()
        if parent is None:
            return False
        owner, identifier = parent
        if owner is self.services and identifier == self.witness.batch:
            return True
        extension = self.owners.get('extension')
        job = extension._jobs.get(identifier) if extension is not None and owner is extension else None
        return job is not None and ('extension', job.job_id, job.attempt) in self.jobs

    def check_new(self):
        from .job_service import JobServiceError
        if not self.allows_new():
            raise JobServiceError('保存先が変わりました。')

    def accept(self, kind, job):
        from .job_service import JobStorageError

        self.check_new()
        item = kind, job.job_id, job.attempt
        try:
            self.lease.check()
            self.store.append_save_drain_job(self.witness.generation, item)
        except (OSError, ValueError, sqlite3.Error) as error:
            raise JobStorageError('old save acceptance could not be committed') from error
        self.jobs.add(item)

    def check_job(self, kind, job):
        from .job_service import JobCancelled
        if (kind, job.job_id, job.attempt) not in self.jobs:
            raise JobCancelled('old save generation is not confirmed')
        try:
            self.lease.check()
        except (OSError, ValueError) as error:
            raise JobCancelled('old save writer is not confirmed') from error
