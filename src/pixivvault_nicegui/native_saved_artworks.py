"""Verified, read-only views of native save locations from the profile.

Never construct a managed writer at an old location: initialization there
could recover a journal or create a lock, through no deliberate user choice.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from threading import RLock
from types import MappingProxyType

from .author_storage import AuthorStorage, LEDGER
from .fs_paths import native_io_path
from .managed_downloads import (
    IDENTITY, MARKER, ManagedDownloadError, ManagedPixivDownloads,
    ManagedReceiptSnapshot, _json_unique, _read_bounded, _safe_path,
)
from .managed_generations import ManagedGenerations
from .saved_media_guard import MediaVerificationState
from .native_profile import (
    ROOT_NAMES, STORAGE_FOLDER, STORAGE_IDENTITY, STORAGE_MARKER,
    _absolute, _assert_chain, _owned_marker,
)


def assert_native_saved_parent(parent, profile_scope):
    """Profile-qualified old storage; verify only. Never take a writer lock."""
    from .managed_network_stop_gate import ManagedNetworkGateStorageError, ManagedNetworkGateBusy
    from .managed_network_stop_storage_binding import OWNER_MARKER, _expected, _verify

    parent = _absolute(parent, kind='directory')
    if parent is None:
        raise ManagedDownloadError('historical location is unavailable')
    base = parent / STORAGE_FOLDER
    _owned_marker(base, STORAGE_MARKER, STORAGE_IDENTITY)
    _assert_chain(base / OWNER_MARKER, kind='file')
    try:
        present = _verify(base, _expected(profile_scope))
        if not present and getattr(profile_scope, 'shared_owner', None) is not None:
            from .managed_stop_migration_binding import verified_storage
            present = verified_storage(profile_scope, base)
        if not present:
            raise ManagedDownloadError('historical location has no profile binding')
    except (ManagedNetworkGateStorageError, ManagedNetworkGateBusy):
        raise ManagedDownloadError('historical location profile binding rejected') from None
    return parent


class _RetainedArtworks:
    # Expose only the existing reader methods; never publish jobs, receipts,
    # author destinations, or generation state through a historical route.
    author_binding = ManagedPixivDownloads.author_binding
    assert_page_visible = ManagedPixivDownloads.assert_page_visible
    partial_listing_visibility = ManagedPixivDownloads.partial_listing_visibility
    catalog_snapshot_tolerant = ManagedPixivDownloads.catalog_snapshot_tolerant
    catalog_snapshot_for_display = ManagedPixivDownloads.catalog_snapshot_for_display
    catalog_snapshot_priority = ManagedPixivDownloads.catalog_snapshot_priority
    _catalog_snapshot_tolerant = ManagedPixivDownloads._catalog_snapshot_tolerant
    _verify_cache_paths = ManagedPixivDownloads._verify_cache_paths
    _ensure_disk_verify_cache = ManagedPixivDownloads._ensure_disk_verify_cache
    _record_disk_verify_entry = ManagedPixivDownloads._record_disk_verify_entry
    flush_verify_cache = ManagedPixivDownloads.flush_verify_cache
    _bound_signature = ManagedPixivDownloads._bound_signature
    verify_works_batch = ManagedPixivDownloads.verify_works_batch
    _assert_not_stand_in = ManagedPixivDownloads._assert_not_stand_in
    _verify_receipt = ManagedPixivDownloads._verify_receipt
    _invalidate_disk_verify_entry = ManagedPixivDownloads._invalidate_disk_verify_entry

    def _receipt(self, relative, **options):
        options.update(recover=False, persist_cache=False)
        return ManagedPixivDownloads._receipt(self, relative, **options)
    _receipt_signature = staticmethod(ManagedPixivDownloads._receipt_signature)
    _page_is_purged = ManagedPixivDownloads._page_is_purged
    _read_saved_page_proof = ManagedPixivDownloads._read_saved_page_proof
    _reject_changed_page = ManagedPixivDownloads._reject_changed_page
    _receipt_for_internal_proof = ManagedPixivDownloads._receipt_for_internal_proof
    read_saved_page = ManagedPixivDownloads.read_saved_page
    thumbnail_disk_key = ManagedPixivDownloads.thumbnail_disk_key
    saved_page_token = ManagedPixivDownloads.saved_page_token
    has_decoded_receipt = ManagedPixivDownloads.has_decoded_receipt
    verified_saved_receipt = ManagedPixivDownloads.verified_saved_receipt

    closed = False
    legacy_quarantine = None
    author_storage = None
    _verify_cache_writable = False

    def __init__(self, parent: Path, profile_scope):
        self.parent = _absolute(parent, kind='directory')
        self._profile_scope = profile_scope
        base = self.parent / STORAGE_FOLDER
        root = base / ROOT_NAMES['pixiv_download_root']
        self.root = root
        self.outputs = root / 'outputs'
        self.generation_outputs = root / 'generations'
        self.assert_owned()
        self._generations = ManagedGenerations.open_read_only(root)
        if native_io_path(base / LEDGER).is_dir():
            self.author_storage = AuthorStorage(None, self, read_only=True)
            self._generations.author_storage = self.author_storage

    def assert_owned(self):
        assert_native_saved_parent(self.parent, self._profile_scope)
        marker = self.root / MARKER
        _safe_path(marker, file=True)
        if json.loads(_read_bounded(marker, 4096), object_pairs_hook=_json_unique) != IDENTITY:
            raise ManagedDownloadError('historical artwork marker rejected')


class _PinnedArtworkRoutes:
    """Receipt references stay writer-native; ownership is a pinned side table."""
    def __init__(self, by_work, by_receipt, archive_capacities):
        self._by_work = MappingProxyType(by_work)
        self._by_receipt = MappingProxyType(by_receipt)
        self._archive_capacities = MappingProxyType(archive_capacities)

    def receipt_archive_capacity(self, relative, receipt, digest):
        key = relative, digest
        if key in self._archive_capacities:
            return self._archive_capacities[key]
        from .managed_download_catalog import author_archive_capacity
        return author_archive_capacity(self.receipt_owner(relative, digest), receipt, digest)

    @staticmethod
    def _check(owner):
        check = getattr(owner, 'assert_owned', None)
        if check is not None:
            check()
        return owner

    def receipt_owner(self, relative, digest):
        if (relative, digest) not in self._by_receipt:
            raise ManagedDownloadError('retained save receipt is not pinned')
        return self._check(self._by_receipt[relative, digest])

    def assert_page_visible(self, work_id, page_no):
        self._check(self._by_work[work_id]).assert_page_visible(work_id, page_no)

    def read_saved_page(self, relative, page_no, digest):
        return self.receipt_owner(relative, digest).read_saved_page(relative, page_no, digest)

    def thumbnail_disk_key(self, relative, page_no, digest, *, post_check=True):
        return self.receipt_owner(relative, digest).thumbnail_disk_key(
            relative, page_no, digest, post_check=post_check
        )

    def saved_page_token(self, relative, page_no, digest):
        return self.receipt_owner(relative, digest).saved_page_token(relative, page_no, digest)

    def _page_is_purged(self, relative, page_no, entry):
        # Relative receipts have distinct generation identifiers, including
        # archive-only metadata receipts. Avoid guessing if there is a clash.
        readers = [owner for (candidate, _), owner in self._by_receipt.items()
                   if candidate == relative]
        if len(readers) != 1:
            return False
        return self._check(readers[0])._page_is_purged(relative, page_no, entry)

    def has_decoded_receipt(self, relative, digest):
        return self.receipt_owner(relative, digest).has_decoded_receipt(relative, digest)

    def can_open_retained(self, target, work_id):
        owner = self._by_work.get(work_id)
        if not isinstance(owner, _RetainedArtworks):
            return False
        owner.assert_owned()
        path = native_io_path(target)
        _safe_path(path, file=True)
        if not path.is_file():
            return False
        if owner.author_storage is not None and owner.author_storage.can_open(path):
            return True
        try:
            relative = path.relative_to(native_io_path(owner.root))
        except ValueError:
            return False
        if len(relative.parts) != 3 or relative.parts[0] not in ('outputs', 'generations'):
            return False
        receipt_location = relative.parent.as_posix() + '/receipt.json'
        for (expected, digest), source in self._by_receipt.items():
            if expected == receipt_location and source is owner:
                receipt, live_digest = owner._receipt(expected, verify_pages=False, recover=False)
                return (receipt['work_id'] == work_id and live_digest == digest
                        and any(entry['name'] == path.name for entry in receipt['files']))
        return False


class NativeSavedArtworks:
    def __init__(self, active_parent=None, previous_parents=(), *, profile_scope=None):
        self.active_parent = active_parent
        self.profile_scope = profile_scope
        self.previous_parents = tuple(p for p in previous_parents if p != active_parent)
        self._readers = {}
        self._past_snapshots = {}
        self._historical_candidates = None
        self._lock = RLock()
        self.unavailable_count = 0
        self._startup_sources = None
        self._startup_work = {}
        self._startup_unavailable = set()
        self._draining_parent = None
        self.startup_unreadable = ()

    def readonly_parents(self, *, has_writer):
        head = (self.active_parent,) if not has_writer and self.active_parent is not None else ()
        return (*head, *(parent for parent in self.previous_parents
                         if parent != self._draining_parent and parent not in self._startup_unavailable))

    def viewer_page_readers(self, *, has_writer):
        """Reuse only read-only owners already admitted for this publication."""
        with self._lock:
            admitted = {p for p, snapshot in self._past_snapshots.items() if snapshot is not None}
            admitted.update(getattr(reader, 'parent', None) for reader, _ in self._startup_sources or ())
            return tuple(self._readers[p] for p in self.readonly_parents(has_writer=has_writer)
                         if p in admitted and p in self._readers)

    def set_draining_parent(self, parent):
        with self._lock:
            self._draining_parent = parent

    def has_saved_media(self, kind):
        # UI routing only; every item is separately owner/receipt verified.
        binding = {'illustration': ('pixiv_download_root', MARKER),
                   'novel': ('novel_download_root', '.pixivvault-novel-jobs.json'),
                   'ugoira': ('ugoira_root', 'jobs.sqlite3')}
        root_name, marker_name = binding[kind]
        for parent in self.readonly_parents(has_writer=False):
            try:
                root = assert_native_saved_parent(parent, self.profile_scope) / STORAGE_FOLDER / ROOT_NAMES[root_name]
                marker = native_io_path(root / marker_name)
                _safe_path(marker, file=True)
                if marker.is_file():
                    return True
            except (OSError, ValueError):
                continue
        return False

    def _snapshot(self, parent, *, verify_pages=True):
        reader = self._readers.get(parent)
        # Each refresh validates live marker ownership even when using a
        # reader's sound in-memory cache.
        if reader is None:
            reader = self._readers[parent] = _RetainedArtworks(parent, self.profile_scope)
        reader.assert_owned()
        return reader, (reader.catalog_snapshot_for_display() if verify_pages else
                        reader.catalog_snapshot_tolerant(verify_pages=False))

    def build_startup(self, active_writer, *, priority_work_ids=None, priority_limit: int = 24):
        """Verify a bounded active-first set across read-only and writable roots."""
        from .managed_download_catalog import build_managed_library

        if active_writer is not None and not self.previous_parents:
            snap, priority_ids, deferred_ids = active_writer.catalog_snapshot_priority(
                priority_work_ids=priority_work_ids, priority_limit=priority_limit)
            self.startup_unreadable = snap.unreadable
            lib, catalog, local = build_managed_library(active_writer, snapshot=snap)
            return lib, catalog, local, priority_ids, deferred_ids

        with self._lock:
            sources = []
            priority_ids, pending = [], {}
            unavailable = 0

            def scan(owner):
                snapshot, first, deferred = owner.catalog_snapshot_priority(
                    priority_work_ids=priority_work_ids,
                    priority_limit=max(0, priority_limit - len(priority_ids)),
                    discover_archives=False)
                sources.append((owner, snapshot))
                priority_ids.extend(first)
                for wid in deferred:
                    pending.setdefault(wid, []).append(owner)

            if active_writer is not None:
                scan(active_writer)
            history = self.readonly_parents(has_writer=active_writer is not None)
            for parent in history:
                try:
                    base = assert_native_saved_parent(parent, self.profile_scope) / STORAGE_FOLDER
                    try:
                        native_io_path(base / ROOT_NAMES['pixiv_download_root']).lstat()
                    except FileNotFoundError:
                        continue  # A root containing only novels or ugoira is legitimate.
                    owner = _RetainedArtworks(parent, self.profile_scope)
                    owner._media_verification = MediaVerificationState(initializing=True)
                    scan(owner)
                    owner._media_verification.finish_initialization()
                    self._readers[parent] = owner
                except (OSError, ValueError, sqlite3.Error):
                    if parent not in self.previous_parents:
                        raise
                    unavailable += 1
            self.unavailable_count = unavailable
            self.startup_unreadable = tuple(item for _, snapshot in sources for item in snapshot.unreadable)
            if active_writer is not None and not unavailable:
                # Filename-only current-root entries need not wait for media
                # checks. Preserve every managed ID (including deferred or
                # damaged history) rather than let a loose file shadow it.
                reserved = set(pending)
                for _, snapshot in sources:
                    reserved.update(snapshot.source_pages)
                    reserved.update(item.work_id for item in snapshot.unreadable)
                owner, snapshot = sources[0]
                sources[0] = owner, owner.add_startup_external_listings(
                    snapshot, reserved_work_ids=reserved)
            self._startup_sources = tuple(sources)
            self._startup_work = pending
            self._historical_candidates = {}
            for owner, snapshot in sources:
                if isinstance(owner, _RetainedArtworks):
                    for wid in snapshot.source_pages:
                        self._historical_candidates.setdefault(wid, []).append(owner.parent)
            lib, catalog, local = self._merge(sources, {})
            return lib, catalog, local, tuple(dict.fromkeys(priority_ids)), tuple(pending)

    @property
    def has_startup_snapshot(self):
        return self._startup_sources is not None

    def verify_startup_chunk(self, work_ids, *, stop_check=None, flush=False):
        with self._lock:
            batches = {}
            for wid in work_ids:
                for owner in self._startup_work.get(wid, ()):
                    batches.setdefault(owner, []).append(wid)

        unreadable = []
        for owner, ids in batches.items():
            historical = isinstance(owner, _RetainedArtworks) and owner.parent in self.previous_parents
            try:
                if isinstance(owner, _RetainedArtworks):
                    owner.assert_owned()
                checked, failed, interrupted = owner.verify_works_batch(ids, stop_check=stop_check, flush=flush)
            except (OSError, ValueError, sqlite3.Error):
                if not historical:
                    raise
                self._drop_startup_reader(owner)
                continue
            if interrupted or checked != len(ids):
                if historical and (stop_check is None or not stop_check()):
                    self._drop_startup_reader(owner)
                    continue
                return 0, tuple(unreadable), True
            unreadable.extend(failed)
        return len(work_ids), tuple(unreadable), False

    def _drop_startup_reader(self, owner):
        with self._lock:
            self._startup_unavailable.add(owner.parent)
            self.unavailable_count += 1
            self._readers.pop(owner.parent, None)
            self._past_snapshots.pop(owner.parent, None)
            self._startup_sources = tuple((reader, snapshot) for reader, snapshot in self._startup_sources
                                          if reader is not owner)
            self._startup_work = {wid: [reader for reader in readers if reader is not owner]
                                  for wid, readers in self._startup_work.items()}
            self._historical_candidates = None

    def finish_startup(self):
        """Leave the partial publication only after all background work was checked."""
        with self._lock:
            was_pending = self._startup_sources is not None
            for owner, snapshot in self._startup_sources or ():
                if isinstance(owner, _RetainedArtworks):
                    try:
                        owner.assert_owned()
                        if (owner._media_verification.has_pending('image')
                                or owner._generations.state_snapshot()['revision'] != snapshot.revision):
                            raise ManagedDownloadError('historical media verification generation changed')
                    except (OSError, ValueError, sqlite3.Error):
                        if owner.parent not in self.previous_parents:
                            raise
                        self._drop_startup_reader(owner)
            self._startup_sources = None
            self._startup_work = {}
            # The final catalog revalidates live receipt ownership before publishing.
            # Retained readers are used without startup gates after that point.
            for owner in self._readers.values():
                owner._media_verification = None
            return was_pending

    def build(self, active_writer, *, refresh_retained=True):
        from .managed_download_catalog import author_archive_capacity, build_managed_library
        if active_writer is not None and not self.previous_parents:
            return build_managed_library(active_writer)
        with self._lock:
            if self._startup_sources is not None:
                return self._merge(self._startup_sources, {})
            sources = []
            if active_writer is not None:
                sources.append((active_writer, active_writer.catalog_snapshot_for_display()))
            past = self.readonly_parents(has_writer=active_writer is not None)
            unavailable = len(self._startup_unavailable)
            reverse = {}
            capacities = {}
            for parent in past:
                try:
                    if refresh_retained or parent not in self._past_snapshots:
                        base = assert_native_saved_parent(parent, self.profile_scope) / STORAGE_FOLDER
                        try:
                            native_io_path(base / ROOT_NAMES['pixiv_download_root']).lstat()
                        except FileNotFoundError:
                            self._readers.pop(parent, None)
                            self._past_snapshots.pop(parent, None)
                            continue  # A valid owned destination may contain only other media.
                        try:
                            owner, snapshot = self._snapshot(parent)
                            archive_capacities = {(relative, digest): author_archive_capacity(owner, receipt, digest)
                                                  for relative, receipt, digest in snapshot.receipts}
                            self._past_snapshots[parent] = (owner, snapshot, archive_capacities)
                        except (OSError, ValueError):
                            self._past_snapshots[parent] = None
                            raise
                    pair = self._past_snapshots[parent]
                    if pair is None:
                        unavailable += 1
                        continue
                    owner, historical, per_root = pair
                    owner.assert_owned()
                    sources.append((owner, historical))
                    capacities.update({(owner, *key): value for key, value in per_root.items()})
                    if parent in self.previous_parents:
                        for wid in historical.source_pages:
                            reverse.setdefault(wid, []).append(parent)
                except (OSError, ValueError, sqlite3.Error):
                    if parent == self.active_parent:
                        raise
                    self._readers.pop(parent, None)
                    self._past_snapshots[parent] = None
                    unavailable += 1
            self._historical_candidates = reverse
            self.unavailable_count = unavailable
            return self._merge(sources, capacities)

    @staticmethod
    def _merge(sources, capacities):
        from .managed_download_catalog import build_managed_library

        rows, pages, tokens, by_work, by_receipt, unreadable = [], {}, {}, {}, {}, {}
        for owner, snapshot in sources:
            for item in snapshot.unreadable:
                unreadable.setdefault(item.work_id, item)
            for relative, receipt, digest in snapshot.receipts:
                wid = receipt['work_id']
                if wid in by_work:
                    continue
                by_work[wid] = by_receipt[relative, digest] = owner
                pages[wid] = snapshot.source_pages[wid]
                tokens[wid] = snapshot.work_tokens[wid]
                rows.append((relative, receipt, digest))
        revision = hashlib.sha256(repr(tuple(s.revision for _, s in sources)).encode()).hexdigest()
        snapshot = ManagedReceiptSnapshot(tuple(rows), MappingProxyType(pages), MappingProxyType(tokens),
                                          revision, tuple(item for wid, item in unreadable.items() if wid not in by_work))
        pinned_capacities = {key: capacities[(owner, *key)]
                             for key, owner in by_receipt.items() if (owner, *key) in capacities}
        return build_managed_library(_PinnedArtworkRoutes(by_work, by_receipt, pinned_capacities),
                                     snapshot=snapshot)

    def reusable(self, selection, *, update_date=None):
        """Only unchanged, byte-verified, fully visible old originals can suppress a save."""
        if not getattr(selection, "page_count_known", True):
            return None
        return self.reusable_artwork(selection.work_id, selection.author_id, selection.page_count,
                                     selection.illustration_type, update_date=update_date)

    def reusable_artwork(self, work_id, author_id, page_count, illustration_type, *, update_date=None,
                         allow_archive_only=True):
        if type(illustration_type) is not int or illustration_type not in (0, 1):
            return None
        with self._lock:
            candidate_roots = (self.previous_parents if self._historical_candidates is None
                               else self._historical_candidates.get(work_id, ()))
            for parent in candidate_roots:
                try:
                    # The normal catalog has already pinned archive-only
                    # entries. Reopen a reader on first use after startup.
                    reader = self._readers.get(parent)
                    if reader is None:
                        reader, _ = self._snapshot(parent, verify_pages=False)
                    reader.assert_owned()
                    result = reader.verified_saved_receipt(work_id, verify_pages=False)
                    if result is None:
                        continue
                    relative, receipt, digest, saved_date, _ = result
                    storage = getattr(reader, 'author_storage', None)
                    external = getattr(storage, 'external', {}).get(work_id)
                    archive_only = (allow_archive_only and saved_date is None and external is not None
                                    and external[0] == relative and reader._generations.current(work_id) is None)
                    # Compare the verified receipt with the proofs of the same
                    # listing. The listing itself has no pixel sizes or hashes.
                    if archive_only and len(external) > 2 and external[2] == digest:
                        binding = getattr(storage, 'external_bindings', {}).get((author_id, digest))
                        if binding is not None:
                            external = (relative, binding.checked_receipt(external[1]), digest)
                    # Imported author stores have only filenames and image bytes:
                    # their catalog uses 0 as a placeholder, not a confirmed
                    # distinction between an illustration and a manga.
                    archive_manga = (archive_only and illustration_type == 1
                                     and receipt['illustration_type'] == 0
                                     and receipt.get('work_id') == work_id
                                     and external == (relative, receipt, digest))
                    if (receipt['page_count'] != page_count or
                            (receipt['illustration_type'] != illustration_type and not archive_manga) or
                            receipt['author_id'] != author_id or
                            (update_date is not None and update_date != saved_date and not archive_only)):
                        continue
                    for number in range(receipt['page_count']):
                        reader.read_saved_page(relative, number, digest)
                    return f'retained/{relative}'
                except (OSError, ValueError):
                    continue
        return None
