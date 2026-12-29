"""Immutable snapshot adapter for receipts written by ManagedPixivDownloads."""
from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from threading import BoundedSemaphore, RLock, local
from types import MappingProxyType
import hashlib
import os
import re

from PIL import Image, UnidentifiedImageError

from .image_budget import MAX_ORIGINAL_PIXELS as _MAX_PIXELS, dimensions_ok, open_bounded_image, thumbnail_png
from .library_models import LibrarySnapshot, LibraryWork
from .local_media_adapter import MediaMissing, MediaUnavailable
from .media import ImageBlob
from .models import Artwork
from .pixiv_read_client import IMAGE_LIMIT

_ID = re.compile(r"[1-9][0-9]{0,19}\Z")
_SHA = re.compile(r"[a-f0-9]{64}\Z")
_PATH = re.compile(r"(?:outputs|generations|author-zip)/work-([1-9][0-9]{0,19})-[a-f0-9]{32}/receipt\.json\Z")
_CONTROL_RECEIPT_TEXT = re.compile(r'[\x00-\x1f\x7f]')
_DECODE = BoundedSemaphore(min(8, max(4, os.cpu_count() or 4)))
_CACHE_LIMIT = 32 * 1024 * 1024
_MAX_SOURCE = IMAGE_LIMIT
_card_batch = local()


@contextmanager
def managed_card_urls():
    """One generation read per owner in a synchronous grid render, never in get/peek."""
    previous = getattr(_card_batch, 'owners', None)
    _card_batch.owners = {}
    try:
        yield
    finally:
        _card_batch.owners = previous


def _receipt(relative, receipt, digest):
    path_match = _PATH.fullmatch(relative) if type(relative) is str else None
    if path_match is None:
        raise ValueError("unsafe receipt path")
    if not isinstance(receipt, dict) or not isinstance(digest, str) or not _SHA.fullmatch(digest):
        raise ValueError("invalid receipt")
    required = {"version", "source", "work_id", "author_id", "author_name", "title",
                "tags", "created_at", "saved_at", "illustration_type", "x_restrict",
                "page_count", "files"}
    if (not required <= set(receipt) <= required | {"bookmark_count", "generation"}
            or ("generation" in receipt and (type(receipt["generation"]) is not int
                                              or receipt["generation"] < 1))
            or type(receipt["version"]) is not int or receipt["version"] != 1 or receipt["source"] != "pixiv-original"):
        raise ValueError("unsupported receipt")
    if (receipt.get("bookmark_count") is not None
            and (type(receipt["bookmark_count"]) is not int or receipt["bookmark_count"] < 0)):
        raise ValueError("invalid bookmark count")
    for key in ("work_id", "author_id"):
        if type(receipt[key]) is not str or not _ID.fullmatch(receipt[key]):
            raise ValueError("invalid receipt identity")
    if path_match.group(1) != receipt["work_id"]:
        raise ValueError("receipt path identity mismatch")
    for key, limit in (("title", 256), ("author_name", 256), ("created_at", 128), ("saved_at", 64)):
        value = receipt[key]
        if type(value) is not str or len(value) > limit or _CONTROL_RECEIPT_TEXT.search(value):
            raise ValueError("invalid receipt string")
    if type(receipt["tags"]) is not list or len(receipt["tags"]) > 100 or any(
        type(tag) is not str or len(tag) > 128 or _CONTROL_RECEIPT_TEXT.search(tag)
        for tag in receipt["tags"]
    ):
        raise ValueError("invalid tags")
    try:
        if datetime.fromisoformat(receipt["saved_at"]).tzinfo is None:
            raise ValueError("naive timestamp")
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid saved_at") from exc
    if type(receipt["illustration_type"]) is not int or receipt["illustration_type"] not in (0, 1):
        raise ValueError("unsupported illustration type")
    if type(receipt["x_restrict"]) is not int or receipt["x_restrict"] not in (0, 1, 2):
        raise ValueError("invalid x_restrict")
    count = receipt["page_count"]
    if type(count) is not int or not 1 <= count <= 1000 or type(receipt["files"]) is not list or len(receipt["files"]) != count:
        raise ValueError("invalid page count")
    total = 0
    for index, entry in enumerate(receipt["files"], 1):
        if not isinstance(entry, dict) or set(entry) != {"name", "bytes", "sha256", "format", "width", "height"}:
            raise ValueError("invalid file entry")
        name = entry["name"]
        fmt = entry["format"]
        ext = {"png": "png", "jpeg": "jpg", "webp": "webp"}.get(fmt) if type(fmt) is str else None
        if relative.startswith('author-zip/') and fmt == 'gif':
            ext = 'gif'
        if ext is None or name != f"page-{index}.{ext}":
            raise ValueError("invalid page filename or format")
        if type(entry["bytes"]) is not int or not 0 < entry["bytes"] <= _MAX_SOURCE:
            raise ValueError("invalid file length")
        total += entry["bytes"]
        if (relative.startswith('author-zip/') and entry['sha256'] is None
                and entry['width'] is None and entry['height'] is None):
            continue
        if type(entry["sha256"]) is not str or not _SHA.fullmatch(entry["sha256"]):
            raise ValueError("invalid file checksum")
        if not dimensions_ok(entry["width"], entry["height"], max_pixels=_MAX_PIXELS):
            raise ValueError("invalid image size")
    if total > 2 * 1024 * 1024 * 1024:
        raise ValueError("saved artwork too large")
    return receipt


