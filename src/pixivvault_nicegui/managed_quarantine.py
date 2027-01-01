"""Recoverable managed-page quarantine, including explicit owned source relocation."""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from threading import RLock
from uuid import uuid4

from .fs_paths import native_io_path
from .managed_root_writer import fenced_writer, writer_fence
from .managed_downloads import (
    IDENTITY, MARKER, MAX_PAGE_BYTES, MAX_RECEIPT_BYTES, ManagedDownloadError,
    ManagedPixivDownloads, _fsync_dir, _image, _json_unique, _read_bounded,
    _safe_path, _stand_in_pages, _write,
)

_OPERATION = re.compile(r'[a-f0-9]{32}\Z')
_QMARKER = '.pixivvault-managed-quarantine.json'
_QIDENTITY = {'application': 'pixivvault-nicegui',
              'purpose': 'managed-original-quarantine', 'version': 1}


def _packet(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True,
                      separators=(',', ':')).encode('ascii')


@dataclass(frozen=True)
class QuarantineResult:
    operation_id: str
    committed: tuple
    failed: tuple
    state_revision: str
    cleanup_warning: bool = False
    unprocessed: tuple = ()
    item_results: tuple = ()
    recovery_required: bool = False
    relocation_results: tuple = ()


@dataclass(frozen=True)
class QuarantineSnapshot:
    state: str
    copy_count: int
    copy_bytes: int
    excluded_pages: int
    location: Path | None
    state_revision: str
    missing_count: int = 0
    corrupt_count: int = 0
    unconfirmed_count: int = 0
    # Present copies that "empty trash" would destroy (same unit as the dialog count).
    purgeable_count: int = 0
    purgeable_bytes: int = 0


@dataclass(frozen=True)
class TrashEmptyResult:
    removed: int
    failed: int


@dataclass(frozen=True)
class QuarantineWorkEntry:
    """Read-only per-work summary of pages currently excluded into quarantine."""
    work_id: str
    title: str
    author_id: str
    author_name: str
    excluded_pages: tuple[int, ...]
    total_pages: int | None
    quarantined_at: str | None
    healthy_count: int = 0
    missing_count: int = 0
    corrupt_count: int = 0
    unconfirmed_count: int = 0
    purged_count: int = 0
    source: str = 'managed'


@dataclass(frozen=True)
class QuarantineIssueEntry:
    """Damaged, missing or unconfirmable quarantine copy shown separately."""
    kind: str
    work_id: str
    page: int
    title: str
    author_id: str
    author_name: str
    reason: str
    quarantined_at: str | None = None
    source: str = 'managed'
    operation_id: str = ''


@dataclass(frozen=True)
class QuarantineListing:
    """Consistent read-only snapshot of quarantined works and damaged/missing copies."""
    state: str
    state_revision: str
    works: tuple[QuarantineWorkEntry, ...]
    issues: tuple[QuarantineIssueEntry, ...]
    excluded_pages: int
    copy_count: int = 0
    missing_count: int = 0
    corrupt_count: int = 0
    unconfirmed_count: int = 0


# States whose copy files are trash. relocating/restoring are in-progress work.
_PURGEABLE_STATES = ('committed', 'moved', 'restored')


def check_trash_confirmation(expected_count, confirmed):
    """Shared gate: an explicit confirmation and a positive integer count."""
    if (confirmed is not True or type(expected_count) is not int
            or expected_count < 1):
        raise ManagedDownloadError('trash confirmation required')


def quarantine_issue_reason(kind, detail='', *, restored=False):
    if kind == 'missing':
        return '隔離コピーの実体ファイルが見つかりません（除外状態は維持しています）'
    if kind == 'unconfirmed':
        return '隔離操作の台帳（manifest.json）が見つからないため確認できません'
    if restored:
        if detail == 'size':
            return '復元済みの控えコピーのサイズが記録と一致しません'
        if detail == 'sha256':
            return '復元済みの控えコピーの内容（ハッシュ）が記録と一致しません'
        return '復元済みの控えコピーのサイズまたは内容が一致しません'
    if detail == 'size':
        return '隔離コピーのサイズが記録と一致しません'
    if detail == 'sha256':
        return '隔離コピーの内容（ハッシュ）が記録と一致しません'
    return '隔離コピーのサイズまたは内容が一致しません'


