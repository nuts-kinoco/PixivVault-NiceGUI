"""Local readers for novels saved under a previous Native destination."""
from contextlib import contextmanager
from threading import RLock

from .fs_paths import native_io_path
from .managed_downloads import _read_bounded
from .managed_novel_jobs import ManagedNovelJobs, _MARKER as JOBS_MARKER, _require
from .native_profile import ROOT_NAMES, STORAGE_FOLDER
from .native_saved_artworks import assert_native_saved_parent
from .novel_storage import NovelExportStore, ROOT_MARKER, _MARKER, _safe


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
    _load = ManagedNovelJobs._load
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
        _require(_read_bounded(self.root / '.pixivvault-novel-jobs.json', 4096) == JOBS_MARKER)

    def _reload(self):
        self._verify_owner()
        _require(self._journal_path.is_file())
        self._journal = self._load()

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
    def __init__(self, locations):
        self.locations = locations
        self._readers = {}
        self._lock = RLock()

    def _reader(self, parent):
        owner = self._readers.get(parent)
        if owner is None:
            owner = self._readers[parent] = _RetainedNovels(parent, self.locations)
        return owner

    def owns(self, owner):
        with self._lock:
            return owner is not None and self._readers.get(getattr(owner, 'parent', None)) is owner

    def read_sources(self, active_owner):
        with self._lock:
            result = []
            for parent in self.locations.readonly_parents(has_writer=active_owner is not None):
                try:
                    owner = self._reader(parent)
                    result.append((owner, owner.saved_entries()))
                except (OSError, ValueError):
                    self._readers.pop(parent, None)
            return tuple(result)

    def current(self, active_owner, work_id, output_format, *, chapter_ids=()):
        with self._lock:
            for parent in self.locations.readonly_parents(has_writer=active_owner is not None):
                try:
                    owner = self._reader(parent)
                    saved = owner.current(work_id, output_format, chapter_ids=chapter_ids)
                except (OSError, ValueError):
                    continue
                if saved is not None:
                    return owner, saved
        return None
