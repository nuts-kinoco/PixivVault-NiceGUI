"""Warm the normal thumbnail cache in list order, independently of HTTP slots."""
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from threading import Event, RLock

from .managed_network_stop_cdn_batch import CDN_CONCURRENCY
from .pixiv_read_client import ClientClosed
from .request_policy import request_scope


class ListThumbnailCancelled(ClientClosed, RuntimeError):
    """The screen left before this speculative request could send."""


@dataclass
class _List:
    token: str
    variant: str
    cancelled: Event = field(default_factory=Event)
    started: set = field(default_factory=set)
    pending: deque = field(default_factory=deque)


class ListThumbnailPrefetch:
    def __init__(self, registry):
        self.registry = registry
        self.lock = RLock()
        self.lists = OrderedDict()
        self.workers = set()
        self._executor = None
        self._running = 0

    def update(self, owner, pin, work_ids, *, bookmark=False):
        with self.lock:
            if self.registry.closed or pin.closed:
                return
            variant = 'bookmark_thumb' if bookmark else 'thumb'
            current = self.lists.get(owner)
            if current is None or (current.token, current.variant) != (pin.token, variant):
                self.cancel(owner)
                current = self.lists[owner] = _List(pin.token, variant)
            current.pending = deque(dict.fromkeys(wid for wid in work_ids if wid not in current.started))
            self.lists.move_to_end(owner)
            count = min(CDN_CONCURRENCY - self._running, len(current.pending))
            if count and self._executor is None:
                self._executor = ThreadPoolExecutor(CDN_CONCURRENCY, thread_name_prefix='pv-list-thumbnails')
            for _ in range(count):
                worker = self._executor.submit(self._work)
                self._running += 1
                self.workers.add(worker)
                worker.add_done_callback(self._worker_done)

    def _worker_done(self, worker):
        with self.lock:
            self.workers.discard(worker)

    def cancel(self, owner):
        with self.lock:
            current = self.lists.pop(owner, None)
            if current is not None:
                current.cancelled.set()

    def close(self):
        with self.lock:
            for owner in tuple(self.lists):
                self.cancel(owner)
            if self._executor is not None:
                self._executor.shutdown(wait=False)
                self._executor = None

    def _work(self):
        try:
            while True:
                with self.lock:
                    current = next((item for item in reversed(self.lists.values()) if item.pending), None)
                    if current is None:
                        self._running -= 1
                        return
                    wid = current.pending.popleft()
                    current.started.add(wid)
                self._load(current, wid)
        except BaseException:
            with self.lock:
                self._running -= 1
            raise

    def _load(self, current, work_id):
        def before_send():
            if current.cancelled.is_set():
                raise ListThumbnailCancelled()

        try:
            before_send()
            # An image already on the wire can finish and serve an attached
            # browser response. A worker still waiting for admission cannot send.
            with request_scope(before_send=before_send):
                self.registry.get_versioned(current.token, work_id, 0, current.variant,
                                            thumbnail_prefetch=True)
        except (RuntimeError, ValueError):
            pass  # Visible cards can retry using their ordinary media URL.
