"""Read-only in-memory images for authenticated bookmarks, including non-downloaded works."""
from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import Future
from contextlib import nullcontext
from dataclasses import replace
import hashlib
from threading import BoundedSemaphore, RLock
from typing import NamedTuple

from .acquisition_stop import RemoteRateStopped, stop_code
from .bookmark_remote_adapter import RemoteBookmark, thumbnail_url
from .image_budget import open_bounded_image, thumbnail_png
from .image_concurrency import CDN_PREPARATION_SLOTS, DisplayImageConcurrency
from .media import ImageBlob
from .list_thumbnail_prefetch import ListThumbnailCancelled
from .pixiv_read_client import HTTPStatusRejected, IMAGE_LIMIT, read_display_image
from .request_policy import request_checkpoint, request_send_checkpoint


_CURRENT_GENERATION = object()


class RemoteImageNotFound(RuntimeError):
    """The requested listing image returned HTTP 404."""


def _propagate_image_stop(error):
    reason = stop_code(error)
    if reason == 'process_rate_stopped':
        raise RemoteRateStopped("remote image acquisition stopped") from None
    if reason:
        raise


class RemoteImageWithVariant(NamedTuple):
    blob: ImageBlob
    variant: str

    @property
    def data(self):
        return self.blob.data

    @property
    def media_type(self):
        return self.blob.media_type


class _ThumbnailFetchSlots:
    def __init__(self, concurrency, preparation):
        self.concurrency = concurrency
        self.preparation = preparation
        self.active = 0

    def __enter__(self):
        with self.concurrency.changed:
            self.concurrency.changed.wait_for(
                lambda: self.active < self.concurrency.limit + self.preparation)
            self.active += 1

    def __exit__(self, *_):
        with self.concurrency.changed:
            self.active -= 1
            self.concurrency.changed.notify_all()


