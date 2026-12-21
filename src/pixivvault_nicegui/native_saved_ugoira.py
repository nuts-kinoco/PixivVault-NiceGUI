"""Playback from earlier native roots, without a historical writer or job recovery."""
from contextlib import closing
from copy import deepcopy
import json
import re
import sqlite3
from threading import RLock, local
from types import SimpleNamespace

from . import ugoira_storage as storage
from .author_storage import AuthorStorage, LEDGER
from .fs_paths import native_io_path, sqlite_readonly_uri
from .job_service import APPLICATION_ID, MAX_OPERATION_IDS, SCHEMA_VERSION, JobSnapshot, _Store, _plain
from .managed_downloads import _json_unique, _read_bounded, _safe_path
from .managed_ugoira import ManagedUgoiraError, ManagedUgoiraJobs, _require_job_owner_marker
from .native_profile import ROOT_NAMES, STORAGE_FOLDER
from .native_saved_artworks import assert_native_saved_parent
from .ugoira_practical import PracticalUgoiraJobs, digest


def _db_stamp(db):
    for suffix in ('-journal', '-wal', '-shm'):
        try:
            db.with_name(db.name + suffix).lstat()
        except FileNotFoundError:
            continue
        raise ManagedUgoiraError()
    _safe_path(db, file=True)
    info = db.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


class _SavedJobHistory:
    """Only data from durable accepted operations, not replayable executable jobs."""
    def __init__(self, db):
        self.path = db
        before = _db_stamp(db)
        with closing(sqlite3.connect(sqlite_readonly_uri(db, immutable=True), uri=True)) as conn:
            conn.execute('PRAGMA query_only=ON')
            conn.execute('PRAGMA trusted_schema=OFF')
            version = conn.execute('PRAGMA user_version').fetchone()[0]
            if (conn.execute('PRAGMA application_id').fetchone()[0] != APPLICATION_ID
                    or version not in (1, SCHEMA_VERSION)):
                raise ManagedUgoiraError()
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            if tables != ({'jobs', 'operations'} if version == 1 else {'jobs', 'operations', 'job_history'}):
                raise ManagedUgoiraError()
            for table in tables:
                if conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0] > MAX_OPERATION_IDS:
                    raise ManagedUgoiraError()
            if version == SCHEMA_VERSION:
                self.connection = conn
                jobs, operations = _Store.load(self)
                jobs = {**self.history, **jobs}
                del self.connection
            else:
                # Version 1 had no retired-job table; never upgrade a retained ledger.
                jobs = {}
                operations = {op: (jid, fingerprint) for op, jid, fingerprint in conn.execute(
                    'SELECT operation_id,job_id,fingerprint FROM operations ORDER BY rowid')}
                for jid, payload in conn.execute('SELECT job_id,payload FROM jobs ORDER BY ordinal'):
                    if not isinstance(payload, str) or len(payload) > 8192:
                        raise ManagedUgoiraError()
                    item = JobSnapshot(**json.loads(payload, object_pairs_hook=_json_unique))
                    if item.job_id != jid:
                        raise ManagedUgoiraError()
                    jobs[jid] = item
        if _db_stamp(db) != before:
            raise ManagedUgoiraError()
        self.stamp = before
        self._records = {}
        self._operations = []
        for op, (jid, fingerprint) in operations.items():
            item = jobs.get(jid)
            if item is None or item.state != 'done':
                continue
            if (re.fullmatch(r'[a-f0-9]{32}', jid) is None
                    or item.kind not in ('ugoira-frames', 'ugoira-gif', 'ugoira-mp4')
                    or type(item.attempt) is not int or item.attempt < 1
                    or item.paused_from is not None
                    or fingerprint != json.dumps((item.kind, item.target_id, item.title), ensure_ascii=True)):
                raise ManagedUgoiraError()
            _plain(item.target_id, maximum=64)
            _plain(item.result, maximum=128)
            self._records[jid] = item
            self._operations.append((op, jid, item.kind, item.target_id, item.title))

    def accepted_operations(self):
        return self._operations

    def retained_job(self, job_id):
        return self._records.get(job_id)

    def verify_unchanged(self):
        if _db_stamp(self.path) != self.stamp:
            raise ManagedUgoiraError()


