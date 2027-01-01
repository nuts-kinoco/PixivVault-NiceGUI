"""Generation-bound local tag predictions in a separate, optional sidecar."""

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import os
import sqlite3
from threading import Event, RLock

from .discovery_sidecars import DERIVED_TAGS, require_main_bootstrap
from .gpu_arbiter import DEFAULT_GPU_ARBITER, GpuInferenceStopped


@dataclass(frozen=True, slots=True)
class DerivedIdentity:
    work_id: str
    page: int
    generation: str
    input_fingerprint: str
    model_fingerprint: str

    def __post_init__(self):
        if (type(self.page) is not int or self.page < 0 or
                any(type(value) is not str or not value for value in
                    (self.work_id, self.generation, self.input_fingerprint, self.model_fingerprint))):
            raise ValueError('invalid derived tag identity')

    def values(self):
        return (self.work_id, self.page, self.generation,
                self.input_fingerprint, self.model_fingerprint)


class DerivedTagStore:
    """Never opens the library database; callers supply a dedicated owned root."""

    def __init__(self, root):
        root = Path(root)
        if not root.is_absolute():
            raise ValueError('derived store root must be absolute')
        # Learning can see the directory before SQLite has committed its identity.
        with DERIVED_TAGS.bootstrap_lock:
            self._open(root)

    def _open(self, root):
        from .managed_downloads import _safe_path
        _safe_path(root)
        root.mkdir(parents=True, exist_ok=True)
        _safe_path(root)
        path = root / DERIVED_TAGS.database
        _safe_path(path, file=True)
        self._lock = RLock()
        existed = path.exists()
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        try:
            if existed:
                marker = self._conn.execute('SELECT kind FROM derived_identity').fetchone()
                if marker != ('pixivvault-d2-derived-tags-v1',):
                    raise ValueError('not a derived tag store')
            else:
                require_main_bootstrap(self._conn)
                self._conn.executescript("BEGIN IMMEDIATE; CREATE TABLE derived_identity(kind TEXT NOT NULL); "
                    "INSERT INTO derived_identity VALUES('pixivvault-d2-derived-tags-v1'); "
                    "CREATE TABLE predictions (work_id TEXT NOT NULL, page INTEGER NOT NULL, "
                    "generation TEXT NOT NULL, input_fingerprint TEXT NOT NULL, model_fingerprint TEXT NOT NULL, "
                    "payload TEXT NOT NULL, PRIMARY KEY(work_id,page,generation,input_fingerprint,model_fingerprint)); COMMIT;")
        except (sqlite3.Error, ValueError):
            self._conn.close()
            raise ValueError('not a derived tag store') from None

    def read(self, identity):
        with self._lock:
            row = self._conn.execute(
                'SELECT payload FROM predictions WHERE work_id=? AND page=? AND generation=? '
                'AND input_fingerprint=? AND model_fingerprint=?', identity.values()).fetchone()
        if row is None:
            return None
        values = json.loads(row[0])
        return tuple((name, confidence) for name, confidence in values)

    def publish(self, identity, predictions):
        values = []
        for name, confidence in predictions:
            if (type(name) is not str or not name.strip() or type(confidence) not in (int, float)
                    or not math.isfinite(confidence) or not 0 <= confidence <= 1):
                raise ValueError('invalid predicted tag')
            values.append((name, float(confidence)))
        payload = json.dumps(values, ensure_ascii=False, separators=(',', ':'))
        with self._lock, self._conn:
            cursor = self._conn.execute('INSERT OR IGNORE INTO predictions VALUES (?,?,?,?,?,?)',
                                        (*identity.values(), payload))
            return cursor.rowcount == 1

    def read_many(self, identities):
        """Read matching derived rows with one database scan."""
        wanted = {identity.values(): identity.work_id for identity in identities}
        if not wanted:
            return {}
        found = {}
        with self._lock:
            cursor = self._conn.execute('SELECT work_id,page,generation,input_fingerprint,model_fingerprint,payload FROM predictions')
            for row in cursor:
                work_id = wanted.get(tuple(row[:5]))
                if work_id is not None:
                    found[work_id] = tuple((name, confidence) for name, confidence in json.loads(row[5]))
        return found

    def close(self):
        with self._lock:
            self._conn.close()