class RemoteBookmarkImages:
    def __init__(self, client, records: tuple[RemoteBookmark, ...], *,
                 max_bytes: int = 32 * 1024 * 1024, display_concurrency=None,
                 verified_pages=None, is_current=None):
        self.client = client
        self._is_current = is_current
        self.cached_thumbnails_only = False
        self.works = {record.work_id: record for record in records}
        self._lock = RLock()
        self._decode_slots = BoundedSemaphore(4)
        display_reader = getattr(client, 'get_display_image_bytes', None)
        if getattr(getattr(client, '_transport', None), 'cdn', None) is not None:
            preparation = CDN_PREPARATION_SLOTS
        else:
            preparation = 0
        self._thumb_fetch_slots = (
            _ThumbnailFetchSlots(display_concurrency or DisplayImageConcurrency(), preparation)
            if callable(display_reader) else BoundedSemaphore(4))
        self._closed = False
        self._cache = OrderedDict()
        self._shared_cache=None
        self._shared_owner=None
        self._bytes, self._limit = 0, max_bytes
        self._pages: dict[str, tuple[str, ...]] = {}
        self._resolved_pages = verified_pages or {}
        self._flights = {}

    def append_author_records(self, records):
        """Extend an author catalog without replacing its existing records."""
        with self._lock:
            author = next(iter(self.works.values())).author_id
            additions = {record.work_id: record for record in records}
            if (self._closed or len(additions) != len(records)
                    or self.works.keys() & additions.keys()
                    or any(record.kind != 'illustration' or record.author_id != author
                           for record in records)):
                raise ValueError('author image snapshot changed')
            self.works.update(additions)

    def listing_thumbnail_identity(self, work_id):
        record = self.works.get(work_id)
        if record is not None and record.thumbnail and not getattr(record, 'unavailable', False):
            return id(self.client), record.visibility, record.thumbnail
        return None

    def configure_cache(self, shared_cache):
        """Bind one application-owned aggregate cache before publication."""
        with self._lock:
            if self._closed: raise RuntimeError("image catalog closed")
            if self._shared_owner is shared_cache: return
            if self._shared_cache is not None: self._shared_cache.close()
            self._cache.clear()
            self._pages.clear()
            if hasattr(self,"_bytes"):self._bytes=0
            if hasattr(self,"_cache_bytes"):self._cache_bytes=0
            self._shared_owner=shared_cache
            self._shared_cache=shared_cache.namespace()

    def configure_prefetch(self,mode,limit):
        with self._lock:
            if self._closed or self._shared_cache is None:raise RuntimeError('learning cache unavailable')
            self._shared_cache.configure_fifo(mode,limit)

    def prefetch_stats(self):
        with self._lock:
            if self._closed or self._shared_cache is None:raise RuntimeError('learning cache unavailable')
            return self._shared_cache.prefetch_stats()

    def _require_current(self):
        if self._is_current is not None and not self._is_current():
            raise ValueError('image snapshot no longer requested')

    def _record(self, work_id, page_no, variant):
        self._require_current()
        record = self.works.get(work_id)
        if (record is None or type(page_no) is not int or
                not 0 <= page_no < record.page_count or variant not in {"thumb", "view", "original"}):
            raise ValueError("image not found")
        if self._closed:
            raise RuntimeError("image catalog closed")
        return record

    def is_animation(self, work_id):
        with self._lock:
            return self._record(work_id,0,'thumb').illustration_type==2

    def supports_original(self, work_id):
        with self._lock:
            record=self.works.get(work_id)
            return (not self._closed and record is not None and
                    record.kind=='illustration' and record.illustration_type in (0,1)
                    and getattr(self.client, 'supports_original', True)
                    and callable(getattr(self.client,'get_artwork_original_pages',None))
                    and callable(getattr(self.client,'get_image_bytes',None)))

    def display_animation(self,work_id):
        from .viewer_gif import DisplayedGif
        with self._lock:
            record=self._record(work_id,0,'view')
            if record.illustration_type!=2:raise ValueError('animation required')
        blob=self.get(work_id,0,'view')
        if blob.media_type!='image/gif':raise ValueError('displayed GIF unavailable')
        return DisplayedGif(record,blob.data,hashlib.sha256(blob.data).hexdigest())

    def needs_metadata(self, work_id: str) -> bool:
        with self._lock:
            record = self._record(work_id, 0, "view")
            return record.kind == "illustration" and record.illustration_type != 2 and not record.page_count_known

    def artwork_for(self, work_id: str):
        with self._lock:
            # Metadata remains readable even when a media type's full viewer
            # is unsupported; one animation must not break all other cards.
            return self._record(work_id, 0, "thumb").as_artwork()

    def _allow_shared_cache(self) -> bool:
        return True

    def _client_scope(self):
        if not self._allow_shared_cache() or self._shared_owner is None:
            return None
        return self._shared_owner.client_scope(self.client)

    def _shared_pages(self, remote_id: str, generation):
        scope = self._client_scope()
        if scope is None:
            return None
        return self._shared_owner.get_meta(('remote-pages', scope, remote_id), generation=generation)

    def _remember_pages(self, record, pages, generation):
        if self._shared_owner is None:
            self._pages[record.work_id] = pages
        else:
            scope = self._client_scope()
            if scope is not None:
                self._shared_owner.put_meta(('remote-pages', scope, record.remote_id), pages,
                                            generation=generation)

    def _verified_view_pages(self, record, generation):
        if record.kind != 'illustration' or record.illustration_type == 2 or not record.page_count_known:
            return None
        pages = self._resolved_pages.get(record.work_id)
        if pages is None or len(pages) != record.page_count:
            pages = (self._pages.get(record.work_id) if self._shared_owner is None
                     else self._shared_pages(record.remote_id, generation))
        return pages if pages is not None and len(pages) == record.page_count else None

    def has_verified_view_page(self, work_id, page_no):
        with self._lock:
            record = self._record(work_id, page_no, 'view')
            generation = self._shared_owner.generation if self._shared_owner is not None else None
            return self._verified_view_pages_for(record, page_no, generation) is not None

    def _verified_view_pages_for(self, record, page_no, generation):
        pages = self._verified_view_pages(record, generation)
        first_view_url = getattr(record, 'first_view_url', None)
        if pages is not None and page_no == 0 and first_view_url and pages[0] != first_view_url:
            # A resident foreground frame can still belong to the detail URL.
            return None
        return pages

    def get_verified_view_page(self, work_id, page_no):
        return self._get_view_blob(work_id, page_no, 'view', verified_only=True)

    def prepare_view_pages(self, work_id):
        """Resolve the remaining URLs after a first-page detail URL was displayed."""
        with self._lock:
            record = self._record(work_id, 0, 'view')
            generation = self._shared_owner.generation if self._shared_owner is not None else None
        return self._load_view_pages(record, generation)

    def _load_view_pages(self, record, generation):
        work_id = record.work_id
        key = (work_id, generation)
        with self._lock:
            self._record(work_id, 0, 'view')
            cached = self._verified_view_pages(record, generation)
            if cached is not None:
                return cached
            pending = self._flights.get(key)
            if pending is None:
                self._flights[key] = future = Future()
        if pending is not None:
            return pending.result()
        try:
            pages = tuple(self.client.get_artwork_pages(record.remote_id))
            if not pages or len(pages) != record.page_count:
                raise RuntimeError('remote page metadata changed; reload bookmarks')
            for url in pages:
                thumbnail_url(url)
            with self._lock:
                self._record(work_id, 0, 'view')
                self._remember_pages(record, pages, generation)
            future.set_result(pages)
            return pages
        except BaseException as error:
            future.set_exception(error)
            raise
        finally:
            with self._lock:
                self._flights.pop(key)

    def _shared_blob_key(self, remote_id: str, page_no: int, variant: str, url: str):
        scope = self._client_scope()
        if scope is None:
            return None
        return ('remote-blob', scope, remote_id, page_no, variant, url)

    def cached_artwork(self, work_id: str, *, generation=_CURRENT_GENERATION):
        with self._lock:
            if generation is _CURRENT_GENERATION:
                generation = self._shared_owner.generation if self._shared_owner is not None else None
            record = self._record(work_id, 0, 'view')
            if record.kind == 'novel' or record.illustration_type == 2 or record.page_count_known:
                return record.as_artwork()
            pages = self._shared_pages(record.remote_id, generation)
            if pages is None or not 1 <= len(pages) <= 1000:
                return None
            known = replace(record, page_count=len(pages), page_count_known=True)
            self.works[work_id] = known
            return known.as_artwork()

    def prepare_artwork(self, work_id: str, *, allow_thumbnail_fallback=False,
                        generation=_CURRENT_GENERATION):
        """Resolve the unknown count, or return None to use the listing image on a 404."""
        with self._lock:
            if generation is _CURRENT_GENERATION:
                generation = self._shared_owner.generation if self._shared_owner is not None else None
            cached = self.cached_artwork(work_id, generation=generation)
            if cached is not None:
                return cached
            record = self._record(work_id, 0, "view")
        try:
            pages = tuple(self.client.get_artwork_pages(record.remote_id))
            if not 1 <= len(pages) <= 1000:
                raise RuntimeError("invalid page count")
            for url in pages:
                thumbnail_url(url)
        except Exception as error:
            _propagate_image_stop(error)
            if allow_thumbnail_fallback and isinstance(error, HTTPStatusRejected) and error.status_code == 404:
                return None
            raise RuntimeError("remote page metadata unavailable") from None
        with self._lock:
            self._record(work_id, 0, "view")
            known = replace(record, page_count=len(pages), page_count_known=True)
            self.works[work_id] = known
            self._remember_pages(record, pages, generation)
            return known.as_artwork()

    def url(self, work_id: str, page_no: int = 0, variant: str = "view") -> str:
        with self._lock:
            self._record(work_id, page_no, variant)
        return f"/media/{work_id}/{page_no}/{variant}.png"

    def get(self, work_id: str, page_no: int = 0, variant: str = "view") -> ImageBlob:
        return self._get_view_blob(work_id, page_no, variant)

    def _get_view_blob(self, work_id, page_no, variant, *, verified_only=False):
        guard = getattr(self.client, 'require_current_view', None)
        if guard is not None:
            guard()
        if verified_only:
            result = self.get_with_variant(work_id, page_no, variant, verified_only=True)
        else:
            result = self.get_with_variant(work_id, page_no, variant)
        if guard is not None:
            guard()
        return result.blob

    def can_prefetch_thumbnail(self, work_id):
        with self._lock:
            record = self.works.get(work_id)
            return (not self._closed and not self.cached_thumbnails_only and record is not None and bool(record.thumbnail)
                    and getattr(getattr(self.client, '_transport', None), 'cdn', None) is not None)

    def get_with_variant(self, work_id: str, page_no: int = 0,
                         variant: str = "view", *, verified_only=False) -> RemoteImageWithVariant:
        """Foreground and learning-prefetch requests share one in-flight read."""
        if self._is_current is not None:
            from .request_policy import request_scope
            # Compose with existing STOP, retry and cancellation checks.
            with request_scope(checkpoint=self._require_current):
                return self._get_with_variant(work_id, page_no, variant, verified_only=verified_only)
        return self._get_with_variant(work_id, page_no, variant, verified_only=verified_only)

    def _get_with_variant(self, work_id, page_no, variant, *, verified_only):
        with self._lock:
            record = self._record(work_id, page_no, variant)
            generation = self._shared_owner.generation if self._shared_owner is not None else None
            pages = self._verified_view_pages_for(record, page_no, generation) if verified_only else None
            if verified_only and pages is None:
                raise ValueError('verified viewer pages unavailable')
            shared_key = (self._shared_blob_key(record.remote_id, page_no, variant, record.thumbnail)
                          if variant == 'thumb' and record.thumbnail else None)
            if shared_key is None:
                flights, lock = self._flights, self._lock
                key = (work_id, page_no, variant, generation)
            else:
                flights, lock = self._shared_owner._thumbnail_flights, self._shared_owner._lock
                key = (shared_key, generation)
        while True:
            with lock:
                future = flights.get(key)
                if future is None:
                    future = flights[key] = Future()
                    break
            try:
                result = future.result()
            except ListThumbnailCancelled:
                # An active view can take over an image cancelled before send.
                request_send_checkpoint()
                continue
            with self._lock:
                self._record(work_id, page_no, variant)
            return result
        try:
            result=self._get_uncached(work_id,page_no,variant,generation, pages)
            with self._lock:
                self._record(work_id,page_no,variant)
                future.set_result(result)
            return result
        except BaseException as exc:
            with lock:
                if flights.get(key) is future:
                    flights.pop(key)
            future.set_exception(exc)
            raise
        finally:
            with lock:
                if flights.get(key) is future:
                    flights.pop(key)

    @staticmethod
    def _cached_variant(cached, requested):
        # The v1 disk cache only persists PNG thumbnails previously scaled to
        # fit 192px. Disk promotion yields a plain ImageBlob in shared memory.
        if isinstance(cached, RemoteImageWithVariant):
            return cached
        if cached is not None and requested == 'thumb':
            return RemoteImageWithVariant(cached, 'thumb_192')
        return None

    def _remember(self, key, blob, actual, generation, *, disk_key=None, shared_key=None):
        entry = RemoteImageWithVariant(blob, actual)
        if self._shared_cache is not None:
            if generation is not None:
                self._shared_cache.put(key, entry, disk_key=disk_key, shared_key=shared_key,
                                       generation=generation)
        else:
            previous = self._cache.pop(key, None)
            if previous is not None:
                self._bytes -= len(previous.data)
            size = len(blob.data)
            if size <= self._limit:
                while self._cache and self._bytes + size > self._limit:
                    self._bytes -= len(self._cache.popitem(last=False)[1].data)
                self._cache[key] = entry
                self._bytes += size
        return entry

    def _get_uncached(self, work_id: str, page_no: int, variant: str, generation,
                      verified_pages=None, *, allow_first_view=True) -> RemoteImageWithVariant:
        key = (work_id, page_no, variant)
        with self._lock:
            record = self._record(work_id, page_no, variant)
            disk_key=("remote-thumbnail-v1:"+work_id+":"+str(page_no)+":"+thumbnail_url(record.thumbnail)) if variant=="thumb" else None
            thumb_shared_key = self._shared_blob_key(record.remote_id, page_no, variant, record.thumbnail) if variant == "thumb" else None
            if self._shared_cache is not None:
                cached = self._cached_variant(
                    self._shared_cache.get(key, disk_key=disk_key, shared_key=thumb_shared_key, generation=generation),
                    variant,
                )
                if cached is not None:
                    return cached
            elif key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
            if variant == 'thumb' and self.cached_thumbnails_only:
                raise ValueError('ranking thumbnail not cached')
        use_listing_thumbnail = False
        # Discovery starts with a thumbnail and an explicitly unknown count.
        # Resolve that metadata before entering the decode semaphore, otherwise
        # a multi-page work would be rejected against the placeholder count=1.
        if variant in ('view','original') and record.kind == 'illustration' and record.illustration_type != 2 and not record.page_count_known:
            from .request_policy import interactive_lane
            with interactive_lane():
                artwork = self.prepare_artwork(work_id, allow_thumbnail_fallback=variant == 'view' and page_no == 0,
                                               generation=generation)
            use_listing_thumbnail = artwork is None
            with self._lock:record=self._record(work_id,page_no,variant)
        if variant == 'original':
            # Fetch one original only when the user requests it. No default
            # prefetch, no written media, and no silent fallback to regular.
            from .image_original import verified_original_blob
            if not self.supports_original(work_id):
                raise RuntimeError('original image unavailable')
            try:
                with self._lock:self._record(work_id,page_no,variant)
                pages=tuple(self.client.get_artwork_original_pages(record.remote_id))
                if len(pages)!=record.page_count:
                    raise ValueError('remote original page set changed')
                for original_url in pages:
                    thumbnail_url(original_url)
                with self._lock:self._record(work_id,page_no,variant)
                raw=read_display_image(self.client, pages[page_no])
                blob=verified_original_blob(raw, max_bytes=IMAGE_LIMIT)
            except Exception as error:
                _propagate_image_stop(error)
                raise RuntimeError('remote original image unavailable') from None
            with self._lock:
                self._record(work_id,page_no,variant)
                return self._remember(key, blob, 'original', generation)
        if variant == 'view' and record.illustration_type == 2:
            from .ugoira_gif import render_ugoira_gif
            with self._lock:self._record(work_id,page_no,variant)
            try:
                manifest=self.client.get_ugoira_manifest(record.remote_id)
                if manifest.work_id!=record.remote_id:raise ValueError('animation identity changed')
                with self._lock:self._record(work_id,page_no,variant)
                archive=self.client.get_ugoira_archive(manifest)
            except HTTPStatusRejected as error:
                _propagate_image_stop(error)
                raise
            with self._decode_slots:
                with self._lock:self._record(work_id,page_no,variant)
                rendered=render_ugoira_gif(archive,manifest)
            blob=ImageBlob(rendered.data,'image/gif','"'+rendered.sha256+'"')
            with self._lock:
                self._record(work_id,page_no,variant)
                return self._remember(key, blob, 'ugoira_gif', generation)
        shared_key = None
        detail_view = False
        try:
            with self._lock:
                self._record(work_id, page_no, variant)
            if use_listing_thumbnail or variant == "thumb" or record.kind == "novel":
                url = record.thumbnail
                actual = 'thumb_192' if variant == 'thumb' else (
                    'listing_thumb_fallback' if use_listing_thumbnail else 'novel_cover')
            else:
                pages = verified_pages
                if pages is None:
                    with self._lock:
                        pages = self._verified_view_pages(record, generation)
                if pages is None:
                    early = self._resolved_pages.get(work_id, ())
                    if page_no < len(early):
                        pages = early
                if pages is None and page_no == 0 and allow_first_view and record.page_count_known:
                    first_view_url = getattr(record, 'first_view_url', None)
                    if first_view_url:
                        # A detail URL serves only the foreground first page.
                        # It supplies no page-list or speculative-view proof.
                        pages = (first_view_url,)
                        detail_view = True
                if pages is None:
                    pages = self._load_view_pages(record, generation)
                url = pages[page_no]
                actual = 'regular_view'
            fetch_slot = self._thumb_fetch_slots if variant == "thumb" else nullcontext()
            with fetch_slot:
                with self._lock:
                    self._record(work_id, page_no, variant)
                    shared_key = self._shared_blob_key(record.remote_id, page_no, variant, url)
                    if self._shared_cache is not None and shared_key is not None:
                        cached = self._cached_variant(
                            self._shared_cache.get(key, disk_key=disk_key, shared_key=shared_key, generation=generation),
                            variant,
                        )
                        if cached is not None:
                            return cached
                    elif key in self._cache:
                        self._cache.move_to_end(key)
                        return self._cache[key]
                self._before_image_fetch()
                request_checkpoint()
                data = read_display_image(self.client, thumbnail_url(url))
            if not isinstance(data, bytes) or len(data) > IMAGE_LIMIT:
                raise RuntimeError("remote image exceeds limit")
            if variant == "thumb":
                with self._decode_slots:
                    with self._lock:
                        self._record(work_id, page_no, variant)
                    with open_bounded_image(data, formats=("PNG", "JPEG", "WEBP", "GIF")) as image:
                        png = thumbnail_png(image)
                blob = ImageBlob(png, "image/png", '"' + hashlib.sha256(png).hexdigest() + '"')
            else:
                from .image_original import verified_view_blob
                with self._decode_slots:
                    with self._lock:
                        self._record(work_id, page_no, variant)
                    blob = verified_view_blob(data, max_bytes=IMAGE_LIMIT)
        except ListThumbnailCancelled:
            raise
        except Exception as error:
            # HTTP exception strings and Pillow messages may contain external data.
            _propagate_image_stop(error)
            if detail_view and isinstance(error, HTTPStatusRejected) and error.status_code == 404:
                return self._get_uncached(work_id, page_no, variant, generation, allow_first_view=False)
            if ((use_listing_thumbnail or variant == 'thumb') and isinstance(error, HTTPStatusRejected)
                    and error.status_code == 404 and not getattr(error, 'gate_cleanup_errors', ())):
                raise RemoteImageNotFound("remote image unavailable") from None
            raise RuntimeError("remote image unavailable") from None
        with self._lock:
            if self._closed:
                raise RuntimeError("image catalog closed")
            return self._remember(key, blob, actual, generation, disk_key=disk_key, shared_key=shared_key)

    def _before_image_fetch(self):
        pass

    def peek(self, work_id: str, page_no: int, variant: str):
        with self._lock:
            self._record(work_id, page_no, variant)
            key = (work_id, page_no, variant)
            if self._shared_cache is not None:
                cached = self._shared_cache.get(key) or self._shared_cache.peek_memory(key)
            else:
                cached = self._cache.get(key)
            return cached.blob if isinstance(cached, RemoteImageWithVariant) else cached

    def adopt_prefetched_view(self, work_id: str) -> bool:
        """Attach a retained page-zero view from another pin of this reader."""
        with self._lock:
            record = self._record(work_id, 0, 'view')
            if self._shared_cache is None or record.kind != 'illustration' or record.illustration_type == 2:
                return False
            generation = self._shared_owner.generation
            pages = self._shared_pages(record.remote_id, generation)
            if not pages or (record.page_count_known and len(pages) != record.page_count):
                return False
            shared_key = self._shared_blob_key(record.remote_id, 0, 'view', pages[0])
            entry = self._shared_cache.get((work_id, 0, 'view'), shared_key=shared_key, generation=generation)
            return isinstance(entry, RemoteImageWithVariant) and entry.variant == 'regular_view'

    def peek_with_variant(self, work_id: str, page_no: int,
                          variant: str) -> RemoteImageWithVariant | None:
        """Read an in-memory result without changing eviction order or fetching."""
        with self._lock:
            self._record(work_id, page_no, variant)
            key = (work_id, page_no, variant)
            namespace = self._shared_cache
            if namespace is None:
                return self._cache.get(key)
            return self._cached_variant(namespace.peek_memory(key), variant)

    def close(self):
        with self._lock:
            self._closed = True
            self._cache.clear()
            if self._shared_cache is not None:self._shared_cache.close()
            self._pages.clear()
            self._bytes = 0


