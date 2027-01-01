"""Read-only validation of Native novel storage."""
from collections import Counter
from contextlib import closing, contextmanager
from itertools import islice
import os
import re
import sqlite3
from threading import RLock

from .fs_paths import native_io_path, sqlite_readonly_uri
from .job_service import APPLICATION_ID, SCHEMA_VERSION
from .managed_downloads import _read_bounded
from .managed_novel_jobs import ManagedNovelError, ManagedNovelJobs, _MARKER as JOBS_MARKER, _MAX_LEDGER, _require
from .native_profile import ROOT_NAMES, STORAGE_FOLDER
from .native_saved_artworks import assert_native_saved_parent
from .novel_storage import NovelExportStore, NovelStorageError, NovelStorageIntegrityError, NovelStorageIOError, ROOT_MARKER, _MARKER, _safe


_JOBS_MARKER_NAME = '.pixivvault-novel-jobs.json'
_LEGACY_NOVEL = re.compile(r'.+\([1-9][0-9]{0,19}\)\.(txt|epub)', re.IGNORECASE)
_AVAILABLE = frozenset({'absent', 'empty_folder', 'empty_initialized', 'verified'})


class _NovelInspectionError(ValueError):
    """A fixed category for diagnostics and local startup decisions."""


def _legacy_layout(root):
    # Flet places title(id).TXT/EPUB in an author directory, with an optional
    # work directory. Recognize names only. These are never managed receipts.
    frontier = [root]
    remaining = 128
    for _ in range(3):
        next_level = []
        for folder in frontier:
            _safe(folder)
            with os.scandir(folder) as entries:
                for entry in islice(entries, remaining):
                    remaining -= 1
                    if entry.is_file(follow_symlinks=False) and _LEGACY_NOVEL.fullmatch(entry.name):
                        _safe(native_io_path(folder / entry.name), file=True)
                        return True
                    if entry.is_dir(follow_symlinks=False):
                        next_level.append(folder / entry.name)
            if not remaining:
                return False
        frontier = next_level
    return False