class ManagedDownloadCatalog:
    """Per-client pinned receipt snapshot; owner retains writer lifetime."""

    def __init__(self, writer, receipts, *, snapshot=None, ai_types=None):
        self._writer = writer
        receipts = tuple(receipts)
        if snapshot is None and callable(getattr(writer, 'catalog_snapshot', None)):
            snapshot = writer.catalog_snapshot()
        if snapshot is not None and snapshot.receipts != receipts:
            raise ValueError('managed catalog snapshot changed')
        self.snapshot = snapshot
        self.unreadable_works = tuple(getattr(snapshot, 'unreadable', ())) if snapshot is not None else ()
        entries = {}
        works = {}
        pinned = []
        source_pages = {}
        for relative, source_receipt, digest in receipts:
            receipt = _receipt(relative, source_receipt, digest)
            if relative.startswith('author-zip/'):
                from .author_zip_catalog import copy_receipt
                receipt = copy_receipt(receipt)
            else:
                receipt = deepcopy(receipt)
            work_id = receipt["work_id"]
            if work_id in entries:
                raise ValueError("duplicate saved work")
            entries[work_id] = (relative, receipt, digest)
            pinned.append((relative, receipt, digest))
            visible = (snapshot.source_pages[work_id] if snapshot is not None
                       else tuple(range(receipt['page_count'])))
            if (type(visible) is not tuple
                    or any(type(page) is not int or not 0 <= page < receipt['page_count']
                           for page in visible)
                    or tuple(sorted(set(visible))) != visible):
                raise ValueError('managed source-page mapping rejected')
            source_pages[work_id] = visible
            if not visible:
                continue
            first = receipt['files'][visible[0]]
            art = Artwork(work_id, receipt["title"], receipt["author_name"],
                          page_count=len(visible), tags=tuple(receipt["tags"]),
                          aspect_ratio=first["width"] / first["height"] if first["height"] else 1.0,
                          author_id=receipt["author_id"], bookmark_count=receipt.get("bookmark_count"),
                          create_date=receipt["created_at"] or None,
                          x_restrict=None if relative.startswith('author-zip/') else receipt["x_restrict"],
                          ai_type=(ai_types or {}).get((work_id, digest)))
            works[work_id] = LibraryWork(
                art, receipt["author_id"], last_backup=receipt["saved_at"],
                author_name=receipt["author_name"],
                capacity_bytes=sum(receipt['files'][page]['bytes'] for page in visible),
                work_type_known=not relative.startswith('author-zip/'),
                work_type="manga" if receipt["illustration_type"] == 1 else "illust")
        if snapshot is not None and set(snapshot.source_pages) != set(source_pages):
            raise ValueError('managed source-page identities changed')
        self.source_pages = MappingProxyType(source_pages)
        # An independent catalog owns its copy of receipt metadata.
        self._receipts = tuple(pinned)
        self._entries = entries
        self.works = works
        self._lock = RLock()
        self._cache = OrderedDict()
        self._cache_bytes = 0
        self._probe_keys = {}
        self._closed = False
        self._shared_cache=None
        self._shared_owner=None

    def configure_cache(self, shared_cache):
        """Bind one application-owned aggregate cache before publication."""
        with self._lock:
            if self._closed: raise RuntimeError("image catalog closed")
            if self._shared_owner is shared_cache: return
            if self._shared_cache is not None: self._shared_cache.close()
            self._cache.clear()
            self._probe_keys.clear()
            if hasattr(self,"_bytes"):self._bytes=0
            if hasattr(self,"_cache_bytes"):self._cache_bytes=0
            self._shared_owner=shared_cache
            self._shared_cache=shared_cache.namespace()

    @property
    def receipts(self):
        from .author_zip_catalog import copy_receipt
        return tuple((relative, copy_receipt(receipt) if relative.startswith('author-zip/')
                      else deepcopy(receipt), digest) for relative, receipt, digest in self._receipts)

    def _entry(self, work_id, page_no, variant):
        if self._closed:
            raise MediaUnavailable("catalog closed")
        work = self.works.get(work_id) if isinstance(work_id, str) else None
        if work is None or type(page_no) is not int or not 0 <= page_no < work.page_count or variant not in ("thumb", "view", "original"):
            raise MediaMissing("image not found")
        return self._entries[work_id], self.source_pages[work_id][page_no]

    def _check_visibility(self, work_id, source_page, *, url_entry=None):
        try:
            if url_entry is not None and self.snapshot is not None:
                batch = getattr(_card_batch, 'owners', None)
                if batch is not None:
                    owner = self.receipt_owner(url_entry[0], url_entry[2])
                    check = getattr(owner, 'assert_card_visible', None)
                    if check is not None:
                        check(url_entry, source_page, batch)
                        return
            guard = getattr(self._writer, 'assert_page_visible', None)
            if callable(guard):
                guard(work_id, source_page)
        except (OSError, ValueError) as error:
            raise MediaUnavailable('saved page access changed') from error

    def _check(self, work_id, page_no, variant, *, check_visibility=True):
        entry, source_page = self._entry(work_id, page_no, variant)
        if check_visibility:
            self._check_visibility(work_id, source_page)
        return entry

    def source_page_identity(self, work_id, page_no=0):
        from .managed_downloads import ManagedPageIdentity
        with self._lock:
            (relative, receipt, digest), source_page = self._entry(work_id, page_no, 'view')
        self._check_visibility(work_id, source_page)
        with self._lock:
            if self._closed:
                raise MediaUnavailable("catalog closed")
            if self.snapshot is None:
                return None
            return ManagedPageIdentity(
                work_id, source_page, receipt['page_count'],
                receipt['author_id'], relative, digest,
                self.snapshot.work_tokens[work_id])

    def supports_original(self, work_id):
        with self._lock:
            return not self._closed and work_id in self.works

    def receipt_owner(self, relative, digest):
        route = getattr(self._writer, 'receipt_owner', None)
        return route(relative, digest) if route is not None else self._writer

    def external_target(self,work_id,page_no=0):
        with self._lock:
            (relative,receipt,digest),source_page=self._entry(work_id,page_no,'view')
        self._check_visibility(work_id,source_page)
        raw=self._writer.read_saved_page(relative,source_page,digest)
        entry=self._checked_entry(relative, receipt, digest, source_page)
        if len(raw)!=entry['bytes'] or hashlib.sha256(raw).hexdigest()!=entry['sha256']:
            raise MediaUnavailable('saved image changed')
        owner = self.receipt_owner(relative, digest)
        target=Path(owner.root)/relative.rsplit('/',1)[0]/entry['name']
        if getattr(owner, 'author_storage', None) is not None:
            binding = owner.author_binding(receipt, digest)
            if binding and binding[1][source_page] is not None:
                target = owner.author_storage.checked_location(binding, source_page)
        with self._lock:
            if self._closed:raise MediaUnavailable('catalog closed')
        return target

    def url(self, work_id: str, page_no: int = 0, variant: str = "view") -> str:
        with self._lock:
            entry, source_page = self._entry(work_id, page_no, variant)
        self._check_visibility(work_id, source_page, url_entry=entry)
        with self._lock:
            if self._closed:
                raise MediaUnavailable("catalog closed")
        return f"/media/{work_id}/{page_no}/{variant}.png"

    def artwork_for(self, work_id: str):
        with self._lock:
            return self.works[work_id].artwork if work_id in self.works and not self._closed else None

    def peek(self, work_id: str, page_no: int, variant: str, *, promote=True):
        with self._lock:
            _, source_page = self._entry(work_id, page_no, variant)
        self._check_visibility(work_id, source_page)
        with self._lock:
            if self._closed:
                raise MediaUnavailable("catalog closed")
            key = (work_id, page_no, variant)
            if self._shared_cache is None:
                return self._cache.get(key)
            return self._shared_cache.get(key) if promote else self._shared_cache.peek_memory(key)

    def _checked_entry(self, relative, receipt, digest, source_page):
        entry = receipt['files'][source_page]
        if entry['sha256'] is not None:
            return entry
        owner = self.receipt_owner(relative, digest)
        binding = owner.author_storage.external_bindings.get((receipt['author_id'], digest))
        if binding is None or source_page not in binding.proofs:
            raise MediaUnavailable('original page proof unavailable')
        return binding.proofs[source_page]

    def _external_probe_key(self, relative, receipt, digest, source_page, raw):
        if not relative.startswith('author-zip/'):
            return None
        owner = self.receipt_owner(relative, digest)
        storage = getattr(owner, 'author_storage', None)
        if storage is None:
            return None
        binding = storage.external_bindings.get((receipt['author_id'], digest))
        if binding is None:
            return None
        work_id = receipt['work_id']
        archive_stamp = binding.stores[source_page].archive_stamp
        if archive_stamp:
            offset, crc, compress_size = binding.stamps[source_page]
            stamp_str = ':'.join(str(x) for x in archive_stamp)
            return (
                f'managed-ext-thumb-v1:{work_id}:{source_page}:{digest}:zip:'
                f'{stamp_str}:{crc}:{len(raw)}:{compress_size}:{offset}'
            )
        sample_size = 4096
        hasher = hashlib.blake2b(digest_size=16)
        size = len(raw)
        if size <= sample_size * 3:
            hasher.update(raw)
        else:
            mid = (size - sample_size) // 2
            hasher.update(raw[:sample_size])
            hasher.update(raw[mid:mid + sample_size])
            hasher.update(raw[size - sample_size:])
        stamp_str = ':'.join(str(x) for x in binding.stamps[source_page])
        return f'managed-ext-thumb-v1:{work_id}:{source_page}:{digest}:file:{stamp_str}:{hasher.hexdigest()}'

    def _decode(self, relative, receipt, digest, page_no, variant, cache, generation, *, cached=None):
        source_page = self.source_pages[receipt['work_id']][page_no]
        key = (receipt["work_id"], page_no, variant)
        probed_disk_key = None
        if cached is not None and variant in ('view', 'original') and relative.startswith('author-zip/'):
            probe = getattr(self._writer, "thumbnail_disk_key", None)
            with self._lock:
                expected_key = self._probe_keys.get((receipt["work_id"], source_page))
            if callable(probe) and expected_key is not None:
                probed_key = probe(relative, source_page, digest)
                if probed_key == expected_key:
                    with self._lock:
                        self._entry(receipt["work_id"], page_no, variant)
                        if self._closed:
                            raise MediaUnavailable("catalog closed")
                    return cached
        if variant == "thumb":
            probe = getattr(self._writer, "thumbnail_disk_key", None)
            if callable(probe):
                disk_enabled = (
                    cache is not None
                    and (not hasattr(cache, "owner") or cache.owner.disk is not None)
                )
                if cached is not None:
                    probed_disk_key = probe(relative, source_page, digest)
                    if probed_disk_key is not None:
                        with self._lock:
                            self._entry(receipt["work_id"], page_no, variant)
                            if self._closed:
                                raise MediaUnavailable("catalog closed")
                        return cached
                elif disk_enabled:
                    try:
                        probed_disk_key = probe(relative, source_page, digest, post_check=False)
                    except TypeError:
                        probed_disk_key = probe(relative, source_page, digest)
                    if probed_disk_key is not None:
                        hit = cache.get(key, disk_key=probed_disk_key, generation=generation)
                        if hit is not None:
                            with self._lock:
                                self._entry(receipt["work_id"], page_no, variant)
                            self._check_visibility(receipt["work_id"], source_page)
                            with self._lock:
                                if self._closed:
                                    raise MediaUnavailable("catalog closed")
                            return hit
        raw = self._writer.read_saved_page(relative, source_page, digest)
        entry = self._checked_entry(relative, receipt, digest, source_page)
        if not isinstance(raw, bytes) or len(raw) != entry["bytes"] or hashlib.sha256(raw).hexdigest() != entry["sha256"]:
            raise MediaUnavailable("saved image has changed")
        external_key = self._external_probe_key(relative, receipt, digest, source_page, raw)
        if external_key is not None:
            with self._lock:
                self._probe_keys[(receipt["work_id"], source_page)] = external_key
        if cached is not None:
            return cached
        if variant in ('view', 'original'):
            # Keep the managed receipt's exact size, format and SHA-256 checks.
            from .image_original import verified_original_blob, verified_view_blob
            expected_size = (entry['width'], entry['height'])
            try:
                if variant == 'view':
                    with _DECODE:
                        with self._lock:
                            self._entry(receipt['work_id'], page_no, variant)
                        self._check_visibility(receipt['work_id'], source_page)
                        with self._lock:
                            if self._closed:
                                raise MediaUnavailable("catalog closed")
                        # The reader has checked these bytes against the exact
                        # receipt, and the catalog verified the page digest above.
                        from .managed_downloads import ManagedPixivDownloads
                        already_decoded = (
                            relative.startswith('author-zip/')
                            or (isinstance(self._writer, ManagedPixivDownloads)
                                and self._writer.has_decoded_receipt(relative, digest))
                        )
                        blob = verified_view_blob(raw, expected_size=expected_size,
                                                  known_sha256=entry['sha256'], already_decoded=already_decoded,
                                                  max_bytes=_MAX_SOURCE)
                else:
                    blob = verified_original_blob(raw, expected_size=expected_size,
                                                  known_sha256=entry['sha256'], max_bytes=_MAX_SOURCE)
                suffix = str(entry['format']).lower()
                expected_mime = {'jpg': 'image/jpeg', 'jpeg': 'image/jpeg',
                                 'png': 'image/png', 'webp': 'image/webp', 'gif': 'image/gif'}.get(suffix)
                if blob.media_type != expected_mime:
                    raise ValueError('original format changed')
                return blob
            except ValueError:
                raise MediaUnavailable('saved original image could not be verified') from None
        disk_key = (
            probed_disk_key
            if probed_disk_key is not None
            else ("managed-thumbnail-v1:" + receipt["work_id"] + ":" + str(source_page) + ":" + entry["sha256"] + ":" + digest)
            if variant == "thumb" else None
        )
        if cache is not None and disk_key is not None and probed_disk_key is None:
            hit = cache.get(key, disk_key=disk_key, generation=generation)
            if hit is not None:
                with self._lock:
                    self._entry(receipt["work_id"], page_no, variant)
                self._check_visibility(receipt["work_id"], source_page)
                with self._lock:
                    if self._closed:
                        raise MediaUnavailable("catalog closed")
                return hit
        with _DECODE:
            with self._lock:
                self._entry(receipt["work_id"], page_no, variant)
            self._check_visibility(receipt["work_id"], source_page)
            with self._lock:
                if self._closed:
                    raise MediaUnavailable("catalog closed")
            try:
                with open_bounded_image(raw, max_pixels=_MAX_PIXELS) as img:
                    if img.width != entry["width"] or img.height != entry["height"]:
                        raise MediaUnavailable("saved image dimensions changed")
                    expected_format = "JPEG" if entry["format"].lower() in ("jpg", "jpeg") else entry["format"].upper()
                    if img.format != expected_format:
                        raise MediaUnavailable("saved image format changed")
                    data = thumbnail_png(img)
            except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
                raise MediaUnavailable("saved image decode failed") from exc
            blob=ImageBlob(data, "image/png", '"' + hashlib.sha256(data).hexdigest() + '"')
            if cache is not None and disk_key is not None:
                cache.put(key,blob,disk_key=disk_key,generation=generation)
            return blob

    def image_token(self, work_id, page_no=0, variant='view'):
        with self._lock:
            relative, _, digest = self._check(work_id, page_no, variant, check_visibility=False)
            source_page = self.source_pages[work_id][page_no]
        return self._writer.saved_page_token(relative, source_page, digest)

    def preload_permitted(self, work_id, page_no):
        """Speculation may use only a previously verified saved generation."""
        from .saved_media_guard import verification_state
        with self._lock:
            (relative, _, digest), _ = self._entry(work_id, page_no, 'view')
        owner = self.receipt_owner(relative, digest)
        state = verification_state(owner)
        return state is not None and state.is_verified_generation('image', work_id, (relative, digest))

    def preload_requires_background(self, work_id, page_no):
        return True

    def preload_blob_valid(self, work_id, page_no, blob):
        """Recheck the requested saved page and its cached display bytes, without publishing proof."""
        if not self.preload_permitted(work_id, page_no):
            return False
        with self._lock:
            (relative, receipt, digest), source_page = self._entry(work_id, page_no, 'view')
        raw = self._writer.read_saved_page(relative, source_page, digest)
        entry = self._checked_entry(relative, receipt, digest, source_page)
        if len(raw) != entry['bytes'] or hashlib.sha256(raw).hexdigest() != entry['sha256']:
            return False
        if blob.etag != '"' + entry['sha256'] + '"' or blob.data != raw:
            return False
        return self.preload_permitted(work_id, page_no)

    def get_fresh(self, work_id, page_no=0, variant='view'):
        with self._lock:
            (relative, receipt, digest), source_page = self._entry(work_id, page_no, variant)
            cache = self._shared_cache
            generation = cache.generation if cache is not None else None
        self._check_visibility(work_id, source_page)
        try:
            blob = self._decode(relative, receipt, digest, page_no, variant, cache, generation)
        except (OSError, ValueError, KeyError) as exc:
            raise MediaUnavailable('saved image read failed') from exc
        with self._lock:
            if self._closed:
                raise MediaUnavailable('catalog closed')
        return blob

    def get(self, work_id: str, page_no: int = 0, variant: str = "view") -> ImageBlob:
        with self._lock:
            (relative, receipt, digest), source_page = self._entry(work_id, page_no, variant)
        deferred = receipt['files'][source_page]['sha256'] is None
        if not deferred:
            self._check_visibility(work_id, source_page)
        with self._lock:
            if self._closed:
                raise MediaUnavailable("catalog closed")
            key = (work_id, page_no, variant)
            cache = self._shared_cache
            generation = cache.generation if cache is not None else None
            cached = cache.get(key,generation=generation) if cache is not None else self._cache.get(key)
            if cached is not None:
                if self._shared_cache is None:self._cache.move_to_end(key)
        if cached is not None and not deferred:
            return cached
        # Even a cached external image must pass the pinned file, generation
        # and visibility checks in the ordinary decode path.
        try:
            blob = self._decode(relative, receipt, digest, page_no, variant, cache, generation, cached=cached)
        except (OSError, ValueError, KeyError) as exc:
            raise MediaUnavailable("saved image read failed") from exc
        with self._lock:
            if self._closed:
                raise MediaUnavailable("catalog closed")
            existing = cache.get(key,generation=generation) if cache is not None else self._cache.get(key)
            if existing is not None:
                return existing
            if self._shared_cache is not None:
                if self._shared_cache is cache:
                    cache.put(key,blob,generation=generation)
                return blob
            if len(blob.data) <= _CACHE_LIMIT:
                while self._cache and self._cache_bytes + len(blob.data) > _CACHE_LIMIT:
                    _, old = self._cache.popitem(last=False)
                    self._cache_bytes -= len(old.data)
                self._cache[key] = blob
                self._cache_bytes += len(blob.data)
            return blob

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._shared_cache is not None:self._shared_cache.close()
            self._cache.clear()
            self._probe_keys.clear()
            self._cache_bytes = 0


