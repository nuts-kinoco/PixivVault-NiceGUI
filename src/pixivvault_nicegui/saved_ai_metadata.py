"""Local AI classification from already observed scalar data, bound to an exact receipt.

Do not add fields to any managed receipt or request another Pixiv read. Unknown
values (including legacy receipts without a matching observation) stay unknown.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from threading import Lock

from .fs_paths import native_io_path, sqlite_readonly_uri

_ID = re.compile(r"[1-9][0-9]{0,19}\Z")
_SHA = re.compile(r"[a-f0-9]{64}\Z")
_FOLDER = ".pixivvault-observed-ai-v1"
_OWNER = b"pixivvault/observed-ai/v1"
_CREATE_LOCK = Lock()


def known(value):
    return value if type(value) is int and value in (0, 1, 2) else None


def _owned(owner):
    from .managed_downloads import IDENTITY, MARKER, _json_unique, _read_bounded

    if getattr(owner, "closed", False):
        raise ValueError("saved AI source retired")
    root = _bounded(owner.root)
    check = getattr(owner, "assert_owned", None)
    if callable(check):
        check()
    if (
        json.loads(_read_bounded(_bounded(root / MARKER), 4096), object_pairs_hook=_json_unique)
        != IDENTITY
    ):
        raise ValueError("saved AI source retired")
    return root


_PRIVATE = "ai-facts"
_PRIVATE_OWNER = b"pixivvault/observed-ai/v2:"
_MAX_PATH_UNITS = 32767  # extended Windows path including final NUL


def _bounded(path):
    def units(s):
        return len(s.encode("utf-16-le", "strict")) // 2

    if units(str(path)) + 1 > _MAX_PATH_UNITS:
        raise ValueError("optional metadata path too long")
    path = native_io_path(path)
    if units(str(path)) + 1 > _MAX_PATH_UNITS or any(units(x) > 255 for x in path.parts[1:]):
        raise ValueError("optional metadata path too long")
    return path


def _observation_store(owner, digest, *, create=False):
    """A marked native-storage sibling of author-storage; never a child of artwork-originals."""
    from uuid import uuid4
    from .managed_downloads import _read_bounded, _safe_path, _write
    from .native_profile import (
        ROOT_NAMES,
        STORAGE_FOLDER,
        STORAGE_IDENTITY,
        STORAGE_MARKER,
        _owned_marker,
    )

    root = _owned(owner)
    area = root.parent
    if root.name != ROOT_NAMES["pixiv_download_root"] or area.name != STORAGE_FOLDER:
        raise ValueError("no independently owned ancillary area")
    _bounded(area / STORAGE_MARKER)
    _owned_marker(area, STORAGE_MARKER, STORAGE_IDENTITY)
    folder = _bounded(area / _PRIVATE)
    marker = _bounded(folder / "id")
    _bounded(folder / digest)  # preflight even before creating the directory
    _safe_path(folder)
    if create:
        with _CREATE_LOCK:
            if not folder.exists():
                token = uuid4().hex
                staging = _bounded(area / (".ai-facts-" + token))
                staging.mkdir()
                _write(_bounded(staging / "id"), _PRIVATE_OWNER + token.encode("ascii"))
                try:
                    staging.rename(folder)
                except FileExistsError:
                    pass  # Another process published its own complete store.
    raw = _read_bounded(marker, 100)
    if (
        not raw.startswith(_PRIVATE_OWNER)
        or re.fullmatch(b"[0-9a-f]{32}", raw[len(_PRIVATE_OWNER) :]) is None
    ):
        raise ValueError("foreign AI metadata store")
    return folder, raw[len(_PRIVATE_OWNER) :] + b":"


def record_observation(owner, wid, digest, value):
    """Only ancillary data; neither failure nor absence changes save success."""
    from .managed_downloads import _write

    if (
        known(value) is None
        or type(wid) is not str
        or not _ID.fullmatch(wid)
        or type(digest) is not str
        or not _SHA.fullmatch(digest)
        or getattr(owner, "read_only", False)
        or getattr(getattr(owner, "author_storage", None), "read_only", False)
        or getattr(owner, "_verify_cache_writable", True) is False
    ):
        return
    try:
        folder, prefix = _observation_store(owner, digest, create=True)
        _write(_bounded(folder / digest), prefix + f"{wid}:{digest}:{value}".encode("ascii"))
    except (ValueError, OSError, RuntimeError):
        return


def _old_store(root):
    # Read earlier supplementary records only on an already initialized,
    # verified root. Never bootstrap an index or repair a foreign folder.
    from .managed_downloads import _read_bounded, _safe_path
    from .managed_generations import ManagedGenerations

    folder = _bounded(root / _FOLDER)
    _safe_path(folder)
    if _read_bounded(_bounded(folder / "OWNER"), 128) != _OWNER:
        raise ValueError("foreign legacy AI metadata store")
    reader = ManagedGenerations.open_read_only(root)
    reader.state_snapshot(verify_quarantine_payloads=False, recover=False)
    return folder, b""


def _observed(owner, root, refs, cancelled):
    from .managed_downloads import _read_bounded

    found = {}
    for get in (lambda: _observation_store(owner, refs[0][1]), lambda: _old_store(root)):
        if cancelled() or all(key in found for key in refs):
            break
        try:
            folder, prefix = get()
        except (ValueError, OSError, RuntimeError):
            continue
        for wid, digest in refs:
            if cancelled():
                return found
            if (wid, digest) in found:
                continue
            try:
                raw = _read_bounded(_bounded(folder / digest), 160)
            except (OSError, ValueError):
                continue
            for flag in (0, 1, 2):
                if raw == prefix + f"{wid}:{digest}:{flag}".encode("ascii"):
                    found[wid, digest] = flag
                    break
    return found


def _safe_db_path(root):
    from .managed_downloads import _safe_path

    path = _bounded(root / ".pixivvault-managed-metadata.sqlite3")
    _safe_path(path, file=True)
    if path.stat().st_nlink != 1:
        raise ValueError("unsafe metadata database")
    for suffix in ("-journal", "-wal", "-shm"):
        aux = _bounded(path.with_name(path.name + suffix))
        _safe_path(aux, file=True)
        if suffix == "-wal" and aux.exists() and aux.stat().st_size:
            raise ValueError("metadata writer not settled")
    return path


def _db_classifications(root, refs, cancelled):
    from contextlib import closing
    from .metadata_ledger import MAX_METADATA_BYTES, _safe_metadata

    found = {}
    try:
        path = _safe_db_path(root)

        def stamp(p):
            info = p.stat(follow_symlinks=False)
            return info.st_dev, info.st_ino

        before = stamp(path)
        with closing(sqlite3.connect(sqlite_readonly_uri(path, immutable=False), uri=True, timeout=0.1)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            if db.execute("PRAGMA user_version").fetchone()[0] not in (0, 1):
                return {}
            for wid, digest in refs:
                if cancelled():
                    return found
                row = db.execute(
                    "SELECT json_body,json_sha FROM metadata WHERE work_id=? AND base_sha=? AND state='done' AND length(json_body)<=?",
                    (wid, digest, MAX_METADATA_BYTES),
                ).fetchone()
                if not row or type(row[0]) is not bytes or hashlib.sha256(row[0]).hexdigest() != row[1]:
                    continue
                try:
                    info = json.loads(row[0])
                    v = (
                        known(info.get("ai_type"))
                        if type(info) is dict and _safe_metadata(info) == row[0]
                        else None
                    )
                except (ValueError, UnicodeError, TypeError):
                    continue
                if v is not None:
                    found[wid, digest] = v
        if stamp(_safe_db_path(root)) != before:
            return {}  # Retired/replaced DB: independent observations still apply.
    except (sqlite3.Error, OSError, ValueError):
        # Do not reopen a broken DB per item; only this source is unavailable.
        return {}
    return found


def _read_owner(owner, refs, *, cancelled=lambda: False):
    if cancelled():
        return {}
    try:
        root = _owned(owner)
    except (ValueError, OSError, RuntimeError):
        return {}
    refs = tuple(
        (w, d)
        for w, d in refs
        if type(w) is str and type(d) is str and _ID.fullmatch(w) and _SHA.fullmatch(d)
    )
    if not refs or cancelled():
        return {}
    found = _db_classifications(root, refs, cancelled)
    missing = [key for key in refs if key not in found]
    if missing and not cancelled():
        found.update(_observed(owner, root, missing, cancelled))
    return found


def read_ai_types(owner, receipts):
    if owner is None:
        return {}
    owned = {}
    for relative, rec, digest in receipts:
        if (
            type(rec) is not dict
            or type(rec.get("work_id")) is not str
            or not _ID.fullmatch(rec["work_id"])
            or type(digest) is not str
            or not _SHA.fullmatch(digest)
        ):
            continue  # leave invalid receipt handling to the ordinary verifier
        try:
            actual = (
                owner.receipt_owner(relative, digest)
                if getattr(owner, "receipt_owner", None)
                else owner
            )
        except (ValueError, OSError, KeyError, RuntimeError):
            continue
        if getattr(actual, "root", None) is not None:
            owned.setdefault(id(actual), (actual, []))[1].append((rec["work_id"], digest))
    found = {}
    for source, refs in owned.values():
        found.update(_read_owner(source, refs))
    return found


def partial_display_ai(groups, cancelled):
    """Enrich only the private DTO; never change the verified partial receipt."""
    owners = {}
    for wid, rows in groups.items():
        for pin, _ in rows:
            owners.setdefault(id(pin.owner), (pin.owner, []))[1].append((wid, pin.receipt_sha256))
    values = {}
    for owner, refs in owners.values():
        values.update(_read_owner(owner, refs, cancelled=cancelled))
    return {
        wid: tuple(
            (pin, dict(row, display_ai_type=values.get((wid, pin.receipt_sha256)))) for pin, row in rows
        )
        for wid, rows in groups.items()
    }


def _intent_key(operation_id, spec):
    raw = json.dumps(spec, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    return hashlib.sha256(
        b"pixivvault:observed-ai:intent:v1\0" + operation_id.encode("utf-8") + b"\0" + raw
    ).hexdigest()


def record_intent_ai(owner, operation_id, spec, wid, flag):
    record_observation(owner, wid, _intent_key(operation_id, spec), flag)


def read_intent_ai(owner, operation_id, spec, wid):
    try:
        root = _owned(owner)
        key = _intent_key(operation_id, spec)
        return _observed(owner, root, ((wid, key),), lambda: False).get((wid, key))
    except (OSError, ValueError, RuntimeError):
        return None