def _empty_initialized_root(root, exports):
    db = root / 'jobs.sqlite3'

    def stamp():
        for suffix in ('-wal', '-shm', '-journal'):
            try:
                db.with_name(db.name + suffix).lstat()
            except FileNotFoundError:
                continue
            raise _NovelInspectionError('queue_unconfirmed')
        _safe(db, file=True)
        info = db.stat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    try:
        before = stamp()
        with closing(sqlite3.connect(sqlite_readonly_uri(db), uri=True, timeout=1)) as db_conn:
            version = db_conn.execute('PRAGMA user_version').fetchone()[0]
            tables = {row[0] for row in db_conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            expected = {'jobs', 'operations'} if version == 1 else {'jobs', 'operations', 'job_history'}
            if (db_conn.execute('PRAGMA application_id').fetchone()[0] != APPLICATION_ID
                    or version not in (1, SCHEMA_VERSION) or tables != expected):
                raise _NovelInspectionError('queue_unconfirmed')
            if any(db_conn.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone() for table in expected):
                return False
        if stamp() != before:
            raise _NovelInspectionError('queue_unconfirmed')
    except FileNotFoundError:
        return False
    except sqlite3.Error:
        raise _NovelInspectionError('queue_unconfirmed') from None
    for folder in (exports / 'outputs', exports / '.staging'):
        _safe(folder)
        if next(folder.iterdir(), None) is not None:
            return False
    if {child.name for child in root.iterdir()} - {_JOBS_MARKER_NAME, 'jobs.sqlite3', 'jobs.sqlite3.lock', 'exports'}:
        return False
    return not (root / 'novel-journal.json').exists()


class _RetainedNovelExports:
    # Reuse exact receipt/completion/payload validation, without the writable
    # exporter or its filesystem-backed writer lock.
    reconcile = NovelExportStore.reconcile
    _verify = staticmethod(NovelExportStore._verify)

    def __init__(self, root):
        self.root = native_io_path(root)
        self._lock = RLock()
        with self._locked():
            pass

    @contextmanager
    def _locked(self):
        with self._lock:
            _safe(self.root)
            _require(_read_bounded(self.root / ROOT_MARKER, 4096) == _MARKER)
            yield


class _RetainedNovels:
    _validate_proof = staticmethod(ManagedNovelJobs._validate_proof)
    _verified = ManagedNovelJobs._verified
    _current = ManagedNovelJobs.current
    _closing = _closed = _faulted = False
    author_storage = None

    def __init__(self, parent, locations):
        self.parent = parent
        self.locations = locations
        self.root = parent / STORAGE_FOLDER / ROOT_NAMES['novel_download_root']
        self._journal_path = native_io_path(self.root / 'novel-journal.json')
        self._lock = RLock()
        self._verify_owner()
        self.store = _RetainedNovelExports(self.root / 'exports')

    def _verify_owner(self):
        assert_native_saved_parent(self.parent, self.locations.profile_scope)
        _require(_read_bounded(self.root / _JOBS_MARKER_NAME, 4096) == JOBS_MARKER)

    def _reload(self):
        self._verify_owner()
        try:
            raw = _read_bounded(self._journal_path, _MAX_LEDGER)
        except FileNotFoundError:
            if _empty_initialized_root(self.root, self.store.root):
                self._journal = {'version': 1, 'intents': {}, 'jobs': {}, 'active': {}}
                return 'empty_initialized'
            raise _NovelInspectionError('ledger_missing') from None
        try:
            self._journal = ManagedNovelJobs._decode_journal(raw)
        except ManagedNovelError:
            raise _NovelInspectionError('ledger_mismatch') from None
        return None

    def current(self, work_id, output_format, *, chapter_ids=()):
        with self._lock:
            self._reload()
            return self._current(work_id, output_format, chapter_ids=chapter_ids)

    def saved_entries(self):
        with self._lock:
            self._reload()
            result = []
            for _, row in sorted(self._journal['active'].items()):
                proof = row['proof']
                try:
                    saved = self.store.reconcile(proof['relative_receipt'],
                                                 expected_sha256=proof['sha256']).saved
                except (OSError, ValueError):
                    continue
                if saved is not None:
                    result.append(saved)
            return tuple(result)


class RetainedNovelLibrary:
    def __init__(self, locations, startup=None):
        self.locations = locations
        self.startup = startup
        self.startup_results = {}
        self._verified = {}
        self._readers = {}
        self._lock = RLock()

    def startup_steps(self, active_owner):
        for parent in self.locations.readonly_parents(has_writer=active_owner is not None):
            yield lambda stop_check, root=parent: self._verify_startup_root(root, stop_check)

    def _verify_startup_root(self, parent, stop_check):
        counts = Counter()
        with self._lock:
            self.startup_results[parent] = counts
            self._readers.pop(parent, None)
            self._verified.pop(parent, None)
        try:
            base = assert_native_saved_parent(parent, self.locations.profile_scope) / STORAGE_FOLDER
            root = native_io_path(base / ROOT_NAMES['novel_download_root'])
            try:
                root.lstat()
            except FileNotFoundError:
                counts['absent'] += 1
                return counts
            _safe(root)
            try:
                (root / _JOBS_MARKER_NAME).lstat()
            except FileNotFoundError:
                with os.scandir(root) as children:
                    empty = next(children, None) is None
                counts['empty_folder' if empty else 'legacy_layout' if _legacy_layout(root)
                       else 'owner_unverified'] += 1
                return counts
            try:
                owner = _RetainedNovels(parent, self.locations)
            except (FileNotFoundError, ManagedNovelError, NovelStorageError):
                raise _NovelInspectionError('owner_unverified') from None
            initial = owner._reload()
            if initial is not None:
                counts[initial] += 1
            journal = owner._journal
            rows = []
            for row in journal['active'].values():
                if stop_check():
                    return Counter(interrupted=1)
                proof = row['proof']
                try:
                    saved = owner.store.reconcile(proof['relative_receipt'],
                                                  expected_sha256=proof['sha256']).saved
                except (NovelStorageIOError, NovelStorageIntegrityError) as error:
                    counts[error.reason] += 1
                except PermissionError:
                    counts['permission'] += 1
                except TimeoutError:
                    counts['timeout'] += 1
                except (OSError, ValueError):
                    counts['io_unconfirmed'] += 1
                else:
                    if saved is not None:
                        rows.append(saved)
                    else:
                        counts['body_missing'] += 1
            owner._reload()
            if journal != owner._journal:
                raise _NovelInspectionError('ledger_changed')
            if not stop_check():
                with self._lock:
                    self._readers[parent] = owner
                    self._verified[parent] = journal, tuple(rows)
                    counts['verified'] = len(rows)
        except _NovelInspectionError as error:
            counts[error.args[0]] += 1
        except PermissionError:
            counts['permission'] += 1
        except TimeoutError:
            counts['timeout'] += 1
        except (OSError, ValueError, sqlite3.Error):
            counts['io_unconfirmed'] += 1
        return counts

    def startup_issues(self, parent):
        return self.startup_results.get(parent, {}).keys() - _AVAILABLE

    def _reader(self, parent):
        owner = self._readers.get(parent)
        if owner is None:
            owner = self._readers[parent] = _RetainedNovels(parent, self.locations)
        return owner

    def owns(self, owner):
        with self._lock:
            return (owner is not None and self._readers.get(getattr(owner, 'parent', None)) is owner
                    and (self.startup is None or not self.startup.failed))

    def read_sources(self, active_owner, *, only_parent=None):
        """Read visible novels, optionally from just one save parent."""
        with self._lock:
            result = []
            for parent in self.locations.readonly_parents(has_writer=active_owner is not None):
                if only_parent is not None and parent != only_parent:
                    continue
                try:
                    if self.startup is not None:
                        if self.startup.failed or parent not in self._verified:
                            continue
                        journal, rows = self._verified[parent]
                        owner = self._readers[parent]
                        with owner._lock:
                            owner._reload()
                            if owner._journal == journal:
                                result.append((owner, rows))
                        continue
                    owner = self._reader(parent)
                    result.append((owner, owner.saved_entries()))
                except (OSError, ValueError):
                    self._verified.pop(parent, None)
                    self._readers.pop(parent, None)
            return tuple(result)

    def current(self, active_owner, work_id, output_format, *, chapter_ids=()):
        with self._lock:
            for parent in self.locations.readonly_parents(has_writer=active_owner is not None):
                try:
                    if self.startup is not None and (self.startup.failed or parent not in self._verified):
                        continue
                    owner = self._reader(parent)
                    saved = owner.current(work_id, output_format, chapter_ids=chapter_ids)
                except (OSError, ValueError):
                    continue
                if saved is not None and (self.startup is None or saved in self._verified[parent][1]):
                    return owner, saved
        return None
