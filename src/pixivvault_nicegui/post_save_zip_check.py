"""Read-only, cancellable CRC verification after a committed author ZIP save."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from threading import Condition, Event, Thread
from pathlib import Path
from zipfile import BadZipFile
import zlib

from .author_storage import _open_archive_bytes, _open_checked_directory
from .job_failure import TargetExistsConflict
from .managed_downloads import ManagedDownloadError
from .managed_root_writer import writer_fence

_READ_SIZE = 1 << 20
_MAX_PENDING = 128
_FENCE_RETRY_S = 0.05
_WARNING = 'zip-postcheck:'
_INCOMPLETE = 'zip-postcheck-unavailable'


@dataclass(eq=False)
class _Check:
    author_id: str
    path: Path
    file_id: tuple
    cancelled: Event = field(default_factory=Event)


class PostSaveZipCheck:
    """At most one reader and one queued save per author. Writers never join it."""

    def __init__(self, storage):
        self.storage = storage
        self._condition = Condition()
        self._pending: OrderedDict[str, _Check] = OrderedDict()
        self._active: _Check | None = None
        self._worker: Thread | None = None
        self._closed = False
        self._warning_stamps = {}

    def _invalidate(self, author_id):
        item = self._pending.pop(author_id, None)
        if item is not None:
            item.cancelled.set()
        if self._active is not None and self._active.author_id == author_id:
            self._active.cancelled.set()

    def invalidate(self, author_id):
        """Called before writer operations, inside the existing writer fence."""
        with self._condition:
            self._invalidate(author_id)

    def submit(self, author_id, path, stamp):
        """After commit, with the writer's already captured file identity."""
        with self._condition:
            if self._closed:
                return
            self._invalidate(author_id)
            if self._warning_stamps.get(author_id) != tuple(stamp):
                self._warning_stamps.pop(author_id, None)
                self.storage.warnings.pop(_WARNING + author_id, None)
            if len(self._pending) >= _MAX_PENDING:
                _, discarded = self._pending.popitem(last=False)
                discarded.cancelled.set()
                self.storage.warnings[_INCOMPLETE] = '保存後のZIP検査に未実施の項目があります。'
            self._pending[author_id] = _Check(author_id, path, tuple(stamp[:3]))
            if self._worker is None:
                worker = Thread(target=self._run, name='PV-AuthorZipPostCheck', daemon=True)
                try:
                    worker.start()
                except (OSError, RuntimeError):
                    self._pending.clear()
                    self.storage.warnings[_INCOMPLETE] = '保存後のZIP検査を開始できませんでした。'
                    return
                self._worker = worker
            self._condition.notify()

    def begin_shutdown(self):
        with self._condition:
            self._closed = True
            for request in self._pending.values():
                request.cancelled.set()
            self._pending.clear()
            if self._active is not None:
                self._active.cancelled.set()
            self._condition.notify_all()

    def close(self, timeout=5.0):
        self.begin_shutdown()
        with self._condition:
            worker = self._worker
        if worker is not None:
            worker.join(timeout)
            if worker.is_alive():
                raise RuntimeError('author ZIP post-save verification shutdown unverified')

    def wait_idle(self, timeout):
        """An internal observation; never part of a save."""
        with self._condition:
            return self._condition.wait_for(
                lambda: not self._pending and self._active is None, timeout)

    def _read_all(self, stream, cancelled):
        # Keep this diagnostic single-threaded. Do not spend foreground CRC
        # workers on it or call testzip(), which cannot stop inside an entry.
        with _open_checked_directory(stream) as archive:
            members = archive.infolist()
            if not members:
                raise BadZipFile('empty archive')
            blocks = 0
            for entry in members:
                if cancelled.is_set():
                    return
                with archive.open(entry) as content:
                    while not cancelled.is_set() and content.read(_READ_SIZE):
                        blocks += 1
                        if blocks == 8:
                            blocks = 0
                            if cancelled.wait(0.001):
                                return  # leave a regular I/O opportunity to a save

    def _snapshot(self, request, stream, *, previous=None, corrupt=False):
        while not request.cancelled.is_set():
            try:
                # The fence covers only a small identity/stat check and result
                # adjudication. It is never held during the archive reads.
                with writer_fence(self.storage.writer.root, blocking=False):
                    if request.cancelled.is_set():
                        return None
                    self.storage._check()
                    stamp = tuple(self.storage._zip_stamped(request.path, stream))
                    if stamp[:3] != request.file_id:
                        return None  # a different file at the same path
                    if previous == stamp and corrupt:
                        with self._condition:
                            identity = stamp
                            if (self._active is request and not self._closed
                                    and not request.cancelled.is_set()
                                    and self._warning_stamps.get(request.author_id) != identity):
                                self._warning_stamps[request.author_id] = identity
                                self.storage.warnings[_WARNING + request.author_id] = (
                                    f'作者 {request.author_id} のZIPで破損を検出しました。'
                                    '保存済みのZIPを確認してください。')
                    return stamp
            except ManagedDownloadError:
                # Do not wait for the writer or hold the condition lock.
                # Cancellation also interrupts this low-frequency idle poll.
                request.cancelled.wait(_FENCE_RETRY_S)
        return None

    def _inspect(self, request):
        # If content is modified in place after save, a stable read of the
        # same file may diagnose it. If it changes during this scan, discard
        # that result and retry once. Never follow a move or a replacement.
        for _ in range(2):
            if request.cancelled.is_set():
                return
            try:
                # FILE_SHARE_READ|WRITE|DELETE: a foreground writer can begin
                # a new transaction without waiting for this descriptor.
                with _open_archive_bytes(request.path) as stream:
                    before = self._snapshot(request, stream)
                    if before is None:
                        return
                    corrupt = False
                    try:
                        self._read_all(stream, request.cancelled)
                    except (BadZipFile, EOFError, zlib.error):
                        corrupt = True
                    after = self._snapshot(request, stream, previous=before, corrupt=corrupt)
                    if after is None or after == before:
                        return
            except (OSError, ValueError, TargetExistsConflict, NotImplementedError, RuntimeError):
                # A missing, replaced, unsupported, or unreadable archive is
                # not evidence of corruption and cannot generate that warning.
                return

    def _run(self):
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or self._pending)
                if self._closed:
                    return
                _, request = self._pending.popitem(last=False)
                self._active = request
            try:
                self._inspect(request)
            finally:
                with self._condition:
                    self._active = None
                    self._condition.notify_all()
