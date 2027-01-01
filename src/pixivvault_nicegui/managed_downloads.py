"""Isolated, authenticated original Pixiv artwork saving with verified receipts."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from functools import lru_cache
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import stat
import time
import zlib
from threading import Lock, RLock
from types import MappingProxyType
from uuid import uuid4

from PIL import Image

from .bookmark_remote_adapter import RemoteBookmark
from .pixiv_read_client import ArtworkDetailUnconfirmed, HTTPStatusRejected, IMAGE_LIMIT, read_saved_image
from .fs_paths import logical_path, native_io_path
from .image_budget import (
    MAX_ORIGINAL_PIXELS as MAX_PIXELS, MAX_PARALLEL_PIXELS,
    DimensionLimit, dimensions_ok, open_bounded_image,
)
from .job_service import JobCancelled
from .job_failure import JobFailure, job_failure_code


MARKER = ".pixivvault-managed-pixiv-downloads.json"
IDENTITY = {"application": "pixivvault-nicegui", "purpose": "managed-pixiv-originals", "version": 1}
MAX_PAGE_BYTES = IMAGE_LIMIT
MAX_TOTAL = 2 * 1024 * 1024 * 1024
MAX_PAGES = 1000
MAX_RECEIPT_BYTES = 512 * 1024
_MAX_SAVED_RECEIPTS = 1_000_000  # same ceiling as managed_generations._MAX_ENTRIES
# A work verified in full is trusted again for this long while its folder (listing, sizes, times) is
# unchanged. A rewrite that keeps size and time is not seen by that check, so every entry is verified
# in full again after this many seconds (spread +-25% per work so a big library does not expire at
# once), when the store is reopened, and always when the bytes are read (read_saved_page hashes them).
_RECEIPT_RECHECK_SECONDS = 1800.0
_ID = re.compile(r"[1-9][0-9]{0,19}\Z")
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_FILE = re.compile(r"page-([1-9][0-9]{0,3})\.(png|jpg|webp)\Z")


class ManagedDownloadError(JobFailure, ValueError):
    """Fixed public error text; never includes URLs or downloaded metadata."""


class _SaveStage(Enum):
    PREPARE = "prepare"
    RECORD_LOOKUP = "record_lookup"
    IDENTITY = "identity"
    REVISION_LOOKUP = "revision_lookup"
    PAGE_LOOKUP = "page_lookup"
    STAGING = "staging"
    ORIGINAL_REQUEST = "original_request"
    RESPONSE_VALIDATION = "response_validation"
    FIRST_WRITE = "first_write"
    PAGE_WRITE = "page_write"
    PROGRESS = "progress"
    VERIFICATION = "verification"
    PUBLICATION = "publication"


def _warn_save_failure(stage: _SaveStage, error: Exception) -> None:
    """One bounded terminal warning; no exception object, text, cause, payload or IDs."""
    try:
        from .job_service import JobRequestPaused, JobStorageError
        if type(stage) is not _SaveStage or isinstance(error, (JobCancelled, JobRequestPaused)):
            return
        from . import pixiv_read_client as read
        from .account_scope import AccountMismatch
        from .managed_network_stop_gate import (
            ManagedNetworkGateBusy, ManagedNetworkGateStorageError, ManagedNetworkStopped,
        )
        from .managed_network_stop_shared_scope import SharedGetOutcomeUncertain, SharedStopOwnerAbsent
        from .managed_network_stop_transport import StaleCredentialReader
        from .native_get_drain import NativeGetDrainInProgress
        from .preferences import PreferencesError

        # Exact identities only: a third-party subclass may expose arbitrary
        # class names or a status property backed by untrusted response data.
        status_types = (
            (HTTPStatusRejected, "HTTPStatusRejected"),
            (read.ArtworkNotFound, "ArtworkNotFound"),
            (read.AuthorNotFound, "AuthorNotFound"),
            (ManagedNetworkStopped, "ManagedNetworkStopped"),
        )
        allowed = (
            *status_types,
            (read.ReadDeadlineExceeded, "ReadDeadlineExceeded"),
            (read.ResponseRejected, "ResponseRejected"),
            (read.TransportFailed, "TransportFailed"),
            (read._InterruptedRead, "_InterruptedRead"),
            (read._PooledConnectionLost, "_PooledConnectionLost"),
            (read.ResponseLimitExceeded, "ResponseLimitExceeded"),
            (read.InvalidPayload, "InvalidPayload"),
            (read.DestinationRejected, "DestinationRejected"),
            (read.ApiRejected, "ApiRejected"),
            (read.AuthenticationMissing, "AuthenticationMissing"),
            (read.CookieSourceRejected, "CookieSourceRejected"),
            (read._ReadCookieAdvanced, "_ReadCookieAdvanced"),
            (AccountMismatch, "AccountMismatch"),
            (PreferencesError, "PreferencesError"),
            (StaleCredentialReader, "StaleCredentialReader"),
            (SharedGetOutcomeUncertain, "SharedGetOutcomeUncertain"),
            (SharedStopOwnerAbsent, "SharedStopOwnerAbsent"),
            (NativeGetDrainInProgress, "NativeGetDrainInProgress"),
            (read.ClientClosed, "ClientClosed"),
            (ManagedNetworkGateBusy, "ManagedNetworkGateBusy"),
            (ManagedNetworkGateStorageError, "ManagedNetworkGateStorageError"),
            (ManagedDownloadError, "ManagedDownloadError"),
            (JobStorageError, "JobStorageError"),
            (PermissionError, "PermissionError"),
            (FileNotFoundError, "FileNotFoundError"),
            (FileExistsError, "FileExistsError"),
            (TimeoutError, "TimeoutError"),
            (OSError, "OSError"),
            (ValueError, "ValueError"),
            (RuntimeError, "RuntimeError"),
            (TypeError, "TypeError"),
            (MemoryError, "MemoryError"),
        )
        kind = type(error)
        name = next((label for cls, label in allowed if kind is cls), "Unknown")
        # A STOP code can describe an existing gate, not a new wire response.
        has_status = any(kind is cls for cls, _ in status_types)
        status = getattr(error, "status_code", None) if has_status else None
        suffix = f" status={status}" if type(status) is int and 100 <= status <= 599 else ""
        logging.getLogger(__name__).warning("managed save failure stage=%s type=%s%s",
                                            stage.value, name, suffix)
    except Exception:
        # Diagnostics (including broken log handlers) cannot replace the failure.
        pass


class LegacyV5Uncertain(ManagedDownloadError):
    """A generationless index has no reliable witness of its latest state."""

    def __init__(self):
        super().__init__('保管領域の状態を確認できません（旧形式の判別不能）。バックアップから復元してください。')


class ManagedPageSelectionChanged(ManagedDownloadError):
    """The pinned selection no longer belongs to the current visible state."""


class ManagedPageQuarantined(ManagedPageSelectionChanged):
    """A verified current exclusion intentionally hides this original page."""


@dataclass(frozen=True)
class UnreadableManagedWork:
    work_id: str
    reason: str
    relative_receipt: str | None = None


_UNREADABLE_REASONS = frozenset({
    'ページ欠損',
    'ページ破損',
    '領収書欠損',
    '領収書破損',
    '領収書不整合',
    '保存フォルダ不整合',
    '保存ファイル不整合',
    '領収書検証失敗',
})


def _unreadable_reason(error: ManagedDownloadError) -> str:
    reason = getattr(error, 'failure_reason', None)
    if reason in _UNREADABLE_REASONS:
        return reason
    text = str(error)
    if text in ('managed storage link rejected', 'managed storage reparse point rejected',
                'managed directory rejected', 'managed file rejected'):
        return '保存ファイル不整合'
    if text in ('receipt location rejected', 'active receipt verification failed'):
        return '領収書不整合'
    return '領収書検証失敗'


def format_unreadable_managed_works_notice(
    unreadable: tuple[UnreadableManagedWork, ...], *, limit: int = 20
) -> str:
    """Fixed-format status text naming only count, work IDs and fixed reasons."""
    if not unreadable:
        return ''
    shown = '、'.join(
        f'{item.work_id}（{item.reason if item.reason in _UNREADABLE_REASONS else "領収書検証失敗"}）'
        for item in unreadable[:limit]
    )
    extra = f' ほか{len(unreadable) - limit}件' if len(unreadable) > limit else ''
    return f'読めない管理保存作品 {len(unreadable)}件を一覧から除きました: {shown}{extra}'


@dataclass(frozen=True)
class ManagedReceiptSnapshot:
    receipts: tuple
    source_pages: object
    work_tokens: object
    revision: str
    unreadable: tuple[UnreadableManagedWork, ...] = ()


def _startup_listing_pages(generations, rows, before, legacy_before):
    active = before['entries']
    legacy_excluded = legacy_before['exclusions'] if legacy_before is not None else {}
    pages, tokens = {}, {}
    empty_token = None
    for _, receipt, _ in rows:
        wid = receipt['work_id']
        hidden = _stand_in_pages(receipt)
        exclusions = before['exclusions'].get(wid, {})
        pages[wid] = tuple(n for n in range(receipt['page_count']) if n not in hidden
                           and str(n) not in exclusions and f"{wid}:{n+1}" not in legacy_excluded)
        if wid in active or exclusions:
            tokens[wid] = generations._work_token(before, wid)
        else:
            if empty_token is None:
                empty_token = generations._work_token(before, wid)
            tokens[wid] = empty_token
    return pages, tokens


def _discover_archives(storage, active, verification, *, listing=False):
    rows = storage.discover(active)
    if listing:
        if verification is not None:
            for relative, receipt, digest in rows:
                verification.observe_listing('image', receipt['work_id'], (relative, digest))
        from .author_zip_catalog import copy_receipt
        return tuple((rel, copy_receipt(receipt), digest) for rel, receipt, digest in rows)
    checked = []
    for relative, receipt, digest in rows:
        try:
            checked.append((relative, storage.external_receipt(receipt, digest, verify=True), digest))
        except (ValueError, OSError):
            storage.warnings[receipt['author_id']] = '保存先の一部の作品を確認できません。'
    rows = checked
    if verification is not None:
        # Discovery builds receipts from decoded members or matching archive
        # proofs. Do not undo a failed read of the very same generation.
        from .saved_media_guard import VERIFIED
        for relative, receipt, digest in rows:
            wid = receipt['work_id']
            generation = (relative, digest)
            if not verification.is_checked_generation('image', wid, generation):
                verification.mark('image', wid, VERIFIED, generation=generation)
    return rows


@dataclass(frozen=True)
class ManagedPageIdentity:
    work_id: str
    source_page_no: int
    source_page_count: int
    author_id: str
    relative_receipt: str
    receipt_sha256: str
    work_state_token: str


@lru_cache(maxsize=1024)
def _path_chain(absolute: str):
    # Cache only path construction, never a stat or a trust decision.
    # Key by exact spelling (Windows Path equality folds case).
    path = native_io_path(absolute)
    return (path, *path.parents)


def _safe_path(path: Path, *, file: bool = False) -> None:
    # Validate the same spelling used by filesystem I/O. Long native paths
    # still traverse every parent through lstat and retain the reparse fence.
    spelling = os.fspath(path)
    chain = _path_chain(spelling if os.path.isabs(spelling) else str(Path(path).absolute()))
    for item in chain:
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode):
            raise ManagedDownloadError("managed storage link rejected")
        if getattr(info, "st_file_attributes", 0) & 0x400:
            raise ManagedDownloadError("managed storage reparse point rejected")
        if item is chain[0] and file:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ManagedDownloadError("managed file rejected")
        elif not stat.S_ISDIR(info.st_mode):
            raise ManagedDownloadError("managed directory rejected")


def _write(path: Path, data: bytes) -> None:
    path = native_io_path(path)
    _safe_path(path.parent)
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _read_bounded(path: Path, limit: int) -> bytes:
    path = native_io_path(path)
    _safe_path(path, file=True)
    with path.open('rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size < 0 or info.st_size > limit:
            raise ManagedDownloadError('managed file rejected')
        data = stream.read(min(limit + 1, info.st_size + 1))
        if (len(data) > limit or len(data) != info.st_size
                or os.fstat(stream.fileno()).st_size != info.st_size):
            raise ManagedDownloadError('managed file rejected')
        return data


def _json_unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate key')
        result[key] = value
    return result


def _fsync_dir(path: Path) -> None:
    if os.name != "nt":
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _text(value: object, maximum: int, *, empty: bool = True) -> str:
    if (type(value) is not str or len(value) > maximum or (not empty and not value)
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ManagedDownloadError("artwork metadata rejected")
    return value


def _record(value: object, work_id: str) -> RemoteBookmark:
    if not isinstance(value, RemoteBookmark) or value.remote_id != work_id or value.kind != "illustration":
        raise ManagedDownloadError("artwork record rejected")
    if (not _ID.fullmatch(value.author_id) or type(value.illustration_type) is not int
            or value.illustration_type not in (0, 1)
            or type(value.page_count) is not int or not 1 <= value.page_count <= MAX_PAGES
            or value.page_count_known is not True or type(value.x_restrict) is not int
            or value.x_restrict not in (0, 1, 2)
            or (value.bookmark_count is not None
                and (type(value.bookmark_count) is not int or value.bookmark_count < 0))):
        raise ManagedDownloadError("artwork record rejected")
    _text(value.title, 256)
    _text(value.author_name, 256)
    _text(value.created_at, 128)
    if type(value.tags) is not tuple or len(value.tags) > 100:
        raise ManagedDownloadError("artwork metadata rejected")
    for tag in value.tags:
        _text(tag, 128)
    return value


# A fixed 1x1 PNG: its digest identifies a stand-in even when no quarantine store is bound.
_STAND_IN = bytes.fromhex('89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de0000000c49444154789c63606060000000040001f61738550000000049454e44ae426082')
_STAND_IN_SHA = hashlib.sha256(_STAND_IN).hexdigest()


def _external_page(owner, relative, digest, number):
    """Resolve a listed page against the current generation and visibility fences."""
    from .saved_media_guard import require_media_ready
    match = re.fullmatch(r'author-zip/work-([1-9][0-9]{0,19})-[a-f0-9]{32}/receipt[.]json', relative)
    storage = owner.author_storage
    row = storage.external.get(match[1]) if match else None
    if (owner.closed or row is None or (row[0], row[2]) != (relative, digest)
            or type(number) is not int or not 0 <= number < row[1]['page_count']):
        raise ManagedDownloadError('original page unavailable')
    wid = row[1]['work_id']
    require_media_ready(owner, 'image', wid, generation=(relative, digest))
    state = owner._generations.state_snapshot(recover=False)
    if wid in state['entries'] or storage.author_held(row[1]['author_id']):
        raise ManagedPageSelectionChanged('original listing changed')
    if state['operations'] or state['exclusions']:
        owner._generations.assert_page_visible(wid, number, recover=False)
    if owner.legacy_quarantine is not None and number in owner.legacy_quarantine.excluded_pages(wid, recover=False):
        raise ManagedPageQuarantined('managed page is quarantined')
    binding = storage.external_bindings.get((row[1]['author_id'], digest))
    if binding is None:
        raise ManagedPageSelectionChanged('original listing changed')
    if binding.proofs.get(number, {}).get('sha256') == _STAND_IN_SHA:
        raise ManagedPageQuarantined('managed page is quarantined')
    return row[1], binding


def _stand_in_pages(receipt) -> frozenset:
    """Pages that hold only the stand-in of an emptied page: never visible."""
    return frozenset(index for index, entry in enumerate(receipt['files'])
                     if entry['sha256'] == _STAND_IN_SHA)


def _purged_stand_in() -> bytes:
    """Smallest valid image for a page that was emptied from the trash.

    The page stays excluded (hidden) and unrecoverable; the stand-in only keeps
    the immutable receipt structurally complete without fetching the page again.
    """
    return _STAND_IN


def _image(data: bytes) -> tuple[str, str, int, int]:
    if type(data) is not bytes or not data:
        raise ManagedDownloadError("image size rejected", reason_code="image_format_invalid")
    if len(data) > MAX_PAGE_BYTES:
        raise ManagedDownloadError("image size rejected", reason_code="image_size_limit")
    try:
        formats = ("PNG", "JPEG", "WEBP")
        with open_bounded_image(data, formats=formats, max_pixels=MAX_PIXELS) as image:
            kind = image.format
            width, height = image.size
            if kind not in formats or getattr(image, "n_frames", 1) != 1:
                raise ManagedDownloadError("image format rejected", reason_code="image_format_invalid")
            image.verify()
        with open_bounded_image(data, formats=formats, max_pixels=MAX_PIXELS) as image:
            if image.size != (width, height) or image.format != kind:
                raise ManagedDownloadError("image format rejected", reason_code="image_format_invalid")
            # Decode every scan, but avoid materializing a full-size JPEG just
            # to validate it. The file and receipt retain original bytes/size.
            if kind == "JPEG" and width * height > MAX_PARALLEL_PIXELS:
                image.draft(None, (max(1, width // 8), max(1, height // 8)))
            decode_size = image.size
            image.load()
            if image.size != decode_size:
                raise ManagedDownloadError("image format rejected", reason_code="image_format_invalid")
    except ManagedDownloadError:
        # ValueError below also matches our error: preserve the explicit reason.
        raise
    except (DimensionLimit, Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ManagedDownloadError("image format rejected", reason_code="image_size_limit") from None
    except (OSError, ValueError, SyntaxError, OverflowError):
        raise ManagedDownloadError("image format rejected", reason_code="image_format_invalid") from None
    return {"PNG": ("png", "png"), "JPEG": ("jpg", "jpeg"), "WEBP": ("webp", "webp")}[kind] + (width, height)


from .managed_root_writer import bootstrap_fenced_init


class ManagedPixivDownloads:
    author_storage = None
    _verify_cache_writable = True

    def author_binding(self, receipt, digest):
        if self.author_storage is not None:
            return self.author_storage.binding(receipt['author_id'], digest)
        return None

    @bootstrap_fenced_init
    def __init__(self, root: Path, client, *, resolve_record):
        self.root = Path(root)
        if not self.root.is_absolute() or self.root.parent == self.root:
            raise ManagedDownloadError("managed root must be an absolute subdirectory")
        _safe_path(self.root)
        self.root = logical_path(native_io_path(self.root).resolve())
        self.client = client
        if not callable(resolve_record):
            raise ManagedDownloadError("artwork resolver required")
        self.resolve_record = resolve_record
        self.closed = False
        self.legacy_quarantine = None
        self._writer = Lock()
        self._writer_active = False
        self._page_writer = Lock()
        self._work_locks_guard = Lock()
        self._work_locks: dict[str, RLock] = {}
        marker = native_io_path(self.root / MARKER)
        if native_io_path(self.root).exists():
            if tuple(native_io_path(self.root).iterdir()) and not marker.is_file():
                raise ManagedDownloadError("foreign managed root rejected")
        else:
            native_io_path(self.root).mkdir(parents=True)
        _safe_path(self.root)
        if marker.exists():
            _safe_path(marker, file=True)
            try:
                if json.loads(_read_bounded(marker, 4096), object_pairs_hook=_json_unique) != IDENTITY:
                    raise ManagedDownloadError("managed marker rejected")
            except (OSError, UnicodeError, ValueError, RecursionError):
                raise ManagedDownloadError("managed marker rejected") from None
        else:
            from .managed_generations import _index_creation_guard
            with _index_creation_guard(self.root):
                _write(marker, json.dumps(IDENTITY, sort_keys=True).encode("utf-8"))
        from .managed_generations import ManagedGenerations, _index_creation_guard, reject_uncertain_old_v5
        reject_uncertain_old_v5(self.root)
        self.outputs = self.root / "outputs"
        self.incomplete = self.root / 'incomplete'
        self.generation_outputs = self.root / 'generations'
        folders = (self.outputs, self.incomplete, self.generation_outputs)
        if any(not native_io_path(folder).is_dir() for folder in folders):
            ManagedGenerations._verify_before_directory_creation(self.root)
            with _index_creation_guard(self.root) as reserved:
                ManagedGenerations._verify_before_directory_creation(self.root, reserved=reserved)
                for folder in folders:
                    _safe_path(folder)
                    native_io_path(folder).mkdir(exist_ok=True)
                    _safe_path(folder)
        else:
            for folder in folders:
                _safe_path(folder)
        self._generations = ManagedGenerations(self.root)
        from .managed_quarantine import ManagedQuarantine
        self.quarantine = ManagedQuarantine(self)

    def work_lock(self, work_id: str) -> RLock:
        """Shared per-work lock for acceptance and active-generation publication."""
        if type(work_id) is not str or not _ID.fullmatch(work_id):
            raise ManagedDownloadError('managed work lock identity rejected')
        with self._work_locks_guard:
            lock = self._work_locks.get(work_id)
            if lock is None:
                lock = RLock()
                self._work_locks[work_id] = lock
            return lock

    @property
    def storage_path(self) -> Path:
        return self.root / "jobs.sqlite3"

    def close(self) -> None:
        self.flush_verify_cache()
        self.closed = True

    def _verify_cache_paths(self) -> tuple[Path, Path]:
        from .startup_verify_cache import RECEIPT_VERIFY_CACHE_FILE, RECEIPT_VERIFY_CACHE_TMP
        return self.root / RECEIPT_VERIFY_CACHE_FILE, self.root / RECEIPT_VERIFY_CACHE_TMP

    def _ensure_disk_verify_cache(self) -> dict[str, dict]:
        loaded = self.__dict__.get('_disk_verify_cache')
        if loaded is None:
            from .startup_verify_cache import load_verify_cache
            cache_path, _ = self._verify_cache_paths()
            loaded = load_verify_cache(cache_path)
            self.__dict__['_disk_verify_cache'] = loaded
        return loaded

    def _record_disk_verify_entry(self, relative: str, digest: str, folder_sig, bound_sig) -> None:
        if folder_sig is None or bound_sig is None:
            return
        from .startup_verify_cache import build_receipt_cache_entry
        disk = self._ensure_disk_verify_cache()
        entry = build_receipt_cache_entry(
            receipt_sha256=digest, folder_sig=folder_sig, bound_sig=bound_sig,
        )
        if disk.get(relative) != entry:
            disk[relative] = entry
            self.__dict__['_verify_cache_dirty'] = True

    def flush_verify_cache(self) -> bool:
        """Persist verified receipt cache entries when writable and dirty."""
        if not getattr(self, '_verify_cache_writable', True):
            return False
        if not self.__dict__.get('_verify_cache_dirty', False):
            return False
        disk = self.__dict__.get('_disk_verify_cache')
        if not isinstance(disk, dict):
            return False
        from .startup_verify_cache import save_verify_cache
        cache_path, tmp_path = self._verify_cache_paths()
        saved = save_verify_cache(cache_path, tmp_path, dict(disk))
        if saved:
            self.__dict__['_verify_cache_dirty'] = False
        return saved

    def _bound_signature(self, receipt: dict, digest: str):
        """Conservative file stat signature for author_storage bound pages, or () if unbound."""
        if self.author_storage is None:
            return ()
        try:
            binding = self.author_binding(receipt, digest)
        except Exception:
            return None
        if not binding:
            return ()
        entries = receipt.get('files')
        if type(entries) is not list or len(binding[1]) != len(entries):
            return None
        from .startup_verify_cache import file_stat_tuple
        items = []
        archive = len(binding) == 2 and binding[0].lower().endswith('.zip')
        stat_info = None
        for idx, member in enumerate(binding[1]):
            if member is None:
                continue
            try:
                # location validates each member. file_stat_tuple checks the
                # complete path; linked pairs need their extra ownership check.
                source = (self.author_storage.location(binding, idx) if len(binding) == 2
                          else self.author_storage.checked_location(binding, idx))
            except Exception:
                return None
            # A ZIP binding has one physical file, even for a multi-page
            # work. Keep each member in the signature, stat its container once.
            if not archive or stat_info is None:
                stat_info = file_stat_tuple(source)
                if stat_info is None:
                    return None
            row = [idx, binding[0], member, str(source), stat_info[0], stat_info[1], stat_info[2]]
            if len(binding) == 3:
                try:
                    master = self.author_storage.location(binding[2], idx)
                except Exception:
                    return None
                m_stat = file_stat_tuple(master)
                if m_stat is None:
                    return None
                row.extend((str(master), m_stat[0], m_stat[1], m_stat[2]))
            items.append(tuple(row))
        return tuple(items)

    def has_decoded_receipt(self, relative: str, digest: str) -> bool:
        """Check the process-local proof created by full receipt verification."""
        cached = getattr(self, '_receipt_cache', {}).get(relative)
        if cached is None or cached[2] != digest:
            return False
        return bool(cached[5]) if len(cached) >= 6 else bool(cached[3])

    def _receipt(self, relative: str, *, verify_pages: bool = True, progress=None, recover=True,
                 use_cache: bool = True, persist_cache: bool = False, _startup_scan: bool = False,
                 _internal_proof: bool = False):
        from .saved_media_guard import require_media_ready, verification_state, VERIFIED
        verification = verification_state(self)
        if verification is not None:
            verification.require_available()
        match_work = (re.fullmatch(r'(?:outputs|generations|author-zip)/work-([1-9][0-9]{0,19})-[a-f0-9]{32}/receipt[.]json', relative)
                      if isinstance(relative, str) else None)
        wid = match_work[1] if match_work else None
        if wid is not None and not verify_pages and not (_startup_scan or _internal_proof):
            require_media_ready(self, 'image', wid)

        def checked(receipt, digest):
            state = verification_state(self)
            if not verify_pages and wid is not None and not (_startup_scan or _internal_proof):
                require_media_ready(self, 'image', wid, generation=(relative, digest))
            if verify_pages and state is not None and wid is not None and receipt.get('work_id') == wid:
                state.finish_pending('image', wid, (relative, digest), VERIFIED)
            return receipt, digest

        if self.author_storage and relative.startswith('author-zip/'):
            match = re.fullmatch(r'author-zip/work-([1-9][0-9]{0,19})-[a-f0-9]{32}/receipt\.json', relative)
            if not match:
                raise ManagedDownloadError('invalid archive reference')
            wid = match[1]
            current = self.author_storage.external.get(wid)
            if current is None or current[0] != relative or self._generations.current(wid) is not None:
                raise ManagedDownloadError('author ZIP changed')
            _, receipt, digest = current
            binding = self.author_binding(receipt, digest)
            if not binding:
                raise ManagedDownloadError('author ZIP changed')
            receipt = self.author_storage.external_receipt(receipt, digest, verify=verify_pages)
            return checked(receipt, digest)
        receipt, digest, _, _ = self._verify_receipt(
            relative, verify_pages=verify_pages, progress=progress, recover=recover,
            allow_missing_pages=False, use_cache=use_cache, persist_cache=persist_cache,
        )
        return checked(receipt, digest)

    def _receipt_for_internal_proof(self, relative, *, recover=True):
        """Read receipt metadata for internal preservation, never for publication.

        Callers must verify their own receipt identity and any bytes they use.
        A failed startup still stops dependent operations.
        """
        return self._receipt(relative, verify_pages=False, recover=recover, _internal_proof=True)

    def _verify_receipt(self, relative: str, *, verify_pages: bool = True, progress=None,
                        recover=True, allow_missing_pages: bool = False,
                        use_cache: bool = True, persist_cache: bool = False):
        pieces = relative.split("/")
        if (len(pieces) != 3 or pieces[0] not in ("outputs", "generations")
                or pieces[2] != "receipt.json"
                or not re.fullmatch(r"work-[1-9][0-9]{0,19}-[0-9a-f]{32}", pieces[1])):
            raise ManagedDownloadError("receipt location rejected")
        folder = native_io_path(self.root / pieces[0] / pieces[1])
        # A work whose folder (listing, sizes, times) and receipt digest are unchanged since full
        # verification is not read, hashed and decoded again. Any change to the folder, its receipt,
        # a page, or author_storage bindings forces a full verification. Quarantined pages are never cached.
        cache = self.__dict__.setdefault('_receipt_cache', {})
        folder_sig = None if allow_missing_pages else self._receipt_signature(folder)
        preloaded_raw = None
        preloaded_digest = None
        preloaded_receipt = None
        preloaded_bound_sig = None
        if use_cache and not allow_missing_pages and folder_sig is not None:
            path = folder / "receipt.json"
            try:
                # _read_bounded checks the file and every parent before open.
                preloaded_raw = _read_bounded(path, MAX_RECEIPT_BYTES)
                if 0 < len(preloaded_raw) <= MAX_RECEIPT_BYTES:
                    preloaded_digest = hashlib.sha256(preloaded_raw).hexdigest()
                    preloaded_receipt = json.loads(preloaded_raw, object_pairs_hook=_json_unique)
                    if isinstance(preloaded_receipt, dict):
                        preloaded_bound_sig = self._bound_signature(preloaded_receipt, preloaded_digest)
            except Exception:
                preloaded_raw = preloaded_digest = preloaded_receipt = preloaded_bound_sig = None
            if preloaded_digest is not None and preloaded_bound_sig is not None:
                full_sig = (folder_sig, preloaded_bound_sig)
                cached = cache.get(relative)
                if (cached is not None and cached[0] == full_sig and cached[2] == preloaded_digest
                        and (cached[3] or not verify_pages)
                        and time.monotonic() - cached[4] < _RECEIPT_RECHECK_SECONDS * (0.75 + zlib.crc32(relative.encode()) % 500 / 1000)):
                    if persist_cache and cached[3]:
                        self._record_disk_verify_entry(relative, preloaded_digest, folder_sig, preloaded_bound_sig)
                    if verify_pages and progress is not None:
                        progress(len(preloaded_receipt['files']), len(preloaded_receipt['files']))
                    return preloaded_receipt, preloaded_digest, frozenset(), None
                # Fall back to conservative persistent verification cache across restarts.
                from .startup_verify_cache import receipt_cache_matches
                disk_entry = self._ensure_disk_verify_cache().get(relative)
                if (receipt_cache_matches(
                        disk_entry,
                        receipt_sha256=preloaded_digest,
                        folder_sig=folder_sig,
                        bound_sig=preloaded_bound_sig)
                        and preloaded_receipt.get('work_id') == pieces[1].split('-')[1]
                        and isinstance(preloaded_receipt.get('files'), list)
                        and len(preloaded_receipt['files']) == preloaded_receipt.get('page_count')):
                    file_sizes = {name: size for name, size, _, _ in folder_sig[1]}
                    bound_indices = {row[0] for row in preloaded_bound_sig}
                    expected_local = {'receipt.json'} | {
                        entry['name'] for idx, entry in enumerate(preloaded_receipt['files'])
                        if idx not in bound_indices and isinstance(entry, dict) and isinstance(entry.get('name'), str)
                    }
                    sizes_ok = (set(file_sizes) == expected_local and all(
                        idx in bound_indices or (isinstance(entry, dict) and file_sizes.get(entry.get('name')) == entry.get('bytes'))
                        for idx, entry in enumerate(preloaded_receipt['files'])
                    ))
                    if sizes_ok:
                        if len(cache) >= 250_000:
                            cache.clear()
                        # Persistent hit proves prior full verification, not in-process decode.
                        cache[relative] = (full_sig, preloaded_raw, preloaded_digest, True, time.monotonic(), False)
                        if verify_pages and progress is not None:
                            progress(len(preloaded_receipt['files']), len(preloaded_receipt['files']))
                        return preloaded_receipt, preloaded_digest, frozenset(), None
        _safe_path(folder)
        path = folder / "receipt.json"
        _safe_path(path, file=True)
        reason = '領収書検証失敗'
        stage = 'receipt'
        try:
            raw = preloaded_raw if preloaded_raw is not None else _read_bounded(path, MAX_RECEIPT_BYTES)
            reason = '領収書破損'
            if not 0 < len(raw) <= MAX_RECEIPT_BYTES:
                raise ValueError()
            receipt = json.loads(raw, object_pairs_hook=_json_unique)
            required = {'version', 'source', 'work_id', 'author_id', 'author_name',
                                'title', 'tags', 'created_at', 'saved_at', 'illustration_type',
                                'x_restrict', 'page_count', 'files'}
            if (not required <= set(receipt) <= required | {'bookmark_count', 'generation'}
                    or ('generation' in receipt and (type(receipt['generation']) is not int
                                                     or receipt['generation'] < 1))
                    or (receipt.get('bookmark_count') is not None
                        and (type(receipt['bookmark_count']) is not int or receipt['bookmark_count'] < 0))):
                raise ValueError()
            entries = receipt["files"]
            if (type(receipt) is not dict or type(receipt.get("version")) is not int
                    or receipt.get("version") != 1
                    or receipt.get("source") != "pixiv-original"
                    or receipt.get("work_id") != pieces[1].split("-")[1]
                    or type(receipt.get("page_count")) is not int
                    or not 1 <= receipt["page_count"] <= MAX_PAGES
                    or type(entries) is not list or len(entries) != receipt["page_count"]
                    or type(receipt['author_id']) is not str or not _ID.fullmatch(receipt["author_id"])
                    or type(receipt["illustration_type"]) is not int
                    or receipt["illustration_type"] not in (0, 1)
                    or type(receipt["x_restrict"]) is not int or receipt["x_restrict"] not in (0, 1, 2)
                    or type(receipt["tags"]) is not list or len(receipt["tags"]) > 100):
                raise ValueError()
            for key, limit in (("title", 256), ("author_name", 256), ("created_at", 128), ("saved_at", 64)):
                _text(receipt[key], limit)
            for tag in receipt["tags"]:
                _text(tag, 128)
            if datetime.fromisoformat(receipt["saved_at"]).tzinfo is None:
                raise ValueError()
            # Only a v4 move's exact receipt/page proof may replace a missing
            # physical source. Other missing pages still fail the receipt.
            relocated = None
            missing_pages = set()
            expected_names = {"receipt.json"}
            binding = self.author_binding(receipt, hashlib.sha256(raw).hexdigest())
            if binding and len(binding[1]) != len(entries):
                raise ValueError('archive page count changed')
            published = set()
            for index, entry in enumerate(entries, 1):
                stage = 'receipt'
                reason = '領収書破損'
                if type(entry) is not dict or set(entry) != {"name", "bytes", "sha256", "format", "width", "height"}:
                    raise ValueError()
                name = entry["name"]
                match = _FILE.fullmatch(name)
                if (match is None or int(match[1]) != index
                        or type(entry['format']) is not str or entry["format"] not in ("png", "jpeg", "webp")
                        or match[2] != {"png": "png", "jpeg": "jpg", "webp": "webp"}[entry["format"]]
                        or type(entry["bytes"]) is not int or not 0 < entry["bytes"] <= MAX_PAGE_BYTES
                        or not dimensions_ok(entry["width"], entry["height"], max_pixels=MAX_PIXELS)
                        or not isinstance(entry["sha256"], str) or not _SHA.fullmatch(entry["sha256"])):
                    raise ValueError()
                item = folder / name
                expected_names.add(name)
                stage = 'page_path'
                reason = '保存ファイル不整合'
                _safe_path(item, file=True)
                if binding and binding[1][index-1] is not None:
                    published.add(name)
                    source = self.author_storage.checked_location(binding, index-1)
                    stage = 'page_read'
                    reason = 'ページ破損'
                    try:
                        source.lstat()
                    except FileNotFoundError:
                        # The committed receipt still proves ownership when
                        # its ordinary author ZIP/folder output has been moved.
                        # A linked bookmark's two-sided proof is different and
                        # must not be treated as a repairable missing page.
                        if not allow_missing_pages or len(binding) != 2:
                            raise
                        missing_pages.add(index - 1)
                        if progress is not None:
                            progress(index, len(entries))
                        continue
                    if verify_pages:
                        data = self.author_storage.read(binding, index-1, entry)
                        if _image(data)[1:] != (entry["format"], entry["width"], entry["height"]):
                            raise ValueError()
                        if progress is not None:
                            progress(index, len(entries))
                    continue
                try:
                    native_io_path(item).lstat()
                    exists = True
                except FileNotFoundError:
                    exists = False
                proof = None
                if not exists:
                    if relocated is None:
                        try:
                            relocated = self._generations.relocation_proofs(recover=recover)
                        except LegacyV5Uncertain:
                            raise
                        except (OSError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
                            failure = ManagedDownloadError("saved receipt verification failed")
                            failure.work_id = pieces[1].split("-")[1]
                            failure.relative_receipt = relative
                            failure.store_level = True
                            raise failure from None
                    proof = relocated.get((relative, index - 1))
                    if proof is None:
                        if not allow_missing_pages:
                            reason = 'ページ欠損'
                            raise ValueError()
                        missing_pages.add(index - 1)
                    elif any(proof['item'][key] != entry[key]
                             for key in ('sha256', 'bytes', 'format', 'width', 'height')):
                        reason = 'ページ欠損'
                        raise ValueError()
                        raise ValueError()
                if verify_pages:
                    if progress is not None:progress(index-1,len(entries))
                    # A purged relocation keeps its manifest/receipt identity but
                    # its bytes were destroyed on purpose (empty trash).
                    if exists or (proof is not None and proof['state'] != 'purged'):
                        stage = 'page_read' if exists else 'relocated_page_read'
                        reason = 'ページ破損'
                        data = (_read_bounded(item, MAX_PAGE_BYTES) if exists else
                                _read_bounded(proof['path'], MAX_PAGE_BYTES))
                        if (len(data) != entry["bytes"] or hashlib.sha256(data).hexdigest() != entry["sha256"]
                                or _image(data)[1:] != (entry["format"], entry["width"], entry["height"])):
                            raise ValueError()
                    if progress is not None:progress(index,len(entries))
            stage = 'receipt'
            reason = '領収書破損'
            if sum(entry["bytes"] for entry in entries) > MAX_TOTAL:
                raise ValueError()
            stage = 'folder'
            actual_names = {item.name for item in folder.iterdir()}
            if actual_names - expected_names:
                reason = '保存フォルダ不整合'
                raise ValueError()
            absent = expected_names - actual_names
            allowed_absent = {
                entries[number]["name"] for path, number in (relocated or {})
                if path == relative
            }
            missing_names = {entries[number]["name"] for number in missing_pages}
            if not missing_names <= absent or not absent <= (allowed_absent | missing_names | published):
                # This also catches an unexpected vanished page even when
                # another page has a valid relocation proof.
                reason = 'ページ欠損'
                raise ValueError()
            digest = hashlib.sha256(raw).hexdigest()
            if not allow_missing_pages and folder_sig is not None and relocated is None:
                bound_sig = self._bound_signature(receipt, digest)
                if bound_sig is not None:
                    if len(cache) >= 250_000:
                        cache.clear()
                    cache[relative] = ((folder_sig, bound_sig), raw, digest, bool(verify_pages),
                                       time.monotonic(), bool(verify_pages))
                    if verify_pages and persist_cache:
                        self._record_disk_verify_entry(relative, digest, folder_sig, bound_sig)
            return receipt, digest, frozenset(missing_pages), relocated
        except LegacyV5Uncertain:
            raise
        except ManagedDownloadError as exc:
            if (type(exc) is not ManagedDownloadError or getattr(exc, 'store_level', False)
                    or str(exc) not in ('managed file rejected', 'managed storage link rejected',
                                        'managed storage reparse point rejected', 'managed directory rejected')):
                raise
            reason = '保存ファイル不整合'
            failure = ManagedDownloadError("saved receipt verification failed")
            failure.work_id = pieces[1].split("-")[1]
            failure.relative_receipt = relative
            failure.failure_reason = reason
            raise failure from None
        except (OSError, KeyError, TypeError, ValueError, OverflowError, RecursionError) as exc:
            if isinstance(exc, FileNotFoundError):
                if stage == 'receipt':
                    reason = '領収書欠損'
                elif stage == 'page_read':
                    reason = 'ページ欠損'
            failure = ManagedDownloadError("saved receipt verification failed")
            # The text stays fixed; these name the work so one damaged work can be found and
            # repaired instead of the whole catalog simply failing.
            failure.work_id = pieces[1].split("-")[1]
            failure.relative_receipt = relative
            failure.failure_reason = reason
            if isinstance(exc, OSError) and not isinstance(exc, (FileNotFoundError, NotADirectoryError)):
                failure.store_level = True
                failure.verification_timeout = isinstance(exc, TimeoutError)
                failure.verification_permission = isinstance(exc, PermissionError)
            raise failure from None

    @staticmethod
    def _receipt_signature(folder):
        """Conservative identity of one work folder: dir mtime plus each regular child's name, size, time and inode."""
        from .startup_verify_cache import folder_stat_signature
        return folder_stat_signature(folder)

    def _legacy_receipts(self) -> tuple[tuple[str, dict, str], ...]:
        if self.closed:
            raise ManagedDownloadError('managed download is closed')
        _safe_path(self.outputs)
        found = []
        seen = set()
        folders = []
        for folder in native_io_path(self.outputs).iterdir():
            if len(folders) >= _MAX_SAVED_RECEIPTS:
                raise ManagedDownloadError('saved receipt limit exceeded')
            folders.append(folder)
        for folder in sorted(folders):
            if not re.fullmatch(r'work-[1-9][0-9]{0,19}-[0-9a-f]{32}', folder.name):
                raise ManagedDownloadError('completed storage structure rejected')
            _safe_path(folder)
            relative = f"outputs/{folder.name}/receipt.json"
            receipt, digest = self._receipt(relative)
            if receipt['work_id'] in seen:
                raise ManagedDownloadError('duplicate completed artwork rejected')
            seen.add(receipt['work_id'])
            found.append((relative, receipt, digest))
        return tuple(found)

    def saved_receipts_with_dates(self, *, verify_pages=True, progress=None,
                                  use_cache: bool = True, persist_cache: bool = False) -> tuple[tuple[str, dict, str, str | None], ...]:
        """Fully verified active receipts with dates from the same index read.

        The generation index can select a legacy v1 output or a newer
        completed generation. Every selected receipt and all pages are verified
        before entering a published catalog. Unpointed generations are inert.
        """
        if self.closed:
            raise ManagedDownloadError('managed download is closed')
        active = self._generations.entries()
        if len(active) > _MAX_SAVED_RECEIPTS:
            raise ManagedDownloadError('saved receipt limit exceeded')
        result = []
        for wid, entry in sorted(active.items()):
            if type(entry) is not dict or wid != entry.get('work_id'):
                raise ManagedDownloadError('active receipt index rejected')
            relative = entry.get('relative_receipt')
            receipt, digest = self._receipt(relative, verify_pages=verify_pages,
                                             use_cache=use_cache, persist_cache=persist_cache,
                                             **({'progress':progress} if progress is not None else {}))
            if receipt['work_id'] != wid or digest != entry.get('sha256'):
                raise ManagedDownloadError('active receipt verification failed')
            value = entry.get('update_date')
            date = value if type(value) is str and value else None
            result.append((relative, receipt, digest, date))
        if verify_pages and persist_cache:
            self.flush_verify_cache()
        return tuple(result)

    def verified_saved_receipt(self, work_id: str, *, verify_pages: bool = True) -> tuple[str, dict, str, str | None, str | None] | None:
        """Verify one active receipt for scheduler reconciliation without a full rescan."""
        if (self.closed or type(work_id) is not str or not _ID.fullmatch(work_id)
                or type(verify_pages) is not bool):
            raise ManagedDownloadError('managed receipt lookup rejected')
        entry = self._generations.current(work_id)
        if entry is None:
            if self.author_storage and work_id in self.author_storage.external:
                relative = self.author_storage.external[work_id][0]
                receipt, digest = self._receipt(relative, verify_pages=verify_pages)
                return relative, receipt, digest, None, None
            return None
        relative = entry.get('relative_receipt')
        receipt, digest = self._receipt(relative, verify_pages=verify_pages)
        if receipt['work_id'] != work_id or digest != entry.get('sha256'):
            raise ManagedDownloadError('active receipt verification failed')
        value = entry.get('update_date')
        date = value if type(value) is str and value else None
        fingerprint = entry.get('accepted_fingerprint')
        if fingerprint is not None and (type(fingerprint) is not str or not re.fullmatch(r'[a-f0-9]{64}', fingerprint)):
            raise ManagedDownloadError('active receipt fingerprint rejected')
        return relative, receipt, digest, date, fingerprint

    def _receipt_with_repair_status(self, relative, work_id, exclusions):
        """Return the active receipt and whether it has all required pages."""
        try:
            receipt, digest = self._receipt(relative)
            return receipt, digest, True
        except ManagedDownloadError as error:
            if (type(error) is not ManagedDownloadError or getattr(error, 'store_level', False)
                    or getattr(error, 'failure_reason', None) != 'ページ欠損'):
                raise
            receipt, digest, missing, relocated = self._verify_receipt(
                relative, allow_missing_pages=True)
            if (not missing or any(str(page) in exclusions for page in missing)
                    or any(proof['item']['work_id'] == work_id and proof['state'] != 'purged'
                           for proof in (relocated or {}).values())):
                raise
            return receipt, digest, False

    def _exclusion_repair_snapshot(self, record, previous, token):
        """Only the non-excluded holes of this exact generation may be repaired."""
        relative, receipt, digest = previous
        state = self._generations.state_snapshot(recover=False)
        wid = record.remote_id
        if (self._generations._work_token(state, wid) != token
                or receipt['author_id'] != record.author_id
                or receipt['illustration_type'] != record.illustration_type
                or receipt['page_count'] != record.page_count):
            raise ManagedDownloadError('quarantine repair generation changed')
        _, current, missing, _ = self._verify_receipt(
            relative, allow_missing_pages=True, recover=False)
        excluded = state['exclusions'][wid]
        if (current != digest or not missing or any(str(n) in excluded for n in missing)):
            raise ManagedDownloadError('quarantine repair receipt changed')
        purged_moves = self.quarantine.verify_repair_exclusions(state, relative, receipt, digest)
        return missing, purged_moves

    def saved_receipt_for_diff(self, work_id: str):
        """Verify an active receipt, allowing proven absent, non-excluded pages."""
        with self.work_lock(work_id):
            state = self._generations.state_snapshot()
            entry = state['entries'].get(work_id)
            if entry is None:
                return None
            relative = entry['relative_receipt']
            receipt, digest, present = self._receipt_with_repair_status(
                relative, work_id, state['exclusions'].get(work_id, {}))
            if receipt['work_id'] != work_id or digest != entry['sha256']:
                raise ManagedDownloadError('active receipt verification failed')
            return (relative, receipt, digest, entry.get('update_date') or None,
                    entry.get('accepted_fingerprint'), present)

    def saved_receipts_tolerant(self, *, verify_pages=False) -> tuple[tuple[tuple[str, dict, str], ...], int]:
        """Per-work read for background readers: a broken work is left out, not fatal.

        Returns (rows, skipped). Every row is still a verified active receipt; only
        the index itself failing to read raises. Not a published catalog snapshot.
        """
        if self.closed:
            raise ManagedDownloadError('managed download is closed')
        rows, skipped = [], 0
        for wid in sorted(self._generations.entries()):
            try:
                found = self.verified_saved_receipt(wid, verify_pages=verify_pages)
            except Exception:
                skipped += 1
                continue
            if found is not None:
                rows.append((found[0], found[1], found[2]))
        if self.author_storage:
            rows.extend(_discover_archives(self.author_storage, self._generations.entries(), None))
        return tuple(rows), skipped

    def saved_receipts(self, *, verify_pages=True, progress=None) -> tuple[tuple[str, dict, str], ...]:
        """Explicit full verification. Pinned page reads keep their cheap receipt proof."""
        if verify_pages:
            self.__dict__.get('_receipt_cache', {}).clear()
        return tuple((relative, receipt, digest)
                     for relative, receipt, digest, _ in self.saved_receipts_with_dates(
                         verify_pages=verify_pages, use_cache=not verify_pages, persist_cache=bool(verify_pages),
                         **({'progress':progress} if progress is not None else {})))

    def catalog_snapshot(self, *, verify_pages=True) -> ManagedReceiptSnapshot:
        """Pin verified receipts and exclusions, tolerating a bounded commit race.

        Only a changed index revision repeats this local observation. Receipt,
        image, manifest or index corruption still raises immediately. No GET or
        mutation is retried, and sustained changes remain a failed snapshot.
        """
        for _ in range(3):
            if self.closed:
                raise ManagedDownloadError('managed catalog snapshot changed')
            before = self._generations.state_snapshot()
            legacy_before=(self.legacy_quarantine.state(verify_outputs=False)
                           if self.legacy_quarantine is not None else None)
            rows = tuple(
                (relative, receipt, digest)
                for relative, receipt, digest, _ in self.saved_receipts_with_dates(
                    verify_pages=verify_pages, use_cache=True, persist_cache=bool(verify_pages))
            )
            after = self._generations.state_snapshot()
            if self.closed:
                raise ManagedDownloadError('managed catalog snapshot changed')
            if before['revision'] != after['revision']:
                continue
            if (legacy_before is not None and
                    self.legacy_quarantine.state(verify_outputs=False)['revision']!=legacy_before['revision']):
                continue
            legacy_excluded=legacy_before['exclusions'] if legacy_before is not None else {}
            pages = {
                receipt['work_id']: tuple(
                    number for number in range(receipt['page_count'])
                    if str(number) not in before['exclusions'].get(receipt['work_id'], {})
                    and f"{receipt['work_id']}:{number+1}" not in legacy_excluded
                    and number not in _stand_in_pages(receipt))
                for _, receipt, _ in rows
            }
            tokens = {wid: self._generations._work_token(before, wid) for wid in pages}
            return ManagedReceiptSnapshot(
                deepcopy(rows), MappingProxyType(pages), MappingProxyType(tokens),
                before['revision'])
        raise ManagedDownloadError('managed catalog snapshot changed')

    def catalog_snapshot_tolerant(self, *, verify_pages=True, verified_only=False,
                                  list_external=False) -> ManagedReceiptSnapshot:
        """Pin verified receipts for library display, isolating only per-work defects.

        Index, journal, quarantine-manifest and storage-root corruption still
        raise immediately. Damaged works are omitted from receipts and reported
        with fixed reasons in ``snapshot.unreadable``.
        """
        if verified_only and verify_pages:
            raise ValueError('verified-only snapshot cannot initiate verification')
        snapshot, _ = self._catalog_snapshot_tolerant(
            verify_pages=verify_pages, verified_only=verified_only, list_external=list_external,
        )
        return snapshot

    def catalog_snapshot_for_display(self):
        snapshot, _ = self._catalog_snapshot_tolerant(verify_pages=True, list_external=True)
        return snapshot

    def catalog_snapshot_priority(
        self, *, priority_work_ids=None, priority_limit: int = 24, discover_archives=True
    ) -> tuple[ManagedReceiptSnapshot, tuple[str, ...], tuple[str, ...]]:
        """Build a display snapshot fast: verify priority works in full now, defer remaining pages.

        All active receipts still undergo receipt-structure and index-digest checks immediately.
        Only the top visible works (plus explicit priority_work_ids) perform full page hashing/decoding
        before returning; the remaining work IDs are returned for chunked background verification.
        """
        explicit = frozenset(priority_work_ids or ())
        limit = max(0, int(priority_limit)) if priority_limit is not None else 0
        for _ in range(3):
            if self.closed:
                raise ManagedDownloadError('managed catalog snapshot changed')
            _safe_path(self.root)
            _safe_path(self.outputs)
            _safe_path(self.generation_outputs)
            before = self._generations.state_snapshot()
            legacy_before = (self.legacy_quarantine.state(verify_outputs=False)
                             if self.legacy_quarantine is not None else None)
            active = before['entries']
            if len(active) > _MAX_SAVED_RECEIPTS:
                raise ManagedDownloadError('saved receipt limit exceeded')
            preliminary = []
            unreadable = []
            for wid, entry in sorted(active.items()):
                if type(entry) is not dict or wid != entry.get('work_id'):
                    raise ManagedDownloadError('active receipt index rejected')
                relative = entry.get('relative_receipt')
                rel_text = relative if type(relative) is str else None
                try:
                    receipt, digest = self._receipt(relative, verify_pages=False, use_cache=True, _startup_scan=True)
                except ManagedDownloadError as error:
                    if not getattr(error, 'failure_reason', None) and str(error) not in (
                            'managed storage link rejected', 'managed storage reparse point rejected',
                            'managed directory rejected', 'managed file rejected', 'receipt location rejected'):
                        raise
                    if type(error) is not ManagedDownloadError or getattr(error, 'store_level', False):
                        raise
                    unreadable.append(UnreadableManagedWork(wid, _unreadable_reason(error), rel_text))
                    continue
                if receipt['work_id'] != wid or digest != entry.get('sha256'):
                    unreadable.append(UnreadableManagedWork(wid, '領収書不整合', rel_text))
                    continue
                preliminary.append((wid, entry, relative, receipt, digest))
            # Order newest-first (matching build_managed_library display order) so visible works verify first.
            ordered_prelim = sorted(
                preliminary,
                key=lambda item: (item[0] in explicit, item[3].get('saved_at') or '', item[0]),
                reverse=True,
            )
            priority_ids: list[str] = []
            priority_set: set[str] = set()
            for wid, _, _, _, _ in ordered_prelim:
                if wid in explicit or len(priority_ids) < limit:
                    priority_ids.append(wid)
                    priority_set.add(wid)
            rows = []
            deferred_ids: list[str] = []
            for wid, entry, relative, receipt, digest in ordered_prelim:
                if wid in priority_set:
                    rel_text = relative if type(relative) is str else None
                    try:
                        verified_receipt, verified_digest = self._receipt(
                            relative, verify_pages=True, use_cache=True, persist_cache=True)
                    except ManagedDownloadError as error:
                        if not getattr(error, 'failure_reason', None) and str(error) not in (
                                'managed storage link rejected', 'managed storage reparse point rejected',
                                'managed directory rejected', 'managed file rejected', 'receipt location rejected'):
                            raise
                        if type(error) is not ManagedDownloadError or getattr(error, 'store_level', False):
                            raise
                        self._invalidate_disk_verify_entry(relative)
                        unreadable.append(UnreadableManagedWork(wid, _unreadable_reason(error), rel_text))
                        continue
                    if verified_receipt['work_id'] != wid or verified_digest != entry.get('sha256'):
                        self._invalidate_disk_verify_entry(relative)
                        unreadable.append(UnreadableManagedWork(wid, '領収書不整合', rel_text))
                        continue
                    rows.append((relative, verified_receipt, verified_digest))
                else:
                    deferred_ids.append(wid)
            after = self._generations.state_snapshot()
            if self.closed:
                raise ManagedDownloadError('managed catalog snapshot changed')
            if before['revision'] != after['revision']:
                continue
            if (legacy_before is not None and
                    self.legacy_quarantine.state(verify_outputs=False)['revision'] != legacy_before['revision']):
                continue
            from .saved_media_guard import verification_state, PENDING, VERIFIED, CORRUPT
            verification = verification_state(self)
            unreadable_ids = {item.work_id for item in unreadable}
            if verification is not None:
                for wid in set(priority_ids) | set(deferred_ids) | unreadable_ids:
                    entry = active[wid]
                    status = CORRUPT if wid in unreadable_ids else PENDING if wid in deferred_ids else VERIFIED
                    verification.mark('image', wid, status,
                                      generation=(entry.get('relative_receipt'), entry.get('sha256')))
            self.flush_verify_cache()
            if self.author_storage and discover_archives:
                rows.extend(_discover_archives(self.author_storage, active, verification, listing=True))
            rows_tuple = tuple(rows)
            pages, tokens = _startup_listing_pages(self._generations, rows_tuple, before, legacy_before)
            unreadable_sorted = tuple(sorted(unreadable, key=lambda item: item.work_id))
            snapshot = ManagedReceiptSnapshot(
                rows_tuple, MappingProxyType(pages), MappingProxyType(tokens),
                before['revision'], unreadable_sorted)
            observer = getattr(self, '_unreadable_observer', None)
            if observer is not None:
                observer(snapshot.unreadable, not deferred_ids)
            return snapshot, tuple(wid for wid in priority_ids if wid not in unreadable_ids), tuple(deferred_ids)
        raise ManagedDownloadError('managed catalog snapshot changed')

    def add_startup_external_listings(self, snapshot, *, reserved_work_ids):
        """Add only current-root filename metadata to the verified startup snapshot."""
        if self.closed or not self.author_storage:
            return snapshot
        before = self._generations.state_snapshot()
        if before['revision'] != snapshot.revision:
            return snapshot
        legacy = self.legacy_quarantine
        legacy_before = legacy.state(verify_outputs=False) if legacy is not None else None
        from .saved_media_guard import verification_state
        rows = _discover_archives(self.author_storage, before['entries'].keys() | reserved_work_ids,
                                  verification_state(self), listing=True)
        if (not rows or self.closed or self._generations.state_snapshot()['revision'] != before['revision']
                or (legacy_before is not None
                    and legacy.state(verify_outputs=False)['revision'] != legacy_before['revision'])):
            return snapshot
        pages, tokens = _startup_listing_pages(self._generations, rows, before, legacy_before)
        return ManagedReceiptSnapshot(
            snapshot.receipts + rows,
            MappingProxyType(dict(snapshot.source_pages) | pages),
            MappingProxyType(dict(snapshot.work_tokens) | tokens),
            snapshot.revision, snapshot.unreadable)

    def _invalidate_disk_verify_entry(self, relative: str | None) -> None:
        if type(relative) is not str:
            return
        self.__dict__.get('_receipt_cache', {}).pop(relative, None)
        disk = self.__dict__.get('_disk_verify_cache')
        if isinstance(disk, dict) and relative in disk:
            disk.pop(relative, None)
            self.__dict__['_verify_cache_dirty'] = True

    def verify_works_batch(
        self, work_ids, *, stop_check=None, flush: bool = False
    ) -> tuple[int, tuple[UnreadableManagedWork, ...], bool]:
        """Verify a bounded chunk of active works in full (interruptible, cache-backed).

        Returns (verified_count, unreadable_works, interrupted).
        """
        from .saved_media_guard import verification_state, VERIFIED, CORRUPT

        if self.closed or (stop_check is not None and stop_check()):
            return 0, (), True
        state = self._generations.state_snapshot()
        active = state['entries']
        verified = 0
        unreadable: list[UnreadableManagedWork] = []
        interrupted = False
        verification = verification_state(self)
        changed = []
        for wid in work_ids:
            if self.closed or (stop_check is not None and stop_check()):
                interrupted = True
                break
            entry = active.get(wid)
            previous = verification.pending_generation('image', wid) if verification is not None else None
            if entry is None:
                if previous is not None:
                    changed.append((wid, previous, None, None))
                verified += 1
                continue
            if type(entry) is not dict or wid != entry.get('work_id'):
                raise ManagedDownloadError('active receipt index rejected')
            relative = entry.get('relative_receipt')
            generation = (relative, entry.get('sha256'))
            rel_text = relative if type(relative) is str else None
            result = VERIFIED
            try:
                receipt, digest = self._receipt(
                    relative, verify_pages=True, use_cache=True, persist_cache=True)
            except ManagedDownloadError as error:
                if not getattr(error, 'failure_reason', None) and str(error) not in (
                        'managed storage link rejected', 'managed storage reparse point rejected',
                        'managed directory rejected', 'managed file rejected', 'receipt location rejected'):
                    raise
                if type(error) is not ManagedDownloadError or getattr(error, 'store_level', False):
                    raise
                self._invalidate_disk_verify_entry(relative)
                result = CORRUPT
                unreadable.append(UnreadableManagedWork(wid, _unreadable_reason(error), rel_text))
            else:
                if receipt['work_id'] != wid or digest != entry.get('sha256'):
                    self._invalidate_disk_verify_entry(relative)
                    result = CORRUPT
                    unreadable.append(UnreadableManagedWork(wid, '領収書不整合', rel_text))
            if previous is not None:
                if previous == generation:
                    verification.finish_pending('image', wid, generation, result)
                else:
                    changed.append((wid, previous, generation, result))
            verified += 1
        if changed and not interrupted:
            latest = self._generations.state_snapshot()['entries']
            for wid, previous, generation, result in changed:
                entry = latest.get(wid)
                current = None if entry is None else (entry.get('relative_receipt'), entry.get('sha256'))
                if current == generation:
                    verification.replace_pending('image', wid, previous, generation, result)
        if flush:
            self.flush_verify_cache()
        return verified, tuple(unreadable), interrupted

    def _ranking_snapshot(self, *, provisional=False):
        """Read only metadata for generations already verified by the library.

        Never discover new archives, recover moves or verify image payloads
        here. A search pins this view before and after reading the index.
        """
        from .saved_media_guard import verification_state
        from zipfile import BadZipFile

        verification = verification_state(self)
        if self.closed or verification is None:
            raise ManagedDownloadError('managed catalog verification changed')
        _safe_path(self.root)
        _safe_path(self.outputs)
        _safe_path(self.generation_outputs)
        state = self._generations.state_snapshot(verify_quarantine_payloads=False, recover=False)
        active = state['entries']
        if len(active) > _MAX_SAVED_RECEIPTS:
            raise ManagedDownloadError('saved receipt limit exceeded')
        legacy = (self.legacy_quarantine.state(verify_outputs=False, recover=False)['exclusions']
                  if self.legacy_quarantine is not None else {})
        rows, unreadable, pages, directories = [], [], {}, {}

        def include(wid, relative, digest, receipt=None):
            if not verification.is_verified_generation('image', wid, (relative, digest)):
                return
            try:
                # The first pass can rank from immutable receipt bytes. The
                # publication pass always checks the live receipt and locations.
                cached = getattr(self, '_receipt_cache', {}).get(relative) if provisional else None
                reuse = cached and cached[3] and cached[2] == digest
                if reuse:
                    receipt = json.loads(cached[1], object_pairs_hook=_json_unique)
                elif receipt is None:
                    if not re.fullmatch(r'(outputs|generations)/work-[1-9][0-9]{0,19}-[a-f0-9]{32}/receipt[.]json', relative):
                        raise ValueError('receipt location rejected')
                    raw = _read_bounded(self.root / relative, MAX_RECEIPT_BYTES)
                    if hashlib.sha256(raw).hexdigest() != digest:
                        raise ValueError('receipt changed')
                    receipt = json.loads(raw, object_pairs_hook=_json_unique)
                if receipt['work_id'] != wid:
                    raise ValueError('receipt owner changed')
                hidden = _stand_in_pages(receipt)
                excluded = state['exclusions'].get(wid, {})
                visible = tuple(n for n in range(receipt['page_count'])
                                if n not in hidden and str(n) not in excluded and f'{wid}:{n+1}' not in legacy)
                if not reuse:
                    self._check_ranking_locations(relative, receipt, digest, visible, directories)
            except (OSError, ValueError, BadZipFile, EOFError, KeyError, IndexError, TypeError, RecursionError):
                # The next provisional pass must check this location too.
                # Keep the generation eligible for recovery if the file returns.
                self.__dict__.get('_receipt_cache', {}).pop(relative, None)
                unreadable.append(UnreadableManagedWork(wid, '保存ファイル不整合', relative))
                return
            rows.append((relative, receipt, digest))
            pages[wid] = visible

        for wid, entry in sorted(active.items()):
            include(wid, entry['relative_receipt'], entry['sha256'])
        if self.author_storage:
            self.author_storage._check()
            for wid, (relative, receipt, digest) in self.author_storage.external.items():
                if wid not in active and verification.is_verified_generation('image', wid, (relative, digest)):
                    binding = self.author_storage.external_bindings.get((receipt['author_id'], digest))
                    if binding and (checked := binding.checked_receipt(receipt)) is not None:
                        include(wid, relative, digest, checked)
        if self.closed or verification_state(self) is not verification:
            raise ManagedDownloadError('managed catalog verification changed')
        tokens = {wid: self._generations._work_token(state, wid) for wid in pages}
        return ManagedReceiptSnapshot(tuple(rows), MappingProxyType(pages), MappingProxyType(tokens),
                                      state['revision'], tuple(unreadable))

    def _check_ranking_locations(self, relative, receipt, digest, visible, directories):
        """Check lengths and ZIP directory entries, never open a member."""
        binding = self.author_binding(receipt, digest)
        if binding and len(binding[1]) != receipt['page_count']:
            raise ValueError('author page count changed')
        for number in visible:
            entry = receipt['files'][number]
            if binding and binding[1][number] is not None:
                container = binding.stores[number].container if hasattr(binding, 'stores') else binding[0]
                if container.lower().endswith('.zip'):
                    from .author_storage import _open_archive
                    if container not in directories:
                        path = self.author_storage.location(binding, number)
                        with _open_archive(path) as archive:
                            directories[container] = {info.filename: info.file_size for info in archive.infolist()}
                    size = directories[container][binding[1][number]]
                else:
                    path = self.author_storage.checked_location(binding, number)
                    size = path.stat().st_size
            else:
                path = native_io_path(self.root / relative).parent / entry['name']
                _safe_path(path, file=True)
                size = path.stat().st_size
            if size != entry['bytes']:
                raise ValueError('page size changed')

    def _catalog_snapshot_tolerant(self, *, verify_pages, for_diff=False, verified_only=False,
                                   list_external=False):
        from .saved_media_guard import verification_state
        verification = verification_state(self) if verified_only else None
        for _ in range(3):
            if self.closed:
                raise ManagedDownloadError('managed catalog snapshot changed')
            _safe_path(self.root)
            _safe_path(self.outputs)
            _safe_path(self.generation_outputs)
            before = self._generations.state_snapshot()
            legacy_before = (self.legacy_quarantine.state(verify_outputs=False)
                             if self.legacy_quarantine is not None else None)
            active = before['entries']
            if len(active) > _MAX_SAVED_RECEIPTS:
                raise ManagedDownloadError('saved receipt limit exceeded')
            rows = []
            repairable = []
            unreadable = []
            for wid, entry in sorted(active.items()):
                if type(entry) is not dict or wid != entry.get('work_id'):
                    raise ManagedDownloadError('active receipt index rejected')
                relative = entry.get('relative_receipt')
                rel_text = relative if type(relative) is str else None
                generation = (relative, entry.get('sha256'))
                if verified_only and (verification is None or not verification.is_verified_generation(
                        'image', wid, generation)):
                    continue
                try:
                    if for_diff:
                        receipt, digest, present = self._receipt_with_repair_status(
                            relative, wid, before['exclusions'].get(wid, {}))
                    else:
                        receipt, digest = self._receipt(
                            relative, verify_pages=verify_pages, use_cache=True,
                            persist_cache=bool(verify_pages))
                        present = True
                except ManagedDownloadError as error:
                    if not getattr(error, 'failure_reason', None) and str(error) not in (
                            'managed storage link rejected', 'managed storage reparse point rejected',
                            'managed directory rejected', 'managed file rejected', 'receipt location rejected'):
                        raise
                    if type(error) is not ManagedDownloadError or getattr(error, 'store_level', False):
                        raise
                    if verify_pages:
                        self._invalidate_disk_verify_entry(relative)
                    unreadable.append(UnreadableManagedWork(wid, _unreadable_reason(error), rel_text))
                    continue
                except ValueError:
                    if verified_only and not verification.is_verified_generation('image', wid, generation):
                        continue
                    raise
                if verified_only and not verification.is_verified_generation('image', wid, generation):
                    continue
                if receipt['work_id'] != wid or digest != entry.get('sha256'):
                    if verify_pages:
                        self._invalidate_disk_verify_entry(relative)
                    unreadable.append(UnreadableManagedWork(wid, '領収書不整合', rel_text))
                    continue
                if present:
                    rows.append((relative, receipt, digest))
                else:
                    unreadable.append(UnreadableManagedWork(wid, 'ページ欠損', rel_text))
                    repairable.append((relative, receipt, digest))
            after = self._generations.state_snapshot()
            if self.closed:
                raise ManagedDownloadError('managed catalog snapshot changed')
            if before['revision'] != after['revision']:
                continue
            if (legacy_before is not None and
                    self.legacy_quarantine.state(verify_outputs=False)['revision'] != legacy_before['revision']):
                continue
            if verified_only and verification_state(self) is not verification:
                raise ManagedDownloadError('managed catalog verification changed')
            state = verification_state(self) if verify_pages and not for_diff and not verified_only else None
            if state is not None:
                from .saved_media_guard import VERIFIED, CORRUPT
                state.require_available()
                unreadable_ids = {item.work_id for item in unreadable}
                verified_ids = {receipt['work_id'] for _, receipt, _ in rows}
                for wid, entry in active.items():
                    generation = (entry.get('relative_receipt'), entry.get('sha256'))
                    if wid in unreadable_ids:
                        state.mark('image', wid, CORRUPT, generation=generation)
                    elif wid in verified_ids:
                        state.mark('image', wid, VERIFIED, generation=generation)
            if verify_pages:
                self.flush_verify_cache()
            if self.author_storage and not for_diff:
                if verified_only:
                    if verification is None or not verification.has_verified_outside('image', active):
                        self.author_storage._check()
                    else:
                        for relative, receipt, digest in self.author_storage.discover(active):
                            wid = receipt['work_id']
                            if verification.is_verified_generation('image', wid, (relative, digest)):
                                binding = self.author_storage.external_bindings.get((receipt['author_id'], digest))
                                if binding and (checked := binding.checked_receipt(receipt)) is not None:
                                    rows.append((relative, checked, digest))
                else:
                    rows.extend(_discover_archives(self.author_storage, active, state, listing=list_external))
            if verified_only:
                rows = [(relative, receipt, digest) for relative, receipt, digest in rows
                        if verification is not None and verification.is_verified_generation(
                            'image', receipt['work_id'], (relative, digest))]
            rows_tuple = tuple(rows)
            legacy_excluded = legacy_before['exclusions'] if legacy_before is not None else {}
            pages = {}
            for _, receipt, _ in rows_tuple:
                wid = receipt['work_id']
                hidden = _stand_in_pages(receipt)
                pages[wid] = tuple(
                    number for number in range(receipt['page_count'])
                    if str(number) not in before['exclusions'].get(wid, {})
                    and f"{wid}:{number+1}" not in legacy_excluded and number not in hidden)
            tokens = {wid: self._generations._work_token(before, wid) for wid in pages}
            snapshot = ManagedReceiptSnapshot(
                deepcopy(rows_tuple), MappingProxyType(pages), MappingProxyType(tokens),
                before['revision'], tuple(unreadable))
            observer = getattr(self, '_unreadable_observer', None)
            if observer is not None:
                observer(snapshot.unreadable, verify_pages)
            return snapshot, tuple(repairable)
        raise ManagedDownloadError('managed catalog snapshot changed')

    def saved_receipts_with_dates_for_diff(self):
        """Keep verified missing-page works in the author preview with files_present=False."""
        for _ in range(3):
            snapshot, repairable = self._catalog_snapshot_tolerant(verify_pages=True, for_diff=True)
            state = self._generations.state_snapshot()
            if state['revision'] != snapshot.revision:
                continue
            rows = [(relative, receipt, digest,
                     state['entries'][receipt['work_id']].get('update_date') or None, present)
                    for receipts, present in ((snapshot.receipts, True), (repairable, False))
                    for relative, receipt, digest in receipts]
            return tuple(sorted(rows, key=lambda row: row[1]['work_id']))
        raise ManagedDownloadError('managed catalog snapshot changed')

    def saved_receipts_with_dates_tolerant(self, *, verify_pages=True):
        for _ in range(3):
            snapshot = self.catalog_snapshot_tolerant(verify_pages=verify_pages)
            state = self._generations.state_snapshot()
            if state['revision'] != snapshot.revision:
                continue
            return tuple((relative, receipt, digest,
                          state['entries'].get(receipt['work_id'], {}).get('update_date') or None)
                         for relative, receipt, digest in snapshot.receipts)
        raise ManagedDownloadError('managed catalog snapshot changed')

    def saved_receipts_for_author_counts(self, *, verify_pages=False):
        """Metadata-only projection. It grants no permission to open or reuse bytes."""
        from .saved_media_guard import CORRUPT, media_status
        if verify_pages:
            raise ValueError('author counts must not read image payloads')
        snapshot, _ = self._catalog_snapshot_tolerant(verify_pages=False, list_external=True)
        return tuple((relative, receipt, digest, None)
                     for relative, receipt, digest in snapshot.receipts
                     if snapshot.source_pages.get(receipt['work_id'])
                     and media_status(self, 'image', receipt['work_id'],
                                      generation=(relative, digest)) != CORRUPT)

    def visible_source_pages(self, work_id: str) -> tuple[int, ...]:
        if self.closed or type(work_id) is not str or not _ID.fullmatch(work_id):
            raise ManagedDownloadError('managed page identity rejected')
        state = self._generations.state_snapshot()
        current = state['entries'].get(work_id)
        if current is None:
            external = self.author_storage.external.get(work_id) if self.author_storage else None
            if external is None:
                return ()
            current = dict(relative_receipt=external[0], sha256=external[2])
        receipt, digest = self._receipt(current['relative_receipt'], verify_pages=False)
        if digest != current['sha256']:
            raise ManagedDownloadError('managed page snapshot changed')
        excluded = state['exclusions'].get(work_id, {})
        legacy_excluded=(self.legacy_quarantine.excluded_pages(work_id)
                         if self.legacy_quarantine is not None else ())
        hidden = _stand_in_pages(receipt)
        return tuple(page for page in range(receipt['page_count'])
                     if str(page) not in excluded and page not in legacy_excluded and page not in hidden)

    def assert_page_available(self, work_id: str, page_no: int, *,
                              expected_work_state_token: str | None = None) -> str:
        if (self.closed or type(work_id) is not str or not _ID.fullmatch(work_id)
                or type(page_no) is not int or not 0 <= page_no < MAX_PAGES):
            raise ManagedDownloadError('managed page identity rejected')
        state = self._generations.state_snapshot()
        if self.legacy_quarantine is not None and page_no in self.legacy_quarantine.excluded_pages(work_id):
            raise ManagedPageQuarantined('managed page is quarantined')
        if str(page_no) in state['exclusions'].get(work_id, {}):
            raise ManagedPageQuarantined('managed page is quarantined')
        self._assert_not_stand_in(state, work_id, page_no)
        token = self._generations._work_token(state, work_id)
        if expected_work_state_token is not None and token != expected_work_state_token:
            raise ManagedPageSelectionChanged('managed page snapshot changed')
        return token

    def _assert_not_stand_in(self, state, work_id: str, page_no: int, *, recover=True) -> None:
        current = state['entries'].get(work_id)
        if current is None:
            return
        receipt, _ = self._receipt(current['relative_receipt'], verify_pages=False, recover=recover)
        if page_no in _stand_in_pages(receipt):
            raise ManagedPageQuarantined('managed page is quarantined')

    def assert_card_visible(self, entry, page_no: int, batch) -> None:
        """Only for URL construction. Actual media requests always check live state."""
        from .saved_media_guard import verification_state
        if self.closed:
            raise ManagedDownloadError('managed download is closed')
        relative, receipt, digest = entry
        work_id = receipt['work_id']
        if self not in batch:
            batch[self] = self._generations.state_snapshot(verify_quarantine_payloads=False, recover=False)
        state = batch[self]
        current = state['entries'].get(work_id)
        verification = verification_state(self)
        if verification is None:
            self.assert_page_visible(work_id, page_no)
            return
        listed = self.author_storage.external.get(work_id) if self.author_storage and current is None else None
        if listed is not None and listed[0] == relative and listed[2] == digest:
            from .saved_media_guard import require_media_ready
            require_media_ready(self, 'image', work_id, generation=(relative, digest))
        elif (not verification.is_verified_generation('image', work_id, (relative, digest))
                or current is None and not relative.startswith('author-zip/')
                or current is not None and (current['relative_receipt'], current['sha256']) != (relative, digest)):
            raise ManagedPageSelectionChanged('managed page snapshot changed')
        if (str(page_no) in state['exclusions'].get(work_id, {}) or page_no in _stand_in_pages(receipt)
                or self.legacy_quarantine is not None
                and page_no in self.legacy_quarantine.excluded_pages(work_id, recover=False)):
            raise ManagedPageQuarantined('managed page is quarantined')

    def partial_listing_visibility(self):
        """Read-only projection guard, NOT permission to serve a page."""
        state = self._generations.state_snapshot(recover=False)
        if self.legacy_quarantine is not None or state['operations'] or state['exclusions']:
            # These stores can have independent physical watches; keep their
            # ordinary per-page checks instead of treating a cache as authority.
            return self.assert_page_visible

        def check(work_id, page_no):
            if self.closed or work_id in state['entries']:
                self.assert_page_visible(work_id, page_no)
        return check

    def assert_page_visible(self, work_id: str, page_no: int) -> None:
        if self.closed:
            raise ManagedDownloadError('managed download is closed')
        if (type(work_id) is not str or not _ID.fullmatch(work_id)
                or type(page_no) is not int or not 0 <= page_no < MAX_PAGES):
            raise ManagedDownloadError('managed page identity rejected')
        state = self._generations.state_snapshot(recover=False)
        # The snapshot already validates the journal and exclusion map.
        # Keep the additional manifest/source watches for quarantine operations.
        if state['operations'] or state['exclusions']:
            self._generations.assert_page_visible(work_id, page_no, recover=False)
        self._assert_not_stand_in(state, work_id, page_no, recover=False)
        if (self.legacy_quarantine is not None
                and page_no in self.legacy_quarantine.excluded_pages(work_id, recover=False)):
            raise ManagedPageQuarantined('managed page is quarantined')

    def save_pinned_page(self, identity: ManagedPageIdentity):
        """Save the exact original page represented by a pinned local viewer."""
        from .managed_viewer_page import SavedViewerPage, selection
        if not isinstance(identity, ManagedPageIdentity):
            raise ManagedDownloadError('pinned page identity rejected')
        selection(identity.work_id, identity.source_page_no,
                  identity.source_page_count, identity.author_id)
        with self._page_writer, self.work_lock(identity.work_id):
            self.assert_page_available(
                identity.work_id, identity.source_page_no,
                expected_work_state_token=identity.work_state_token)
            receipt, digest = self._receipt(identity.relative_receipt, verify_pages=False)
            if (digest != identity.receipt_sha256
                    or receipt['work_id'] != identity.work_id
                    or receipt['author_id'] != identity.author_id
                    or receipt['page_count'] != identity.source_page_count):
                raise ManagedDownloadError('pinned page proof changed')
            data = self.read_saved_page(identity.relative_receipt,
                                        identity.source_page_no, digest)
            entry = receipt['files'][identity.source_page_no]
            if _image(data)[1:] != (entry['format'], entry['width'], entry['height']):
                raise ManagedDownloadError('pinned page image changed')
            self.assert_page_available(
                identity.work_id, identity.source_page_no,
                expected_work_state_token=identity.work_state_token)
            return SavedViewerPage(
                identity.work_id, identity.source_page_no, identity.source_page_count,
                identity.relative_receipt, digest,
                identity.relative_receipt.rsplit('/', 1)[0] + '/' + entry['name'], True)

    def saved_update_date(self, work_id: str) -> str | None:
        """Legacy v1 receipts cannot provide a trustworthy remote timestamp."""
        if self.closed or type(work_id) is not str or not _ID.fullmatch(work_id):
            raise ManagedDownloadError('saved date request rejected')
        entry = self._generations.current(work_id)
        if entry is None:
            return None
        value = entry.get('update_date')
        return value if type(value) is str and value else None

    def measure_active_receipt_bytes(self, relative_receipt: str, expected_receipt_sha256: str) -> tuple[str, int]:
        """Measure verified active receipt and image bytes, without accepting a path from UI."""
        if (self.closed or type(relative_receipt) is not str or type(expected_receipt_sha256) is not str
                or not _SHA.fullmatch(expected_receipt_sha256)):
            raise ManagedDownloadError('capacity request rejected')
        receipt, digest = self._receipt_for_internal_proof(relative_receipt)
        if digest != expected_receipt_sha256:
            raise ManagedDownloadError('capacity receipt changed')
        work_id = receipt['work_id']
        before = self._generations.current(work_id)
        if before is None or before.get('relative_receipt') != relative_receipt or before.get('sha256') != digest:
            raise ManagedDownloadError('capacity active generation changed')
        raw = _read_bounded(self.root / relative_receipt, MAX_RECEIPT_BYTES)
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ManagedDownloadError('capacity receipt changed')
        binding = self.author_binding(receipt, digest)
        total = 0 if binding else len(raw)
        for number, entry in enumerate(receipt['files']):
            # Physical capacity still includes immutable recovery originals.
            # A page destroyed by "empty trash" no longer occupies any space.
            if self._page_is_purged(relative_receipt, number, entry):
                continue
            data = self._read_saved_page_proof(relative_receipt, number, digest)
            if _image(data)[1:] != (entry['format'], entry['width'], entry['height']):
                raise ManagedDownloadError('capacity image rejected')
            if binding and binding[0].lower().endswith('.zip') and binding[1][number] is not None:
                from zipfile import ZipFile
                with ZipFile(self.author_storage.location(binding, number)) as archive:
                    total += archive.getinfo(binding[1][number]).compress_size
            else:
                total += len(data)
        if self.closed or self._generations.current(work_id) != before:
            raise ManagedDownloadError('capacity active generation changed')
        return receipt['author_id'], total

    def _page_is_purged(self, relative_receipt: str, page_no: int, entry) -> bool:
        """True when the source page is gone and its backup was emptied on purpose."""
        path = self.root / relative_receipt.rsplit('/', 1)[0] / entry['name']
        _safe_path(path, file=True)
        if native_io_path(path).exists():
            return False
        proof = self._generations.relocation_proofs().get((relative_receipt, page_no))
        return (proof is not None and proof['state'] == 'purged'
                and all(proof['item'][field] == entry[field]
                        for field in ('sha256', 'bytes', 'format', 'width', 'height')))

    def read_saved_page(self, relative_receipt: str, page_no: int, expected_receipt_sha256: str) -> bytes:
        if self.author_storage and isinstance(relative_receipt, str) and relative_receipt.startswith('author-zip/'):
            from .saved_media_guard import verification_state
            receipt, binding = _external_page(self, relative_receipt, expected_receipt_sha256, page_no)
            generation = (relative_receipt, expected_receipt_sha256)
            try:
                data = self.author_storage.read(binding, page_no, receipt['files'][page_no])
            except ValueError:
                self._reject_changed_page(receipt['work_id'], *generation)
                raise
            _external_page(self, relative_receipt, expected_receipt_sha256, page_no)
            tracker = verification_state(self)
            if tracker is not None and len(binding.proofs) == receipt['page_count']:
                tracker.admit_checked('image', receipt['work_id'], generation)
            return data
        receipt, digest = self._receipt(relative_receipt, verify_pages=False, recover=False)
        if digest != expected_receipt_sha256:
            raise ManagedDownloadError('saved page snapshot changed')
        self.assert_page_visible(receipt['work_id'], page_no)
        if page_no in _stand_in_pages(receipt):
            raise ManagedPageQuarantined('managed page is quarantined')
        data = self._read_saved_page_proof(relative_receipt, page_no, expected_receipt_sha256)
        self.assert_page_visible(receipt['work_id'], page_no)
        return data

    def _read_saved_page_proof(self, relative_receipt: str, page_no: int,
                               expected_receipt_sha256: str) -> bytes:
        """Internal immutable-byte verification, including recovery originals."""
        if self.closed:
            raise ManagedDownloadError('managed download is closed')
        if (type(page_no) is not int or type(expected_receipt_sha256) is not str
                or not _SHA.fullmatch(expected_receipt_sha256)):
            raise ManagedDownloadError("saved page request rejected")
        # The full receipt set is checked at publication / library refresh.
        # For a pinned image request, re-check its manifest and requested bytes
        # only, rather than decoding every page for every thumbnail (O(n²)).
        receipt, digest = self._receipt_for_internal_proof(relative_receipt, recover=False)
        if digest != expected_receipt_sha256 or not 0 <= page_no < receipt["page_count"]:
            raise ManagedDownloadError("saved page snapshot changed")
        binding = self.author_binding(receipt, digest)
        if binding and binding[1][page_no] is not None:
            from .author_storage import PublishedContentChanged
            try:
                return self.author_storage.read(binding, page_no, receipt['files'][page_no])
            except PublishedContentChanged:
                self._reject_changed_page(receipt['work_id'], relative_receipt, digest)
                raise
        folder = self.root / relative_receipt.rsplit("/", 1)[0]
        path = folder / receipt["files"][page_no]["name"]
        _safe_path(path, file=True)
        if native_io_path(path).exists():
            data = _read_bounded(path, MAX_PAGE_BYTES)
        else:
            proof = self._generations.relocation_proofs(recover=False).get((relative_receipt, page_no))
            entry = receipt["files"][page_no]
            if proof is None or any(proof['item'][field] != entry[field]
                                    for field in ('sha256', 'bytes', 'format', 'width', 'height')):
                raise ManagedDownloadError('saved page changed')
            if proof['state'] == 'purged':
                raise ManagedDownloadError('saved page purged from quarantine')
            data = _read_bounded(proof['path'], MAX_PAGE_BYTES)
        if (len(data) != receipt["files"][page_no]["bytes"] or
                hashlib.sha256(data).hexdigest() != receipt["files"][page_no]["sha256"]):
            self._reject_changed_page(receipt['work_id'], relative_receipt, digest)
            raise ManagedDownloadError("saved page changed")
        return data

    def _reject_changed_page(self, work_id, relative, digest):
        from .saved_media_guard import verification_state
        self._invalidate_disk_verify_entry(relative)
        state = verification_state(self)
        if state is not None:
            state.reject_verified('image', work_id, (relative, digest))

    def thumbnail_disk_key(self, relative_receipt: str, page_no: int, expected_receipt_sha256: str,
                           *, post_check: bool = True) -> str | None:
        """Bounded identity probe for thumbnail disk-cache lookup without full payload decode."""
        if self.closed:
            raise ManagedDownloadError('managed download is closed')
        if (type(page_no) is not int or type(expected_receipt_sha256) is not str
                or not _SHA.fullmatch(expected_receipt_sha256)):
            raise ManagedDownloadError('saved page request rejected')
        if self.author_storage and isinstance(relative_receipt, str) and relative_receipt.startswith('author-zip/'):
            from .author_zip_catalog import thumb_disk_key
            receipt, binding = _external_page(self, relative_receipt, expected_receipt_sha256, page_no)
            generation = (relative_receipt, expected_receipt_sha256)
            try:
                disk_key = thumb_disk_key(
                    self.author_storage, binding, page_no, receipt['files'][page_no],
                    receipt['work_id'], page_no, expected_receipt_sha256,
                )
            except ValueError:
                self._reject_changed_page(receipt['work_id'], *generation)
                raise
            if post_check:
                _external_page(self, relative_receipt, expected_receipt_sha256, page_no)
            return disk_key
        receipt, digest = self._receipt(relative_receipt, verify_pages=False, recover=False)
        if digest != expected_receipt_sha256 or not 0 <= page_no < receipt['page_count']:
            raise ManagedDownloadError('saved page snapshot changed')
        wid = receipt['work_id']
        self.assert_page_visible(wid, page_no)
        if page_no in _stand_in_pages(receipt):
            raise ManagedPageQuarantined('managed page is quarantined')
        entry = receipt['files'][page_no]
        from .author_storage import _open_archive_bytes, _open_checked_directory, _zip_path_info
        from .author_zip_catalog import _sample_file_digest
        binding = self.author_binding(receipt, digest)
        if binding and binding[1][page_no] is not None:
            path = self.author_storage.checked_location(binding, page_no)
            member = binding[1][page_no]
            with _open_archive_bytes(path) as stream:
                before = _zip_path_info(stream, path)
                if binding[0].lower().endswith('.zip'):
                    with _open_checked_directory(stream) as archive:
                        info = archive.getinfo(member)
                        if info.file_size != entry['bytes']:
                            raise ManagedDownloadError('saved page size changed')
                        member_tag = f'zip:{info.CRC}:{info.file_size}:{info.compress_size}:{info.header_offset}'
                else:
                    if before.st_size != entry['bytes']:
                        raise ManagedDownloadError('saved page size changed')
                    member_tag = 'file:' + _sample_file_digest(stream, before.st_size)
                after = _zip_path_info(stream, path)
                if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != (
                        before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns):
                    raise ManagedDownloadError('saved page changed during probe')
            disk_key = (
                f"managed-thumbnail-v2:{wid}:{page_no}:{entry['sha256']}:{digest}:"
                f"{before.st_dev}:{before.st_ino}:{before.st_size}:{before.st_mtime_ns}:{member_tag}"
            )
        else:
            path = native_io_path(self.root / relative_receipt).parent / entry['name']
            _safe_path(path, file=True)
            if not path.exists():
                return None  # Relocated quarantine page falls back to full verification.
            with _open_archive_bytes(path) as stream:
                before = _zip_path_info(stream, path)
                if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size != entry['bytes']:
                    raise ManagedDownloadError('saved page attributes changed')
                sample = _sample_file_digest(stream, before.st_size)
                after = _zip_path_info(stream, path)
                if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != (
                        before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns):
                    raise ManagedDownloadError('saved page changed during probe')
            disk_key = (
                f"managed-thumbnail-v2:{wid}:{page_no}:{entry['sha256']}:{digest}:"
                f"{before.st_dev}:{before.st_ino}:{before.st_size}:{before.st_mtime_ns}:file:{sample}"
            )
        if post_check:
            self.assert_page_visible(wid, page_no)
        return disk_key

    def saved_page_token(self, relative_receipt, page_no, expected_receipt_sha256):
        if self.closed:
            raise ManagedDownloadError('managed download is closed')
        if self.author_storage and isinstance(relative_receipt, str) and relative_receipt.startswith('author-zip/'):
            _, binding = _external_page(self, relative_receipt, expected_receipt_sha256, page_no)
            path = self.author_storage.checked_location(binding, page_no)
            info = path.stat()
            return (expected_receipt_sha256, str(path), binding.names[page_no],
                    info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
        receipt, digest = self._receipt(relative_receipt, verify_pages=False, recover=False)
        if (digest != expected_receipt_sha256 or not 0 <= page_no < receipt['page_count']
                or page_no in _stand_in_pages(receipt)):
            raise ManagedDownloadError('saved page snapshot changed')
        wid = receipt['work_id']
        self._generations.assert_page_visible(wid, page_no, verify_payloads=False, recover=False)
        if (self.legacy_quarantine is not None
                and page_no in self.legacy_quarantine.excluded_pages(wid, recover=False)):
            raise ManagedPageQuarantined('managed page is quarantined')
        entry = receipt['files'][page_no]
        binding = self.author_binding(receipt, digest)
        if binding and binding[1][page_no] is not None:
            path = self.author_storage.checked_location(binding, page_no)
            info = path.stat()
            return (digest, str(path), binding[1][page_no], info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
        path = native_io_path(self.root / relative_receipt).parent / entry['name']
        _safe_path(path, file=True)
        with path.open('rb') as stream:
            info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != entry['bytes']:
            raise ManagedDownloadError('saved page attributes changed')
        return (digest, str(path), info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)

    def save_viewer_page(self, work_id, page_no, page_count, author_id, load_record):
        from .managed_viewer_page import save_page
        try:
            return save_page(self, work_id, page_no, page_count, author_id, load_record)
        except (ManagedDownloadError, ArtworkDetailUnconfirmed):
            raise
        except Exception as error:
            raise ManagedDownloadError('viewer page save failed', reason_code=job_failure_code(error)) from None

    def run(self, job, context, *, intent=None) -> str:
        return self._run_locked(job, context, intent=intent)

    def _download_revision(self, record, *, optional):
        from .pixiv_read_client import (
            ApiRejected, InvalidPayload, ReadDeadlineExceeded, ResponseLimitExceeded,
            ResponseRejected, TransportFailed,
        )

        lookup = getattr(self.client, 'get_artwork_update_revision', None)
        if optional and not callable(lookup):
            return ''
        try:
            current = lookup(record.remote_id, record.author_id)
        except (ApiRejected, InvalidPayload, ReadDeadlineExceeded, ResponseLimitExceeded,
                ResponseRejected, TransportFailed) as error:
            # A rate stop is not a missing witness. Propagate it before a
            # subsequent page request or publication of already staged pages.
            if ((isinstance(error, HTTPStatusRejected) and error.status_code == 429)
                    or getattr(error, 'cleanup_failed', False) or getattr(error, 'gate_cleanup_errors', ())):
                raise
            # A plain save can proceed without a witness. Gate and identity
            # failures, cancellation, and accepted author revisions stay strict.
            if optional:
                return ''
            raise
        if (current['author_id'] != record.author_id
                or current['page_count'] != record.page_count
                or current['illustration_type'] != record.illustration_type):
            raise ManagedDownloadError('author metadata changed during download')
        revision = current['update_date']
        if (type(revision) is not str or len(revision) > 128
                or any(ord(char) < 32 or ord(char) == 127 for char in revision)):
            raise ManagedDownloadError('author metadata changed during download')
        return revision

    def _recover_unindexed_author(self, record, intent, update_date, previous, account,
                                  token, fingerprint, legacy_token, context, download_scope):
        """Adopt only a generation bound to a durable pre-rename witness."""
        from .managed_root_writer import writer_fence
        from .job_service import JobRequestPaused

        prefix = f'recovery-{record.remote_id}-'
        root = native_io_path(self.incomplete)
        _safe_path(root)
        candidates = sorted(root.glob(prefix + '*.json'))
        for path in candidates:
            if not re.fullmatch(re.escape(prefix) + r'[0-9a-f]{32}\.json', path.name):
                continue
            context.checkpoint()
            try:
                proof_bytes = _read_bounded(path, 4096)
                proof = json.loads(proof_bytes, object_pairs_hook=_json_unique)
                if (type(proof) is not dict or set(proof) != {
                        'version', 'account', 'work_id', 'author_id', 'page_count',
                        'illustration_type', 'update_date', 'work_state_token',
                        'relative_receipt', 'sha256'}
                        or proof['version'] != 1 or type(proof['version']) is not int
                        or proof['account'] != account or proof['work_id'] != record.remote_id
                        or proof['author_id'] != record.author_id
                        or proof['page_count'] != record.page_count
                        or proof['illustration_type'] != record.illustration_type
                        or not update_date or proof['update_date'] != update_date
                        or proof['work_state_token'] != token
                        or type(proof['relative_receipt']) is not str
                        or not re.fullmatch(r'generations/work-' + re.escape(record.remote_id)
                                            + r'-[0-9a-f]{32}/receipt\.json', proof['relative_receipt'])
                        or type(proof['sha256']) is not str or not _SHA.fullmatch(proof['sha256'])):
                    continue
                relative = proof['relative_receipt']
                # Force fresh full hashing even if this object has cached the receipt.
                self.__dict__.setdefault('_receipt_cache', {}).pop(relative, None)
                receipt, digest = self._receipt(relative)
                if (digest != proof['sha256'] or receipt['work_id'] != record.remote_id
                        or receipt['author_id'] != record.author_id
                        or receipt['page_count'] != record.page_count
                        or receipt['illustration_type'] != record.illustration_type
                        or receipt['x_restrict'] != record.x_restrict
                        or receipt['title'] != record.title
                        or receipt['author_name'] != record.author_name
                        or receipt['tags'] != list(record.tags)
                        or receipt['created_at'] != record.created_at
                        or _stand_in_pages(receipt)):
                    continue
            except (OSError, ValueError, TypeError, KeyError, RecursionError):
                # Candidate-only read failures cannot veto a normal save.
                continue
            while True:
                context.checkpoint()
                try:
                    with writer_fence(self.root), self.work_lock(record.remote_id):
                        check = getattr(context, 'request_wait_checkpoint', None)
                        if check is not None:
                            check()
                        if download_scope is not None:
                            download_scope.verify_observed()
                        if (self.legacy_quarantine is not None
                                and self.legacy_quarantine.download_state(record)[1] != legacy_token):
                            raise ManagedDownloadError('legacy quarantine changed during download')
                        state = self._generations.state_snapshot()
                        if (self._generations._work_token(state, record.remote_id) != token
                                or state['exclusions'].get(record.remote_id)):
                            raise ManagedDownloadError('generation compare-and-swap rejected')
                        self._generations.publish(record.remote_id, relative, digest,
                            intent.update_date if intent is not None else '',
                            intent.expected_receipt_sha256 if intent is not None else (previous[2] if previous else None),
                            intent.expected_relative_receipt if intent is not None else (previous[0] if previous else None), fingerprint,
                            expected_work_state_token=token)
                        from .saved_media_guard import published_verified
                        published_verified(self, 'image', record.remote_id, (relative, digest))
                        self._remove_recovery_witness(path, proof_bytes)
                    return relative
                except JobRequestPaused:
                    continue
        return None

    @staticmethod
    def _remove_recovery_witness(path, expected):
        # The index is already durable. A changed or unreadable witness stays put.
        try:
            if _read_bounded(path, 4096) == expected:
                native_io_path(path).unlink()
        except (OSError, ManagedDownloadError):
            pass

    def _cleanup_job_partials(self, job_id, work_id):
        """Clean only flat staging folders durably associated with this job.

        Unmarked legacy folders and foreign/unknown entries are retained.
        Completed outputs/generations are never deletion candidates.
        """
        root=native_io_path(self.incomplete);_safe_path(root)
        for marker in root.glob('partial-*.owner.json'):
            if not re.fullmatch(r'partial-[a-f0-9]{32}\.owner\.json',marker.name):continue
            try:
                data=json.loads(_read_bounded(marker,4096))
                if data!={'schema':'pixivvault-partial-v1','job_id':job_id,'work_id':work_id}:continue
                folder=root/marker.name.removesuffix('.owner.json')
                if folder.exists():
                    _safe_path(folder);children=list(folder.iterdir())
                    if len(children)>MAX_PAGES+1:continue
                    if any(p.name!='receipt.json' and _FILE.fullmatch(p.name) is None for p in children):continue
                    for p in children:_safe_path(p,file=True)
                    for p in children:p.unlink()
                    folder.rmdir()
                marker.unlink()
            except (OSError,ValueError,TypeError):
                continue  # A changed/foreign folder cannot be safely removed.

    def _run_locked(self, job, context, *, intent=None) -> str:
        # The reservation preserves one staging writer without holding a
        # mutex while requests, pacing or cooperative pause wait.
        with self._writer:
            if self._writer_active:
                raise ManagedDownloadError("managed writer already active")
            self._writer_active = True
        try:
            stage = _SaveStage.PREPARE
            if self.closed or job.kind != "pixiv-illust" or type(job.target_id) is not str or not _ID.fullmatch(job.target_id):
                raise ManagedDownloadError("managed job rejected")
            context.checkpoint()
            stage = _SaveStage.RECORD_LOOKUP
            record = _record(self.resolve_record(job.target_id), job.target_id)
            stage = _SaveStage.PREPARE
            # Refuse a new work the store could not record, before it is downloaded (a save with no
            # intent lands in outputs/ and used to be refused only afterwards).
            self._generations.assert_room(record.remote_id, indexed=True)
            job_id=getattr(job,'job_id',None)
            if type(job_id) is not str or not 1<=len(job_id)<=128:job_id='untracked-'+uuid4().hex
            legacy_pages,legacy_token=(self.legacy_quarantine.download_state(record)
                if self.legacy_quarantine is not None else (frozenset(),None))
            legacy_purged=(self.legacy_quarantine.purged_pages(record.remote_id)
                if self.legacy_quarantine is not None else frozenset())
            if legacy_pages and legacy_pages==frozenset(range(record.page_count)):
                raise ManagedDownloadError('legacy artwork is quarantined')
            _safe_path(self.outputs)
            from .managed_download_requests import ManagedAuthorIntent
            from .managed_download_requests import accepted_author_fingerprint
            if intent is not None and (not isinstance(intent, ManagedAuthorIntent)
                    or intent.record != record or intent.work_id != job.target_id):
                raise ManagedDownloadError('accepted author intent changed')
            fingerprint = (accepted_author_fingerprint(intent, getattr(job, 'job_id', None))
                           if intent is not None else None)
            # Only this work's active receipt determines idempotency/CAS.
            # Scanning+decoding every previously saved image for *each* work
            # in an author batch was quadratic in stored image bytes. Full
            # catalog validation still occurs at startup and library refresh.
            # Read and validate the expected active generation atomically with
            # acceptance's final receipt check, but do not hold the lock over
            # network/image I/O: queued same-ID requests must still deduplicate.
            reused = None
            with self.work_lock(record.remote_id):
                start_state = self._generations.state_snapshot()
                active_entry = start_state['entries'].get(record.remote_id)
                work_state_token = self._generations._work_token(start_state, record.remote_id)
                excluded_pages = frozenset(int(page) for page in
                                           start_state['exclusions'].get(record.remote_id, {}))
                previous = None
                if active_entry is not None:
                    relative = active_entry['relative_receipt']
                    receipt, digest, present = self._receipt_with_repair_status(
                        relative, record.remote_id, start_state['exclusions'].get(record.remote_id, {}))
                    if digest != active_entry['sha256'] or receipt['work_id'] != record.remote_id:
                        raise ManagedDownloadError('active receipt verification failed')
                    previous = (relative, receipt, digest)
                    if intent is None:
                        if (receipt['page_count'] != record.page_count or
                                receipt['illustration_type'] != record.illustration_type or
                                receipt['author_id'] != record.author_id):
                            raise ManagedDownloadError('saved artwork metadata changed')
                        if present:
                            reused = relative
                if intent is not None:
                    actual_digest = previous[2] if previous is not None else None
                    current_date = active_entry['update_date'] if active_entry else None
                    # Crash after the pointer commit but before the job's SQLite
                    # terminal commit: verify and reuse the durable new generation.
                    if (previous is not None and present and current_date == intent.update_date
                            and active_entry.get('accepted_fingerprint') == fingerprint
                            and previous[1]['author_id'] == record.author_id
                            and previous[1]['page_count'] == record.page_count
                            and previous[1]['illustration_type'] == record.illustration_type):
                        reused = previous[0]
                    if reused is None and (actual_digest != intent.expected_receipt_sha256
                            or (previous[0] if previous is not None else None) != intent.expected_relative_receipt
                            or intent.mode == 'new' and previous is not None
                            or intent.mode == 'updated' and previous is None):
                        raise ManagedDownloadError('author download generation changed')
            if reused is not None:
                context.progress(record.page_count, record.page_count)
                context.checkpoint()
                self._cleanup_job_partials(job_id, record.remote_id)
                return reused
            repair_snapshot = None
            if previous is not None and not present and excluded_pages:
                repair_snapshot = self._exclusion_repair_snapshot(record, previous, work_state_token)
            stage = _SaveStage.IDENTITY
            account = self.client.verify_identity()
            from .account_scope import AccountScope
            download_scope = AccountScope(account, self.client) if hasattr(self.client, "_verified_identity") else None
            context.checkpoint()
            can_recover = (type(account) is str and _ID.fullmatch(account)
                           and not legacy_pages and not excluded_pages)
            recovery_date = ''
            if intent is not None or can_recover:
                stage = _SaveStage.REVISION_LOOKUP
                recovery_date = self._download_revision(record, optional=intent is None)
                if intent is not None and recovery_date != intent.update_date:
                    raise ManagedDownloadError('author metadata changed since selection')
                context.checkpoint()
                if recovery_date and can_recover:
                    stage = _SaveStage.PREPARE
                    recovered = self._recover_unindexed_author(
                        record, intent, recovery_date, previous, account, work_state_token, fingerprint,
                        legacy_token, context, download_scope)
                    if recovered is not None:
                        context.progress(record.page_count, record.page_count)
                        self._cleanup_job_partials(job_id, record.remote_id)
                        return recovered
            # A reused/adopted receipt is not a first save. The unread observer
            # only sees this attempt on the ordinary path to a new publication.
            before_baseline = getattr(self, '_before_save_unread_baseline', None)
            if callable(before_baseline):
                before_baseline(record.remote_id, job_id, getattr(job, 'attempt', None), previous is None)
            stage = _SaveStage.PAGE_LOOKUP
            urls = self.client.get_artwork_original_pages(job.target_id)
            context.checkpoint()
            if (type(urls) not in (list, tuple) or len(urls) != record.page_count
                    or any(type(url) is not str or len(url) > 4096 for url in urls)
                    or len(set(urls)) != len(urls)):
                raise ManagedDownloadError("original page list rejected")
            stage = _SaveStage.STAGING
            folder = native_io_path(self.incomplete) / ("partial-" + uuid4().hex)
            folder.mkdir()
            _write(folder.with_name(folder.name+'.owner.json'),json.dumps(dict(
                schema='pixivvault-partial-v1',job_id=job_id,work_id=record.remote_id)).encode())
            files = []
            total_bytes = 0
            stage = _SaveStage.PROGRESS
            context.progress(0, len(urls))
            for index, url in enumerate(urls, 1):
                stage = _SaveStage.PREPARE
                context.checkpoint()
                if (self.legacy_quarantine is not None
                        and self.legacy_quarantine.download_state(record)[1]!=legacy_token):
                    raise ManagedDownloadError('legacy quarantine changed during download')
                if index-1 in legacy_pages:
                    # Like the original, an emptied page is simply not taken; a hidden
                    # stand-in keeps the receipt complete.
                    data=(_purged_stand_in() if index-1 in legacy_purged
                          else self.legacy_quarantine.download_proof(record,index-1))
                elif index - 1 in excluded_pages:
                    if previous is None or index > previous[1]['page_count']:
                        raise ManagedDownloadError('quarantine recovery proof unavailable')
                    if repair_snapshot is not None and index - 1 in repair_snapshot[1]:
                        data = _purged_stand_in()
                    elif repair_snapshot is not None:
                        # Only the pinned local original. The ordinary read path
                        # must continue to reject any incomplete generation.
                        entry = previous[1]['files'][index - 1]
                        path = (self.root / previous[0]).parent / entry['name']
                        data = _read_bounded(path, MAX_PAGE_BYTES)
                        if len(data) != entry['bytes'] or hashlib.sha256(data).hexdigest() != entry['sha256']:
                            raise ManagedDownloadError('quarantine repair page changed')
                    elif self._page_is_purged(previous[0], index - 1, previous[1]['files'][index - 1]):
                        data = _purged_stand_in()
                    else:
                        data = self._read_saved_page_proof(previous[0], index - 1, previous[2])
                else:
                    stage = _SaveStage.ORIGINAL_REQUEST
                    try:
                        data = None
                        if (self.author_storage is not None and intent is not None
                                and intent.mode == 'updated' and previous is not None and present
                                and not legacy_pages and not excluded_pages
                                and not self.author_storage.bookmark_for(job, aid=record.author_id)):
                            data = self.author_storage.existing_update_page(record, previous, index - 1, url)
                        if data is None:
                            data = read_saved_image(self.client, url)
                    except Exception:
                        stage = _SaveStage.PROGRESS
                        context.checkpoint()
                        stage = _SaveStage.ORIGINAL_REQUEST
                        raise
                stage = _SaveStage.PROGRESS
                context.checkpoint()
                stage = _SaveStage.RESPONSE_VALIDATION
                ext, fmt, width, height = _image(data)
                total_bytes += len(data)
                if total_bytes > MAX_TOTAL:
                    raise ManagedDownloadError("managed download size exceeded",
                                               reason_code="download_size_limit")
                name = f"page-{index}.{ext}"
                stage = _SaveStage.FIRST_WRITE if index == 1 else _SaveStage.PAGE_WRITE
                _write(folder / name, data)
                stage = _SaveStage.PROGRESS
                files.append({"name": name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                              "format": fmt, "width": width, "height": height})
                context.progress(index, len(urls))
            stage = _SaveStage.VERIFICATION
            receipt = {"version": 1, "source": "pixiv-original", "work_id": record.remote_id,
                       "author_id": record.author_id, "author_name": record.author_name,
                       "title": record.title, "tags": list(record.tags), "created_at": record.created_at,
                       "saved_at": datetime.now(timezone.utc).isoformat(), "illustration_type": record.illustration_type,
                       "x_restrict": record.x_restrict, "page_count": len(files), "files": files}
            if record.bookmark_count is not None:
                receipt["bookmark_count"] = record.bookmark_count
            context.checkpoint()
            destination = native_io_path(self.generation_outputs)
            final = destination / f"work-{record.remote_id}-{uuid4().hex}"
            # Verify the staged bytes before they enter the completed namespace.
            for entry in files:
                staged = _read_bounded(folder / entry['name'], MAX_PAGE_BYTES)
                if hashlib.sha256(staged).hexdigest() != entry['sha256']:
                    raise ManagedDownloadError('staged image verification failed')
            context.checkpoint()
            if intent is not None or recovery_date:
                # Pre-publish revision gate while bytes remain in incomplete/.
                # A normal revision drift must not create an immutable orphan
                # in generations/ and steadily exhaust capacity on retries.
                stage = _SaveStage.REVISION_LOOKUP
                current_date = self._download_revision(record, optional=intent is None)
                if intent is None and not current_date:
                    recovery_date = ''  # Unconfirmed revision: publish without a recovery witness.
                elif current_date != recovery_date:
                    raise ManagedDownloadError('author metadata changed during download')
                context.checkpoint()
            stage = _SaveStage.PUBLICATION
            from .managed_root_writer import writer_fence
            from .job_service import JobRequestPaused
            proof_path = None
            while True:
                context.checkpoint()
                try:
                    with writer_fence(self.root), self.work_lock(record.remote_id):
                        state_check = getattr(context, 'request_wait_checkpoint', None)
                        if state_check is not None:
                            state_check()
                        if download_scope is not None:
                            download_scope.verify_observed()
                        if (self.legacy_quarantine is not None
                                and self.legacy_quarantine.download_state(record)[1]!=legacy_token):
                            raise ManagedDownloadError('legacy quarantine changed during download')
                        if self._generations.work_state_token(record.remote_id) != work_state_token:
                            raise ManagedDownloadError('generation compare-and-swap rejected')
                        if repair_snapshot is not None and self._exclusion_repair_snapshot(
                                record, previous, work_state_token) != repair_snapshot:
                            raise ManagedDownloadError('quarantine repair targets changed')
                        # Another process may have filled the store since the initial admission check.
                        self._generations.assert_room(record.remote_id, indexed=True)
                        self._generations.prepare_for_publication()
                        receipt['generation'] = self._generations.committed_generation()
                        _write(folder / "receipt.json", json.dumps(receipt, ensure_ascii=False, sort_keys=True).encode("utf-8"))
                        _fsync_dir(folder)
                        relative = f"generations/{final.name}/receipt.json"
                        if recovery_date and can_recover:
                            receipt_bytes = _read_bounded(folder / 'receipt.json', MAX_RECEIPT_BYTES)
                            proof = {'version': 1, 'account': account, 'work_id': record.remote_id,
                                     'author_id': record.author_id, 'page_count': record.page_count,
                                     'illustration_type': record.illustration_type,
                                     'update_date': recovery_date, 'work_state_token': work_state_token,
                                     'relative_receipt': relative, 'sha256': hashlib.sha256(receipt_bytes).hexdigest()}
                            proof_path = native_io_path(self.incomplete) / f'recovery-{record.remote_id}-{uuid4().hex}.json'
                            proof_bytes = json.dumps(proof, sort_keys=True).encode('utf-8')
                            _write(proof_path, proof_bytes)
                            _fsync_dir(self.incomplete)
                        if self.author_storage is not None:
                            from .author_storage import artwork_sources
                            proof_hash = hashlib.sha256(_read_bounded(folder / 'receipt.json', MAX_RECEIPT_BYTES)).hexdigest()
                            storage = self.author_storage
                            use_folder = storage.services.preferences.get_setting('use_work_folder', '0') == '1'
                            sources = artwork_sources(folder, receipt, urls if use_folder else ())
                            if legacy_pages or excluded_pages:
                                raise ManagedPageQuarantined('excluded artwork cannot be published')

                            def recheck():
                                if hasattr(context, 'cancel_checkpoint'):
                                    context.cancel_checkpoint()
                                if download_scope is not None:
                                    download_scope.verify_observed()
                                if self._generations.work_state_token(record.remote_id) != work_state_token:
                                    raise ManagedDownloadError('generation changed before author publication')
                                if (self.legacy_quarantine is not None and
                                        self.legacy_quarantine.download_state(record)[1] != legacy_token):
                                    raise ManagedDownloadError('quarantine changed before author publication')

                            storage.publish(record.author_id, record.author_name, {proof_hash: sources},
                                            recheck, bookmark=storage.bookmark_for(job, aid=record.author_id))
                            recheck()
                            final.mkdir()
                            (folder / 'receipt.json').rename(final / 'receipt.json')
                        else:
                            folder.rename(final)
                        _fsync_dir(destination)
                        _, digest = self._receipt(relative)
                        expected_previous_sha256 = (
                            intent.expected_receipt_sha256 if intent is not None
                            else (previous[2] if previous is not None else None)
                        )
                        expected_previous_relative_receipt = (
                            intent.expected_relative_receipt if intent is not None
                            else (previous[0] if previous is not None else None)
                        )
                        self._generations.publish(record.remote_id, relative, digest,
                            intent.update_date if intent is not None else '',
                            expected_previous_sha256,
                            expected_previous_relative_receipt, fingerprint,
                            expected_work_state_token=work_state_token)
                        from .saved_media_guard import published_verified
                        published_verified(self, 'image', record.remote_id, (relative, digest))
                        if proof_path is not None:
                            self._remove_recovery_witness(proof_path, proof_bytes)
                    break
                except JobRequestPaused:
                    # The nonparking check runs before any publication write.
                    continue
            from .saved_ai_metadata import record_observation
            record_observation(self, record.remote_id, digest, record.ai_type)
            self._cleanup_job_partials(job_id,record.remote_id)
            return relative
        except ManagedDownloadError as error:
            _warn_save_failure(stage, error)
            raise
        except JobCancelled:
            raise
        except Exception as error:
            _warn_save_failure(stage, error)
            if (type(error) is HTTPStatusRejected and error.status_code == 404
                    and not getattr(error, 'cleanup_failed', False)
                    and not getattr(error, 'gate_cleanup_errors', ())):
                code = 'http_not_found'
            else:
                code = job_failure_code(error)
            raise ManagedDownloadError("managed download failed", reason_code=code) from None
        finally:
            with self._writer:
                self._writer_active = False
