"""Conservative persistent verification cache for startup media recovery.

This cache is strictly an optimization: any missing, malformed, unreadable,
tampered, or mismatched entry falls back to full verification. Cache hits
require matching receipt SHA-256 digests, directory modification times, exact
directory file listings, file sizes, nanosecond mtimes, and file identity
(inode/single-link regular file without symlinks or reparse points).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import time

from .fs_paths import native_io_path
from .managed_downloads import _fsync_dir, _json_unique, _read_bounded, _safe_path

RECEIPT_VERIFY_CACHE_FILE = '.pixivvault-receipt-verify-cache.json'
RECEIPT_VERIFY_CACHE_TMP = '.pixivvault-receipt-verify-cache.tmp'
UGOIRA_VERIFY_CACHE_FILE = '.pixivvault-ugoira-verify-cache.json'
UGOIRA_VERIFY_CACHE_TMP = '.pixivvault-ugoira-verify-cache.tmp'

_CACHE_VERSION = 1
_MAX_CACHE_BYTES = 128 * 1024 * 1024
_MAX_CACHE_ENTRIES = 250_000
_SHA_RE = re.compile(r'[0-9a-f]{64}\Z')


def is_sha256(value: object) -> bool:
    return type(value) is str and _SHA_RE.fullmatch(value) is not None


def folder_stat_signature(folder: Path) -> tuple[int, tuple[tuple[str, int, int, int], ...]] | None:
    """Conservative directory snapshot: dir mtime_ns + sorted (name, size, mtime_ns, ino).

    Returns None on any symlink, reparse point, subdirectory, hardlink, or I/O error,
    forcing full verification to handle or reject the anomaly.
    """
    try:
        io_folder = native_io_path(folder)
        _safe_path(io_folder)
        info = os.lstat(io_folder)
        if (not stat.S_ISDIR(info.st_mode)
                or stat.S_ISLNK(info.st_mode)
                or (getattr(info, 'st_file_attributes', 0) & 0x400)):
            return None
        items: list[tuple[str, int, int, int]] = []
        with os.scandir(io_folder) as listing:
            for entry in listing:
                child = os.lstat(entry.path)
                if (entry.is_symlink()
                        or stat.S_ISLNK(child.st_mode)
                        or not stat.S_ISREG(child.st_mode)
                        or child.st_nlink != 1
                        or (getattr(child, 'st_file_attributes', 0) & 0x400)):
                    return None
                items.append((entry.name, int(child.st_size), int(child.st_mtime_ns), int(child.st_ino)))
        return int(info.st_mtime_ns), tuple(sorted(items))
    except (OSError, ValueError):
        return None


def file_stat_tuple(path: Path) -> tuple[int, int, int] | None:
    """Conservative single-file snapshot: (size, mtime_ns, ino) for a safe regular file."""
    try:
        io_path = native_io_path(path)
        _safe_path(io_path, file=True)
        info = os.lstat(io_path)
        if (not stat.S_ISREG(info.st_mode)
                or stat.S_ISLNK(info.st_mode)
                or info.st_nlink != 1
                or (getattr(info, 'st_file_attributes', 0) & 0x400)):
            return None
        return int(info.st_size), int(info.st_mtime_ns), int(info.st_ino)
    except (OSError, ValueError):
        return None


def build_receipt_cache_entry(
    *,
    receipt_sha256: str,
    folder_sig: tuple[int, tuple[tuple[str, int, int, int], ...]],
    bound_sig: tuple[tuple[object, ...], ...] = (),
) -> dict:
    return {
        'receipt_sha256': receipt_sha256,
        'folder_mtime_ns': folder_sig[0],
        'files': [list(item) for item in folder_sig[1]],
        'bound': [list(item) for item in bound_sig],
    }


def receipt_cache_matches(
    cached: object,
    *,
    receipt_sha256: str,
    folder_sig: tuple[int, tuple[tuple[str, int, int, int], ...]] | None,
    bound_sig: tuple[tuple[object, ...], ...] | None,
) -> bool:
    if folder_sig is None or bound_sig is None or type(cached) is not dict:
        return False
    if (cached.get('receipt_sha256') != receipt_sha256
            or not is_sha256(receipt_sha256)
            or cached.get('folder_mtime_ns') != folder_sig[0]):
        return False
    raw_files = cached.get('files')
    if type(raw_files) is not list or len(raw_files) != len(folder_sig[1]):
        return False
    for left, right in zip(raw_files, folder_sig[1]):
        if type(left) is not list or len(left) != 4 or tuple(left) != right:
            return False
    raw_bound = cached.get('bound')
    if type(raw_bound) is not list or len(raw_bound) != len(bound_sig):
        return False
    for left, right in zip(raw_bound, bound_sig):
        if type(left) is not list or tuple(left) != right:
            return False
    return True


def build_ugoira_cache_entry(
    *,
    result: str,
    receipt_sha256: str,
    intent_sha256: str,
    pointer_sha256: str | None,
    dirs: tuple[tuple[str, int, tuple[tuple[str, int, int, int], ...]], ...],
    files: tuple[tuple[str, int, int, int], ...],
) -> dict:
    return {
        'result': result,
        'receipt_sha256': receipt_sha256,
        'intent_sha256': intent_sha256,
        'pointer_sha256': pointer_sha256,
        'dirs': [[rel, mtime_ns, [list(item) for item in items]] for rel, mtime_ns, items in dirs],
        'files': [list(item) for item in files],
    }


def ugoira_cache_matches(
    cached: object,
    *,
    root: Path,
    expected_result: str,
    intent_sha256: str,
    pointer_sha256: str | None,
    receipt_sha256: str,
) -> bool:
    if type(cached) is not dict:
        return False
    if (cached.get('result') != expected_result
            or cached.get('intent_sha256') != intent_sha256
            or cached.get('pointer_sha256') != pointer_sha256
            or cached.get('receipt_sha256') != receipt_sha256
            or not is_sha256(intent_sha256)
            or not is_sha256(receipt_sha256)
            or (pointer_sha256 is not None and not is_sha256(pointer_sha256))):
        return False
    raw_dirs = cached.get('dirs')
    raw_files = cached.get('files')
    if type(raw_dirs) is not list or type(raw_files) is not list or not raw_dirs:
        return False
    for item in raw_dirs:
        if type(item) is not list or len(item) != 3:
            return False
        rel, expected_mtime, expected_children = item
        if (type(rel) is not str or not rel or rel.startswith('/') or '..' in rel.split('/')
                or type(expected_mtime) is not int or type(expected_children) is not list):
            return False
        sig = folder_stat_signature(root / rel)
        if sig is None or sig[0] != expected_mtime or len(sig[1]) != len(expected_children):
            return False
        for left, right in zip(expected_children, sig[1]):
            if type(left) is not list or len(left) != 4 or tuple(left) != right:
                return False
    for item in raw_files:
        if type(item) is not list or len(item) != 4:
            return False
        rel, expected_size, expected_mtime, expected_ino = item
        if (type(rel) is not str or not rel or rel.startswith('/') or '..' in rel.split('/')
                or type(expected_size) is not int or type(expected_mtime) is not int
                or type(expected_ino) is not int):
            return False
        actual = file_stat_tuple(root / rel)
        if actual != (expected_size, expected_mtime, expected_ino):
            return False
    return True


def load_verify_cache(path: Path) -> dict[str, dict]:
    """Load persistent verification cache safely; any error returns empty dict."""
    try:
        io_path = native_io_path(path)
        if not io_path.exists():
            return {}
        raw = _read_bounded(io_path, _MAX_CACHE_BYTES)
        parsed = json.loads(raw, object_pairs_hook=_json_unique)
        if (type(parsed) is not dict
                or parsed.get('version') != _CACHE_VERSION
                or type(parsed.get('entries')) is not dict
                or len(parsed['entries']) > _MAX_CACHE_ENTRIES):
            return {}
        entries: dict[str, dict] = {}
        for key, value in parsed['entries'].items():
            if type(key) is str and type(value) is dict:
                entries[key] = value
        return entries
    except Exception:
        return {}


def save_verify_cache(path: Path, tmp_path: Path, entries: dict[str, dict]) -> bool:
    """Atomically persist verification cache; never raises on failure."""
    try:
        if len(entries) > _MAX_CACHE_ENTRIES:
            return False
        io_path = native_io_path(path)
        io_tmp = native_io_path(tmp_path)
        _safe_path(io_path.parent)
        payload = json.dumps(
            {'version': _CACHE_VERSION, 'entries': entries},
            ensure_ascii=True,
            separators=(',', ':'),
        ).encode('utf-8')
        if len(payload) > _MAX_CACHE_BYTES:
            return False
        if io_tmp.exists():
            _safe_path(io_tmp, file=True)
            io_tmp.unlink()
        with io_tmp.open('xb') as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        deadline = time.monotonic() + 1.0
        delay = 0.005
        while True:
            try:
                os.replace(io_tmp, io_path)
                break
            except PermissionError:
                if time.monotonic() + delay > deadline:
                    raise
                time.sleep(delay)
                delay = min(delay * 1.5, 0.05)
        _fsync_dir(io_path.parent)
        return True
    except Exception:
        try:
            io_tmp = native_io_path(tmp_path)
            if io_tmp.exists():
                _safe_path(io_tmp, file=True)
                io_tmp.unlink()
        except Exception:
            pass
        return False
