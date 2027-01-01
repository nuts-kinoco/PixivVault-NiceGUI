"""Application-owned serial job execution, with optional dedicated persistence.

No legacy app, network client, cookie, or default database is imported here.
The injected runner must raise on failure and return a completion receipt.
Views own only filters/selection; accepted jobs outlive individual views.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from .job_failure import job_failure_code
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from threading import Condition, RLock, Thread, current_thread
from time import monotonic, time_ns
from uuid import uuid4
from .fs_paths import native_io_path, sqlite_readonly_uri


STATES = frozenset({"queued", "running", "paused", "stopping", "done", "error", "stopped"})
UNFINISHED = frozenset({"queued", "running", "paused", "stopping"})
APPLICATION_ID = 0x50564A31
SCHEMA_VERSION = 2
# Per ledger. Was 10,000; the static-illustration ledger is also freed by retire_jobs() during bulk
# runs, the others (exports, novels, ugoira) only grow. Each commit costs O(ledger), so keep it bounded.
MAX_OPERATION_IDS = 100_000
# A normal remote GET has a ten-second per-request deadline. An abnormally
# persistent gate owner must not leave accepted jobs invisibly queued forever.
_ADMISSION_DEFER_MAX_SECONDS = 20.0


class JobServiceError(RuntimeError):
    pass


class JobCancelled(JobServiceError):
    pass


class JobRequestPaused(JobServiceError):
    """Leave the network gate before waiting for this job to resume."""


FOLDER_FORWARDED = "folder_forwarded"
FOLDER_UNCONFIRMED = "folder_handoff_unconfirmed"
FOLDER_RESTORED = "folder_restored_paused"


class JobStorageError(JobServiceError):
    pass


class JobAdmissionDeferred(JobServiceError):
    """Admission cannot observe a gate while another bounded request owns it.

    Unlike an invalid policy or corrupted durable state, this is a temporary
    refusal: do not execute the runner and do not permanently fault the queue.
    """


@dataclass(frozen=True, slots=True)
class JobSnapshot:
    job_id: str
    kind: str
    target_id: str
    title: str
    state: str = "queued"
    done: int = 0
    total: int = 0
    revision: int = 1
    attempt: int = 1
    error_code: str = ""
    result: str | None = None
    paused_from: str | None = None
    control_revision: int = 1
    recovery_account: str | None = None


def _new_job_id():
    # Time-ordered (UUIDv7 layout) so queues can be merged across media ledgers
    # without changing the stored row format.
    millis, rest = divmod(time_ns(), 1_000_000)
    return f"{millis:012x}7{rest * 4096 // 1_000_000:03x}{uuid4().hex[16:]}"


def job_created_order(job_id):
    """Sort key of a job id; ids issued before time ordering sort as oldest."""
    if not re.fullmatch(r"[a-f0-9]{12}7[a-f0-9]{19}", job_id):
        return 0
    return int(job_id[:12] + job_id[13:16], 16)


def _decode_job(payload):
    fields = json.loads(payload)
    if type(fields) is dict:
        fields.pop('enqueued_ns', None)  # written only by unreleased 2026-12-25 builds
    return JobSnapshot(**fields)


def _job_payload(job):
    fields = asdict(job)
    if job.recovery_account is None:
        del fields['recovery_account']  # unchanged encoding for non-recovered jobs
    return json.dumps(fields, ensure_ascii=True)


def _plain(value, *, maximum=256, empty=False) -> str:
    if (type(value) is not str or len(value) > maximum or (not empty and not value)
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError("invalid job field")
    return value


def _regular_unlinked(path: Path) -> None:
    # Inspect the same spelling used for IO, including every long-path ancestor.
    path = native_io_path(path)
    for item in (path, *path.parents):
        if item.is_symlink():
            raise JobStorageError("job storage links are not allowed")
        try:
            metadata = item.lstat()
        except FileNotFoundError:
            continue
        if getattr(metadata, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
            raise JobStorageError("job storage reparse points are not allowed")
        if item == path and stat.S_ISREG(metadata.st_mode) and metadata.st_nlink != 1:
            raise JobStorageError("job storage hard links are not allowed")


def create_job_schema(connection):
    connection.executescript(f"""
        BEGIN IMMEDIATE;
        PRAGMA application_id={APPLICATION_ID};
        PRAGMA user_version={SCHEMA_VERSION};
        CREATE TABLE jobs (job_id TEXT PRIMARY KEY, ordinal INTEGER NOT NULL, payload TEXT NOT NULL);
        CREATE TABLE operations (operation_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, fingerprint TEXT NOT NULL);
        CREATE TABLE job_history (job_id TEXT PRIMARY KEY, payload TEXT NOT NULL);
        COMMIT;
    """)

def portable_retained_queue(source, retained):
    """Export existing live/history/operation rows for verified retained publications only."""
    from contextlib import closing
    selected=set(retained)
    with closing(sqlite3.connect(':memory:')) as target:
        create_job_schema(target)
        if selected and source.is_file():
            with closing(sqlite3.connect(sqlite_readonly_uri(source,immutable=False),uri=True)) as connection:
                verify_job_schema(connection)
                version=connection.execute('PRAGMA user_version').fetchone()[0]
                for table, columns in [('jobs','job_id,ordinal,payload'),
                        ('operations','operation_id,job_id,fingerprint'),('job_history','job_id,payload')]:
                    if table=='job_history' and version==1:continue
                    # Stream each known table once, preserving only selected job IDs.
                    id_column=1 if table=='operations' else 0
                    rows=connection.execute(f'SELECT {columns} FROM {table}')
                    target.executemany(f'INSERT INTO {table} ({columns}) VALUES ('+
                        ','.join('?' for _ in columns.split(','))+')',
                        (row for row in rows if row[id_column] in selected))
        target.commit()
        # A broken historical publication is not evidence against its neighbours.
        # Source is read-only: filter only this in-memory recovery copy; owner
        # startup and all ordinary callers continue to use strict validation.
        live, _, history = read_job_records(target, skip_invalid_history=True)
        invalid = [jid for jid, in target.execute('SELECT job_id FROM job_history') if jid not in history]
        target.executemany('DELETE FROM job_history WHERE job_id=?',((jid,) for jid in invalid))
        target.executemany('DELETE FROM operations WHERE job_id=?',((jid,) for jid in invalid if jid not in live))
        target.commit()
        read_job_records(target)
        return target.serialize()

def verify_job_schema(connection, *, current_only=False):
    if (connection.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID
            or connection.execute("PRAGMA user_version").fetchone()[0] not in (1,SCHEMA_VERSION)):
        raise JobStorageError("unmanaged job database rejected")
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    version=connection.execute("PRAGMA user_version").fetchone()[0]
    if tables != ({"jobs", "operations"} if version==1 else {"jobs","operations","job_history"}):
        raise JobStorageError("unmanaged job database rejected")
    if current_only and (version != SCHEMA_VERSION or
                         connection.execute('PRAGMA quick_check(1)').fetchone() != ('ok',)):
        raise JobStorageError('unverified recovery database')


def _verified_history(jid,payload,bindings,bound):
    if len(payload)>8192:raise ValueError()
    item=_decode_job(payload)
    if (item.job_id!=jid or jid not in bound or item.state not in ('done','error','stopped')
        or type(item.attempt) is not int or item.attempt<1
        or type(item.revision) is not int or item.revision<1
        or type(item.control_revision) is not int or item.control_revision<1
        or type(item.done) is not int or type(item.total) is not int or not 0<=item.done<=item.total):raise ValueError()
    if re.fullmatch(r'[a-f0-9]{32}',jid) is None:raise ValueError()
    _plain(item.kind,maximum=32);_plain(item.target_id,maximum=128);_plain(item.title,empty=True)
    _plain(item.error_code,maximum=128,empty=True)
    if item.result is not None:_plain(item.result,maximum=2048,empty=True)
    if item.paused_from is not None:raise ValueError()
    fingerprint=json.dumps((item.kind,item.target_id,item.title),ensure_ascii=True)
    if (jid,fingerprint) not in bindings:raise ValueError()
    return item


def read_job_records(connection, *, skip_invalid_history=False):
    try:
        jobs = {}
        for job_id, payload in connection.execute("SELECT job_id,payload FROM jobs ORDER BY ordinal"):
            if len(payload) > 8192:
                raise ValueError()
            job = _decode_job(payload)
            if (job.job_id != job_id or not re.fullmatch(r"[a-f0-9]{32}", job_id)
                    or job.state not in STATES or type(job.attempt) is not int or job.attempt < 1
                    or type(job.revision) is not int or job.revision < 1
                    or type(job.control_revision) is not int or job.control_revision < 1
                    or type(job.done) is not int or type(job.total) is not int
                    or not 0 <= job.done <= job.total
                    or (job.recovery_account is not None and (type(job.recovery_account) is not str
                        or re.fullmatch(r'[1-9][0-9]{0,19}', job.recovery_account) is None))):
                raise ValueError()
            _plain(job.kind, maximum=32)
            _plain(job.target_id, maximum=128)
            _plain(job.title, empty=True)
            jobs[job_id] = job
        operations = {op: (jid, fingerprint) for op, jid, fingerprint in connection.execute(
            "SELECT operation_id,job_id,fingerprint FROM operations ORDER BY rowid")}
        if len(operations) > MAX_OPERATION_IDS:
            raise ValueError()
        history={}
        bindings=set(operations.values())
        bound={jid for jid,_ in bindings}
        historical = (connection.execute('SELECT job_id,payload FROM job_history') if
                      connection.execute('PRAGMA user_version').fetchone()[0] != 1 else ())
        for jid,payload in historical:
            try:
                history[jid]=_verified_history(jid,payload,bindings,bound)
            except (ValueError,TypeError,KeyError):
                if not skip_invalid_history:raise
        return jobs, operations, history
    except (ValueError, TypeError, sqlite3.Error):
        raise JobStorageError("saved job state rejected") from None


class _Store:
    def __init__(self, path: Path, *, recovery_only=False):
        self.path = Path(path)
        self.connection = None
        self.lock_file = None
        self._last_operations = None
        self._last_jobs = {};self.history = {}
        if not self.path.is_absolute():
            raise JobStorageError("job storage requires an absolute path")
        # Keep the caller's logical identity; only filesystem/VFS access uses
        # Windows extended spelling. Do not shorten or relocate the store.
        self._io_path = native_io_path(self.path)
        _regular_unlinked(self.path)
        if not recovery_only:
            if self._io_path.exists():
                self._verify()
            self._io_path.parent.mkdir(parents=True, exist_ok=True)
        lock = self._io_path.with_name(self._io_path.name + ".lock")
        _regular_unlinked(lock)
        try:
            self.lock_file = lock.open("r+b" if recovery_only else "a+b")
            if os.fstat(self.lock_file.fileno()).st_size == 0:
                if recovery_only:
                    raise OSError('unverified empty job lock')
                self.lock_file.write(b"0")
                self.lock_file.flush()
            self.lock_file.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, ValueError):
            if self.lock_file is not None:
                self.lock_file.close()
                self.lock_file = None
            raise JobStorageError("job storage is already owned or unavailable") from None
        try:
            _regular_unlinked(self.path)
            existed = self._io_path.exists()
            if recovery_only:
                if (not existed or self._io_path.stat().st_size > 256 * 1024 * 1024 or
                        any(self._io_path.with_name(self._io_path.name + suffix).exists()
                            for suffix in ('-wal', '-shm', '-journal'))):
                    raise JobStorageError('unverified recovery database')
                self._verify(current_only=True)
            elif existed:
                self._verify()
            else:
                descriptor = os.open(self._io_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
                os.close(descriptor)
            if recovery_only:
                uri = sqlite_readonly_uri(self.path, immutable=False).replace('?mode=ro', '?mode=rw')
                self.connection = sqlite3.connect(uri, uri=True, check_same_thread=False, timeout=0.1)
            else:
                self.connection = sqlite3.connect(self._io_path, check_same_thread=False, timeout=0.1)
            if not existed:
                create_job_schema(self.connection)
            self.connection.execute("PRAGMA synchronous=FULL")
            if self.connection.execute("PRAGMA user_version").fetchone()[0]==1:
                with self.connection:
                    self.connection.execute("BEGIN IMMEDIATE")
                    self.connection.execute("CREATE TABLE job_history (job_id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
                    self.connection.execute("PRAGMA user_version=2")
            identity = self._io_path.stat()
            self.identity = identity.st_dev, identity.st_ino
        except BaseException:
            self.close()
            raise

    def _verify(self, *, current_only=False):
        connection = None
        try:
            connection = sqlite3.connect(sqlite_readonly_uri(self.path, immutable=current_only), uri=True)
            verify_job_schema(connection,current_only=current_only)
        except sqlite3.Error:
            raise JobStorageError("unmanaged job database rejected") from None
        finally:
            if connection is not None:
                connection.close()

    def load(self):
        jobs, operations, self.history = read_job_records(self.connection)
        self._last_jobs=dict(jobs)
        self._last_operations=operations
        return jobs, operations

    def write(self, jobs, operations, retired=frozenset()):
        try:
            _regular_unlinked(self.path)
            current = self._io_path.stat()
            if (current.st_dev, current.st_ino) != self.identity:
                raise JobStorageError("job storage identity changed")
            history={jid: item for jid, item in self.history.items() if jid not in retired}
            bound={jid for jid,_ in operations.values()}
            for jid,old in self._last_jobs.items():
                if jid in bound and jid not in jobs:
                    history[jid]=(replace(old,state='stopped',error_code='deleted',paused_from=None,
                        revision=old.revision+1,control_revision=old.control_revision+1)
                        if old.state in UNFINISHED else old)
            for jid,item in jobs.items():
                if jid in bound and item.state not in UNFINISHED:history[jid]=item
            updates=[(jid,_job_payload(item)) for jid,item in history.items()
                     if self.history.get(jid)!=item]
            with self.connection:
                if retired:
                    self.connection.executemany('DELETE FROM job_history WHERE job_id=?',[(jid,) for jid in retired])
                    self.connection.executemany('DELETE FROM operations WHERE job_id=?',[(jid,) for jid in retired])
                self.connection.executemany('INSERT INTO job_history VALUES (?,?) ON CONFLICT(job_id) DO UPDATE SET payload=excluded.payload',updates)
                self.connection.execute("DELETE FROM jobs")
                self.connection.executemany("INSERT INTO jobs VALUES (?,?,?)", [
                    (job.job_id, index, _job_payload(job))
                    for index, job in enumerate(jobs.values())])
                if operations is not self._last_operations:
                    previous = self._last_operations or {}
                    if (len(operations) > MAX_OPERATION_IDS or any(
                            operations.get(key) != value for key, value in previous.items()
                            if value[0] not in retired)):
                        raise JobStorageError("operation ledger mutation rejected")
                    self.connection.executemany("INSERT INTO operations VALUES (?,?,?)", [
                        (op, value[0], value[1]) for op, value in operations.items() if op not in previous])
            self._last_operations = operations
            self.history=history;self._last_jobs=dict(jobs)
        except (OSError, sqlite3.Error):
            raise JobStorageError("job state could not be saved") from None

    def close(self):
        if self.connection is not None:
            self.connection.close()
            self.connection = None
        if self.lock_file is not None:
            self.lock_file.close()
            self.lock_file = None


class JobContext:
    def __init__(self, service, job_id: str, attempt: int):
        self._service = service
        self._job_id = job_id
        self._attempt = attempt

    def _state(self):
        service = self._service
        # The ledger replaces the mapping after each commit. This read also
        # works when gate admission cannot take the job's condition lock.
        job = service._jobs.get(self._job_id)
        if (service._closing or service._fatal or job is None or job.attempt != self._attempt
                or job.state in {"stopping", "stopped", "done", "error"}):
            raise JobCancelled("job no longer active")
        service._check_save_generation(job)
        return job.state

    def checkpoint(self) -> None:
        from .request_policy import wait_on_request_pause

        while wait_on_request_pause(self._service._condition, lambda: self._state() == "paused"):
            pass

    def cancel_checkpoint(self) -> None:
        """Reject stop/close at a local storage checkpoint without waiting for resume."""
        self._state()

    def request_wait_checkpoint(self) -> None:
        if self._state() == "paused":
            raise JobRequestPaused()

    def publish(self, callback, *, finish_local=False):
        """Fence an external durable CAS against pause/stop/close/stale attempts.

        The callback must be bounded local I/O and must not wait for a worker.
        Snapshot readers remain nonblocking while the control lock is held.
        A journal callback inside a storage transaction finishes locally on pause;
        the caller waits outside the storage lock before activating its output.
        """
        if not callable(callback):
            raise ValueError("invalid publication callback")
        with self._service._condition:
            if not finish_local:
                self.checkpoint()
            allowed = {"running", "paused"} if finish_local else {"running"}
            job = self._service._jobs.get(self._job_id)
            if (job is None or job.attempt != self._attempt or job.state not in allowed
                    or self._service._closing or self._service._fatal):
                raise JobCancelled("job no longer active")
            self._service._check_save_generation(job)
            return callback()

    def progress(self, done: int, total: int) -> None:
        if type(done) is not int or type(total) is not int or not 0 <= done <= total:
            raise ValueError("invalid job progress")
        service = self._service
        with service._condition:
            # Keep the checkpoint and progress publication in one lock scope.
            # Otherwise pause could land between them and look like a cancel.
            self.checkpoint()
            job = service._jobs.get(self._job_id)
            if (job is None or job.attempt != self._attempt or job.state != "running"
                    or service._closing or service._fatal):
                raise JobCancelled("job no longer active")
            if done < job.done or (job.total and total != job.total):
                raise ValueError("job progress cannot move backwards or change total")
            service._replace(job, done=done, total=total)


def _folder_recovery_rows(current, history, operations, manifest, *, account, allow_unsealed):
    """Build a paused old-owner update, or reject every row without writing."""
    updated = dict(current)
    states = set()
    for row in manifest:
        key = row['job']
        job = current.get(key) or history.get(key)
        ids = tuple(identifier for identifier, (owner, _) in operations.items() if owner == key)
        if (job is None or job.target_id != row['target'] or job.kind != 'pixiv-illust'
                or job.attempt != 1 or job.done or job.total or job.result is not None
                or ids != tuple(row['operations']) or job.recovery_account not in (None, account)):
            raise JobServiceError('old folder queue identity changed')
        if job.state == 'stopped' and job.error_code == FOLDER_FORWARDED and job.revision == row['revision'] + 1:
            states.add('sealed')
        elif (job.state == 'paused' and job.paused_from == 'queued' and job.error_code == FOLDER_RESTORED
                and current.get(key) == job and job.revision > row['revision']):
            states.add('restored')
        elif (allow_unsealed and current.get(key) == job and job.revision == row['revision']
                and (job.state, job.paused_from) == (row['state'], row['paused_from']) and not job.error_code):
            states.add('untouched')
        else:
            raise JobServiceError('old folder queue was not proved unclaimed')
        if job.error_code != FOLDER_RESTORED or job.recovery_account != account:
            updated[key] = replace(job, state='paused', paused_from='queued', error_code=FOLDER_RESTORED,
                                   revision=job.revision+1, control_revision=job.control_revision+1,
                                   recovery_account=account)
    if len(states) != 1:
        raise JobServiceError('old folder queue proofs disagree')
    return updated


class JobService:
    """Serial execution; completed snapshots are published only after persistence.

    An optional dispatch admission callback can fail closed *before* a queued
    job becomes running. A rejected job is durably paused; it is never retried
    automatically, including after an application restart. The callback must
    return an actual bool and must not do remote I/O.
    """

    def __init__(self, runner, storage: Path | None = None, *, max_jobs: int = 50,
                 dispatch_admission=None, terminal_callback=None):
        if (not callable(runner) or type(max_jobs) is not int or max_jobs < 1
                or (dispatch_admission is not None and not callable(dispatch_admission))
                or (terminal_callback is not None and not callable(terminal_callback))):
            raise ValueError("invalid job service configuration")
        self._runner = runner
        self._dispatch_admission = dispatch_admission
        self._terminal_callback = terminal_callback
        self._max_jobs = max_jobs
        self._condition = Condition(RLock())
        self._jobs: dict[str, JobSnapshot] = {}
        self._published: tuple[JobSnapshot, ...] = ()
        self._operations = {}
        self._store = None
        self._thread = None
        self._active: tuple[str, int] | None = None
        self._closing = False
        self._closed = False
        self._fatal = False
        self._native_exit_freeze = False
        self._native_drain = None
        if storage is not None:
            store = _Store(Path(storage))
            try:
                jobs, operations = store.load()
                from .native_save_drain import confirmed_queued_jobs
                plan = confirmed_queued_jobs.get()
                preserved = {} if plan is None else plan.get(os.path.normcase(str(Path(storage))), {})
                if any(jobs.get(job_id) != job for job_id, job in preserved.items()):
                    raise JobStorageError('old queued job changed after validation')
                # `stopping` without the `interrupted` error marker means an
                # explicit user Stop. A graceful application close, however,
                # also uses `stopping` for an active worker; that transition
                # carries the explicit interrupted marker. Preserve the latter
                # for verified generation reconciliation on restart.
                recovered = {key: (
                    replace(job, state="stopped", revision=job.revision + 1,
                            control_revision=job.control_revision + 1,
                            paused_from=None, error_code=job.error_code)
                    if job.state == "stopping" else
                    replace(job, state="stopped", revision=job.revision + 1,
                            control_revision=job.control_revision + 1,
                            paused_from=None, error_code="interrupted")
                    if key not in preserved and job.state in UNFINISHED and not
                       (job.state == 'paused' and job.paused_from == 'queued' and job.error_code == FOLDER_RESTORED)
                    else job)
                    for key, job in jobs.items()}
                store.write(recovered, operations)
                self._jobs, self._operations = recovered, operations
                self._published = tuple(reversed(tuple(recovered.values())))
                self._store = store
            except BaseException:
                store.close()
                raise

    @property
    def closed(self):
        return self._closed

    @property
    def faulted(self):
        return self._fatal

    def snapshot(self) -> tuple[JobSnapshot, ...]:
        # Readers run on the UI loop. Never wait for SQLite fsync or a writer's
        # control lock: publish one immutable tuple only after commit succeeds.
        return self._published

    @property
    def operation_count(self):
        return len(self._operations)

    def accepted_operations(self):
        """Durable acceptance order, including retired/deleted history.

        This is acceptance evidence only, never evidence of completion and
        never permission to replay an operation whose job has been retired.
        """
        result=[]
        for operation,(jid,raw) in self._operations.items():
            kind,target,title=json.loads(raw)
            result.append((operation,jid,kind,target,title))
        return tuple(result)

    def retained_job(self,job_id):
        """Exact terminal metadata, independent of the bounded display window."""
        with self._condition:
            return self._jobs.get(job_id) or (self._store.history.get(job_id) if self._store else None)

    def restore_retained(self,job_id):
        """Explicit owner/UI action; restore history without executing it."""
        with self._condition:
            if self._closing or self._fatal:raise JobServiceError('job service is unavailable')
            if job_id in self._jobs:return self._jobs[job_id]
            if self._active and self._active[0]==job_id:raise JobServiceError('job is still active')
            old=self._store.history.get(job_id) if self._store else None
            if old is None:return None  # legacy retirement before history existed
            # A different queue generation owns any transferred job. This
            # receipt must never create a runnable Retry under the old root.
            if old.error_code in (FOLDER_FORWARDED, FOLDER_UNCONFIRMED) or old.state not in ('error','stopped'):
                return old
            jobs=dict(self._jobs)
            while len(jobs)>=self._max_jobs:
                key=next((k for k,j in jobs.items() if j.state not in UNFINISHED),None)
                if key is None:raise JobServiceError('job queue is full')
                del jobs[key]
            recovered=replace(old,state='error',paused_from=None,revision=old.revision+1,
                control_revision=old.control_revision+1,error_code=old.error_code or 'restored_stopped')
            jobs[job_id]=recovered;self._commit(jobs)
            return recovered

    def operation_ids(self, job_id: str) -> tuple[str, ...]:
        """Read durable request identities for an existing job without doing I/O.

        Used by a managed executor to recover the exact accepted input. Deleted
        history keeps idempotency tombstones but does not authorize replay.
        """
        published, operations = self._published, self._operations
        if type(job_id) is not str or not any(job.job_id == job_id for job in published):
            return ()
        return tuple(key for key, value in operations.items() if value[0] == job_id)

    def reconcile_interrupted(self, job_id: str, *, receipt: str | None = None,
                              page_count: int | None = None) -> bool:
        """Durably resolve a recovered interrupted job after external verification.

        Only a stopped job marked by restart recovery as `interrupted` may be
        resolved. The owning service must independently validate its accepted
        intent and active receipt before supplying a completion receipt.
        Without one, the interrupted job becomes a retryable error rather
        than remaining permanently stopped with no Retry control.
        """
        if (type(job_id) is not str or
                (receipt is None and page_count is not None) or
                (receipt is not None and (type(receipt) is not str or
                    not receipt or len(receipt) > 2048 or type(page_count) is not int
                    or not 1 <= page_count <= 1000))):
            raise JobServiceError('invalid interrupted job reconciliation')
        with self._condition:
            if self._closing or self._fatal:
                raise JobServiceError('job service is unavailable')
            job = self._jobs.get(job_id)
            if job is None or job.state != 'stopped' or job.error_code != 'interrupted':
                return False
            if receipt is None:
                self._replace(job, state='error',
                              result=None, error_code='interrupted')
            else:
                self._replace(job, state='done', done=page_count, total=page_count,
                              result=receipt, error_code='')
            return True

    def reconcile_completed(self, job_id: str, *, expected_result: str, valid: bool) -> bool:
        """Owner-verified completion integrity gate, before exposing a reopened service.

        The runner owner must check its own typed receipt. An invalid result
        becomes a durable retryable error; stopped/cancelled rows are never revived.
        The expected result is a compare-and-set guard against stale inspection.
        """
        _plain(job_id, maximum=32)
        _plain(expected_result, maximum=2048)
        if type(valid) is not bool:
            raise JobServiceError('invalid completed job reconciliation')
        with self._condition:
            if self._closing or self._fatal:
                raise JobServiceError('job service is unavailable')
            job = self._jobs.get(job_id)
            if job is None or job.state != 'done' or job.result != expected_result:
                return False
            if not valid:
                self._replace(job, state='error', done=0, total=0,
                              result=None, error_code='receipt_invalid')
            return True

    def _commit(self, jobs, operations=None, retired=frozenset()):
        operations = self._operations if operations is None else operations
        if self._store is not None:
            self._store.write(jobs, operations, retired)
        self._jobs = jobs
        self._operations = operations
        self._published = tuple(reversed(tuple(jobs.values())))
        self._condition.notify_all()

    def _replace(self, job, **fields):
        if any(key in fields for key in ("state", "attempt")):
            fields["control_revision"] = job.control_revision + 1
        updated = replace(job, revision=job.revision + 1, **fields)
        self._commit(dict(self._jobs, **{job.job_id: updated}))
        return updated

    def enqueue(self, kind: str, target_id: str, title: str = "", operation_id: str | None = None) -> JobSnapshot:
        _plain(kind, maximum=32)
        _plain(target_id, maximum=128)
        _plain(title, empty=True)
        if operation_id is not None:
            _plain(operation_id, maximum=128)
        fingerprint = json.dumps((kind, target_id, title), ensure_ascii=True)
        with self._condition:
            if self._closing or self._fatal or self._native_exit_freeze:
                raise JobServiceError("job service is unavailable")
            drain = self._native_drain
            if drain is not None:
                drain[0].check_new()
            if operation_id in self._operations:
                jid, previous = self._operations[operation_id]
                if previous != fingerprint or jid not in self._jobs:
                    raise JobServiceError("operation already used")
                return self._jobs[jid]
            if operation_id is not None and len(self._operations) >= MAX_OPERATION_IDS:
                # Keep old idempotency tombstones instead of silently allowing
                # an old request to replay. The finite migration sandbox stops
                # accepting new operation IDs when its stated cap is reached.
                raise JobServiceError("job operation history is full")
            for job in self._jobs.values():
                if job.kind == kind and job.target_id == target_id and job.state in UNFINISHED:
                    if operation_id is not None:
                        operations = dict(self._operations)
                        operations[operation_id] = (job.job_id, fingerprint)
                        self._commit(dict(self._jobs), operations)
                    return job
            jobs = dict(self._jobs)
            while len(jobs) >= self._max_jobs:
                terminal = next((key for key, value in jobs.items() if value.state not in UNFINISHED), None)
                if terminal is None:
                    raise JobServiceError("job queue is full")
                del jobs[terminal]
            job = JobSnapshot(_new_job_id(), kind, target_id, title)
            jobs[job.job_id] = job
            operations = dict(self._operations)
            if operation_id is not None:
                operations[operation_id] = (job.job_id, fingerprint)
            try:
                if drain is not None:
                    drain[0].accept(drain[1], job)
                self._commit(jobs, operations)
            except JobStorageError:
                if drain is not None:
                    self._fatal = True
                    self._condition.notify_all()
                raise
            if self._thread is None:
                self._thread = Thread(target=self._work, name="pixivvault-jobs", daemon=True)
                self._thread.start()
            return job

    def _check_save_generation(self, job):
        if self._native_drain is not None:
            admission, kind = self._native_drain
            try:
                admission.check_job(kind, job)
            except JobCancelled:
                self._fatal = True
                raise

    def enqueue_with_status(self, kind, target_id, title='', operation_id=None):
        """Atomically distinguish a new job from an already accepted one."""
        with self._condition:
            existing = frozenset(self._jobs)
            job = self.enqueue(kind, target_id, title, operation_id)
            return job, job.job_id not in existing

    def folder_handoff_snapshot(self, candidates):
        """Return exact durable operation bindings from a dispatch-fenced owner."""
        with self._condition:
            if not self._native_exit_freeze or self._fatal or self._closing or self._store is None:
                raise JobServiceError('folder handoff requires a durable dispatch reservation')
            intents = []
            for job in candidates:
                if (self._jobs.get(job.job_id) != job
                        or (job.state, job.paused_from) not in (('queued', None), ('paused', 'queued'))
                        or job.attempt != 1 or job.done or job.total or job.error_code or job.result is not None):
                    raise JobServiceError('folder handoff source job is not a fresh queued attempt')
                operations = tuple((identifier, fingerprint) for identifier, (owner, fingerprint)
                                   in self._operations.items() if owner == job.job_id)
                if not operations:
                    raise JobServiceError('folder handoff source has no accepted operation')
                intents.append((job, operations))
            return tuple(intents)

    def seal_forwarded_jobs(self, candidates):
        """Commit inert source receipts before the separate destination can claim."""
        with self._condition:
            rows = self.folder_handoff_snapshot(candidates)
            jobs = dict(self._jobs)
            for job, _ in rows:
                jobs[job.job_id] = replace(job, state='stopped', paused_from=None, error_code=FOLDER_FORWARDED,
                                           revision=job.revision + 1, control_revision=job.control_revision + 1)
            try:
                self._commit(jobs)
            except JobStorageError:
                self._fatal = True
                self._condition.notify_all()
                raise

    def unseal_forwarded_jobs(self, rows):
        """Abort before destination installation while the original lease is held."""
        with self._condition:
            if not self._native_exit_freeze or self._closing or self._fatal:
                raise JobServiceError('source restoration requires original dispatch reservation')
            jobs = dict(self._jobs)
            for source, operations in rows:
                existing = jobs.get(source.job_id)
                if (existing is None or existing.error_code != FOLDER_FORWARDED
                        or self._operations is None or any(
                            self._operations.get(identifier) != (source.job_id, fingerprint)
                            for identifier, fingerprint in operations)):
                    raise JobServiceError('source restoration proof changed')
                jobs[source.job_id] = replace(source, revision=existing.revision+1,
                                               control_revision=existing.control_revision+1)
            try:
                self._commit(jobs)
            except JobStorageError:
                self._fatal = True
                self._condition.notify_all()
                raise

    def restore_verified_forwarded_as_paused(self, manifest, *, account=None):
        """Restore exact sealed rows without claiming anything under the old root."""
        with self._condition:
            if not self._native_exit_freeze or self._fatal or self._closing or self._store is None:
                raise JobServiceError('old queue is not exclusively reserved')
            jobs = _folder_recovery_rows(self._jobs, self._store.history, self._operations, manifest,
                                         account=account, allow_unsealed=False)
            if len(jobs) > self._max_jobs:
                raise JobServiceError('old queue is full')
            try:
                self._commit(jobs)
            except JobStorageError:
                self._fatal = True
                self._condition.notify_all()
                raise

    def install_forwarded_jobs(self, rows, *, start=True):
        """Install accepted IDs exactly once; existing IDs never become retried jobs."""
        with self._condition:
            if self._closing or self._closed or self._fatal or self._store is None:
                raise JobServiceError('destination queue not available')
            jobs, operations = dict(self._jobs), dict(self._operations)
            for job, identifiers in rows:
                fingerprint = json.dumps((job.kind, job.target_id, job.title), ensure_ascii=True)
                if ((job.state, job.paused_from) not in (('queued', None), ('paused', 'queued'))
                        or job.attempt != 1 or job.done or job.total or job.error_code
                        or not identifiers or any(data != fingerprint for _, data in identifiers)):
                    raise JobServiceError('invalid forwarded request')
                prior = jobs.get(job.job_id) or self._store.history.get(job.job_id)
                current_ids = {identifier for identifier, (owner, _) in operations.items()
                               if owner == job.job_id}
                incoming_ids = {identifier for identifier, _ in identifiers}
                if prior is not None:
                    # A paused job may legitimately return A→B→A without
                    # ever running. Only replace A's sealed tombstone with
                    # an exact newer generation, never another live/terminal
                    # attempt, operation identity, or request fingerprint.
                    if (prior.error_code != FOLDER_FORWARDED or prior.state != 'stopped'
                            or (prior.kind, prior.target_id, prior.title, prior.attempt) !=
                               (job.kind, job.target_id, job.title, job.attempt)
                            or prior.revision >= job.revision or prior.control_revision >= job.control_revision
                            or current_ids != incoming_ids
                            or any(operations.get(key) != (job.job_id, fingerprint) for key in incoming_ids)):
                        raise JobServiceError('destination already recorded this job')
                    jobs.pop(job.job_id, None)
                elif current_ids or any(identifier in operations for identifier in incoming_ids):
                    raise JobServiceError('destination already recorded this operation')
                if any(value.kind == job.kind and value.target_id == job.target_id
                       and value.state in UNFINISHED for value in jobs.values()):
                    raise JobServiceError('destination already owns a live job for this work')
                new_ids = incoming_ids - current_ids
                if len(incoming_ids) != len(identifiers) or len(operations) + len(new_ids) > MAX_OPERATION_IDS:
                    raise JobServiceError('forwarded operation history capacity exceeded')
                while len(jobs) >= self._max_jobs:
                    terminal = next((key for key, item in jobs.items() if item.state not in UNFINISHED), None)
                    if terminal is None:
                        raise JobServiceError('destination queue is full')
                    del jobs[terminal]
                jobs[job.job_id] = replace(job, revision=job.revision + 2,
                                           control_revision=job.control_revision + 2)
                operations.update({identifier: (job.job_id, fingerprint) for identifier, _ in identifiers})
            if rows:
                try:
                    self._commit(jobs, operations)
                except JobStorageError:
                    self._fatal = True
                    self._condition.notify_all()
                    raise
                if start:
                    self.start_forwarded_jobs()

    def withhold_unconfirmed_forwarded_jobs(self, rows):
        with self._condition:
            if not self._native_exit_freeze:
                raise JobServiceError('destination must remain fenced')
            jobs = dict(self._jobs)
            try:
                for original, _ in rows:
                    job = jobs.get(original.job_id)
                    if job is None or (job.state, job.paused_from) not in (('queued', None), ('paused', 'queued')):
                        raise JobStorageError('destination forwarded row changed')
                    jobs[job.job_id] = replace(job, state='stopped', paused_from=None,
                                               error_code=FOLDER_UNCONFIRMED, revision=job.revision + 1,
                                               control_revision=job.control_revision + 1)
                self._commit(jobs)
            except BaseException:
                self._fatal = True
                self._condition.notify_all()
                raise

    def start_forwarded_jobs(self):
        with self._condition:
            if (not self._closing and not self._fatal and not self._native_exit_freeze
                    and self._thread is None and any(job.state == 'queued' for job in self._jobs.values())):
                self._thread = Thread(target=self._work, name="pixivvault-jobs", daemon=True)
                self._thread.start()

    def retire_jobs(self, job_ids) -> tuple[str, ...]:
        """Forget finished jobs together with their operation IDs (bulk-run capacity).

        The operation ledger is append-only and capped, so a long author run would
        otherwise fill it. Owner API: the caller must already have recorded each
        job's outcome elsewhere and must not retire a job another component still
        needs. Only terminal, non-active jobs are retired; the rest are left alone.
        Jobs, their operations and their history leave in one transaction. A retired
        operation ID may be accepted again as a new request.
        """
        ids = set(job_ids)
        if any(type(job_id) is not str or not re.fullmatch(r"[a-f0-9]{32}", job_id) for job_id in ids):
            raise JobServiceError("invalid job id")
        with self._condition:
            if self._closing or self._fatal:
                raise JobServiceError("job service is unavailable")
            retire = set()
            for job_id in ids:
                job = self._jobs.get(job_id) or (self._store.history.get(job_id) if self._store else None)
                drain = self._native_drain
                if (drain is not None and job is not None
                        and (drain[1], job_id, job.attempt) in drain[0].jobs):
                    continue
                if (job is not None and job.state in ("done", "error", "stopped")
                        and job.error_code not in (FOLDER_FORWARDED, FOLDER_UNCONFIRMED)
                        and not (self._active and self._active[0] == job_id)):
                    retire.add(job_id)
            if not retire:
                return ()
            jobs = {key: job for key, job in self._jobs.items() if key not in retire}
            operations = {key: value for key, value in self._operations.items() if value[0] not in retire}
            try:
                self._commit(jobs, operations, frozenset(retire))
            except JobStorageError:
                self._fatal = True
                self._condition.notify_all()
                raise
            return tuple(sorted(retire))

    def _move_queued_locked(self, job_id: str, delta: int) -> bool:
        entries = list(self._jobs.items())
        queued_indices = [index for index, (_, item) in enumerate(entries) if item.state == "queued"]
        position = next((idx for idx, entry_idx in enumerate(queued_indices)
                         if entries[entry_idx][0] == job_id), None)
        if position is None:
            return False
        target_position = position + delta
        if not 0 <= target_position < len(queued_indices):
            return False
        src_index = queued_indices[position]
        dst_index = queued_indices[target_position]
        src_id, src_job = entries[src_index]
        dst_id, dst_job = entries[dst_index]
        entries[src_index] = (
            dst_id,
            replace(dst_job, revision=dst_job.revision + 1, control_revision=dst_job.control_revision + 1),
        )
        entries[dst_index] = (
            src_id,
            replace(src_job, revision=src_job.revision + 1, control_revision=src_job.control_revision + 1),
        )
        self._commit(dict(entries))
        return True

    def control(self, job_id: str, action: str, expected_revision: int | None = None,
                expected_control_revision: int | None = None) -> bool:
        with self._condition:
            if (self._closing or self._fatal
                    or (self._native_drain is not None and action in {'delete', 'retry'})
                    or (self._native_exit_freeze and action in {"retry", "resume", "move_up", "move_down"})):
                return False
            job = self._jobs.get(job_id)
            if (job is None or job.error_code in (FOLDER_FORWARDED, FOLDER_UNCONFIRMED)
                    or (self._native_exit_freeze and (job.state, job.paused_from) in
                        (('queued', None), ('paused', 'queued')))
                    or (expected_revision is not None and (
                        type(expected_revision) is not int or expected_revision != job.revision))):
                return False
            if (expected_control_revision is not None and
                    (type(expected_control_revision) is not int or expected_control_revision != job.control_revision)):
                return False
            if action == "delete":
                # The in-flight context keeps its identity and sees absence as
                # cancellation at its next checkpoint; it cannot revive the row.
                jobs = dict(self._jobs)
                del jobs[job_id]
                self._commit(jobs)
                return True
            if action == "pause" and job.state in {"queued", "running"}:
                self._replace(job, state="paused", paused_from=job.state)
            elif action == "resume" and job.state == "paused":
                if job.error_code == FOLDER_RESTORED and self._dispatch_admission is not None:
                    try:
                        if self._dispatch_admission(job) is not True:
                            return False  # keep the durable recovery receipt
                    except (JobAdmissionDeferred, JobStorageError):
                        return False
                    except Exception as error:
                        if job_failure_code(error) in ('verification_pending', 'retry_pending'):
                            return False
                        raise
                self._replace(job, state=job.paused_from or "queued", paused_from=None,
                              error_code="" if job.error_code == FOLDER_RESTORED else job.error_code)
                if (job.paused_from or 'queued') == 'queued':
                    self.start_forwarded_jobs()
            elif action == "stop" and job.state in {"queued", "running", "paused"}:
                # A never-started attempt has no runner to acknowledge cancellation.
                waiting = job.state == "queued" or (job.state == "paused" and job.paused_from == "queued")
                active = self._active == (job.job_id, job.attempt)
                self._replace(job, state="stopped" if waiting and not active else "stopping", paused_from=None)
            elif action == "retry" and job.state == "error":
                if any(other.job_id != job_id and other.kind == job.kind and other.target_id == job.target_id
                       and other.state in UNFINISHED for other in self._jobs.values()):
                    return False
                self._replace(job, state="queued", attempt=job.attempt + 1, done=0, total=0,
                              error_code="", result=None, paused_from=None)
                if self._thread is None:
                    self._thread = Thread(target=self._work, name="pixivvault-jobs", daemon=True)
                    self._thread.start()
            elif action in {"move_up", "move_down"} and job.state == "queued":
                return self._move_queued_locked(job_id, -1 if action == "move_up" else 1)
            else:
                return False
            return True

    def _work(self):
        deferred_job_id = None
        deferred_since = None
        while True:
            terminal = None
            with self._condition:
                if self._closing or self._fatal:
                    return
                try:
                    for job in tuple(self._jobs.values()):
                        if job.state == "stopping":
                            self._replace(job, state="stopped")
                    # A queued-origin pause reserves its own job only; it must
                    # not prevent later queued jobs from running serially.
                    next_job = None if self._native_exit_freeze else next(
                        (job for job in self._jobs.values() if job.state == "queued"), None)
                    if next_job is None:
                        deferred_job_id, deferred_since = None, None
                        self._condition.wait()
                        continue
                    if deferred_job_id != next_job.job_id:
                        deferred_job_id, deferred_since = next_job.job_id, None
                    try:
                        self._check_save_generation(next_job)
                    except JobCancelled:
                        self._condition.notify_all()
                        return
                    if self._dispatch_admission is not None:
                        try:
                            allowed = self._dispatch_admission(next_job)
                            if type(allowed) is not bool:
                                raise JobServiceError("invalid dispatch admission result")
                        except JobAdmissionDeferred:
                            # An in-flight guarded GET may hold the durable
                            # gate lock. Never admit the queued runner until
                            # a fresh check succeeds; release the queue lock
                            # before retrying so control/UI remain available.
                            if deferred_since is None:
                                deferred_since = monotonic()
                            if monotonic() - deferred_since >= _ADMISSION_DEFER_MAX_SECONDS:
                                # Persistent OS lock ownership / permission
                                # uncertainty is visible and durable. Only an
                                # explicit Resume can re-evaluate admission;
                                # there is never an automatic GET retry.
                                self._replace(next_job, state="paused", paused_from="queued",
                                              error_code="admission_unavailable")
                                deferred_job_id, deferred_since = None, None
                                continue
                            self._condition.wait(timeout=0.1)
                            continue
                        except Exception as error:
                            reason = job_failure_code(error)
                            if reason in ('verification_pending', 'retry_pending'):
                                self._replace(next_job, state="paused", paused_from="queued", error_code=reason)
                                deferred_job_id, deferred_since = None, None
                                continue
                            # A broken/indeterminate safety policy cannot
                            # authorize execution. Leave the last committed
                            # queued state untouched; no runner is invoked.
                            self._fatal = True
                            self._condition.notify_all()
                            return
                        deferred_job_id, deferred_since = None, None
                        if not allowed:
                            # Durable rather than a volatile sleep: a later
                            # enqueue, user retry or restart cannot silently
                            # run work rejected by a network stop policy.
                            self._replace(next_job, state="paused", paused_from="queued",
                                          error_code="admission_blocked")
                            continue
                    job = self._replace(next_job, state="running", error_code="")
                    self._active = (job.job_id, job.attempt)
                except JobStorageError:
                    self._fatal = True
                    self._condition.notify_all()
                    return
            context = JobContext(self, job.job_id, job.attempt)
            result, outcome, reason = None, "done", ""
            try:
                if job.kind == 'extension-command':
                    from .native_save_drain import accepted_save_parent
                    with accepted_save_parent(self, job.job_id):
                        result = self._runner(job, context)
                else:
                    result = self._runner(job, context)
                if type(result) is not str or not result or len(result) > 2048:
                    raise ValueError("runner did not produce a completion receipt")
                context.checkpoint()
            except JobCancelled:
                outcome = "stopped"
            except Exception as error:
                outcome, reason = "error", job_failure_code(error)
            with self._condition:
                current = self._jobs.get(job.job_id)
                self._active = None
                if self._native_drain is not None and self._fatal:
                    self._condition.notify_all()
                    return
                if current is not None and current.attempt == job.attempt:
                    if self._closing or current.state in {"stopping", "stopped"}:
                        outcome = "stopped"
                        reason = ("interrupted" if self._closing and
                                  current.error_code == "interrupted" else "")
                    try:
                        terminal = self._replace(current, state=outcome, paused_from=None, error_code=reason,
                                                 result=result if outcome == "done" else None)
                    except JobStorageError:
                        self._fatal = True
                        # A storage fault is a separate volatile diagnostic.
                        # Keep the last committed snapshot; never publish a
                        # terminal state which the database did not accept.
                self._condition.notify_all()
            # Keep callbacks outside the job lock, after durable publication.
            if terminal is not None and self._terminal_callback is not None:
                try:
                    self._terminal_callback(terminal)
                except Exception:
                    pass

    def close(self, *, timeout: float = 10.0) -> None:
        with self._condition:
            if self._closed:
                return
            if self._thread is current_thread():
                raise JobServiceError("job worker cannot close its owner")
            self._closing = True
            jobs = {key: replace(job, state="stopping" if self._active and self._active[0] == key else "stopped",
                                 revision=job.revision + 1, control_revision=job.control_revision + 1,
                                 paused_from=None,
                                 error_code=(job.error_code if job.state == "stopping" else "interrupted"))
                    if job.state in UNFINISHED and not (self._native_drain is not None and job.state == 'queued') and not
                       (job.state == 'paused' and job.paused_from == 'queued' and job.error_code == FOLDER_RESTORED)
                    else job for key, job in self._jobs.items()}
            if self._native_drain is None or not self._fatal:
                try:
                    self._commit(jobs)
                except JobStorageError:
                    self._fatal = True
            if self._fatal:
                self._condition.notify_all()
            thread = self._thread
        if thread is not None and thread is not current_thread():
            thread.join(timeout=timeout)
            if thread.is_alive():
                raise JobServiceError("job worker has not stopped")
        with self._condition:
            if self._store is not None:
                self._store.close()
            self._closed = True