class LegacyNovelPreviewImages(RemoteBookmarkImages):
    """Version-owned legacy metadata URLs, used only for author thumbnails."""

    def _allow_shared_cache(self) -> bool:
        return False

    def __init__(self, client, urls, enabled):
        from types import SimpleNamespace
        self._urls = dict(urls)
        self._enabled = enabled
        records = tuple(SimpleNamespace(work_id=wid, remote_id=wid.removeprefix('novel:'),
                         thumbnail=url, page_count=1, kind='novel', illustration_type=None)
                        for wid, url in self._urls.items())
        super().__init__(client, records)
        self._thumb_fetch_slots = BoundedSemaphore(2)

    def clone(self, client):
        with self._lock:
            if self._closed:
                raise RuntimeError('image catalog closed')
            return LegacyNovelPreviewImages(client, self._urls, self._enabled)

    def get_with_variant(self, work_id, page_no=0, variant='view'):
        if variant != 'thumb' or self.client is None or not self._enabled():
            raise RuntimeError('legacy preview unavailable')
        return super().get_with_variant(work_id, page_no, variant)

    def _before_image_fetch(self):
        if self.client is None or not self._enabled():
            raise RuntimeError('legacy preview unavailable')

    def close(self):
        super().close()
        self._urls.clear()
        self.works.clear()
