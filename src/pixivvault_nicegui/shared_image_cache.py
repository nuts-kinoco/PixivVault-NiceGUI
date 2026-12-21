"""Aggregate LRU for all media snapshots and opt-in owned thumbnail disk storage."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar


_shelf_warm_guard = ContextVar('shelf_warm_guard', default=None)


@contextmanager
def shelf_cache_warm(current):
    """Background shelf reads may use spare memory, never evict a viewed image."""
    token = _shelf_warm_guard.set(current)
    try:
        yield
    finally:
        _shelf_warm_guard.reset(token)
from collections import OrderedDict
import heapq
from pathlib import Path
from threading import Condition, RLock
from uuid import uuid4
from weakref import WeakKeyDictionary
import hashlib
import os
import re
import stat
import time
from .media import ImageBlob


_TMP_NAME_RE = re.compile(r'[a-f0-9]{32}\.tmp\Z')
_CACHE_NAME_RE = re.compile(r'[a-f0-9]{64}\.cache\Z')
_PNG_MAGIC = b'\x89PNG\r\n\x1a\n'
_MAX_CACHE_FILE_BYTES = 32 * 1024 * 1024


class ImageCacheError(RuntimeError):
    pass


def _budget(value):
    if type(value) is not int or value <= 0:
        raise ValueError('cache budget must be positive bytes')
    return value


def _safe_stat(info):
    return (not stat.S_ISLNK(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & 0x400
            and (not stat.S_ISREG(info.st_mode) or info.st_nlink == 1))


def _safe_node_path(path):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return True
    return _safe_stat(info)


def _safe_node(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return True
    return _safe_stat(info)


def _safe_open_fd(stream, node):
    info = os.fstat(stream.fileno())
    if (not stat.S_ISREG(info.st_mode) or not _safe_stat(info)
            or not _safe_stat(node) or not os.path.samestat(info, node)):
        raise ImageCacheError('cache file identity rejected')
    return info


def _safe_open_file(stream, path):
    node = os.lstat(os.fspath(path))
    return _safe_open_fd(stream, node)


class DiskThumbnailCache:
    """Image-only .cache files in a marked root; no URLs, cookies or paths stored.

    Exclusive owner lock prevents two app instances from racing eviction.
    Budgets count each stored file's full bytes, including its integrity header.
    Only this marked root's known cache files can be evicted.
    """
    MARKER = 'pixivvault-nicegui-thumbnail-cache-v1'
    _MARKER_BYTES = MARKER.encode('ascii')

    def __init__(self, root, *, max_bytes):
        self.root = Path(root).absolute()
        self._root_str = str(self.root)
        self._parent_strs = tuple(str(p) for p in self.root.parents)
        self._marker_str = os.path.join(self._root_str, '.pixivvault-thumbnail-cache')
        if not all(_safe_node_path(p) for p in (self._root_str, *self._parent_strs)):
            raise ImageCacheError('cache root cannot be a link')
        self._lock = RLock()
        self._io_cond = Condition(self._lock)
        self._closed = False
        self._clearing = False
        self._active_readers = {}
        self._total_readers = 0
        self._active_writers = 0
        self._disk_gen = 0
        self.max_bytes = _budget(max_bytes)
        if self.root.exists() and not self.root.is_dir():
            raise ImageCacheError('cache root must be a directory')
        self.root.mkdir(parents=True, exist_ok=True)
        root_stat = os.lstat(self._root_str)
        if not _safe_stat(root_stat) or not stat.S_ISDIR(root_stat.st_mode):
            raise ImageCacheError('cache root cannot be a link')
        self._root_stat = root_stat
        marker = self.root / '.pixivvault-thumbnail-cache'
        if marker.exists():
            if not _safe_node_path(self._marker_str) or marker.read_bytes() != self._MARKER_BYTES:
                raise ImageCacheError('cache root marker rejected')
        else:
            with os.scandir(self._root_str) as it:
                if next(it, None) is not None:
                    raise ImageCacheError('unmarked nonempty cache root rejected')
            with marker.open('xb') as stream:
                stream.write(self._MARKER_BYTES)
        owner = self.root / '.owner.lock'
        owner_str = str(owner)
        if not _safe_node_path(owner_str):
            raise ImageCacheError('cache owner lock rejected')
        self._owner = owner.open('a+b')
        try:
            _safe_open_file(self._owner, owner_str)
            if self._owner.seek(0, 2) == 0:
                self._owner.write(b'0')
                self._owner.flush()
            self._owner.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self._owner.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._entries = {}
            self._heap = []
            self._seq = 0
            self._bytes = 0
            seq = 0
            total_bytes = 0
            entries = self._entries
            heap = self._heap
            with os.scandir(self._root_str) as it:
                for entry in it:
                    name = entry.name
                    if name in ('.pixivvault-thumbnail-cache', '.owner.lock'):
                        continue
                    if _TMP_NAME_RE.match(name):
                        info = os.lstat(entry.path)
                        if _safe_stat(info):
                            os.unlink(entry.path)
                            continue
                        raise ImageCacheError('unknown cache root contents')
                    if not _CACHE_NAME_RE.match(name):
                        raise ImageCacheError('unknown cache root contents')
                    info = os.lstat(entry.path)
                    if not stat.S_ISREG(info.st_mode) or not _safe_stat(info):
                        raise ImageCacheError('unknown cache root contents')
                    seq += 1
                    size = info.st_size
                    mtime_ns = info.st_mtime_ns
                    entries[name] = (size, mtime_ns, seq)
                    heap.append((mtime_ns, seq, name))
                    total_bytes += size
            self._seq = seq
            self._bytes = total_bytes
            heapq.heapify(heap)
            self._evict(0)
        except Exception:
            self._owner.close()
            raise ImageCacheError('thumbnail cache already owned or unavailable') from None

    def _verify_marker(self):
        try:
            marker_node = os.lstat(self._marker_str)
        except OSError:
            raise ImageCacheError('cache marker changed') from None
        if not _safe_stat(marker_node) or not stat.S_ISREG(marker_node.st_mode):
            raise ImageCacheError('cache marker changed')
        try:
            with open(self._marker_str, 'rb') as stream:
                marker_info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(marker_info.st_mode)
                        or not _safe_stat(marker_info)
                        or not os.path.samestat(marker_info, marker_node)
                        or marker_info.st_size != len(self._MARKER_BYTES)
                        or stream.read(len(self._MARKER_BYTES) + 1) != self._MARKER_BYTES):
                    raise ImageCacheError('cache marker changed')
        except OSError:
            raise ImageCacheError('cache marker changed') from None

    def _guard_fast(self):
        if self._closed:
            raise ImageCacheError('thumbnail cache closed')
        try:
            root_info = os.lstat(self._root_str)
        except OSError:
            raise ImageCacheError('cache root changed') from None
        if (not _safe_stat(root_info) or not stat.S_ISDIR(root_info.st_mode)
                or not os.path.samestat(root_info, self._root_stat)):
            raise ImageCacheError('cache root changed')
        # On Windows, the open .owner.lock handle locks every ancestor directory
        # against rename/reparse replacement; on POSIX verify parent chain too.
        if os.name != 'nt':
            for parent in self._parent_strs:
                if not _safe_node_path(parent):
                    raise ImageCacheError('cache root changed')
        self._verify_marker()

    def _guard(self):
        if self._closed:
            raise ImageCacheError('thumbnail cache closed')
        try:
            root_info = os.lstat(self._root_str)
        except OSError:
            raise ImageCacheError('cache root changed') from None
        if (not _safe_stat(root_info) or not stat.S_ISDIR(root_info.st_mode)
                or not os.path.samestat(root_info, self._root_stat)):
            raise ImageCacheError('cache root changed')
        for parent in self._parent_strs:
            if not _safe_node_path(parent):
                raise ImageCacheError('cache root changed')
        self._verify_marker()

    def _rebuild_heap(self):
        self._heap = [
            (mtime_ns, seq, name)
            for name, (_size, mtime_ns, seq) in self._entries.items()
        ]
        heapq.heapify(self._heap)

    def _record_entry(self, name, size, mtime_ns):
        old = self._entries.get(name)
        if old is not None:
            self._bytes -= old[0]
        self._seq += 1
        seq = self._seq
        self._entries[name] = (size, mtime_ns, seq)
        self._bytes += size
        heapq.heappush(self._heap, (mtime_ns, seq, name))
        if len(self._heap) > max(1024, len(self._entries) * 2):
            self._rebuild_heap()

    def _evict(self, extra):
        while self._entries and self._bytes + extra > self.max_bytes:
            while self._heap:
                mtime_ns, seq, name = self._heap[0]
                cur = self._entries.get(name)
                if cur is not None and cur[2] == seq:
                    break
                heapq.heappop(self._heap)
            else:
                self._rebuild_heap()
                continue
            if self._active_readers.get(name, 0) > 0:
                while self._active_readers.get(name, 0) > 0:
                    self._io_cond.wait()
                # Re-evaluate loop after releasing lock during wait.
                continue
            path = os.path.join(self._root_str, name)
            if not _safe_node_path(path):
                raise ImageCacheError('cache entry changed')
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            heapq.heappop(self._heap)
            self._entries.pop(name, None)
            self._bytes -= cur[0]

    def configure(self, max_bytes):
        with self._lock:
            while self._clearing and not self._closed:
                self._io_cond.wait()
            self._guard()
            self.max_bytes = _budget(max_bytes)
            self._evict(0)

    def get(self, identity):
        name = hashlib.sha256(identity.encode('utf-8')).hexdigest() + '.cache'
        with self._lock:
            while self._clearing and not self._closed:
                self._io_cond.wait()
            if self._closed:
                raise ImageCacheError('thumbnail cache closed')
            if name not in self._entries:
                hit = False
            else:
                hit = True
                max_bytes = self.max_bytes
                gen = self._disk_gen
                self._active_readers[name] = self._active_readers.get(name, 0) + 1
                self._total_readers += 1
        if not hit:
            self._guard_fast()
            return None
        result = None
        data_len = 0
        try:
            self._guard_fast()
            path = os.path.join(self._root_str, name)
            try:
                node = os.lstat(path)
            except FileNotFoundError:
                return None
            if not _safe_stat(node) or not stat.S_ISREG(node.st_mode):
                return None
            try:
                with open(path, 'rb') as stream:
                    info = _safe_open_fd(stream, node)
                    limit = min(max_bytes, _MAX_CACHE_FILE_BYTES)
                    if info.st_size < 40 or info.st_size > limit:
                        return None
                    data = stream.read(info.st_size + 1)
                    if len(data) != info.st_size or data[32:40] != _PNG_MAGIC:
                        return None
                    png = data[32:]
                    digest = hashlib.sha256(png)
                    if digest.digest() != data[:32]:
                        return None
                    # Never update metadata via a path that may be replaced with a hardlink.
                    if os.utime in os.supports_fd:
                        os.utime(stream.fileno(), None)
            except FileNotFoundError:
                return None
            data_len = len(data)
            result = ImageBlob(png, 'image/png', '"' + digest.hexdigest() + '"')
            return result
        finally:
            now_ns = time.time_ns() if result is not None else 0
            with self._lock:
                remaining = self._active_readers.get(name, 0) - 1
                if remaining > 0:
                    self._active_readers[name] = remaining
                else:
                    self._active_readers.pop(name, None)
                self._total_readers -= 1
                if remaining <= 0 or self._total_readers == 0:
                    self._io_cond.notify_all()
                if result is not None and not self._closed and self._disk_gen == gen and name in self._entries:
                    self._record_entry(name, data_len, now_ns)

    def _put_guarded(self, identity, blob, *, commit_check=None):
        if blob.media_type != 'image/png' or not blob.data.startswith(_PNG_MAGIC):
            return
        payload_len = 32 + len(blob.data)
        if payload_len > _MAX_CACHE_FILE_BYTES:
            return
        digest = hashlib.sha256(blob.data).digest()
        name = hashlib.sha256(identity.encode('utf-8')).hexdigest() + '.cache'
        with self._lock:
            if payload_len > min(self.max_bytes, _MAX_CACHE_FILE_BYTES):
                return
            while self._clearing and not self._closed:
                self._io_cond.wait()
            if self._closed:
                raise ImageCacheError('thumbnail cache closed')
            if payload_len > min(self.max_bytes, _MAX_CACHE_FILE_BYTES):
                return
            if commit_check is not None and not commit_check():
                return
            start_gen = self._disk_gen
            self._active_writers += 1
        temporary = None
        committed = False
        try:
            self._guard_fast()
            temporary = os.path.join(self._root_str, uuid4().hex + '.tmp')
            with open(temporary, 'xb') as stream:
                stream.write(digest)
                stream.write(blob.data)
                stream.flush()
            path = os.path.join(self._root_str, name)
            with self._lock:
                while (self._active_readers.get(name, 0) > 0
                       and not self._closed and not self._clearing
                       and self._disk_gen == start_gen):
                    self._io_cond.wait()
                if self._closed:
                    raise ImageCacheError('thumbnail cache closed')
                if (self._clearing or self._disk_gen != start_gen
                        or (commit_check is not None and not commit_check())
                        or payload_len > min(self.max_bytes, _MAX_CACHE_FILE_BYTES)):
                    return
                if not _safe_node_path(path):
                    raise ImageCacheError('cache entry changed')
                old = self._entries.pop(name, None)
                if old is not None:
                    self._bytes -= old[0]
                try:
                    self._evict(payload_len)
                    if (self._closed or self._clearing or self._disk_gen != start_gen
                            or (commit_check is not None and not commit_check())
                            or payload_len > min(self.max_bytes, _MAX_CACHE_FILE_BYTES)):
                        if old is not None:
                            self._entries[name] = old
                            self._bytes += old[0]
                            heapq.heappush(self._heap, (old[1], old[2], name))
                        return
                    if not _safe_node_path(path):
                        raise ImageCacheError('cache entry changed')
                    os.replace(temporary, path)
                    committed = True
                except BaseException:
                    if old is not None and not committed:
                        self._entries[name] = old
                        self._bytes += old[0]
                        heapq.heappush(self._heap, (old[1], old[2], name))
                    raise
                self._record_entry(name, payload_len, os.lstat(path).st_mtime_ns)
        finally:
            if not committed and temporary is not None:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass
            with self._lock:
                self._active_writers -= 1
                if self._active_writers == 0:
                    self._io_cond.notify_all()

    def put(self, identity, blob):
        self._put_guarded(identity, blob)

    def clear(self):
        with self._lock:
            while self._clearing and not self._closed:
                self._io_cond.wait()
            if self._closed:
                raise ImageCacheError('thumbnail cache closed')
            self._clearing = True
            self._disk_gen += 1
            self._io_cond.notify_all()
            try:
                while self._total_readers > 0 or self._active_writers > 0:
                    self._io_cond.wait()
                self._guard()
                deleted = 0
                for name in tuple(self._entries):
                    path = os.path.join(self._root_str, name)
                    if not _safe_node_path(path):
                        raise ImageCacheError('cache entry changed')
                    try:
                        os.unlink(path)
                    except FileNotFoundError:
                        pass
                    else:
                        deleted += 1
                    old = self._entries.pop(name)
                    self._bytes -= old[0]
                self._heap.clear()
                return deleted
            finally:
                self._clearing = False
                self._io_cond.notify_all()

    @property
    def bytes(self):
        with self._lock:
            return self._bytes

    def close(self):
        with self._lock:
            if not self._closed:
                self._closed = True
                self._disk_gen += 1
                self._io_cond.notify_all()
                while self._total_readers > 0 or self._active_writers > 0 or self._clearing:
                    self._io_cond.wait()
                self._owner.close()


class SharedImageCache:
    _RETIRED_NAMESPACE = '__retired__'
    _MAX_META_ENTRIES = 4096

    def __init__(self,*,max_bytes,disk=None):
        self.max_bytes=_budget(max_bytes);self.disk=disk
        self._lock=RLock();self._entries=OrderedDict();self._bytes=0;self._closed=False
        self._disk_cond = Condition(self._lock)
        self._disk_writes = 0
        self._ns_disk_writes = {}
        self._clearing = False
        self._namespaces=set()
        self._shared_index={}
        self._key_shared={}
        self._meta=OrderedDict()
        self._client_scopes=WeakKeyDictionary()
        self._thumbnail_flights={}
        self._generation = object()

    @property
    def generation(self):
        with self._lock:
            return self._generation

    def client_scope(self, client):
        """Return a stable, non-reused token bound to one client instance."""
        if client is None:
            return None
        with self._lock:
            if self._closed:
                return None
            try:
                token = self._client_scopes.get(client)
                if token is None:
                    token = uuid4().hex
                    self._client_scopes[client] = token
                return token
            except TypeError:
                return None

    def get_meta(self, key, *, generation):
        with self._lock:
            if self._closed or generation is not self._generation:
                return None
            value = self._meta.get(key)
            if value is not None:
                self._meta.move_to_end(key)
            return value

    def put_meta(self, key, value, *, generation):
        with self._lock:
            if self._closed or generation is not self._generation:
                return
            self._meta[key] = value
            self._meta.move_to_end(key)
            while len(self._meta) > self._MAX_META_ENTRIES:
                self._meta.popitem(last=False)

    def _unlink_shared(self, full):
        sk = self._key_shared.pop(full, None)
        if sk is not None and self._shared_index.get(sk) == full:
            self._shared_index.pop(sk, None)

    def _drop_entry(self, full):
        old = self._entries.pop(full, None)
        if old is not None:
            self._bytes -= len(old.data)
            self._unlink_shared(full)
        return old

    def namespace(self):
        with self._lock:
            if self._closed:raise ImageCacheError('image cache closed')
            identity=uuid4().hex;self._namespaces.add(identity)
            return ImageCacheNamespace(self,identity)

    def _evict(self,extra=0):
        while self._entries and self._bytes+extra>self.max_bytes:
            full,blob=self._entries.popitem(last=False);self._bytes-=len(blob.data)
            self._unlink_shared(full)

    def configure(self,max_bytes):
        with self._lock:
            if self._closed:raise ImageCacheError('image cache closed')
            self.max_bytes=_budget(max_bytes);self._evict()

    def clear(self):
        with self._lock:
            while self._clearing and not self._closed:
                self._disk_cond.wait()
            if self._closed:
                raise ImageCacheError('image cache closed')
            self._clearing = True
            self._generation = object()
            memory_count = len(self._entries)
            self._entries.clear(); self._bytes = 0
            self._shared_index.clear(); self._key_shared.clear(); self._meta.clear()
            while self._disk_writes > 0:
                self._disk_cond.wait()
            disk = self.disk
        try:
            return disk.clear() if disk is not None else memory_count
        finally:
            with self._lock:
                self._clearing = False
                self._disk_cond.notify_all()

    def stats(self):
        with self._lock:return {'bytes':self._bytes,'limit':self.max_bytes,'entries':len(self._entries),'namespaces':len(self._namespaces)}

    def close(self):
        with self._lock:
            self._closed = True
            self._entries.clear(); self._namespaces.clear(); self._bytes = 0
            self._shared_index.clear(); self._key_shared.clear(); self._meta.clear()
            self._disk_cond.notify_all()
            while self._disk_writes > 0 or self._clearing:
                self._disk_cond.wait()
            disk = self.disk
        if disk is not None:
            disk.close()


class ImageCacheNamespace:
    def __init__(self,owner,identity):
        self.owner=owner;self.identity=identity;self.closed=False
        self._fifo=OrderedDict();self._fifo_mode=None;self._fifo_limit=None
        self._aliases={}

    @property
    def generation(self):
        return self.owner.generation

    def _trim_fifo(self):
        for key in tuple(self._fifo):
            if (self.identity,key) not in self.owner._entries:self._fifo.pop(key,None)
        if self._fifo_mode is None:return
        def over():
            if self._fifo_mode=='count':return len(self._fifo)>self._fifo_limit
            return sum(len(self.owner._entries[(self.identity,key)].data) for key in self._fifo)>self._fifo_limit
        while self._fifo and over():
            key,_=self._fifo.popitem(last=False)
            self.owner._drop_entry((self.identity,key))

    def configure_fifo(self,mode,limit):
        if mode not in {'bytes','count'}:raise ValueError('invalid prefetch mode')
        _budget(limit)
        with self.owner._lock:
            if self.closed or self.owner._closed:raise ImageCacheError('image cache closed')
            self._fifo_mode=mode;self._fifo_limit=limit
            for namespace,key in self.owner._entries:
                if namespace==self.identity and isinstance(key,tuple) and len(key)==3 and key[2]=='view':
                    self._fifo.setdefault(key,None)
            self._trim_fifo()

    def prefetch_stats(self):
        with self.owner._lock:
            self._trim_fifo()
            size=sum(len(self.owner._entries[(self.identity,key)].data) for key in self._fifo)
            return {'mode':self._fifo_mode,'limit':self._fifo_limit,'entries':len(self._fifo),'bytes':size,
                    'full':self._fifo_mode is not None and (len(self._fifo) if self._fifo_mode=='count' else size)>=self._fifo_limit}

    def peek_memory(self, key):
        """Read only the current memory entry without promoting its recency."""
        with self.owner._lock:
            if self.closed or self.owner._closed:
                return None
            blob = self.owner._entries.get((self.identity, key))
            if blob is not None:
                return blob
            sk = self._aliases.get(key)
            if sk is not None:
                owner_full = self.owner._shared_index.get(sk)
                if owner_full is not None:
                    blob = self.owner._entries.get(owner_full)
                    if blob is not None:
                        return blob
                self._aliases.pop(key, None)
            return None

    def get(self,key,*,disk_key=None,shared_key=None,generation=None):
        with self.owner._lock:
            current = self.owner._generation
            if self.closed or self.owner._closed or (generation is not None and generation is not current):
                return None
            full=(self.identity,key)
            blob=self.owner._entries.get(full)
            if blob is not None:self.owner._entries.move_to_end(full);return blob
            if shared_key is not None:
                owner_full=self.owner._shared_index.get(shared_key)
                if owner_full is not None and owner_full in self.owner._entries:
                    blob=self.owner._entries[owner_full]
                    if owner_full[0]==SharedImageCache._RETIRED_NAMESPACE:
                        # Adopt retired shared entry into this namespace without duplicating bytes.
                        self.owner._entries.pop(owner_full)
                        self.owner._key_shared.pop(owner_full, None)
                        self.owner._entries[full]=blob
                        self.owner._shared_index[shared_key]=full
                        self.owner._key_shared[full]=shared_key
                        self._aliases.pop(key, None)
                        if self._fifo_mode is not None and isinstance(key,tuple) and len(key)==3 and key[2]=='view':
                            self._fifo.setdefault(key,None)
                            self._trim_fifo()
                    else:
                        self.owner._entries.move_to_end(owner_full)
                        self._aliases[key]=shared_key
                    return blob
        if disk_key is not None and self.owner.disk is not None:
            try:blob=self.owner.disk.get(disk_key)
            except (OSError,ImageCacheError):blob=None
            if blob is not None:
                with self.owner._lock:
                    if self.closed or self.owner._closed or current is not self.owner._generation:
                        return None
                    self.put(key,blob,shared_key=shared_key,generation=current)
                    return blob
        return None

    def put(self,key,blob,*,disk_key=None,shared_key=None,generation=None):
        disk = None
        current_gen = None
        with self.owner._lock:
            while (self.owner._clearing and not self.closed and not self.owner._closed
                   and (generation is None or generation is self.owner._generation)):
                self.owner._disk_cond.wait()
            if self.closed or self.owner._closed or (generation is not None and generation is not self.owner._generation):
                return
            full=(self.identity,key)
            warm = _shelf_warm_guard.get()
            if warm is not None:
                if (not warm() or full in self.owner._entries
                        or self.owner._bytes + len(blob.data) > self.owner.max_bytes):
                    return
                # Foreground uses normal LRU policy. This speculative entry is
                # the first eviction candidate and never writes to disk.
                self.owner._entries[full] = blob
                self.owner._entries.move_to_end(full, last=False)
                self.owner._bytes += len(blob.data)
                if shared_key is not None and shared_key not in self.owner._shared_index:
                    self.owner._shared_index[shared_key] = full
                    self.owner._key_shared[full] = shared_key
                return
            self._aliases.pop(key, None)
            self.owner._drop_entry(full)
            if shared_key is not None:
                prior=self.owner._shared_index.get(shared_key)
                if prior is not None and prior[0]==SharedImageCache._RETIRED_NAMESPACE:
                    self.owner._drop_entry(prior)
            if len(blob.data)<=self.owner.max_bytes:
                self.owner._evict(len(blob.data));self.owner._entries[full]=blob;self.owner._bytes+=len(blob.data)
                if shared_key is not None:
                    self.owner._shared_index[shared_key]=full
                    self.owner._key_shared[full]=shared_key
            if self._fifo_mode is not None and isinstance(key,tuple) and len(key)==3 and key[2]=='view':
                self._fifo.setdefault(key,None)
                self._trim_fifo()
            # Track in-flight disk persistence so owner lock is released during I/O
            # while close()/clear() still drain and abort stale/closed publications.
            if disk_key is not None and self.owner.disk is not None:
                disk = self.owner.disk
                current_gen = self.owner._generation
                self.owner._disk_writes += 1
                self.owner._ns_disk_writes[self.identity] = self.owner._ns_disk_writes.get(self.identity, 0) + 1
        if disk is not None:
            try:
                put_guarded = getattr(disk, '_put_guarded', None)
                if put_guarded is not None:
                    put_guarded(
                        disk_key,
                        blob,
                        commit_check=lambda: (
                            not self.closed
                            and not self.owner._closed
                            and self.owner._generation is current_gen
                        ),
                    )
                else:
                    disk.put(disk_key, blob)
            except (OSError, ImageCacheError):
                pass
            finally:
                with self.owner._lock:
                    self.owner._disk_writes -= 1
                    remaining = self.owner._ns_disk_writes.get(self.identity, 0) - 1
                    if remaining > 0:
                        self.owner._ns_disk_writes[self.identity] = remaining
                    else:
                        self.owner._ns_disk_writes.pop(self.identity, None)
                    self.owner._disk_cond.notify_all()

    def clear(self, *, retain_shared=False):
        with self.owner._lock:
            keys=[key for key in self.owner._entries if key[0]==self.identity]
            for full in keys:
                sk = self.owner._key_shared.get(full) if retain_shared else None
                if sk is not None and self.owner._shared_index.get(sk) == full:
                    blob = self.owner._entries.pop(full)
                    self.owner._key_shared.pop(full, None)
                    retired = (SharedImageCache._RETIRED_NAMESPACE, sk)
                    if retired in self.owner._entries:
                        self.owner._drop_entry(retired)
                    self.owner._entries[retired] = blob
                    self.owner._shared_index[sk] = retired
                    self.owner._key_shared[retired] = sk
                else:
                    self.owner._drop_entry(full)
            self._fifo.clear()
            self._aliases.clear()

    def close(self):
        with self.owner._lock:
            self.clear(retain_shared=True)
            self.closed = True
            self.owner._namespaces.discard(self.identity)
            self.owner._disk_cond.notify_all()
            while self.owner._ns_disk_writes.get(self.identity, 0) > 0:
                self.owner._disk_cond.wait()
