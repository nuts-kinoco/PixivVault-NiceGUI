"""Safe, verified copy-and-switch migration for native PixivVault storage.

Existing data is never deleted automatically. A move copies every file into a
private staging directory inside the destination parent, verifies file count,
byte sizes, and SHA-256 hashes against the source, and promotes the staging
directory atomically only after full verification passes.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import errno
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
from threading import Event
from typing import Callable
from uuid import uuid4

from .fs_paths import native_io_path
from .managed_network_stop_storage_binding import OWNER_MARKER
from .media_jobs import validate_media_roots
from .native_profile import (
    NativeProfileError, STORAGE_FOLDER, STORAGE_IDENTITY, STORAGE_MARKER,
    _absolute, _assert_chain, _existing, _owned_marker,
)
from .test_owner_runtime import require_inside

MOVE_KEEP_ORIGINAL_NOTICE = (
    '保存先を変更し、既存データを新しい保存先へコピー・検証しました。'
    '元の保存先は残してあります。不要なら手動で削除してください。'
)

_CHUNK_BYTES = 1024 * 1024
_STAGE_PREFIX = '.pixivvault-move-stage-'
_ARTWORK_RECEIPT_RE = re.compile(
    r'^artwork-originals/(?:outputs|generations)/work-([1-9][0-9]{0,19})-[0-9a-f]{32}/receipt\.json$'
)
_ROOT_LOCAL_STOP_NAMES = frozenset({
    '.pixivvault-network-stop.sqlite3',
    '.pixivvault-network-stop.sqlite3.lock',
    '.pixivvault-network-stop.sqlite3-journal',
    '.pixivvault-network-stop.sqlite3-wal',
    '.pixivvault-network-stop.sqlite3-shm',
})
_MEDIA_STOP_ROOTS = ('artwork-originals', 'novels', 'ugoira')
_Hardlink = tuple[int, int, int]  # device, inode, link count
_HARDLINK_ERROR = '保存先の外を参照するか、参照先を確認できないハードリンクが含まれています。'


class StorageMoveError(ValueError):
    """User-safe fixed diagnostic for storage move failures."""


class StorageMoveInsufficientSpaceError(StorageMoveError):
    """Destination volume lacks sufficient free space."""


class StorageMoveCancelledError(StorageMoveError):
    """User cancelled the storage move before publication."""


class StorageMoveVerificationError(StorageMoveError):
    """Post-copy count, size, or SHA-256 verification failed."""


class StorageMoveDestinationExistsError(StorageMoveError):
    """Destination already contains a PixivVault-NiceGUI directory."""


class StorageMoveRollbackError(StorageMoveError):
    """A failed migration could not verify removal of its new copies."""


class StorageMoveOwnershipError(StorageMoveError):
    """Source or destination ownership/STOP boundaries forbid migration."""


@dataclass(frozen=True, slots=True)
class StorageMoveSummary:
    source_parent: Path
    dest_parent: Path
    source_base: Path
    dest_base: Path
    work_count: int
    file_count: int
    total_bytes: int
    required_bytes: int
    free_bytes: int
    destination_exists: bool
    has_data: bool


@dataclass(frozen=True, slots=True)
class StorageMoveResult:
    source_parent: Path
    dest_parent: Path
    source_base: Path
    dest_base: Path
    work_count: int
    file_count: int
    total_bytes: int


def format_bytes(num_bytes: int) -> str:
    value = max(0, int(num_bytes))
    units = ('B', 'KB', 'MB', 'GB', 'TB')
    scaled = float(value)
    for idx, unit in enumerate(units):
        if scaled < 1024.0 or idx == len(units) - 1:
            if unit == 'B':
                return f'{int(scaled)} B'
            if scaled >= 100:
                return f'{scaled:.0f} {unit}'
            if scaled >= 10:
                return f'{scaled:.1f} {unit}'
            return f'{scaled:.2f} {unit}'
        scaled /= 1024.0
    return f'{value} B'


def _is_enospc(error: OSError) -> bool:
    return (
        getattr(error, 'errno', None) == errno.ENOSPC
        or getattr(error, 'winerror', None) in (39, 112)
    )


def _check_cancel(cancel_event: Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise StorageMoveCancelledError('データの移動を中断しました。元の保存先の設定のままです。')


def _assert_safe_entry(info: os.stat_result) -> None:
    if stat.S_ISLNK(info.st_mode) or (getattr(info, 'st_file_attributes', 0) & 0x400):
        raise StorageMoveOwnershipError('リンクやreparse pointを含む保存先は移動できません。')
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        raise StorageMoveOwnershipError('通常のファイル・フォルダ以外を含む保存先は移動できません。')


def _assert_file_link(info: os.stat_result, source_link: _Hardlink | None = None) -> None:
    if source_link is None:
        matches = info.st_nlink == 1
    else:
        matches = (info.st_dev, info.st_ino, info.st_nlink) == source_link
    if not matches:
        raise StorageMoveOwnershipError(_HARDLINK_ERROR)


def _validate_endpoints(
    source_parent: Path,
    dest_parent: Path,
    *,
    profile_root: Path | None = None,
) -> tuple[Path, Path, Path, Path]:
    try:
        src_parent = _absolute(source_parent, kind='directory')
        dst_parent = _absolute(dest_parent, kind='directory')
        _existing(src_parent, kind='directory')
        _existing(dst_parent, kind='directory')
        src_base = src_parent / STORAGE_FOLDER
        dst_base = dst_parent / STORAGE_FOLDER
        require_inside(src_base)
        require_inside(dst_base)
        _assert_chain(src_base, kind='directory')
        _assert_chain(dst_base, kind='directory')
        if src_parent.resolve() == dst_parent.resolve():
            raise StorageMoveError('移動元と移動先に同じフォルダは指定できません。')
        try:
            validate_media_roots(src_base, dst_base)
            if profile_root is not None:
                validate_media_roots(dst_base, Path(profile_root))
        except ValueError:
            raise StorageMoveError('移動元・移動先・設定領域が重なっているため移動できません。') from None
        if not src_base.exists():
            raise StorageMoveError('元の保存先にデータ領域が見つかりません。')
        _owned_marker(src_base, STORAGE_MARKER, STORAGE_IDENTITY)
    except StorageMoveError:
        raise
    except NativeProfileError as exc:
        raise StorageMoveError(str(exc)) from None
    except (OSError, ValueError):
        raise StorageMoveError('保存先のパスを確認できませんでした。') from None
    return src_parent, dst_parent, src_base, dst_base


def _scan_storage_tree(
    source_base: Path,
) -> tuple[list[str], list[tuple[str, int]], int, dict[str, _Hardlink]]:
    """Inventory the source and prove every hardlink name belongs to the copied tree."""
    rel_dirs: list[str] = []
    rel_files: list[tuple[str, int]] = []
    works: set[tuple[str, str]] = set()
    links: dict[str, _Hardlink] = {}
    root_io = native_io_path(source_base)

    def walk(current_io: Path, rel_prefix: str) -> None:
        try:
            entries = sorted(os.scandir(current_io), key=lambda item: item.name)
        except OSError:
            raise StorageMoveError('元の保存先のフォルダを読み取れませんでした。') from None
        for entry in entries:
            name = entry.name
            if name.startswith(_STAGE_PREFIX):
                continue
            rel = f'{rel_prefix}/{name}' if rel_prefix else name
            child_io = current_io / name
            try:
                info = os.lstat(child_io)
            except OSError:
                raise StorageMoveError('元の保存先のファイル情報を読み取れませんでした。') from None
            _assert_safe_entry(info)
            if stat.S_ISDIR(info.st_mode):
                rel_dirs.append(rel)
                walk(child_io, rel)
            else:
                # Never silently drop or move unmigrated root-local STOP gates.
                parts = rel.split('/')
                if len(parts) == 2 and parts[0] in _MEDIA_STOP_ROOTS and parts[1] in _ROOT_LOCAL_STOP_NAMES:
                    raise StorageMoveOwnershipError(
                        '取得停止履歴を含む保存先は移動できません。先に停止履歴の移行を行ってください。'
                    )
                if info.st_nlink != 1:
                    if info.st_nlink < 2 or not info.st_dev or not info.st_ino:
                        raise StorageMoveOwnershipError(_HARDLINK_ERROR)
                    links[rel] = (info.st_dev, info.st_ino, info.st_nlink)
                rel_files.append((rel, info.st_size))
                if name == 'receipt.json':
                    art_match = _ARTWORK_RECEIPT_RE.fullmatch(rel)
                    if art_match is not None:
                        works.add(('artwork', art_match.group(1)))
                    elif rel.startswith('novels/') and not rel.startswith('novels/incomplete/'):
                        works.add(('novel', rel.rsplit('/', 1)[0]))
                    elif rel.startswith('ugoira/frames/'):
                        works.add(('ugoira', rel.rsplit('/', 1)[0]))

    walk(root_io, '')
    names_by_file = Counter((device, inode) for device, inode, _ in links.values())
    if any(names_by_file[device, inode] != count for device, inode, count in links.values()):
        raise StorageMoveOwnershipError(_HARDLINK_ERROR)
    return rel_dirs, rel_files, len(works), links


def has_existing_storage_data(source_parent: Path | None) -> bool:
    """Return True if source_parent holds an owned storage directory with user data."""
    if source_parent is None:
        return False
    try:
        parent = Path(source_parent)
        if not parent.is_absolute() or not parent.is_dir():
            return False
        base = parent / STORAGE_FOLDER
        require_inside(base)
        _assert_chain(base, kind='directory')
        if not base.is_dir():
            return False
        _owned_marker(base, STORAGE_MARKER, STORAGE_IDENTITY)
        marker_names = {STORAGE_MARKER, OWNER_MARKER}
        for entry in os.scandir(native_io_path(base)):
            if entry.name.startswith(_STAGE_PREFIX):
                continue
            if entry.name not in marker_names:
                return True
        return False
    except Exception:
        return False


def _required_bytes(total_bytes: int, file_count: int, reserve_bytes: int | None) -> int:
    reserve = max(64 * 1024, 4096 * file_count) if reserve_bytes is None else max(0, int(reserve_bytes))
    return total_bytes + reserve


def _direct_outputs(base):
    """Copy only paths referenced by this installation. Never walk the selected parent."""
    from .author_storage import LEDGER, _load, _target, _ID, linked_pair
    from .managed_downloads import _safe_path
    ledger = native_io_path(base / LEDGER)
    files = {}
    try:
        _safe_path(ledger)
        if ledger.exists():
            for path in ledger.glob('*.json'):
                if not _ID.fullmatch(path.stem):
                    continue
                entries = _load(path)
                for key, (container, names) in entries.items():
                    if key.endswith('.master'):
                        continue
                    if not (container.lower().endswith((f'({path.stem}).zip', f'({path.stem})'))
                            or re.fullmatch(r'☆ブックマーク\([1-9][0-9]{0,19}\)', container)):
                        raise ValueError()
                    for number, name in enumerate(names):
                        source = _target(ledger.parent.parent, container, name)
                        if source not in files:
                            master = entries.get(key + '.master')
                            peer = None
                            if master:
                                if not master[0].endswith(f'({path.stem})'):
                                    raise ValueError()
                                peer = _target(ledger.parent.parent, master[0], master[1][number])
                                linked_pair(source, peer)
                            else:
                                _safe_path(source, file=True)
                            files[source] = source.stat().st_size, peer
    except (OSError, TypeError, ValueError, AttributeError):
        raise StorageMoveVerificationError('作者ZIP・作品ファイルの参照先を確認できません。') from None
    return files


def _copy_direct(files, src_parent, dst_parent, stage, cancel_event, published):
    from .author_storage import _regular_file_id, linked_pair
    from .managed_downloads import _safe_path
    plans = []
    for source, (size, peer) in files.items():
        _check_cancel(cancel_event)
        target = native_io_path(dst_parent) / source.relative_to(native_io_path(src_parent))
        _safe_path(target, file=True)
        link = dest_peer = None
        if peer:
            link = linked_pair(source, peer)
            dest_peer = native_io_path(dst_parent) / peer.relative_to(native_io_path(src_parent))
            _safe_path(dest_peer, file=True)
            if dest_peer.exists() or target.exists():
                raise StorageMoveDestinationExistsError('移動先に同名のブックマークがあります。')
        if target.exists():
            if _hash_regular_file(source) != _hash_regular_file(target):
                raise StorageMoveDestinationExistsError('移動先に内容の異なる同名の作品があります。')
            continue
        candidate = stage / (uuid4().hex + '.part')
        proof = _copy_regular_file(source, candidate, cancel_event=cancel_event, source_link=link)
        if (proof[1] != size or _hash_regular_file(candidate, cancel_event=cancel_event) != proof
                or _hash_regular_file(source, cancel_event=cancel_event, source_link=link) != proof):
            raise StorageMoveVerificationError('作者ZIP・作品ファイルのコピーを確認できません。')
        plans.append((candidate, target, dest_peer))
    _check_cancel(cancel_event)
    for candidate, target, dest_peer in plans:
        _check_cancel(cancel_event)
        _safe_path(target.parent)
        target.parent.mkdir(parents=True, exist_ok=True)
        _safe_path(target.parent)
        staged_file = native_io_path(candidate)
        identity = _regular_file_id(staged_file)
        # Record each published path immediately. The POSIX exclusive-link
        # path is recorded before unlinking the stage, which can also fail.
        if os.name == 'nt':
            staged_file.rename(target)
            published.append((target, identity))
        else:
            os.link(staged_file, target)
            published.append((target, identity))
            staged_file.unlink()
        if dest_peer:
            _safe_path(dest_peer.parent)
            dest_peer.parent.mkdir(parents=True, exist_ok=True)
            _safe_path(dest_peer.parent)
            os.link(target, dest_peer)
            published.append((dest_peer, identity))
            linked_pair(target, dest_peer)


def inspect_storage_move(
    source_parent: Path,
    dest_parent: Path,
    *,
    profile_root: Path | None = None,
    disk_usage_fn=None,
    reserve_bytes: int | None = None,
) -> StorageMoveSummary:
    """Inspect existing storage and destination free space without modifying disk."""
    src_parent, dst_parent, src_base, dst_base = _validate_endpoints(
        source_parent, dest_parent, profile_root=profile_root,
    )
    rel_dirs, rel_files, work_count, _ = _scan_storage_tree(src_base)
    direct = _direct_outputs(src_base)
    file_count = len(rel_files) + len(direct)
    total_bytes = sum(size for _, size in rel_files) + sum(size for size, _ in direct.values())
    required = _required_bytes(total_bytes, file_count, reserve_bytes)
    usage_fn = shutil.disk_usage if disk_usage_fn is None else disk_usage_fn
    try:
        free_bytes = int(usage_fn(dst_parent).free)
    except OSError:
        raise StorageMoveError('移動先の空き容量を確認できませんでした。') from None
    marker_names = {STORAGE_MARKER, OWNER_MARKER}
    has_data = bool(rel_dirs) or any(rel not in marker_names for rel, _ in rel_files)
    return StorageMoveSummary(
        source_parent=src_parent,
        dest_parent=dst_parent,
        source_base=src_base,
        dest_base=dst_base,
        work_count=work_count,
        file_count=file_count,
        total_bytes=total_bytes,
        required_bytes=required,
        free_bytes=free_bytes,
        destination_exists=dst_base.exists(),
        has_data=has_data,
    )


def _hash_regular_file(
    path: Path,
    *,
    cancel_event: Event | None = None,
    source_link: _Hardlink | None = None,
) -> tuple[str, int]:
    io_path = native_io_path(path)
    info = os.lstat(io_path)
    _assert_safe_entry(info)
    if not stat.S_ISREG(info.st_mode):
        raise StorageMoveVerificationError('検証対象が通常ファイルではありません。')
    _assert_file_link(info, source_link)
    digest = hashlib.sha256()
    total = 0
    with io_path.open('rb') as stream:
        _assert_file_link(os.fstat(stream.fileno()), source_link)
        while True:
            _check_cancel(cancel_event)
            chunk = stream.read(_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def _copy_regular_file(
    src_file: Path,
    dst_file: Path,
    *,
    cancel_event: Event | None = None,
    source_link: _Hardlink | None = None,
) -> tuple[str, int]:
    """Copy one regular file cleanly with fsync; returns (sha256_hex, byte_size)."""
    src_io = native_io_path(src_file)
    dst_io = native_io_path(dst_file)
    info = os.lstat(src_io)
    _assert_safe_entry(info)
    if not stat.S_ISREG(info.st_mode):
        raise StorageMoveOwnershipError('通常ファイル以外はコピーできません。')
    _assert_file_link(info, source_link)
    digest = hashlib.sha256()
    total = 0
    with src_io.open('rb') as reader, dst_io.open('xb') as writer:
        _assert_file_link(os.fstat(reader.fileno()), source_link)
        while True:
            _check_cancel(cancel_event)
            chunk = reader.read(_CHUNK_BYTES)
            if not chunk:
                break
            writer.write(chunk)
            digest.update(chunk)
            total += len(chunk)
        writer.flush()
        os.fsync(writer.fileno())
    return digest.hexdigest(), total


def _cleanup_stage(stage: Path) -> None:
    """Safely delete only our own unpublished staging tree without following links."""
    stage_io = native_io_path(stage)
    try:
        info = os.lstat(stage_io)
    except FileNotFoundError:
        return
    except OSError:
        return
    if stat.S_ISLNK(info.st_mode) or (getattr(info, 'st_file_attributes', 0) & 0x400):
        return
    if not stat.S_ISDIR(info.st_mode):
        return
    if not stage.name.startswith(_STAGE_PREFIX):
        return

    def remove_tree(current: Path) -> None:
        try:
            entries = list(os.scandir(current))
        except OSError:
            return
        for entry in entries:
            child = current / entry.name
            try:
                child_info = os.lstat(child)
            except OSError:
                continue
            if stat.S_ISLNK(child_info.st_mode) or (getattr(child_info, 'st_file_attributes', 0) & 0x400):
                continue
            if stat.S_ISDIR(child_info.st_mode):
                remove_tree(child)
            else:
                try:
                    os.unlink(child)
                except OSError:
                    pass
        try:
            os.rmdir(current)
        except OSError:
            pass

    remove_tree(stage_io)


def _verify_staged_copy(
    source_base: Path,
    stage: Path,
    expected_dirs: list[str],
    expected_files: dict[str, tuple[str, int, bytes | None]],
    source_links: dict[str, _Hardlink],
    *,
    cancel_event: Event | None = None,
    on_progress: Callable[[str, int, int, int, int], None] | None = None,
) -> tuple[int, int]:
    """Independently verify directory set, file count, sizes, and SHA-256 hashes."""
    stage_dirs: list[str] = []
    stage_files: dict[str, int] = {}
    stage_io = native_io_path(stage)

    def scan_stage(current_io: Path, rel_prefix: str) -> None:
        for entry in sorted(os.scandir(current_io), key=lambda item: item.name):
            rel = f'{rel_prefix}/{entry.name}' if rel_prefix else entry.name
            child_io = current_io / entry.name
            info = os.lstat(child_io)
            _assert_safe_entry(info)
            if stat.S_ISDIR(info.st_mode):
                stage_dirs.append(rel)
                scan_stage(child_io, rel)
            else:
                _assert_file_link(info)
                stage_files[rel] = info.st_size

    scan_stage(stage_io, '')

    if set(stage_dirs) != set(expected_dirs):
        raise StorageMoveVerificationError('コピー後のフォルダ構成が一致しませんでした。')
    if len(stage_files) != len(expected_files) or set(stage_files) != set(expected_files):
        raise StorageMoveVerificationError('コピー後のファイル件数が一致しませんでした。')

    total_expected_bytes = sum(size for _, size, _ in expected_files.values())
    if sum(stage_files.values()) != total_expected_bytes:
        raise StorageMoveVerificationError('コピー後の合計サイズが一致しませんでした。')

    total_count = len(expected_files)
    verified_count = 0
    verified_bytes = 0
    for rel in sorted(expected_files):
        _check_cancel(cancel_event)
        expected_sha, expected_size, synthetic_bytes = expected_files[rel]
        if stage_files[rel] != expected_size:
            raise StorageMoveVerificationError('コピー後のファイルサイズが一致しませんでした。')
        dst_sha, dst_size = _hash_regular_file(stage / rel, cancel_event=cancel_event)
        if dst_size != expected_size or dst_sha != expected_sha:
            raise StorageMoveVerificationError('コピー後のハッシュ検証に失敗しました。')
        if synthetic_bytes is None:
            src_sha, src_size = _hash_regular_file(
                source_base / rel, cancel_event=cancel_event, source_link=source_links.get(rel),
            )
            if src_size != dst_size or src_sha != dst_sha:
                raise StorageMoveVerificationError('元の保存先とのハッシュ検証に失敗しました。')
        verified_count += 1
        verified_bytes += dst_size
        if on_progress is not None:
            on_progress('verify', verified_count, total_count, verified_bytes, total_expected_bytes)

    marker_path = native_io_path(stage / STORAGE_MARKER)
    if not marker_path.is_file() or marker_path.read_bytes() != STORAGE_IDENTITY:
        raise StorageMoveVerificationError('移動先の所有マーカー検証に失敗しました。')

    return verified_count, verified_bytes


def copy_and_verify_storage(
    source_parent: Path,
    dest_parent: Path,
    *,
    profile_root: Path | None = None,
    owner_binding_bytes: bytes | None = None,
    disk_usage_fn=None,
    reserve_bytes: int | None = None,
    on_progress: Callable[[str, int, int, int, int], None] | None = None,
    cancel_event: Event | None = None,
) -> StorageMoveResult:
    """Copy source storage into a staging dir, verify count/size/SHA-256, and promote atomically."""
    _check_cancel(cancel_event)
    src_parent, dst_parent, src_base, dst_base = _validate_endpoints(
        source_parent, dest_parent, profile_root=profile_root,
    )
    if dst_base.exists():
        raise StorageMoveDestinationExistsError(
            '移動先にすでに PixivVault-NiceGUI フォルダが存在するため、上書きを防いで中止しました。別のフォルダを選んでください。'
        )
    rel_dirs, rel_files, work_count, source_links = _scan_storage_tree(src_base)
    direct = _direct_outputs(src_base)
    file_count = len(rel_files) + len(direct)
    total_bytes = sum(size for _, size in rel_files) + sum(size for size, _ in direct.values())
    extra_binding = (
        owner_binding_bytes is not None
        and not any(rel == OWNER_MARKER for rel, _ in rel_files)
    )
    extra_bytes = len(owner_binding_bytes) if extra_binding else 0
    required = _required_bytes(total_bytes + extra_bytes, file_count + int(extra_binding), reserve_bytes)
    usage_fn = shutil.disk_usage if disk_usage_fn is None else disk_usage_fn
    try:
        free_bytes = int(usage_fn(dst_parent).free)
    except OSError:
        raise StorageMoveError('移動先の空き容量を確認できませんでした。') from None
    if free_bytes < required:
        raise StorageMoveInsufficientSpaceError(
            f'移動先の空き容量が不足しています（必要: {format_bytes(required)} / 空き: {format_bytes(free_bytes)}）。'
        )

    stage = dst_parent / f'{_STAGE_PREFIX}{uuid4().hex}'
    require_inside(stage)
    promoted = False
    try:
        native_io_path(stage).mkdir(exist_ok=False)
        for rel_dir in rel_dirs:
            _check_cancel(cancel_event)
            native_io_path(stage / rel_dir).mkdir(parents=True, exist_ok=True)

        expected_files: dict[str, tuple[str, int, bytes | None]] = {}
        copied_count = 0
        copied_bytes = 0
        for rel_file, _expected_size in rel_files:
            _check_cancel(cancel_event)
            src_file = src_base / rel_file
            dst_file = stage / rel_file
            sha_hex, size = _copy_regular_file(
                src_file, dst_file, cancel_event=cancel_event, source_link=source_links.get(rel_file),
            )
            expected_files[rel_file] = (sha_hex, size, None)
            copied_count += 1
            copied_bytes += size
            if on_progress is not None:
                on_progress('copy', copied_count, file_count, copied_bytes, total_bytes)

        if owner_binding_bytes is not None:
            owner_dest = native_io_path(stage / OWNER_MARKER)
            if extra_binding:
                with owner_dest.open('xb') as stream:
                    stream.write(owner_binding_bytes)
                    stream.flush()
                    os.fsync(stream.fileno())
                expected_files[OWNER_MARKER] = (
                    hashlib.sha256(owner_binding_bytes).hexdigest(),
                    len(owner_binding_bytes),
                    owner_binding_bytes,
                )
            elif not owner_dest.is_file() or owner_dest.read_bytes() != owner_binding_bytes:
                raise StorageMoveOwnershipError('元の保存先の所有バインディングが一致しません。')

        verified_count, verified_bytes = _verify_staged_copy(
            src_base, stage, rel_dirs, expected_files, source_links,
            cancel_event=cancel_event, on_progress=on_progress,
        )
        _check_cancel(cancel_event)
        # A name can move outside the tree without changing its file's link count.
        try:
            _assert_chain(src_base, kind='directory')
        except NativeProfileError as exc:
            raise StorageMoveOwnershipError(str(exc)) from None
        _, _, _, current_links = _scan_storage_tree(src_base)
        if current_links != source_links:
            raise StorageMoveOwnershipError(_HARDLINK_ERROR)
        _check_cancel(cancel_event)
        if dst_base.exists():
            raise StorageMoveDestinationExistsError(
                '移動先にすでに PixivVault-NiceGUI フォルダが存在するため、上書きを防いで中止しました。'
            )
        from .author_storage import _remove_created_file
        published = []
        try:
            _copy_direct(direct, src_parent, dst_parent, stage, cancel_event, published)
            verified_count += len(direct)
            verified_bytes += sum(size for size, _ in direct.values())
            _check_cancel(cancel_event)
            native_io_path(stage).rename(native_io_path(dst_base))
            promoted = True
        except BaseException:
            cleaned = [_remove_created_file(path, identity) for path, identity in reversed(published)]
            if not all(cleaned):
                raise StorageMoveRollbackError(
                    'コピーの取り消しを確認できません。元の保存先の設定のままです。移動先を確認してください。'
                ) from None
            raise
        return StorageMoveResult(
            source_parent=src_parent,
            dest_parent=dst_parent,
            source_base=src_base,
            dest_base=dst_base,
            work_count=work_count,
            file_count=verified_count,
            total_bytes=verified_bytes,
        )
    except StorageMoveError:
        raise
    except OSError as exc:
        if _is_enospc(exc):
            raise StorageMoveInsufficientSpaceError(
                'コピー中に移動先の空き容量が不足しました。元の保存先の設定のままです。'
            ) from None
        raise StorageMoveError('データのコピー中にエラーが発生しました。元の保存先の設定のままです。') from None
    finally:
        if not promoted:
            _cleanup_stage(stage)