class _RetainedUgoira:
    closed = False  # The read-only AuthorStorage view is valid only during this scan.
    # Borrow only inspection/playback operations. No producer is constructed.
    _spec = PracticalUgoiraJobs._spec
    _read_stored_source = PracticalUgoiraJobs._read_stored_source
    entry = PracticalUgoiraJobs.entry
    _completed_jobs = PracticalUgoiraJobs._completed_jobs
    current = PracticalUgoiraJobs.current
    _damaged_gif_completion = PracticalUgoiraJobs._damaged_gif_completion
    library = PracticalUgoiraJobs.library
    playback = PracticalUgoiraJobs.playback
    _verified_result = ManagedUgoiraJobs._verified_result
    _verified_mp4 = ManagedUgoiraJobs._verified_mp4
    _reference_stamp = ManagedUgoiraJobs._reference_stamp
    _reference_gif = ManagedUgoiraJobs._reference_gif

    def __init__(self, parent, profile_scope):
        self.parent = assert_native_saved_parent(parent, profile_scope)
        self.scope = profile_scope
        self.root = native_io_path(self.parent / STORAGE_FOLDER / ROOT_NAMES['ugoira_root'])
        self.requests = self.root / 'requests'
        self.request_incomplete = self.root / 'request-incomplete'
        self.gifs = self.root / 'gifs'
        self.mp4s = self.root / 'mp4s'
        frame_root = self.root / 'media'
        self.frames = SimpleNamespace(root=frame_root, frames=frame_root / 'frames')
        # Guard in the reused entry() only; _load is read-only regardless.
        self._fetch_state = local()
        self._fallback_refs = {}
        self.assert_owned()
        self.jobs = _SavedJobHistory(self.root / 'jobs.sqlite3')
        self.author_storage = None
        if (self.root.parent / LEDGER).is_dir():
            self.author_storage = AuthorStorage(SimpleNamespace(ugoira=self), self, read_only=True)

    def assert_owned(self):
        if assert_native_saved_parent(self.parent, self.scope) != self.parent:
            raise ManagedUgoiraError()
        _require_job_owner_marker(self.root)

    def _load(self, key, checkpoint=lambda: None):
        checkpoint()
        spec = self._spec(key)
        return self._read_stored_source(spec, self.requests / key / 'source-pointer.json', checkpoint)

    def _source(self, token, inspection, checkpoint=lambda: None):
        checkpoint()
        if re.fullmatch(r'[a-f0-9]{32}', token) is None:
            raise ManagedUgoiraError()
        if _read_bounded(self.frames.root / storage.MARKER, 4096) != storage._MARKER_BYTES:
            raise ManagedUgoiraError()
        metadata, receipt = storage._metadata(inspection)
        folder = self.frames.frames / token
        completion = storage._completion_bytes(token, digest(receipt))
        # Frames are checked against the already decoded, sealed source ZIP.
        # Do not call the frame writer's reconciliation/owner lock here.
        storage._verify_contents(folder, inspection, metadata, receipt, completion, checkpoint)
        return storage._saved_result(token, inspection, receipt)

    def _find_source(self, job, inspection, checkpoint):
        match = re.fullmatch(r'media/frames/([a-f0-9]{32})/receipt[.]json', job.result or '')
        if match is None:
            raise ManagedUgoiraError()
        return self._source(match[1], inspection, checkpoint)

    def verify_unchanged(self):
        self.jobs.verify_unchanged()
        self.assert_owned()


