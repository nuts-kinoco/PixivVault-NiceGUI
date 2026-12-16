"""Warm the normal thumbnail cache in list order, independently of HTTP slots."""
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from threading import RLock

from .image_concurrency import CDN_PREPARATION_SLOTS, DISPLAY_IMAGE_CONCURRENCY
from .pixiv_read_client import ClientClosed
from .request_policy import request_scope


_THUMBNAIL_WORKERS = max(DISPLAY_IMAGE_CONCURRENCY) + CDN_PREPARATION_SLOTS


class ListThumbnailCancelled(ClientClosed, RuntimeError):
    """The screen left before this speculative request could send."""


@dataclass
class _List:
    token: str
    variant: str
    visible: frozenset = field(default_factory=frozenset)
    started: set = field(default_factory=set)
    pending: deque = field(default_factory=deque)


class ListThumbnailPrefetch:
    def __init__(self, registry, concurrency):
        self.registry = registry
        self.concurrency = concurrency
        self.lock = RLock()
        self.lists = OrderedDict()
        self.workers = set()
        self._executor = None
        self._closed = False
        self._running = 0

    def update(self, owner, pin, work_ids, *, bookmark=False):
        with self.lock:
            if self._closed or self.registry.closed or pin.closed:
                return
            variant = 'bookmark_thumb' if bookmark else 'thumb'
            current = self.lists.get(owner)
            if current is None or (current.token, current.variant) != (pin.token, variant):
                self.cancel(owner)
                current = self.lists[owner] = _List(pin.token, variant)
            shown = tuple(dict.fromkeys(work_ids))
            current.visible = frozenset(shown)
            current.pending = deque(wid for wid in shown if wid not in current.started)
            self.lists.move_to_end(owner)
            self._start_workers(min(self.concurrency.limit - self._running, len(current.pending)))

    def _start_workers(self, count):
        if count <= 0:
            return
        if self._executor is None:
            self._executor = ThreadPoolExecutor(_THUMBNAIL_WORKERS, thread_name_prefix='pv-list-thumbnails')
        for _ in range(count):
            worker = self._executor.submit(self._work)
            self._running += 1
            self.workers.add(worker)
            worker.add_done_callback(self._worker_done)

    def refresh_limit(self):
        with self.lock:
            pending = sum(len(current.pending) for current in self.lists.values())
            self._start_workers(min(self.concurrency.limit - self._running, pending))

    def _worker_done(self, worker):
        with self.lock:
            self.workers.discard(worker)

    def cancel(self, owner):
        with self.lock:
            current = self.lists.pop(owner, None)
            if current is not None:
                current.visible = frozenset()
                current.pending.clear()

    def close(self):
        with self.lock:
            self._closed = True
            for owner in tuple(self.lists):
                self.cancel(owner)
            executor = self._executor
        if executor is not None:
            # The workers and their completion callbacks still need this lock.
            # In-flight readers also release their CDN batch before returning.
            executor.shutdown(wait=True)
            with self.lock:
                self._executor = None

    def _work(self):
        try:
            while True:
                with self.lock:
                    current = next((item for item in reversed(self.lists.values()) if item.pending), None)
                    if current is None or self._running > self.concurrency.limit + CDN_PREPARATION_SLOTS:
                        self._running -= 1
                        return
                    wid = current.pending.popleft()
                    current.started.add(wid)
                self._load(current, wid)
                with self.lock:
                    # Overlap decoding/cache writes with admission of the next wave.
                    capacity = self.concurrency.limit + CDN_PREPARATION_SLOTS
                    self._start_workers(min(capacity - self._running, len(current.pending)))
        except BaseException:
            with self.lock:
                self._running -= 1
            raise

    def _load(self, current, work_id):
        def before_send():
            if work_id not in current.visible:
                raise ListThumbnailCancelled()

        try:
            before_send()
            # An image already on the wire can finish and serve an attached
            # browser response. A worker still waiting for admission cannot send.
            with request_scope(before_send=before_send):
                self.registry.get_versioned(current.token, work_id, 0, current.variant,
                                            thumbnail_prefetch=True)
        except ListThumbnailCancelled:
            with self.lock:
                current.started.discard(work_id)
                if work_id in current.visible:
                    current.pending.appendleft(work_id)
        except (RuntimeError, ValueError):
            pass  # Visible cards can retry using their ordinary media URL.
