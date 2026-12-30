"""Reference-counted image snapshots: one client's reload cannot change another's images."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from threading import RLock
from uuid import uuid4
import re

from .author_shelf import shelf_identity
from .local_media_adapter import MediaMissing, MediaUnavailable
from .media import ImageBlob
from .image_concurrency import DisplayImageConcurrency
from .list_thumbnail_prefetch import ListThumbnailPrefetch

_ID = re.compile(r"(?:novel:)?[A-Za-z0-9_-]{1,128}\Z")


@dataclass
class _Version:
    local: object | None
    remote: object | None
    preview: object | None = None
    refs: int = 0
    pins: int = 0
    thumbnail_mode: str | None = None
    thumbnail_tokens: dict[tuple[str, str], str] = field(default_factory=dict)
    reading_proof: tuple | None = None
    parent: str | None = None  # a private local listing borrows one shared version

    def close(self) -> None:
        if self.local is not None:
            self.local.close()
        if self.remote is not None:
            self.remote.close()
        if self.preview is not None:
            self.preview.close()


class PinnedLibraryImages:
    def __init__(self, registry: LibraryImageRegistry, token: str):
        self.registry, self.token = registry, token
        self.closed = False

    def url(self, work_id: str, page_no: int = 0, variant: str = "view") -> str:
        if self.closed:
            raise RuntimeError("image snapshot closed")
        return self.registry.url_for(self.token, work_id, page_no, variant)

    def bookmark_url(self, work_id: str) -> str:
        if self.closed:
            raise RuntimeError('image snapshot closed')
        return self.registry.bookmark_url_for(self.token, work_id)

    def is_animation(self,work_id):
        return not self.closed and self.registry.is_animation_versioned(self.token,work_id)

    def supports_original(self,work_id):
        return not self.closed and self.registry.supports_original_versioned(self.token,work_id)

    def supports_novel_cover(self,work_id):
        return not self.closed and self.registry.supports_novel_cover_versioned(self.token,work_id)

    def display_animation(self,work_id):
        if self.closed:raise RuntimeError('image snapshot closed')
        return self.registry.display_animation_versioned(self.token,work_id)

    def can_open(self, work_id: str) -> bool:
        return not self.closed and self.registry.can_open(self.token, work_id)

    def configure_prefetch(self,mode,limit):
        if self.closed:raise RuntimeError('image snapshot closed')
        return self.registry.configure_prefetch(self.token,mode,limit)

    def prefetch_stats(self):
        if self.closed:raise RuntimeError('image snapshot closed')
        return self.registry.prefetch_stats(self.token)

    def peek(self,work_id,page_no=0,variant='view'):
        if self.closed:raise RuntimeError('image snapshot closed')
        try:return self.registry.metadata_versioned(self.token,work_id,page_no,variant)
        except RuntimeError:return None

    def get(self,work_id,page_no=0,variant='view'):
        if self.closed:raise RuntimeError('image snapshot closed')
        return self.registry.get_versioned(self.token,work_id,page_no,variant)

    def can_open_external(self,work_id):
        return not self.closed and self.registry.can_open_external(self.token,work_id)

    def external_target(self,work_id,page_no=0):
        if self.closed:raise RuntimeError('image snapshot closed')
        return self.registry.external_target(self.token,work_id,page_no)

    def visible_saved_page(self, work_id, source_page):
        if self.closed:
            raise RuntimeError('image snapshot closed')
        return self.registry.visible_saved_page(self.token, work_id, source_page)

    def shelf_source_page(self, work_id, page_no):
        if self.closed:
            return None
        return self.registry.shelf_saved_image(self.token, work_id, page_no)

    def shelf_view_url(self, work_id, page_no, *, verified_only=False):
        descriptor = self.shelf_source_page(work_id, page_no)
        if descriptor is None:
            return ''
        suffix = '&verified_view=1' if verified_only else ''
        return f'{self.url(work_id, page_no, "view")}&shelf_media={descriptor[1]}{suffix}'

    def shelf_reading_page(self, work_id, page_no, *, load=False, expected=None, match_identity=None):
        if self.closed:
            return None
        return self.registry.shelf_reading_page(self.token, work_id, page_no,
                                                load=load, expected=expected, match_identity=match_identity)

    def shelf_visible_page(self, work_id, source_page):
        if self.closed:
            return None
        return self.registry.shelf_visible_page(self.token, work_id, source_page)

    def shelf_can_open(self, work_id):
        return not self.closed and self.registry.shelf_can_open(self.token, work_id)

    def shelf_is_current(self):
        return not self.closed and self.registry.shelf_is_current(self.token)

    def warm_shelf_page(self, work_id, page_no, current, *, cached_only=False):
        if self.closed:
            return False
        return bool(self.registry.shelf_saved_image(self.token, work_id, page_no, warm=current,
                                                    cached_only=cached_only))

    def source_page_identity(self, work_id, page_no=0):
        if self.closed:
            raise RuntimeError('image snapshot closed')
        return self.registry.source_page_identity_versioned(self.token, work_id, page_no)

    def is_saved_still_thumbnail(self, work_id: str) -> bool:
        """Scheduling hint only; URL and HTTP access checks still run independently."""
        return not self.closed and self.registry.is_saved_still_thumbnail(self.token, work_id)

    def is_remote_view(self, work_id: str) -> bool:
        return not self.closed and self.registry.is_remote_view(work_id, token=self.token)

    def needs_metadata(self, work_id: str) -> bool:
        return not self.closed and self.registry.needs_metadata(self.token, work_id)

    def cached_artwork(self, work_id: str):
        return None if self.closed else self.registry.cached_artwork(self.token, work_id)

    def prefetch_view_url(self, work_id, page_no, *, before_decode):
        if self.closed:
            return None
        return self.registry.prefetch_view_url_for(self.token, work_id, page_no, before_decode=before_decode)

    def prepare_artwork(self, work_id: str):
        if self.closed:
            raise RuntimeError("image snapshot closed")
        return self.registry.prepare_artwork(self.token, work_id)

    def prepare_view_pages(self, work_id: str):
        if self.closed:
            raise RuntimeError('image snapshot closed')
        return self.registry.prepare_artwork(self.token, work_id, method='prepare_view_pages')

    def artwork_for(self, work_id: str):
        return self.registry.artwork_for(self.token, work_id)

    def append_author_records(self, records) -> None:
        self.registry.append_author_records(self, records)

    def reuse_ranking_thumbnails(self, previous=None) -> None:
        self.registry.link_ranking_thumbnails(self, previous)

    def reuse_list_thumbnails(self, previous=None) -> None:
        self.registry.link_list_thumbnails(self, previous)

    def prefetch_thumbnails(self, owner, work_ids, *, bookmark=False):
        self.registry._thumbnail_prefetch.update(owner, self, work_ids, bookmark=bookmark)

    def close(self) -> None:
        self.registry.release_pin(self)


class LibraryImageRegistry:
    """Short locks only; image I/O never holds this registry's lock.

    The catalog query identifies immutable content, not a per-request cache
    buster. Viewer request identity remains exclusively in the URL fragment.
    """
    def __init__(self, demo, *, max_versions: int = 16, shared_cache=None, display_concurrency=None):
        self.demo = demo
        self.shared_cache=shared_cache
        if shared_cache is not None:demo.configure_cache(shared_cache)
        self._lock = RLock()
        self._versions: dict[str, _Version] = {}
        self._thumbnail_owners: dict[str, dict[str, tuple[str, str]]] = {}
        self._missing_recommendation_thumbnails = OrderedDict()
        self._current: str | None = None
        self._closed = False
        self._max_versions = max_versions
        self._thumbnail_prefetch = ListThumbnailPrefetch(self, display_concurrency or DisplayImageConcurrency())
        self.publish(None, None)

    def cancel_thumbnail_prefetch(self, owner):
        self._thumbnail_prefetch.cancel(owner)

    def close_thumbnail_prefetch(self):
        self._thumbnail_prefetch.close()

    def refresh_thumbnail_prefetch_limit(self):
        self._thumbnail_prefetch.refresh_limit()

    def bind_shared_cache(self, shared_cache):
        """Bind existing and future pins once, after service resources initialize."""
        with self._lock:
            if self._closed: raise RuntimeError("image registry closed")
            if self.shared_cache is shared_cache:return
            if self.shared_cache is not None:raise RuntimeError("image cache already bound")
            providers=[self.demo]
            for version in self._versions.values():providers.extend((version.local,version.remote,version.preview))
            unique={id(provider):provider for provider in providers if provider is not None}
            if any(not callable(getattr(provider,"configure_cache",None)) for provider in unique.values()):
                raise ValueError("provider does not support shared image cache")
            for provider in unique.values():provider.configure_cache(shared_cache)
            self.shared_cache=shared_cache

    @property
    def library(self):
        with self._lock:
            return self._versions[self._current].local

    def _prune(self) -> None:
        for key, scope in tuple(self._versions.items()):
            if scope.parent is not None and scope.refs == 0:
                self._versions.pop(key)
                self._versions[scope.parent].refs -= 1
                scope.close()  # its local facade never closes the borrowed provider
        retired = [key for key, value in self._versions.items()
                   if key != self._current and value.refs == 0]
        for key in retired:
            self._versions.pop(key).close()

    def publish(self, local, remote, preview=None) -> str:
        with self._lock:
            if self._closed:
                raise RuntimeError("image registry closed")
            self._prune()
            current_free = self._current is not None and self._versions[self._current].refs == 0
            if len(self._versions) >= self._max_versions and not current_free:
                raise RuntimeError("too many active image snapshots; close an older view")
            if self.shared_cache is not None:
                for provider in (local,remote,preview):
                    if provider is not None:provider.configure_cache(self.shared_cache)
            token = uuid4().hex
            self._versions[token] = _Version(local, remote, preview)
            self._current = token
            self._prune()
            return token

    def clone_legacy_preview(self, reader):
        with self._lock:
            preview = self._version(self._current).preview
            return None if preview is None else preview.clone(reader)

    def projection_base(self, pin):
        with self._lock:
            if self._closed or pin.closed or pin.registry is not self or pin.token != self._current:
                raise MediaUnavailable('saved listing retired')
            return self._version(pin.token).local

    def acquire_local_projection(self, base, local) -> PinnedLibraryImages:
        """A read-only local listing, not a remote catalog or a new shared current."""
        with self._lock:
            if self._closed or base.closed or base.registry is not self or base.token != self._current:
                raise MediaUnavailable("saved listing retired")
            self._prune()
            if len(self._versions) >= self._max_versions:
                raise MediaUnavailable("saved listing capacity exhausted")
            parent = self._versions[base.token]
            if local.complete_catalog is not parent.local:
                raise MediaUnavailable("saved listing source changed")
            token = uuid4().hex
            self._versions[token] = _Version(local, None, refs=1, pins=1, parent=base.token)
            parent.refs += 1
            return PinnedLibraryImages(self, token)

    def acquire_display_overlay(self, base, local) -> PinnedLibraryImages:
        """Add a view-private display facade without publishing a new saved source."""
        from .sparse_display import Catalog
        with self._lock:
            if (self._closed or base.closed or base.registry is not self
                    or type(local) is not Catalog or not self.shelf_is_current(base.token)):
                raise MediaUnavailable("saved listing retired")
            parent = self._version(base.token)
            if (local.complete_catalog is not parent.local
                    or (parent.parent is not None and parent.parent != self._current)):
                raise MediaUnavailable("saved listing source changed")
            self._prune()
            if len(self._versions) >= self._max_versions:
                raise MediaUnavailable("saved listing capacity exhausted")
            token = uuid4().hex
            self._versions[token] = _Version(local, None, refs=1, pins=1, parent=base.token)
            parent.refs += 1
            return PinnedLibraryImages(self, token)

    def display_overlay_base(self, pin):
        with self._lock:
            if (self._closed or pin.closed or pin.registry is not self
                    or not self.shelf_is_current(pin.token)):
                raise MediaUnavailable("saved listing retired")
            return self._version(pin.token).local

    def acquire_catalog(self, remote) -> PinnedLibraryImages:
        """Own a non-current catalog; ranking refresh never replaces library media."""
        with self._lock:
            if self._closed:
                raise RuntimeError("image registry closed")
            self._prune()
            if len(self._versions) >= self._max_versions:
                raise RuntimeError("too many active image snapshots; close an older view")
            if self.shared_cache is not None:remote.configure_cache(self.shared_cache)
            token = uuid4().hex
            self._versions[token] = _Version(None, remote, refs=1, pins=1)
            return PinnedLibraryImages(self, token)

    def append_author_records(self, pin, records) -> None:
        from .remote_media import RemoteBookmarkImages

        with self._lock:
            version = self._version(pin.token)
            remote = version.remote
            if (pin.closed or pin.token == self._current or version.local is not None
                    or version.thumbnail_mode == 'ranking' or type(remote) is not RemoteBookmarkImages
                    or not remote.works):
                raise ValueError('author image snapshot unavailable')
            remote.append_author_records(records)

    def link_ranking_thumbnails(self, pin, previous) -> None:
        from .remote_media import RemoteBookmarkImages

        with self._lock:
            version = self._version(pin.token)
            remote = version.remote
            if (pin.closed or pin.token == self._current or not isinstance(remote, RemoteBookmarkImages)
                    or version.local is not None):
                raise ValueError("ranking thumbnail snapshot unavailable")
            self.link_list_thumbnails(pin, previous, mode='ranking')

    def link_list_thumbnails(self, pin, previous, *, mode='list') -> None:
        """Hand off issued page-zero list URLs before releasing the old pin.

        Each alias is scoped to a work and variant and owned by active pins.
        No old version is retained solely for its thumbnail URLs.
        """
        with self._lock:
            version = self._version(pin.token)
            if pin.closed:
                raise ValueError('list image snapshot unavailable')
            if version.thumbnail_mode is None:
                version.thumbnail_mode = mode
            if (not isinstance(previous, PinnedLibraryImages) or previous.closed
                    or previous.registry is not self or previous.token == pin.token):
                return
            prior = self._version(previous.token)
            for identity, alias in prior.thumbnail_tokens.items():
                if identity in version.thumbnail_tokens:
                    continue
                source = self._list_thumbnail_source(prior, *identity)
                if source is not None and source == self._list_thumbnail_source(version, *identity):
                    version.thumbnail_tokens[identity] = alias
                    self._thumbnail_owners[alias][pin.token] = identity

    def _list_thumbnail_source(self, version, work_id, variant):
        provider = (version.remote if variant == 'bookmark_thumb'
                    else self._provider(version, work_id, variant))
        if provider is None or provider is self.demo:
            return None
        if variant == 'bookmark_thumb':
            covers = getattr(version.local, 'supports_novel_cover', None)
            if not callable(covers) or not covers(work_id):
                return None
        if provider is version.local:
            source_base = getattr(provider, "listing_thumbnail_source_base", None)
            if source_base is not None:
                provider = source_base(work_id)
                if provider is None:
                    return None  # Display-only data must not borrow thumbnail aliases.
            work = provider.works.get(work_id)
            pages = getattr(provider, 'source_pages', {}).get(work_id)
            if work is None or (pages is not None and not pages):
                return None
            # Reads still validate the source from the replacement library catalog.
            selection = getattr(getattr(provider, 'composition', None), 'selections', {}).get(work_id)
            return (type(provider), getattr(provider, 'root', None), work.author_id, work.work_type,
                    pages, getattr(selection, 'source', None))
        identity = getattr(provider, 'listing_thumbnail_identity', None)
        source = identity(work_id) if identity is not None else None
        return (type(provider), source) if source is not None else None

    def _list_thumbnail_token(self, version, token, work_id, variant):
        if version.thumbnail_mode is None or not version.pins:
            return token
        identity = (work_id, variant)
        alias = version.thumbnail_tokens.get(identity)
        if alias is None and self._list_thumbnail_source(version, *identity) is not None:
            alias = uuid4().hex
            version.thumbnail_tokens[identity] = alias
            self._thumbnail_owners[alias] = {token: identity}
        return alias or token

    def release_pin(self, pin: PinnedLibraryImages) -> None:
        with self._lock:
            if pin.closed:
                return
            pin.closed = True
            token = pin.token
            version = self._versions.get(token)
            if version is not None:
                version.pins -= 1
                if not version.pins:
                    for alias in version.thumbnail_tokens.values():
                        owners = self._thumbnail_owners[alias]
                        owners.pop(token)
                        if not owners:
                            self._thumbnail_owners.pop(alias)
                    version.thumbnail_tokens.clear()
            self.release(token)

    def _thumbnail_version(self, token, work_id, page_no, variant):
        owners = self._thumbnail_owners.get(token)
        if owners is None:
            return token
        owner = next(reversed(owners))
        if page_no != 0 or (work_id, variant) != owners[owner]:
            raise ValueError('image not found')
        return owner

    def acquire(self) -> PinnedLibraryImages:
        with self._lock:
            if self._closed:
                raise RuntimeError("image registry closed")
            token = self._current
            self._versions[token].refs += 1
            self._versions[token].pins += 1
            return PinnedLibraryImages(self, token)

    def release(self, token: str) -> None:
        with self._lock:
            version = self._versions.get(token)
            if version is not None:
                version.refs = max(0, version.refs - 1)
            self._prune()

    def _version(self, token: str | None) -> _Version:
        if self._closed:
            raise RuntimeError("image registry closed")
        version = self._versions.get(token or self._current)
        if version is None:
            raise ValueError("image snapshot not found")
        return version

    def _provider(self, version: _Version, work_id: str, variant=None):
        cover = getattr(version.local, 'supports_novel_cover', None)
        if variant in {'thumb', 'cover'} and callable(cover) and cover(work_id):
            if variant == 'cover':
                return version.local
            work = version.local.works[work_id]
            if not work.has_thumbnail_url:
                return version.local
            if version.preview is not None and work_id in version.preview.works:
                return version.preview
            remote_record = getattr(version.remote, 'works', {}).get(work_id)
            if remote_record is not None and getattr(remote_record, 'thumbnail', None):
                return version.remote
            return self.demo
        if version.local is not None and work_id in getattr(version.local, 'source_pages', {}):
            # Empty page maps are managed tombstones, not permission to use
            # another local/remote copy of the same work.
            return version.local
        if version.local is not None and work_id in version.local.works:
            # Local still-image catalogs cannot decode novel text/animation.
            # A supported remote preview may serve those identities instead.
            work = version.local.works[work_id]
            if getattr(work, "work_type", None) not in {"novel", "ugoira"}:
                return version.local
        if version.remote is not None and work_id in version.remote.works:
            return version.remote
        return self.demo

    def is_animation_versioned(self,token,work_id):
        with self._lock:
            provider=self._provider(self._version(token),work_id)
            predicate=getattr(provider,'is_animation',None)
            return bool(predicate and predicate(work_id))

    def supports_novel_cover_versioned(self, token, work_id):
        with self._lock:
            local = self._version(token).local
            method = getattr(local, 'supports_novel_cover', None)
            return bool(callable(method) and method(work_id))

    def supports_original_versioned(self,token,work_id):
        with self._lock:
            provider=self._provider(self._version(token),work_id)
            predicate=getattr(provider,'supports_original',None)
            return bool(callable(predicate) and predicate(work_id))

    def supports_original(self,work_id):
        with self._lock:
            token=self._current
        return self.supports_original_versioned(token,work_id)

    def display_animation_versioned(self,token,work_id):
        with self._lock:
            version=self._version(token)
            provider=self._provider(version,work_id)
            method=getattr(provider,'display_animation',None)
            if method is None:raise ValueError('animation unavailable')
            version.refs+=1
        try:return method(work_id)
        finally:self.release(token)

    def is_animation(self,work_id):
        with self._lock:token=self._current
        return self.is_animation_versioned(token,work_id)

    def display_animation(self,work_id):
        with self._lock:token=self._current
        return self.display_animation_versioned(token,work_id)

    def can_open(self, token: str, work_id: str) -> bool:
        with self._lock:
            key = token or self._current
            version = self._version(key)
            provider = self._provider(version, work_id)
            version.refs += 1
        try:
            can_open_some = getattr(provider, "display_can_open_work", None)
            if can_open_some is not None:
                verdict = can_open_some(work_id)
                if verdict is not None:
                    return verdict
            provider.url(work_id, 0, "view")
            return True
        except (ValueError, RuntimeError):
            return False
        finally:
            self.release(key)

    def configure_prefetch(self,token,mode,limit):
        with self._lock:
            remote=self._version(token).remote
            if remote is None or not hasattr(remote,'configure_prefetch'):raise RuntimeError('learning cache unavailable')
            return remote.configure_prefetch(mode,limit)

    def prefetch_stats(self,token):
        with self._lock:
            remote=self._version(token).remote
            if remote is None or not hasattr(remote,'prefetch_stats'):raise RuntimeError('learning cache unavailable')
            return remote.prefetch_stats()

    def can_open_external(self,token,work_id):
        with self._lock:
            provider=self._provider(self._version(token),work_id)
            allowed = getattr(provider, 'allows_external_target', None)
            return (callable(getattr(provider,'external_target',None)) and work_id in getattr(provider,'works',{})
                    and (not callable(allowed) or allowed(work_id)))

    def external_target(self,token,work_id,page_no=0):
        with self._lock:
            version=self._version(token)
            provider=self._provider(version,work_id)
            method=getattr(provider,'external_target',None)
            if method is None:raise ValueError('saved target unavailable')
            version.refs+=1
        try:return method(work_id,page_no)
        finally:self.release(token)

    def visible_saved_page(self, token, work_id, source_page):
        with self._lock:
            provider = self._provider(self._version(token), work_id)
            pages = getattr(provider, 'source_pages', {}).get(work_id)
            if pages is None:
                return source_page
            return pages.index(source_page) if source_page in pages else None

    def _shelf_catalog(self, version, work_id):
        source = version.local
        work = getattr(source, 'works', {}).get(work_id)
        if (work is None or getattr(work, 'work_type', None) in {'ugoira', 'novel'}
                or self._provider(version, work_id, 'view') is not source):
            raise ValueError('no saved still-image work')
        pages = getattr(source, 'source_pages', {}).get(work_id, range(work.page_count))
        return source, pages

    def shelf_visible_page(self, token, work_id, source_page):
        with self._lock:
            try:
                _, pages = self._shelf_catalog(self._version(token), work_id)
                return pages.index(source_page)
            except (ValueError, RuntimeError):
                return None

    def shelf_can_open(self, token, work_id):
        with self._lock:
            try:
                _, pages = self._shelf_catalog(self._version(token), work_id)
                return bool(pages)
            except (ValueError, RuntimeError):
                return False

    def shelf_is_current(self, token):
        # Identity is atomically replaced when the local registry publishes a
        # snapshot. This path also runs while the image cache owns its lock.
        projection = self._versions.get(token)
        if self._closed:
            return False
        if token == self._current:
            return True
        if projection is None or projection.parent is None:
            return False
        # A still-open private reader survives unrelated publications, but not
        # the retirement of its actual storage owner. No network policy changes.
        from .sparse_display import Catalog
        if type(projection.local) is Catalog:
            parent = self._versions.get(projection.parent)
            return (not projection.local.closed and parent is not None
                    and (projection.parent == self._current or parent.parent == self._current))
        guard = getattr(projection.local, 'source_active', None)
        return guard() if guard is not None else projection.parent == self._current

    @staticmethod
    def _shelf_source_name(source, work_id):
        # Adding separately saved pages must not invalidate existing reading
        # positions for works still supplied by the very same base catalog.
        name_for = getattr(source, "shelf_source_name", None)
        return name_for(work_id) if name_for is not None else type(source).__name__

    def shelf_saved_image(self, token, work_id, page_no, *, warm=None, cached_only=False):
        """Use only this pin's local catalog; speculative reads cannot go online."""
        from .shared_image_cache import shelf_cache_warm
        with self._lock:
            if not self.shelf_is_current(token):
                return None
            version = self._version(token)
            source, pages = self._shelf_catalog(version, work_id)
            if type(page_no) is not int or not 0 <= page_no < len(pages):
                raise ValueError('no saved page')
            version.refs += 1
        try:
            if warm is not None:
                cache = self.shared_cache
                if cache is None or not warm():
                    return False
                background = getattr(source, 'preload_requires_background', None)
                if cached_only and background is not None and background(work_id, page_no):
                    return False  # Full receipt checks must not block foreground requests.
                allowed = getattr(source, 'preload_permitted', None)
                if allowed is not None and not allowed(work_id, page_no):
                    return False
                blob = source.peek(work_id, page_no, 'view', promote=False)
                if blob is not None:
                    return self._cached_source_current(source, work_id, page_no, blob) and warm()
                if cached_only:
                    return False
                stats = cache.stats()
                if stats['bytes'] >= stats['limit']:
                    return False
                with shelf_cache_warm(warm):
                    source.get(work_id, page_no, 'view')
                blob = source.peek(work_id, page_no, 'view', promote=False)
                return (blob is not None and self._cached_source_current(source, work_id, page_no, blob)
                        and warm())
            identity = shelf_identity(
                self._shelf_source_name(source, work_id), source.image_token(work_id, page_no, 'view'))
            return (pages[page_no], identity) if identity is not None else None
        finally:
            self.release(token)

    @staticmethod
    def _cached_source_current(source, work_id, page_no, blob):
        check = getattr(source, 'preload_blob_valid', None)
        if check is not None:
            return check(work_id, page_no, blob)
        # Legacy local view blobs bind the bytes to a checked file/ZIP handle.
        if blob.source_token is None:
            return False
        return source.image_token(work_id, page_no, 'view') == blob.source_token

    def shelf_reading_page(self, token, work_id, page_no, *, load=False, expected=None, match_identity=None):
        """Identify verified page content independently of its storage location."""
        with self._lock:
            if not self.shelf_is_current(token):
                return None
            version = self._version(token)
            source, pages = self._shelf_catalog(version, work_id)
            if type(page_no) is not int or not 0 <= page_no < len(pages):
                return None
            source_page = pages[page_no]
            version.refs += 1
        try:
            blob = source.peek(work_id, page_no, 'view', promote=False)
            etag = blob.etag if blob is not None else None
            if expected is not None:
                # The media receipt and cached blob describe the bytes actually
                # displayed. Recording them requires no new filesystem access.
                if (blob is None or blob.source_token is None
                        or expected != (source_page, shelf_identity(self._shelf_source_name(source, work_id),
                                                                    blob.source_token))):
                    return None
            elif load:
                raw = source.image_token(work_id, page_no, 'view')
                if raw is None:
                    return None
                if blob is None or blob.source_token not in (None, raw):
                    read_digest = getattr(source, 'reading_content_etag', None)
                    etag = read_digest(work_id, page_no) if read_digest is not None else None
                    blob = None
                    if etag is None:
                        blob = source.get_fresh(work_id, page_no, 'view')
                        etag = blob.etag
                if ((blob is not None and blob.source_token not in (None, raw))
                        or source.image_token(work_id, page_no, 'view') != raw):
                    return None
            else:
                return None
            if (not self.shelf_is_current(token)
                    or not re.fullmatch(r'"[a-f0-9]{64}"', etag)):
                return None
            # Local verified view blobs carry a SHA-256 ETag of the bytes.
            # Work and original page bind identical pixels to their attribution.
            identity = shelf_identity('saved-view-v1', (work_id, source_page, etag))
            portable = 'content-v1:' + identity
            if load and expected is None and match_identity == portable:
                with self._lock:
                    if self.shelf_is_current(token):
                        # One small receipt per version, never another pixel cache.
                        version.reading_proof = (work_id, page_no, raw, etag)
            return source_page, portable
        finally:
            self.release(token)

    def get_shelf_versioned(self, token, work_id, page_no, variant, identity, *, cached_only=False):
        if (not re.fullmatch(r'[a-f0-9]{64}', identity) or variant not in ('view', 'original')):
            raise ValueError('invalid saved media request')
        with self._lock:
            if not self.shelf_is_current(token):
                raise ValueError('saved media snapshot changed')
            version = self._version(token)
            source, pages = self._shelf_catalog(version, work_id)
            if not 0 <= page_no < len(pages):
                raise ValueError('no saved page')
            version.refs += 1
        try:
            def checked_token():
                raw = source.image_token(work_id, page_no, variant)
                if (shelf_identity(self._shelf_source_name(source, work_id), raw) != identity
                        or not self.shelf_is_current(token)):
                    raise ValueError('saved media source changed')
                return raw

            raw = checked_token()
            if cached_only:
                blob = source.peek(work_id, page_no, variant, promote=False)
                if (blob is None or blob.source_token not in (None, raw)
                        or not self._cached_source_current(source, work_id, page_no, blob)):
                    raise ValueError('no matching prefetched saved page')
            else:
                proof = version.reading_proof
                verified = getattr(source, 'get_verified_view', None)
                if (variant == 'view' and proof is not None
                        and proof[:3] == (work_id, page_no, raw) and verified is not None):
                    blob = verified(work_id, page_no, proof[3])
                else:
                    blob = source.get(work_id, page_no, variant)
                if blob.source_token not in (None, raw):
                    blob = source.get_fresh(work_id, page_no, variant)
                    if blob.source_token != raw:
                        raise ValueError('saved media source changed')
            checked_token()
            return blob
        finally:
            self.release(token)

    def source_page_identity_versioned(self, token, work_id, page_no=0):
        with self._lock:
            key = token or self._current
            version = self._version(key)
            provider = self._provider(version, work_id)
            method = getattr(provider, 'source_page_identity', None)
            if method is None:
                return None
            version.refs += 1
        try:
            return method(work_id, page_no)
        finally:
            self.release(key)

    def source_page_identity(self, work_id, page_no=0):
        with self._lock:
            token = self._current
        return self.source_page_identity_versioned(token, work_id, page_no)

    def url_for(self, token: str, work_id: str, page_no: int, variant: str) -> str:
        if (not isinstance(work_id, str) or not _ID.fullmatch(work_id) or
                type(page_no) is not int or not 0 <= page_no < 10000 or
                variant not in {"thumb", "cover", "view", "original"}):
            raise ValueError("invalid image identity")
        with self._lock:
            key = token or self._current
            version = self._version(key)
            provider = self._provider(version, work_id, variant)
            url_token = (self._list_thumbnail_token(version, key, work_id, variant)
                         if variant == 'thumb' and page_no == 0 else token)
            version.refs += 1
        try:
            if provider is self.demo:
                try:
                    return self.demo.url(work_id, page_no, variant)
                except ValueError:
                    # Missing offline media is rendered as an HTTP error/placeholder,
                    # never an exception during construction of the entire grid.
                    return f"/media/{work_id}/{page_no}/{variant}.png?catalog={token}"
            try:
                return provider.url(work_id, page_no, variant) + f"?catalog={url_token}"
            except MediaUnavailable:
                if variant in {'thumb', 'cover'}:
                    return ''  # Keep the card in the grid with its existing placeholder.
                raise
        finally:
            self.release(key)

    @staticmethod
    def _recommendation_thumbnail_key(provider, token, work_id):
        identity = getattr(provider, 'recommendation_thumbnail_identity', None)
        return identity(work_id) if identity is not None else (token, work_id)

    def _remember_missing_recommendation_thumbnail(self, key):
        with self._lock:
            missing = self._missing_recommendation_thumbnails
            if self._closed or key in missing:
                return False
            missing[key] = None
            if len(missing) > 1024:
                missing.popitem(last=False)
            return True

    def recommendation_thumbnail_url(self, token, work_id):
        with self._lock:
            provider = self._provider(self._version(token), work_id, 'thumb')
            if provider is self.demo:
                try:
                    return self.demo.url(work_id, 0, 'thumb')
                except ValueError:
                    return None
            key = self._recommendation_thumbnail_key(provider, token, work_id)
            if key in self._missing_recommendation_thumbnails:
                return None
        url = self.url_for(token, work_id, 0, 'thumb')
        return url + '&recommend_thumb=1' if url else None

    def get_recommendation_thumbnail(self, token, work_id):
        return self.get_versioned(token, work_id, 0, 'thumb', recommendation_thumbnail=True)

    def prefetch_view_url_for(self, token, work_id, page_no, *, before_decode):
        with self._lock:
            key = token or self._current
            version = self._version(key)
            provider = self._provider(version, work_id, 'view')
            verified = getattr(provider, 'has_verified_view_page', None)
            if verified is None and before_decode:
                return None
            version.refs += 1
        try:
            if verified is None:
                return self.url_for(key, work_id, page_no, 'view')
            if verified(work_id, page_no):
                return self.url_for(key, work_id, page_no, 'view') + '&verified_view=1'
            return None
        finally:
            self.release(key)

    def bookmark_url_for(self, token: str, work_id: str) -> str:
        remote = None
        with self._lock:
            key = token or self._current
            version = self._version(key)
            covers = getattr(version.local, 'supports_novel_cover', None)
            if (callable(covers) and covers(work_id) and version.remote is not None
                    and work_id in getattr(version.remote, 'works', {})):
                remote = version.remote
                url_token = self._list_thumbnail_token(version, key, work_id, 'bookmark_thumb')
                version.refs += 1
        if remote is not None:
            try:
                remote.url(work_id, 0, 'thumb')
                return f'/media/{work_id}/0/bookmark_thumb.png?catalog={url_token}'
            finally:
                self.release(key)
        return self.url_for(token, work_id, 0, 'thumb')

    def is_saved_still_thumbnail(self, token: str, work_id: str) -> bool:
        with self._lock:
            version = self._version(token)
            work = getattr(version.local, 'works', {}).get(work_id)
            return (not getattr(work, 'display_only_pages', ())
                    and getattr(work, 'work_type', None) in {'illustration', 'illust', 'manga'}
                    and self._provider(version, work_id, 'thumb') is version.local)

    def is_remote_view(self, work_id: str, *, token=None) -> bool:
        with self._lock:
            version = self._version(token)
            return version.remote is not None and self._provider(version, work_id) is version.remote

    def needs_metadata(self, token: str, work_id: str) -> bool:
        with self._lock:
            provider = self._provider(self._version(token), work_id)
            predicate = getattr(provider, "needs_metadata", None)
            return bool(predicate and predicate(work_id))

    def artwork_for(self, token: str, work_id: str):
        with self._lock:
            provider = self._provider(self._version(token), work_id)
            retrieve = getattr(provider, "artwork_for", None)
            return retrieve(work_id) if retrieve is not None else None

    def cached_artwork(self, token: str, work_id: str):
        with self._lock:
            provider = self._provider(self._version(token), work_id)
            retrieve = getattr(provider, 'cached_artwork', None)
            return retrieve(work_id) if retrieve is not None else None

    def prepare_artwork(self, token: str, work_id: str, *, method='prepare_artwork'):
        with self._lock:
            version = self._version(token)
            provider = self._provider(version, work_id)
            prepare = getattr(provider, method, None)
            if prepare is None:
                raise ValueError("metadata provider unavailable")
            version.refs += 1
        try:
            return prepare(work_id)
        finally:
            self.release(token)

    def url(self, work_id: str, page_no: int = 0, variant: str = "view") -> str:
        with self._lock:
            token = self._current
        return self.url_for(token, work_id, page_no, variant)

    def local_url(self, work_id, *, variant='thumb'):
        """Locate an image in the current local or synthetic catalog only."""
        with self._lock:
            token = self._current
            version = self._version(token)
            provider = self._provider(version, work_id, variant)
            if provider not in (version.local, self.demo):
                return None
            version.refs += 1
        try:
            if provider is self.demo:
                return self.demo.url(work_id, 0, variant)
            return self.url_for(token, work_id, 0, variant)
        except (KeyError, ValueError, RuntimeError):
            return None
        finally:
            self.release(token)

    def local_bytes(self, work_id):
        """Read only the current local catalog, never a remote or demo fallback."""
        return self._local_image(work_id, 'get_fresh', lambda blob: blob.data)

    def local_image_token(self, work_id):
        return self._local_image(work_id, 'image_token', lambda token: token)

    def _local_image(self, work_id, method, project):
        with self._lock:
            token = self._current
            version = self._version(token)
            local = version.local
            if local is None or self._provider(version, work_id, 'view') is not local:
                return None
            version.refs += 1
        try:
            lookup = getattr(local, method, None)
            return project(lookup(work_id, 0, 'view')) if callable(lookup) else None
        except (ValueError, OSError, RuntimeError, KeyError):
            return None
        finally:
            self.release(token)

    def get(self, work_id: str, page_no: int = 0, variant: str = "view") -> ImageBlob:
        # Internal service callers already own this app. HTTP callers must
        # present a version token for any non-demo media.
        with self._lock:
            token = self._current
        return self.get_versioned(token, work_id, page_no, variant)

    def get_versioned(self, token: str | None, work_id: str, page_no: int, variant: str,
                      *, verified_view=False, thumbnail_prefetch=False,
                      recommendation_thumbnail=False) -> ImageBlob | None:
        if verified_view and (token is None or variant != 'view'):
            raise ValueError('verified view snapshot required')
        if token is None:
            return self.demo.get(work_id, page_no, variant)
        if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{32}", token):
            raise ValueError("invalid image snapshot")
        if not thumbnail_prefetch and variant in ('thumb', 'bookmark_thumb'):
            notify = getattr(self, '_on_foreground_activity', None)
            if callable(notify):
                notify(0.35)
        recommendation_key = None
        with self._lock:
            key = self._thumbnail_version(token, work_id, page_no, variant)
            version = self._version(key)
            if variant == 'bookmark_thumb':
                covers = getattr(version.local, 'supports_novel_cover', None)
                provider = version.remote
                if not (callable(covers) and covers(work_id) and provider is not None
                        and work_id in getattr(provider, 'works', {}) and page_no == 0):
                    if not thumbnail_prefetch:
                        raise ValueError('image not found')
                    provider = self._provider(version, work_id, 'thumb')
                actual_variant = 'thumb'
            else:
                provider = self._provider(version, work_id, variant)
                actual_variant = variant
            if recommendation_thumbnail:
                # Resolve and pin the live owner before checking confirmed source
                # misses. A retired alias fails above and cannot mark a source missing.
                recommendation_key = self._recommendation_thumbnail_key(provider, key, work_id)
                if recommendation_key in self._missing_recommendation_thumbnails:
                    return None
            if thumbnail_prefetch:
                eligible = getattr(provider, 'can_prefetch_thumbnail', None)
                if not callable(eligible) or not eligible(work_id):
                    raise ValueError('no remote listing thumbnail')
                identity = getattr(provider, 'recommendation_thumbnail_identity', None)
                if identity is not None:
                    recommendation_key = identity(work_id)
                    if recommendation_key in self._missing_recommendation_thumbnails:
                        raise ValueError('recommendation thumbnail not found')
            version.refs += 1  # Own the resource while a response is decoded.
        try:
            if verified_view:
                if provider is version.local:
                    if self.shelf_is_current(key):
                        blob = provider.peek(work_id, page_no, 'view', promote=False)
                        if (blob is not None and self._cached_source_current(provider, work_id, page_no, blob)
                                and self.shelf_is_current(key)):
                            return blob
                    raise ValueError('no prefetched saved page')
                read = getattr(provider, 'get_verified_view_page', None)
                if read is None:
                    raise ValueError('verified viewer pages unavailable')
                return read(work_id, page_no)
            guard = getattr(version.local, 'check_novel_preview', None)
            covers = getattr(version.local, 'supports_novel_cover', None)
            guarded = (actual_variant == 'thumb' and provider in (version.remote, version.preview)
                    and callable(guard) and callable(covers) and covers(work_id))
            try:
                if guarded:
                    guard(work_id, page_no)
                result = provider.get(work_id, page_no, actual_variant)
                if guarded:
                    guard(work_id, page_no)
            except (MediaMissing, RuntimeError) as error:
                from .remote_media import RemoteImageNotFound

                if recommendation_key is not None and isinstance(error, (MediaMissing, RemoteImageNotFound)):
                    first = self._remember_missing_recommendation_thumbnail(recommendation_key)
                    if recommendation_thumbnail:
                        if first:
                            raise MediaMissing('recommendation thumbnail not found') from None
                        return None
                raise
            return result
        finally:
            self.release(key)

    def metadata_versioned(self, token: str | None, work_id: str, page_no: int, variant: str):
        """HEAD must not start an authenticated metadata or image request."""
        if token is None:
            return self.demo.get(work_id, page_no, variant)
        if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{32}", token):
            raise ValueError("invalid image snapshot")
        with self._lock:
            token = self._thumbnail_version(token, work_id, page_no, variant)
            version = self._version(token)
            if variant == 'bookmark_thumb':
                covers = getattr(version.local, 'supports_novel_cover', None)
                provider = version.remote
                if not (callable(covers) and covers(work_id) and provider is not None
                        and work_id in getattr(provider, 'works', {}) and page_no == 0):
                    raise ValueError('image not found')
                actual_variant = 'thumb'
            else:
                provider = self._provider(version, work_id, variant)
                actual_variant = variant
            version.refs += 1
        try:
            guard = getattr(version.local, 'check_novel_preview', None)
            covers = getattr(version.local, 'supports_novel_cover', None)
            guarded = (actual_variant == 'thumb' and provider in (version.remote, version.preview)
                       and callable(guard) and callable(covers) and covers(work_id))
            if guarded:
                guard(work_id, page_no)
            if provider is self.demo:
                return self.demo.get(work_id, page_no, actual_variant)
            peek = getattr(provider, "peek", None)
            if peek is None:
                raise RuntimeError("image metadata not cached")
            cached = peek(work_id, page_no, actual_variant)
            if cached is None:
                raise RuntimeError("image metadata not cached")
            if guarded:
                guard(work_id, page_no)
            return cached
        finally:
            self.release(token)

    def cache_control(self, work_id: str) -> str:
        # Browser caching stays disabled. Only the explicit application-owned thumbnail
        # cache may persist sanitized images; it never stores credentials or URLs.
        return "no-store"

    @property
    def closed(self) -> bool:
        # Shutdown only sets this flag. GIF delivery reads it on the UI loop
        # and must not wait for provider cleanup under the catalog lock.
        return self._closed

    def close(self) -> None:
        # Image workers release their catalog references under _lock.
        self.close_thumbnail_prefetch()
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for version in self._versions.values():
                version.close()
            self._versions.clear()
            self._thumbnail_owners.clear()
            self._missing_recommendation_thumbnails.clear()
            self.demo.close()