class RetainedUgoiraLibrary:
    """Keep active-first results and use the exact verified owner's playback."""
    def __init__(self, locations, startup=None):
        self.locations = locations
        self.startup = startup
        self.startup_failures = 0
        self.startup_unavailable = 0
        self.startup_damaged = 0
        self._verified = {}
        self.unavailable_count = 0
        self._lock = RLock()

    def startup_steps(self, active_owner):
        for parent in self.locations.readonly_parents(has_writer=active_owner is not None):
            yield lambda stop_check, root=parent: self._verify_startup_root(root, stop_check)

    def _verify_startup_root(self, parent, stop_check):
        damaged = 0

        def checkpoint():
            if stop_check():
                raise ManagedUgoiraError()

        def count_damage():
            nonlocal damaged
            damaged += 1

        try:
            if not self._has_root(parent):
                return
            owner = _RetainedUgoira(parent, self.locations.profile_scope)
            entries = owner.library(checkpoint=checkpoint, on_damaged=count_damage)
            owner.verify_unchanged()
            if not stop_check():
                with self._lock:
                    self._verified[parent] = owner, entries
                    self.startup_damaged += damaged
        except (OSError, ValueError, RuntimeError, sqlite3.Error, TypeError, KeyError):
            if not stop_check():
                if parent in self.locations.previous_parents:
                    self.startup_unavailable += 1
                else:
                    self.startup_failures += 1

    def _has_root(self, parent):
        native = assert_native_saved_parent(parent, self.locations.profile_scope)
        root = native_io_path(native / STORAGE_FOLDER / ROOT_NAMES['ugoira_root'])
        try:
            root.lstat()
        except FileNotFoundError:
            return False
        return True

    def _retained_rows(self, parent):
        if self.startup is not None:
            if self.startup.failed or parent not in self._verified:
                return None
            owner, entries = self._verified[parent]
        else:
            if not self._has_root(parent):
                return None
            owner = _RetainedUgoira(parent, self.locations.profile_scope)
            entries = owner.library()
        owner.verify_unchanged()
        return owner, entries

    def _routes(self, active_owner):
        rows = {}
        unavailable = 0
        if active_owner is not None:
            for row in active_owner.library():
                spec = row['spec']
                rows[spec['work_id'], spec['output']] = active_owner, row
        for parent in self.locations.readonly_parents(has_writer=active_owner is not None):
            try:
                verified = self._retained_rows(parent)
                if verified is None:
                    continue
                owner, entries = verified
                for row in entries:
                    spec = row['spec']
                    rows.setdefault((spec['work_id'], spec['output']), (owner, row))
            except (OSError, ValueError, RuntimeError, sqlite3.Error, TypeError, KeyError):
                unavailable += 1
        self.unavailable_count = unavailable
        return rows

    def library(self, active_owner):
        with self._lock:
            rows = self._routes(active_owner)
            return tuple(deepcopy(row) if owner is not active_owner else row
                         for owner, row in rows.values())

    def current(self, active_owner, work_id, output_format):
        # Verify just the matching historical output, never open a writer.
        with self._lock:
            for parent in self.locations.readonly_parents(has_writer=active_owner is not None):
                try:
                    if self.startup is not None:
                        verified = self._retained_rows(parent)
                        if verified is None:
                            continue
                        owner, entries = verified
                        pinned = next((row for row in entries if
                                       (row['spec']['work_id'], row['spec']['output']) == (work_id, output_format)), None)
                        if pinned is None:
                            continue
                    else:
                        owner = self._open_parent(parent)
                        if owner is None:
                            continue
                    saved = owner.current(work_id, output_format)
                    owner.verify_unchanged()
                except (OSError, ValueError, RuntimeError, sqlite3.Error, TypeError, KeyError):
                    continue
                if saved is not None and (self.startup is None or saved == pinned):
                    return owner, saved
        return None

    def playback(self, active_owner, entry):
        key = entry['spec']['work_id'], entry['spec']['output']
        with self._lock:
            if active_owner is not None and not self.locations.readonly_parents(has_writer=True):
                return active_owner.playback(entry)
            resolved = self._routes(active_owner).get(key)
            if resolved is None or resolved[1] != entry:
                raise ManagedUgoiraError()
            owner, verified = resolved
            result = owner.playback(verified)
            if owner is not active_owner:
                owner.verify_unchanged()
            return result