def author_archive_capacity(owner, receipt, digest):
    """Return archive sizes and loose bytes separately for split works."""
    storage = getattr(owner, 'author_storage', None)
    if storage is not None and (external := getattr(storage, 'external_bindings', {}).get(
            (receipt['author_id'], digest))) is not None:
        archives = {store for store in external.stores if store.archive_stamp}
        if not archives:
            return None
        loose = sum(entry['bytes'] for store, entry in zip(external.stores, receipt['files'])
                    if not store.archive_stamp)
        return loose, tuple((storage.parent / store.container, store.archive_stamp[3]) for store in archives)
    binding = storage.binding(receipt['author_id'], digest) if storage else None
    if binding and binding[0].lower().endswith('.zip'):
        member = next((i for i, name in enumerate(binding[1]) if name is not None), None)
        if member is not None:
            path = storage.checked_location(binding, member)
            return 0, ((path, path.stat().st_size),)
    return None


def build_managed_library(writer, *, snapshot=None):
    """Combine managed receipts with metadata-only listings of external works."""
    if snapshot is None:
        reader = getattr(writer, 'catalog_snapshot_for_display', None) or getattr(writer, 'catalog_snapshot_tolerant', None)
        if not callable(reader):
            reader = getattr(writer, 'catalog_snapshot', None)
        snapshot = reader() if callable(reader) else None
    receipts = snapshot.receipts if snapshot is not None else writer.saved_receipts()
    from .saved_ai_metadata import read_ai_types
    receipts = tuple(receipts)
    catalog = ManagedDownloadCatalog(writer, receipts, snapshot=snapshot, ai_types=read_ai_types(writer, receipts))
    ordered = tuple(sorted(catalog.works.values(), key=lambda item: item.last_backup or "", reverse=True))
    capacities = {}
    if getattr(writer, 'author_storage', None) or getattr(writer, 'receipt_owner', None):
        archives = set()
        for work in ordered:
            aid = work.author_id
            relative, receipt, digest = catalog._entries[work.work_id]
            capacity = getattr(writer, 'receipt_archive_capacity', None)
            archive = (capacity(relative, receipt, digest) if capacity is not None
                       else author_archive_capacity(catalog.receipt_owner(relative, digest), receipt, digest))
            size = work.capacity_bytes
            if archive is not None:
                size, containers = archive
                for path, length in containers:
                    if path not in archives:
                        archives.add(path)
                        size += length
            capacities[aid] = capacities.get(aid, 0) + size
    return LibrarySnapshot(ordered, author_capacities=capacities), catalog, tuple(item.artwork for item in ordered)