class DerivedTagWorker:
    """One explicitly enabled worker; a stop invalidates any in-flight result."""

    def __init__(self, store, predict, is_current, *, can_run=lambda: True):
        self.store, self.predict, self.is_current = store, predict, is_current
        self.can_run = can_run
        self._wake = Event()
        self._gpu_cancel = Event()
        self._lock = RLock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='pv-d2-derived-tags')
        self._epoch = 0
        self._paused = False
        self._closed = False
        self._future = None
        self._completed = 0
        self._total = 0

    def submit(self, identity):
        with self._lock:
            if self._closed or self._paused or (self._future is not None and not self._future.done()):
                result = Future()
                result.set_result(False)
                return result
            epoch = self._epoch
            self._future = self._executor.submit(self._run, identity, epoch)
            return self._future

    def submit_batch(self, identities):
        with self._lock:
            if self._closed or self._paused or (self._future is not None and not self._future.done()):
                result = Future()
                result.set_result(0)
                return result
            epoch = self._epoch
            self._future = self._executor.submit(self._run_batch, tuple(identities), epoch)
            return self._future

    def submit_plan(self, build):
        """Create the work list on the worker, never on the UI thread."""
        with self._lock:
            if self._closed or self._paused or (self._future is not None and not self._future.done()):
                return None
            epoch = self._epoch
            self._future = self._executor.submit(self._run_plan, build, epoch)
            return self._future

    def _run_plan(self, build, epoch):
        try:
            return self._run_batch(build(), epoch)
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            return 0

    def _run_batch(self, identities, epoch):
        if os.name == 'nt':
            try:
                import ctypes
                kernel = ctypes.WinDLL('kernel32', use_last_error=True)
                kernel.GetCurrentThread.restype = ctypes.c_void_p
                kernel.SetThreadPriority.argtypes = (ctypes.c_void_p, ctypes.c_int)
                kernel.SetThreadPriority(kernel.GetCurrentThread(), -1)
            except (OSError, AttributeError):
                pass
        completed = 0
        with self._lock:
            self._completed, self._total = 0, len(identities)
        for identity in identities:
            while True:
                with self._lock:
                    if self._closed or self._paused or epoch != self._epoch:
                        return completed
                if not self.can_run():
                    self._wake.wait(.25)
                    self._wake.clear()
                    continue
                completed += bool(self._run(identity, epoch))
                if self.can_run():
                    break
            with self._lock:
                self._completed = completed
        return completed

    def progress(self):
        with self._lock:
            return self._completed, self._total, self._paused

    def _run(self, identity, epoch):
        try:
            if not self.can_run() or not self.is_current(identity):
                return False
            if self.store.read(identity) is not None:
                return False
            with self._lock:
                if self._closed or self._paused or epoch != self._epoch:
                    return False
                self._gpu_cancel = Event()
            with DEFAULT_GPU_ARBITER.stop_scope(cancel=self._gpu_cancel):
                predicted = self.predict(identity)
            if predicted is None:
                return False
            with self._lock:
                if self._closed or self._paused or epoch != self._epoch or not self.is_current(identity):
                    return False
                return self.store.publish(identity, predicted)
        except GpuInferenceStopped:
            if not self._closed:
                raise
            return False
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            return False

    def pause(self):
        with self._lock:
            self._paused = True
            self._epoch += 1
            self._wake.set()

    def resume(self):
        with self._lock:
            if not self._closed:
                self._paused = False
                self._wake.set()

    def wake(self):
        self._wake.set()

    def close(self):
        with self._lock:
            self._closed = True
            DEFAULT_GPU_ARBITER.cancel(self._gpu_cancel)
            self._epoch += 1
            self._wake.set()
        self._executor.shutdown(wait=True, cancel_futures=False)