def _iso_mtime(path):
    try:
        info = native_io_path(path).lstat()
    except OSError:
        return None
    return datetime.fromtimestamp(info.st_mtime, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def sort_quarantine_works(entries):
    ordered = sorted(entries, key=lambda item: item.work_id)
    return tuple(sorted(ordered, key=lambda item: item.quarantined_at or '', reverse=True))


def sort_quarantine_issues(entries):
    rank = {'corrupt': 0, 'missing': 1, 'unconfirmed': 2}
    return tuple(sorted(entries, key=lambda item: (rank.get(item.kind, 9), item.work_id, item.page, item.operation_id)))


def inspect_quarantine_copy_detail(path, size, digest):
    """Display-only payload validation returning (status, bytes, reason_code)."""
    _safe_path(path, file=True)
    try:
        with native_io_path(path).open('rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ManagedDownloadError('quarantine file rejected')
            if info.st_size != size:
                return 'corrupt', 0, 'size'
            data = stream.read(size + 1)
    except FileNotFoundError:
        return 'missing', 0, 'missing'
    if len(data) != size:
        return 'corrupt', 0, 'size'
    if hashlib.sha256(data).hexdigest() != digest:
        return 'corrupt', 0, 'sha256'
    return 'healthy', len(data), ''


def inspect_quarantine_copy(path, size, digest):
    """Display-only payload validation; structural/path errors still propagate."""
    status, length, _ = inspect_quarantine_copy_detail(path, size, digest)
    return status, length

class ManagedQuarantine:
    def __init__(self, owner):
        if not isinstance(owner, ManagedPixivDownloads):
            raise ManagedDownloadError('quarantine owner rejected')
        self.owner = owner
        self.root = owner.root / 'quarantine'
        self.incomplete = self.root / 'incomplete'
        self.operations = self.root / 'operations'
        self._lock = RLock()

    def _check(self):
        if self.owner.closed:
            raise ManagedDownloadError('managed download is closed')
        if json.loads(_read_bounded(self.owner.root / MARKER, 4096),
                      object_pairs_hook=_json_unique) != IDENTITY:
            raise ManagedDownloadError('quarantine owner rejected')

    def location(self):
        """Resolve an existing owned trash directory without creating anything."""
        with self._lock:
            self._check()
            _safe_path(self.root)
            try:
                native_io_path(self.root).lstat()
            except FileNotFoundError:
                return None
            marker = self.root / _QMARKER
            if json.loads(_read_bounded(marker, 4096),
                          object_pairs_hook=_json_unique) != _QIDENTITY:
                raise ManagedDownloadError('quarantine root rejected')
            return self.root

    def verify_repair_exclusions(self, state, relative, receipt, digest):
        """Validate copies and intentional purges against the pinned active source.

        Do not acquire the quarantine lock inside a work lock. The caller
        rechecks the snapshot and proofs under the writer fence before publish.
        """
        self._check()
        if json.loads(_read_bounded(self.root / _QMARKER, 4096),
                      object_pairs_hook=_json_unique) != _QIDENTITY:
            raise ManagedDownloadError('quarantine root rejected')
        wid = receipt['work_id']
        pages = state['exclusions'][wid]
        proofs = {relative: (receipt, digest, frozenset())}
        purged_moves = set()
        for operation_id in set(pages.values()):
            op = state['operations'][operation_id]
            moving = op.get('mode', 'copy') == 'move'
            purged = op['state'] == 'purged'
            if not purged and (moving or op['state'] != 'committed'):
                raise ManagedDownloadError('quarantine repair requires committed copy or purge')
            manifest = self._manifest(operation_id, op)
            if not purged:
                self._verify_copies(manifest)
            for item in manifest['items']:
                if item['work_id'] != wid:
                    continue
                number = item['page_no']
                # A previous repair may have published a new generation.
                # Pin the original manifest to its own receipt, *and* require
                # the same verified page in the current active generation.
                source = item['relative_receipt']
                if source not in proofs:
                    original, original_hash, absent, _ = self.owner._verify_receipt(
                        source, allow_missing_pages=True, recover=False)
                    proofs[source] = (original, original_hash, absent)
                original, original_hash, absent = proofs[source]
                if (pages.get(str(number)) != operation_id or number in absent
                        or item['receipt_sha256'] != original_hash
                        or any(original[key] != receipt[key] for key in
                               ('work_id', 'author_id', 'illustration_type', 'page_count'))
                        or number >= receipt['page_count']
                        or any(item[key] != original['files'][number][key]
                               for key in ('sha256', 'bytes', 'format', 'width', 'height'))):
                    raise ManagedDownloadError('quarantine repair source changed')
                if moving:
                    # A purged move intentionally has no source or backup. On
                    # later repairs only the inert stand-in may have replaced it.
                    if (not self.owner._page_is_purged(source, number, original['files'][number])
                            or (relative != source and number not in _stand_in_pages(receipt))):
                        raise ManagedDownloadError('purged relocation proof changed')
                    purged_moves.add(number)
                elif any(item[key] != receipt['files'][number][key]
                         for key in ('sha256', 'bytes', 'format', 'width', 'height')):
                    raise ManagedDownloadError('quarantine repair page changed')
        return frozenset(purged_moves)

    def snapshot(self):
        """Count present published copies separately from active exclusions.

        Validated manifests identify published files; incomplete/orphan outputs
        are not counted. A removed copy does not remove its durable exclusion.
        No image decode, GET, directory preparation or metadata write occurs.
        """
        with self._lock:
            try:
                location = self.location()
                state = self.owner._generations.state_snapshot(
                    verify_quarantine_payloads=False, tolerate_missing=True)
                excluded = sum(len(pages) for pages in state['exclusions'].values())
                if location is None:
                    if state['operations'] or excluded:
                        raise ManagedDownloadError('quarantine root missing')
                    return QuarantineSnapshot('uncreated', 0, 0, 0, None,
                                              state['revision'])
                count = total = missing = corrupt = unconfirmed = 0
                purgeable = purgeable_bytes = 0
                lost = state['unconfirmed_operations']
                for operation_id, operation in state['operations'].items():
                    if operation_id in lost:
                        unconfirmed += sum(1 for pages in state['exclusions'].values()
                                           for owner in pages.values() if owner == operation_id)
                        continue
                    if operation['state'] == 'purged':
                        continue  # destroyed on purpose; the exclusion is kept
                    # state_snapshot already validates schema, original proof,
                    # exact filename, operation identity and manifest SHA.
                    manifest = self._manifest(operation_id, operation)
                    folder = self.operations / operation_id
                    _safe_path(folder)
                    for item in manifest['items']:
                        path = folder / item['file']
                        status, size = inspect_quarantine_copy(path, item['bytes'], item['sha256'])
                        if status == 'missing':
                            # A restored copy is not a proof any more; its absence
                            # is not damage (it may have been emptied).
                            if operation['state'] != 'restored':
                                missing += 1
                            continue
                        if status == 'corrupt':
                            corrupt += 1
                        else:
                            count += 1
                            total += size
                        if operation['state'] in _PURGEABLE_STATES:
                            purgeable += 1
                            purgeable_bytes += item['bytes']
                if self.owner._generations.state_snapshot(
                        verify_quarantine_payloads=False, tolerate_missing=True)['revision'] != state['revision']:
                    raise ManagedDownloadError('quarantine snapshot changed')
                if self.location() != location:
                    raise ManagedDownloadError('quarantine root changed')
                return QuarantineSnapshot('ready', count, total, excluded,
                                          location, state['revision'], missing, corrupt, unconfirmed,
                                          purgeable, purgeable_bytes)
            except ManagedDownloadError:
                raise
            except (OSError, ValueError, TypeError, KeyError):
                raise ManagedDownloadError('quarantine summary rejected') from None

    def list_entries(self):
        """Read-only per-work list of quarantined pages and separate issue rows.

        Matches snapshot() counts without modifying files, creating folders or
        decoding images.
        """
        with self._lock:
            try:
                location = self.location()
                state = self.owner._generations.state_snapshot(
                    verify_quarantine_payloads=False, tolerate_missing=True)
                excluded = sum(len(pages) for pages in state['exclusions'].values())
                if location is None:
                    if state['operations'] or excluded:
                        raise ManagedDownloadError('quarantine root missing')
                    return QuarantineListing('uncreated', state['revision'], (), (), 0)
                meta_cache = {}

                def work_meta(wid, relative_receipt=None):
                    if wid in meta_cache:
                        return meta_cache[wid]
                    rel = relative_receipt
                    if not rel:
                        entry = state['entries'].get(wid)
                        rel = entry['relative_receipt'] if entry is not None else None
                    if not rel:
                        meta = ('', '', '', None)
                    else:
                        receipt, _ = self.owner._receipt_for_internal_proof(rel)
                        meta = (
                            receipt.get('title') or '',
                            receipt.get('author_id') or '',
                            receipt.get('author_name') or '',
                            receipt.get('page_count'),
                        )
                    meta_cache[wid] = meta
                    return meta

                buckets = {}

                def bucket_for(wid, relative_receipt=None):
                    bucket = buckets.get(wid)
                    if bucket is None:
                        title, author_id, author_name, total_pages = work_meta(wid, relative_receipt)
                        bucket = {
                            'work_id': wid,
                            'title': title,
                            'author_id': author_id,
                            'author_name': author_name,
                            'total_pages': total_pages,
                            'pages': set(),
                            'quarantined_at': None,
                            'healthy': 0,
                            'missing': 0,
                            'corrupt': 0,
                            'unconfirmed': 0,
                            'purged': 0,
                        }
                        buckets[wid] = bucket
                    return bucket

                def record_time(bucket, stamp):
                    if stamp and (bucket['quarantined_at'] is None or stamp > bucket['quarantined_at']):
                        bucket['quarantined_at'] = stamp

                count = missing = corrupt = unconfirmed = 0
                issues = []
                lost = state['unconfirmed_operations']
                for operation_id, operation in state['operations'].items():
                    if operation_id in lost:
                        for wid in sorted(state['exclusions']):
                            pages = state['exclusions'][wid]
                            for page_key in sorted(pages, key=int):
                                if pages[page_key] != operation_id:
                                    continue
                                page = int(page_key) + 1
                                bucket = bucket_for(wid)
                                bucket['pages'].add(page)
                                bucket['unconfirmed'] += 1
                                unconfirmed += 1
                                issues.append(QuarantineIssueEntry(
                                    'unconfirmed', wid, page,
                                    bucket['title'], bucket['author_id'], bucket['author_name'],
                                    quarantine_issue_reason('unconfirmed'),
                                    None, 'managed', operation_id,
                                ))
                        continue
                    manifest = self._manifest(operation_id, operation)
                    folder = self.operations / operation_id
                    _safe_path(folder)
                    op_time = _iso_mtime(folder / 'manifest.json')
                    if operation['state'] == 'purged':
                        for item in manifest['items']:
                            wid = item['work_id']
                            page_key = str(item['page_no'])
                            if state['exclusions'].get(wid, {}).get(page_key) != operation_id:
                                continue
                            bucket = bucket_for(wid, item['relative_receipt'])
                            bucket['pages'].add(item['page_no'] + 1)
                            bucket['purged'] += 1
                            record_time(bucket, op_time)
                        continue
                    restored = (operation['state'] == 'restored')
                    for item in manifest['items']:
                        wid = item['work_id']
                        page = item['page_no'] + 1
                        title, author_id, author_name, _ = work_meta(wid, item['relative_receipt'])
                        is_excluded = (
                            not restored
                            and state['exclusions'].get(wid, {}).get(str(item['page_no'])) == operation_id
                        )
                        bucket = bucket_for(wid, item['relative_receipt']) if is_excluded else None
                        if bucket is not None:
                            bucket['pages'].add(page)
                            record_time(bucket, op_time)
                        path = folder / item['file']
                        status, _, detail = inspect_quarantine_copy_detail(path, item['bytes'], item['sha256'])
                        if status == 'missing':
                            if not restored:
                                missing += 1
                                if bucket is not None:
                                    bucket['missing'] += 1
                                issues.append(QuarantineIssueEntry(
                                    'missing', wid, page, title, author_id, author_name,
                                    quarantine_issue_reason('missing'),
                                    op_time, 'managed', operation_id,
                                ))
                            continue
                        if status == 'corrupt':
                            corrupt += 1
                            if bucket is not None:
                                bucket['corrupt'] += 1
                            issues.append(QuarantineIssueEntry(
                                'corrupt', wid, page, title, author_id, author_name,
                                quarantine_issue_reason('corrupt', detail, restored=restored),
                                op_time, 'managed', operation_id,
                            ))
                        else:
                            count += 1
                            if bucket is not None:
                                bucket['healthy'] += 1
                if self.owner._generations.state_snapshot(
                        verify_quarantine_payloads=False, tolerate_missing=True)['revision'] != state['revision']:
                    raise ManagedDownloadError('quarantine snapshot changed')
                if self.location() != location:
                    raise ManagedDownloadError('quarantine root changed')
                works = sort_quarantine_works(
                    QuarantineWorkEntry(
                        work_id=b['work_id'],
                        title=b['title'],
                        author_id=b['author_id'],
                        author_name=b['author_name'],
                        excluded_pages=tuple(sorted(b['pages'])),
                        total_pages=b['total_pages'],
                        quarantined_at=b['quarantined_at'],
                        healthy_count=b['healthy'],
                        missing_count=b['missing'],
                        corrupt_count=b['corrupt'],
                        unconfirmed_count=b['unconfirmed'],
                        purged_count=b['purged'],
                        source='managed',
                    )
                    for b in buckets.values() if b['pages']
                )
                return QuarantineListing(
                    'ready', state['revision'], works, sort_quarantine_issues(issues),
                    excluded, count, missing, corrupt, unconfirmed,
                )
            except ManagedDownloadError:
                raise
            except (OSError, ValueError, TypeError, KeyError):
                raise ManagedDownloadError('quarantine listing rejected') from None

    @staticmethod
    def _delete_copy(path):
        """Delete one manifest-listed copy; the manifest itself is never touched."""
        _safe_path(path, file=True)
        try:
            native_io_path(path).unlink()
        except FileNotFoundError:
            return False
        _fsync_dir(path.parent)
        return True

    def _pending_purge_files(self):
        """Copies of already purged operations that still exist (crash residue)."""
        state = self.owner._generations.state_snapshot(
            verify_quarantine_payloads=False, tolerate_missing=True)
        pending = []
        for operation_id, operation in state['operations'].items():
            if operation['state'] != 'purged' or operation_id in state['unconfirmed_operations']:
                continue
            manifest = self._manifest(operation_id, operation)
            folder = self.operations / operation_id
            for item in manifest['items']:
                path = folder / item['file']
                _safe_path(path, file=True)
                if native_io_path(path).exists():
                    pending.append(path)
        return pending

    def finish_purges(self):
        """Complete deletions whose terminal state is already durable."""
        with self._lock:
            self._check()
            if self.location() is None or not self._pending_purge_files():
                return 0
        # Acquire the writer fence before _lock, matching purge/execute/restore.
        with writer_fence(self.owner.root), self._lock:
            self._check()
            if self.location() is None:
                return 0
            done = 0
            for path in self._pending_purge_files():
                try:
                    done += bool(self._delete_copy(path))
                except (OSError, ManagedDownloadError):
                    pass  # retried on the next call
            return done

    @fenced_writer
    def purge(self, *, expected_count, confirmed):
        """Destroy the copies counted by snapshot().purgeable_count.

        The terminal state is committed first, then the bytes are deleted, so an
        interruption leaves a valid index that the next call completes.
        Exclusions and manifests are kept. In-progress and unverifiable
        operations are never touched; any of them that cannot be validated
        makes the whole call refuse before anything changes.
        """
        check_trash_confirmation(expected_count, confirmed)
        with self._lock:
            self._check()
            self.finish_purges()
            state = self.owner._generations.state_snapshot(verify_quarantine_payloads=False)
            candidates = []
            for operation_id, operation in state['operations'].items():
                if operation['state'] not in _PURGEABLE_STATES:
                    continue
                manifest = self._manifest(operation_id, operation)
                folder = self.operations / operation_id
                _safe_path(folder)
                present = []
                for item in manifest['items']:
                    status, _ = inspect_quarantine_copy(folder / item['file'], item['bytes'], item['sha256'])
                    if status != 'missing':
                        present.append(folder / item['file'])
                if present:
                    candidates.append((operation_id, operation['state'], manifest, present))
            if sum(len(entry[3]) for entry in candidates) != expected_count:
                raise ManagedDownloadError('trash content changed')
            removed = failed = 0
            with ExitStack() as locks:
                for wid in sorted({item['work_id'] for entry in candidates
                                   for item in entry[2]['items']}):
                    locks.enter_context(self.owner.work_lock(wid))
                for operation_id, current, _, present in candidates:
                    if current in ('committed', 'moved'):
                        try:
                            revision = self.owner._generations.state_snapshot(
                                verify_quarantine_payloads=False)['revision']
                            self.owner._generations.purge_quarantine(
                                operation_id, expected_revision=revision)
                        except (OSError, ValueError, ManagedDownloadError):
                            # Nothing of this operation was committed or deleted:
                            # report it as left over and go on; a rerun converges.
                            failed += len(present)
                            continue
                    for path in present:
                        try:
                            if self._delete_copy(path):
                                removed += 1
                        except (OSError, ManagedDownloadError):
                            failed += 1
            return TrashEmptyResult(removed, failed)

    def _prepare(self):
        self._check()
        _safe_path(self.root)
        root_io = native_io_path(self.root)
        if not root_io.exists():
            root_io.mkdir()
        marker = root_io / _QMARKER
        _safe_path(marker, file=True)
        if marker.exists():
            if json.loads(_read_bounded(marker, 4096),
                          object_pairs_hook=_json_unique) != _QIDENTITY:
                raise ManagedDownloadError('quarantine root rejected')
        else:
            if any(root_io.iterdir()):
                raise ManagedDownloadError('foreign quarantine root rejected')
            _write(marker, _packet(_QIDENTITY))
        for folder in (self.incomplete, self.operations):
            _safe_path(folder)
            native_io_path(folder).mkdir(exist_ok=True)
            _safe_path(folder)
        _fsync_dir(self.root)

    @staticmethod
    def selection_digest(plan):
        value = {
            'scan_id': plan.scan_id,
            'snapshot_sha256': plan.snapshot_sha256,
            'items': [(item.work_id, item.page, item.relative_receipt,
                       item.receipt_sha256, item.image_sha256,
                       item.file_size, item.width, item.height)
                      for item in plan.items],
            'remaining': list(plan.remaining),
        }
        return hashlib.sha256(_packet(value)).hexdigest()

    @staticmethod
    def _validate_plan(plan):
        from .duplicate_inspection import QuarantinePlan
        if (not isinstance(plan, QuarantinePlan) or not plan.mutation_allowed
                or not 1 <= len(plan.items) <= 250
                or not re.fullmatch(r'[a-f0-9]{64}', plan.state_revision)):
            raise ManagedDownloadError('quarantine plan rejected')
        chosen = {item.key: item for item in plan.items}
        if len(chosen) != len(plan.items):
            raise ManagedDownloadError('quarantine selection rejected')
        expected_remaining = dict(plan.remaining)
        if (len(expected_remaining) != len(plan.remaining)
                or {group.group_id for group in plan.groups} != set(expected_remaining)):
            raise ManagedDownloadError('quarantine group changed')
        matched = set()
        keepers = []
        for group in plan.groups:
            members = {item.key: item for item in group.items}
            selected = set(members) & set(chosen)
            shown = {item.key for item in group.items[:5]}
            if (not selected or not selected <= shown
                    or len(selected) >= len(group.items)
                    or len(group.items) - len(selected) != expected_remaining[group.group_id]
                    or any(members[key] != chosen[key] for key in selected)):
                raise ManagedDownloadError('quarantine group changed')
            matched.update(selected)
            keepers.append(next(item for item in group.items if item.key not in selected))
        if matched != set(chosen):
            raise ManagedDownloadError('quarantine selection rejected')
        return tuple(keepers)

    def _verified_item(self, item):
        self._check()
        current = self.owner._generations.current(item.work_id)
        if (current is None or current['relative_receipt'] != item.relative_receipt
                or current['sha256'] != item.receipt_sha256):
            raise ManagedDownloadError('quarantine snapshot changed')
        receipt, digest = self.owner._receipt(item.relative_receipt, verify_pages=False)
        page = item.page - 1
        if (digest != item.receipt_sha256 or receipt['work_id'] != item.work_id
                or receipt['author_id'] != item.author_id
                or type(item.page) is not int or not 0 <= page < receipt['page_count']):
            raise ManagedDownloadError('quarantine image identity changed')
        entry = receipt['files'][page]
        if ((entry['sha256'], entry['bytes'], entry['width'], entry['height'])
                != (item.image_sha256, item.file_size, item.width, item.height)):
            raise ManagedDownloadError('quarantine image changed')
        data = self.owner.read_saved_page(item.relative_receipt, page, digest)
        if _image(data)[1:] != (entry['format'], entry['width'], entry['height']):
            raise ManagedDownloadError('quarantine image changed')
        return data, entry

    def _copy_page(self, item, destination):
        """A failed attempt stays in incomplete/, never in the success set."""
        data, entry = self._verified_item(item)
        ext = {'png': 'png', 'jpeg': 'jpg', 'webp': 'webp'}[entry['format']]
        filename = f'{item.work_id}-p{item.page}.{ext}'
        path = destination / filename
        _write(path, data)
        copied = _read_bounded(path, MAX_PAGE_BYTES)
        if copied != data:
            raise ManagedDownloadError('quarantine copy verification failed')
        return {
            'work_id': item.work_id, 'page_no': item.page - 1,
            'relative_receipt': item.relative_receipt,
            'receipt_sha256': item.receipt_sha256,
            'sha256': entry['sha256'], 'bytes': entry['bytes'],
            'format': entry['format'], 'width': entry['width'],
            'height': entry['height'], 'file': filename,
        }

    @staticmethod
    def _discard_pinned_windows(source_io, expected_stat, expected_data):
        """Delete the exact Windows file handle verified against the receipt.

        The handle denies concurrent write, rename and delete opens. In
        particular no path lookup is used for the destructive operation.
        """
        import ctypes
        import msvcrt
        from ctypes import wintypes
        from .frozen_source_pin import _kernel

        create, close, invalid = _kernel()
        handle = create(str(source_io), 0x80000000 | 0x00010000,
                        0x00000001, None, 3, 0x00200000, None)
        if handle is None or handle == invalid:
            raise ManagedDownloadError('relocation source cannot be pinned')
        fd = None
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
            handle = None
            before = os.fstat(fd)
            if (not stat.S_ISREG(before.st_mode)
                    or getattr(before, 'st_file_attributes', 0) & 0x400
                    or before.st_nlink != 1
                    or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                    != (expected_stat.st_dev, expected_stat.st_ino,
                        expected_stat.st_size, expected_stat.st_mtime_ns)):
                raise ManagedDownloadError('relocation source identity changed')
            os.lseek(fd, 0, os.SEEK_SET)
            data = bytearray()
            while len(data) <= MAX_PAGE_BYTES:
                part = os.read(fd, min(1024 * 1024, MAX_PAGE_BYTES + 1 - len(data)))
                if not part:
                    break
                data.extend(part)
            if bytes(data) != expected_data:
                raise ManagedDownloadError('relocation source bytes changed')
            _safe_path(source_io, file=True)
            current = source_io.lstat()
            after = os.fstat(fd)
            identity = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_nlink)
            if identity(current) != identity(before) or identity(after) != identity(before):
                raise ManagedDownloadError('relocation source identity changed')
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            dispose = kernel.SetFileInformationByHandle
            dispose.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
            dispose.restype = wintypes.BOOL

            class Disposition(ctypes.Structure):
                # FILE_DISPOSITION_INFO.DeleteFile is a one-byte BOOLEAN,
                # not the four-byte Win32 BOOL.
                _fields_ = [('delete_file', ctypes.c_ubyte)]

            request = Disposition(True)
            if not dispose(msvcrt.get_osfhandle(fd), 4, ctypes.byref(request),
                           ctypes.sizeof(request)):
                raise ManagedDownloadError('relocation pinned delete rejected')
        except ManagedDownloadError:
            raise
        except (OSError, ValueError):
            raise ManagedDownloadError('relocation pinned delete rejected') from None
        finally:
            if fd is not None:
                os.close(fd)
            if handle is not None:
                close(handle)
        if source_io.exists() or source_io.is_symlink():
            raise ManagedDownloadError('relocation source still present')

    def _discard_verified_source(self, source, source_stat, copied, proof, manifest):
        """Keep the published copy immutable while removing its proven source."""
        source_io = native_io_path(source)
        if os.name == 'nt':
            from .frozen_source_pin import FrozenSourcePin
            backup = self.operations / manifest['operation_id'] / proof['file']
            backup_io = native_io_path(backup)
            _safe_path(backup, file=True)
            backup_stat = backup_io.lstat()
            if (backup_stat.st_nlink != 1
                    or backup_stat.st_dev != source_stat.st_dev
                    or backup_stat.st_size != len(copied)):
                raise ManagedDownloadError('relocation recovery copy changed')
            signature = (backup_stat.st_ino, backup_stat.st_size,
                         backup_stat.st_mtime_ns, hashlib.sha256(copied).digest())
            # Pin the last known-good backup before asking Windows to delete
            # the authenticated source handle. The pin denies all other
            # ordinary write/delete/rename opens until after verification.
            with FrozenSourcePin(backup, signature) as backup_pin:
                if not backup_pin.secure:
                    raise ManagedDownloadError('relocation recovery copy cannot be pinned')
                self._discard_pinned_windows(source_io, source_stat, copied)
                backup_pin.check()
                _fsync_dir(source.parent)
                self._verify_copies(manifest)
            return
        # POSIX cannot guarantee a path-based unlink refers to the inode
        # previously inspected. Transfer into a private, unique quarantine
        # staging directory and preserve any mismatched object for recovery.
        stage = self.incomplete / ('relocate-' + uuid4().hex)
        _safe_path(stage)
        stage_io = native_io_path(stage)
        stage_io.mkdir(mode=0o700)
        transferred = stage / 'source'
        _safe_path(transferred, file=True)
        transferred_io = native_io_path(transferred)
        os.rename(source_io, transferred_io)
        _fsync_dir(source.parent)
        _fsync_dir(stage)
        _safe_path(transferred, file=True)
        moved_stat = transferred_io.lstat()
        if (not transferred_io.is_file() or moved_stat.st_nlink != 1
                or moved_stat.st_dev != source_stat.st_dev):
            raise ManagedDownloadError('relocation source changed during transfer')
        moved = _read_bounded(transferred, MAX_PAGE_BYTES)
        if (moved != copied or len(moved) != proof['bytes']
                or hashlib.sha256(moved).hexdigest() != proof['sha256']
                or _image(moved)[1:] != (proof['format'], proof['width'], proof['height'])):
            raise ManagedDownloadError('relocation source changed during transfer')
        self._verify_copies(manifest)
        transferred_io.unlink()
        _fsync_dir(stage)
        stage_io.rmdir()
        _fsync_dir(self.incomplete)

    def _relocate_verified_page(self, item, operation_id):
        """Remove the verified source only while retaining its durable copy.

        Requires an already committed v4 relocating intent: the original is
        excluded before its path may disappear. Both paths are in the same
        explicitly owned managed root. A moved source is first isolated under
        incomplete/, so a last-moment path swap can never replace the sole
        verified recovery copy in operations/.
        """
        self._check()
        state = self.owner._generations.state_snapshot()
        operation = state['operations'].get(operation_id)
        if (operation is None or operation.get('mode') != 'move'
                or operation['state'] != 'relocating'
                or state['exclusions'].get(item.work_id, {}).get(str(item.page - 1)) != operation_id):
            raise ManagedDownloadError('relocation intent rejected')
        manifest = self._manifest(operation_id, operation)
        proof = next((row for row in manifest['items']
                      if row['work_id'] == item.work_id and row['page_no'] == item.page - 1), None)
        if (proof is None or proof['relative_receipt'] != item.relative_receipt
                or proof['receipt_sha256'] != item.receipt_sha256
                or proof['sha256'] != item.image_sha256):
            raise ManagedDownloadError('relocation proof rejected')
        receipt, digest = self.owner._receipt_for_internal_proof(item.relative_receipt)
        if digest != item.receipt_sha256 or receipt['work_id'] != item.work_id:
            raise ManagedDownloadError('relocation receipt changed')
        entry = receipt['files'][item.page - 1]
        source = self.owner.root / item.relative_receipt.rsplit('/', 1)[0] / entry['name']
        destination = self.operations / operation_id / proof['file']
        _safe_path(source, file=True)
        _safe_path(destination, file=True)
        source_io, destination_io = native_io_path(source), native_io_path(destination)
        if not source_io.exists():
            # A prior OS rename completed but the process crashed before the
            # v4 final state commit. Never rename an absent source again.
            self._verify_copies(manifest)
            return
        source_stat = source_io.lstat()
        destination_stat = destination_io.lstat()
        if (not source_io.is_file() or not destination_io.is_file()
                or source_stat.st_nlink != 1 or destination_stat.st_nlink != 1
                or source_stat.st_dev != destination_stat.st_dev):
            raise ManagedDownloadError('relocation link or volume rejected')
        data = _read_bounded(source, MAX_PAGE_BYTES)
        copied = _read_bounded(destination, MAX_PAGE_BYTES)
        if (data != copied or len(data) != proof['bytes']
                or hashlib.sha256(data).hexdigest() != proof['sha256']
                or _image(data)[1:] != (proof['format'], proof['width'], proof['height'])):
            raise ManagedDownloadError('relocation bytes changed')
        self._check()
        _safe_path(source, file=True)
        _safe_path(destination, file=True)
        self._discard_verified_source(source, source_stat, copied, proof, manifest)
        _fsync_dir(destination.parent)

    def _manifest(self, operation_id, operation):
        expected = f'quarantine/operations/{operation_id}/manifest.json'
        if operation['manifest'] != expected:
            raise ManagedDownloadError('quarantine manifest rejected')
        raw = _read_bounded(self.owner.root / expected, MAX_RECEIPT_BYTES)
        if hashlib.sha256(raw).hexdigest() != operation['manifest_sha256']:
            raise ManagedDownloadError('quarantine manifest changed')
        return json.loads(raw, object_pairs_hook=_json_unique)

    def _verify_copies(self, manifest):
        folder = native_io_path(self.operations / manifest['operation_id'])
        _safe_path(folder)
        names = {'manifest.json'}
        for item in manifest['items']:
            names.add(item['file'])
            data = _read_bounded(folder / item['file'], MAX_PAGE_BYTES)
            if (len(data) != item['bytes']
                    or hashlib.sha256(data).hexdigest() != item['sha256']
                    or _image(data)[1:] != (item['format'], item['width'], item['height'])):
                raise ManagedDownloadError('quarantine copy changed')
        if {path.name for path in folder.iterdir()} != names:
            raise ManagedDownloadError('quarantine contents changed')

    @staticmethod
    def _result(plan, operation_id, manifest, state, *, warning=False):
        success = {f"{item['work_id']}:{item['page_no'] + 1}"
                   for item in manifest['items']}
        failed = set(manifest['failed'])
        if (success & failed or success | failed != {item.key for item in plan.items}):
            raise ManagedDownloadError('quarantine operation selection changed')
        return QuarantineResult(
            operation_id,
            tuple(item for item in plan.items if item.key in success),
            tuple(item for item in plan.items if item.key in failed),
            state['revision'], warning,
        )

    @staticmethod
    def _cleanup_empty(stage):
        warning = False
        for folder in (stage / 'copies', stage):
            try:
                _safe_path(folder)
                if folder.exists() and not any(folder.iterdir()):
                    folder.rmdir()
            except OSError:
                warning = True
        return warning

    @fenced_writer
    def execute(self, plan, *, operation_id, mode='copy', confirmed_move=False):
        if (type(mode) is not str or mode not in ('copy', 'move')
                or type(confirmed_move) is not bool
                or (mode == 'move' and not confirmed_move)):
            raise ManagedDownloadError('explicit relocation confirmation required')
        if type(operation_id) is not str or not _OPERATION.fullmatch(operation_id):
            raise ManagedDownloadError('quarantine operation rejected')
        keepers = self._validate_plan(plan)
        selection_sha = self.selection_digest(plan)
        with self._lock:
            self._check()
            state = self.owner._generations.state_snapshot()
            existing = state['operations'].get(operation_id)
            if existing is not None:
                if (existing['state'] != 'committed'
                        or existing['selection_sha256'] != selection_sha
                        or existing.get('mode', 'copy') != mode):
                    raise ManagedDownloadError('quarantine operation selection changed')
                manifest = self._manifest(operation_id, existing)
                self._verify_copies(manifest)
                return self._result(plan, operation_id, manifest, state)
            if state['revision'] != plan.state_revision:
                raise ManagedDownloadError('quarantine snapshot changed')
            self._prepare()
            final = native_io_path(self.operations / operation_id)
            _safe_path(final)
            if final.exists():
                raise ManagedDownloadError('quarantine operation requires recovery')
            stage = native_io_path(self.incomplete) / ('attempt-' + uuid4().hex)
            stage.mkdir()
            copies = stage / 'copies'
            ready = stage / 'ready'
            copies.mkdir()
            ready.mkdir()
            successful = []
            failed = []
            for item in plan.items:
                self._check()
                try:
                    successful.append((item, self._copy_page(item, copies)))
                except Exception:
                    failed.append(item)
            if not successful:
                return QuarantineResult(operation_id, (), tuple(failed),
                                        self.owner._generations.state_snapshot()['revision'])
            manifest = {
                'version': 1, 'operation_id': operation_id,
                'selection_sha256': selection_sha,
                'items': [proof for _, proof in successful],
                'failed': [item.key for item in failed],
            }
            raw = _packet(manifest)
            if len(raw) > MAX_RECEIPT_BYTES:
                raise ManagedDownloadError('quarantine manifest size exceeded')
            for _, proof in successful:
                source = copies / proof['file']
                target = ready / proof['file']
                _safe_path(source, file=True)
                if target.exists() or target.is_symlink():
                    raise ManagedDownloadError('quarantine output collision')
                source.rename(target)
            _write(ready / 'manifest.json', raw)
            _fsync_dir(ready)
            self.owner._generations.prepare_for_quarantine()
            work_ids = {item.work_id for group in plan.groups for item in group.items}
            warning = False
            with ExitStack() as locks:
                for wid in sorted(work_ids):
                    locks.enter_context(self.owner.work_lock(wid))
                self._check()
                if self.owner._generations.state_snapshot()['revision'] != plan.state_revision:
                    raise ManagedDownloadError('quarantine snapshot changed')
                for item in (*keepers, *(item for item, _ in successful)):
                    self._verified_item(item)
                if final.exists() or final.is_symlink():
                    raise ManagedDownloadError('quarantine output collision')
                ready.rename(final)
                _fsync_dir(self.operations)
                self._verify_copies(manifest)
                manifest_sha = hashlib.sha256(raw).hexdigest()
                try:
                    state = self.owner._generations.commit_quarantine(
                        operation_id=operation_id, expected_revision=plan.state_revision,
                        manifest_sha256=manifest_sha, selection_sha256=selection_sha,
                        selected_pages=[(item.work_id, item.page - 1)
                                        for item, _ in successful],
                        mode=mode,
                    )
                except Exception:
                    observed = self.owner._generations.state_snapshot()
                    committed = observed['operations'].get(operation_id)
                    if (committed is None or committed['state'] != 'committed'
                            or committed['manifest_sha256'] != manifest_sha
                            or committed['selection_sha256'] != selection_sha):
                        raise
                    state = observed
                    warning = True
            if mode == 'move':
                # The index is durable and excludes every selected page before
                # the first physical rename. An interrupted relocation remains
                # 'relocating' and can only be recovered or completed explicitly.
                moved = []
                for index, (item, _) in enumerate(successful):
                    try:
                        self._relocate_verified_page(item, operation_id)
                    except Exception:
                        # The failing operation may have removed its source
                        # before reporting an error; never guess its status.
                        state = self.owner._generations.state_snapshot()
                        result = self._result(plan, operation_id, manifest, state)
                        statuses = tuple((page, '移動済み') for page in moved)
                        status = '移動状態を要確認'
                        try:
                            receipt, digest = self.owner._receipt_for_internal_proof(item.relative_receipt)
                            entry = receipt['files'][item.page - 1]
                            path = (self.owner.root / item.relative_receipt).parent / entry['name']
                            data = _read_bounded(path, MAX_PAGE_BYTES)
                            if (digest == item.receipt_sha256 and len(data) == item.file_size
                                    and hashlib.sha256(data).hexdigest() == item.image_sha256):
                                status = '元ファイルあり・移動未完了'
                        except Exception:
                            pass  # Preserve uncertainty if the source cannot be verified.
                        statuses += ((item, status),)
                        statuses += tuple((page, '未処理') for page, _ in successful[index + 1:])
                        return QuarantineResult(result.operation_id, result.committed, result.failed,
                                                result.state_revision, recovery_required=True,
                                                relocation_results=statuses)
                    moved.append(item)
                state = self.owner._generations.transition_quarantine(
                    operation_id, expected_revision=state['revision'], state='moved')
            warning = self._cleanup_empty(stage) or warning
            return self._result(plan, operation_id, manifest, state, warning=warning)

    @fenced_writer
    def restore(self, operation_id, *, expected_revision):
        """Recovery mechanism; callers must explicitly confirm restoration."""
        if type(operation_id) is not str or not _OPERATION.fullmatch(operation_id):
            raise ManagedDownloadError('quarantine operation rejected')
        with self._lock:
            self._check()
            state = self.owner._generations.state_snapshot()
            operation = state['operations'].get(operation_id)
            if (state['revision'] != expected_revision or operation is None
                    or operation['state'] not in ('committed', 'relocating', 'moved', 'restoring')):
                raise ManagedDownloadError('quarantine compare-and-swap rejected')
            manifest = self._manifest(operation_id, operation)
            moving = operation.get('mode') == 'move'

            def checked_receipt(item):
                receipt, digest = self.owner._receipt_for_internal_proof(item['relative_receipt'])
                if (digest != item['receipt_sha256'] or receipt['work_id'] != item['work_id']
                        or any(receipt['files'][item['page_no']][k] != item[k]
                               for k in ('sha256', 'bytes', 'format', 'width', 'height'))):
                    raise ManagedDownloadError('quarantine recovery receipt changed')
                return receipt

            with ExitStack() as locks:
                for wid in sorted({item['work_id'] for item in manifest['items']}):
                    locks.enter_context(self.owner.work_lock(wid))
                if moving:
                    self._verify_copies(manifest)
                    for item in manifest['items']:
                        checked_receipt(item)
                    # Cold copies keep committed records, not our transient staging directory.
                    self._prepare()
                if moving and operation['state'] != 'restoring':
                    state = self.owner._generations.transition_quarantine(
                        operation_id, expected_revision=expected_revision, state='restoring')
                for item in manifest['items']:
                    data = (_read_bounded(self.operations / operation_id / item['file'],
                                          MAX_PAGE_BYTES) if moving else
                            self.owner._read_saved_page_proof(
                                item['relative_receipt'], item['page_no'], item['receipt_sha256']))
                    if (len(data) != item['bytes']
                            or hashlib.sha256(data).hexdigest() != item['sha256']):
                        raise ManagedDownloadError('quarantine recovery proof changed')
                    if moving:
                        receipt = checked_receipt(item)
                        source = (self.owner.root / item['relative_receipt']).parent / receipt['files'][item['page_no']]['name']
                        _safe_path(source, file=True)
                        source_io = native_io_path(source)
                        if source_io.exists():
                            if _read_bounded(source, MAX_PAGE_BYTES) != data:
                                raise ManagedDownloadError('quarantine restoration collision')
                            continue
                        # Stage in the same managed volume and use Windows'
                        # no-overwrite rename. Never replace an unknown file.
                        stage = self.incomplete / ('restore-' + uuid4().hex)
                        _safe_path(stage, file=True)
                        _write(stage, data)
                        if _read_bounded(stage, MAX_PAGE_BYTES) != data or source_io.exists():
                            raise ManagedDownloadError('quarantine restoration collision')
                        _safe_path(source, file=True)
                        os.rename(native_io_path(stage), source_io)
                        _fsync_dir(source.parent)
                if moving:
                    # Restored files must match original receipt structure and
                    # content before the exclusion mask may be released.
                    for item in manifest['items']:
                        self.owner._receipt(item['relative_receipt'])
                self._check()
                return self.owner._generations.restore_quarantine(
                    operation_id, expected_revision=state['revision'] if moving else expected_revision)