class SavedTagBackfill:
    """Optional local-only coordinator over existing verified saved receipts."""

    def __init__(self, store, writer, tagger, library_snapshot, enabled, *, idle=lambda: True):
        self.store, self.writer, self.tagger = store, writer, tagger
        self.library_snapshot, self.enabled, self.idle = library_snapshot, enabled, idle
        self.worker = DerivedTagWorker(store, self._predict, self._current, can_run=idle)

    @staticmethod
    def _model_generation(fingerprint):
        # Match LocalTagger._format's tag categories and thresholds. Bump when
        # those rules change so old predictions immediately become stale.
        return json.dumps([fingerprint, 'wd-general-035-character-085-v1']) if fingerprint else None

    def _identities(self, *, for_display=False):
        from .saved_media_guard import verification_state
        state = verification_state(self.writer)
        fingerprint_reader = (getattr(self.tagger, 'try_current_fingerprint', None)
                              if for_display else None) or self.tagger.metadata_fingerprint
        fingerprint = self._model_generation(fingerprint_reader())
        if state is None or fingerprint is None:
            return ()
        # Similarity filters read saved tags during ranking. A library scan
        # here would discover and decode new ZIP members behind the search.
        ranking = getattr(self.writer, '_ranking_snapshot', None) if for_display else None
        catalog = (ranking() if ranking is not None else
                   self.writer.catalog_snapshot_tolerant(verify_pages=False, verified_only=True))
        eligible = {work.artwork.work_id for work in self.library_snapshot().works if not work.artwork.tags}
        identities = []
        for relative, receipt, generation in catalog.receipts:
            work_id = receipt['work_id']
            pages = catalog.source_pages.get(work_id, ())
            if (work_id not in eligible or not pages or
                    not state.is_verified_generation('image', work_id, (relative, generation))):
                continue
            page = pages[0]
            image_fingerprint = receipt['files'][page]['sha256']
            identities.append(DerivedIdentity(work_id, page, json.dumps([relative, generation]),
                                              image_fingerprint, fingerprint))
        return tuple(identities)

    def _current(self, identity, *, require_idle=True, require_enabled=True):
        from .saved_media_guard import verification_state
        if (require_enabled and not self.enabled()) or (require_idle and not self.idle()):
            return False
        state = verification_state(self.writer)
        if state is None or self._model_generation(self.tagger.metadata_fingerprint()) != identity.model_fingerprint:
            return False
        try:
            relative, generation = json.loads(identity.generation)
            found = self.writer.verified_saved_receipt(identity.work_id, verify_pages=False)
            if (found is None or found[0] != relative or found[2] != generation or
                    not state.is_verified_generation('image', identity.work_id, (relative, generation))):
                return False
            receipt = found[1]
            if receipt['files'][identity.page]['sha256'] != identity.input_fingerprint:
                return False
            self.writer.assert_page_visible(identity.work_id, identity.page)
            library = self.library_snapshot()
            find = getattr(library, 'work_for_id', None)
            work = (find(identity.work_id) if find is not None else
                    next((item for item in library.works if item.artwork.work_id == identity.work_id), None))
            return work is not None and not work.artwork.tags
        except (IndexError, KeyError, TypeError, ValueError):
            return False

    def _predict(self, identity):
        relative, generation = json.loads(identity.generation)
        data = self.writer.read_saved_page(relative, identity.page, generation)
        if hashlib.sha256(data).hexdigest() != identity.input_fingerprint:
            return None
        prediction = self.tagger.predict_with_fingerprint(data)
        if prediction is None or self._model_generation(prediction[0]) != identity.model_fingerprint:
            return None
        return prediction[1]

    def start(self):
        if not self.enabled():
            return None
        return self.worker.submit_plan(self._identities)

    def tags_for(self, work_id):
        for identity in self._identities(for_display=True):
            if identity.work_id == str(work_id) and self._current(identity, require_idle=False, require_enabled=False):
                result = self.store.read(identity)
                return result if self._current(identity, require_idle=False, require_enabled=False) else None
        return None

    def snapshot(self):
        identities = self._identities(for_display=True)
        result = self.store.read_many(identities)
        if self._identities(for_display=True) != identities:
            return {}
        return result

    def pause(self):
        self.worker.pause()

    def resume(self):
        self.worker.resume()

    def close(self):
        self.worker.close()

    def progress(self):
        return self.worker.progress()
