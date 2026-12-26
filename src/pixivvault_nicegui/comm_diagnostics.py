"""Bounded diagnostics: only fixed stages and categories are logged."""
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import stat
from threading import Lock, Thread

_STAGES = frozenset(("author_list", "media_preview", "media_preview_state",
                     "batch_author", "batch_pause", "batch_end"))
_BATCH_CODES = {
    "author_not_found": "not_found", "AuthorNotFound": "not_found",
    "AuthenticationMissing": "auth", "AccountMismatch": "account_changed",
    "InvalidPayload": "invalid_payload", "TransportFailed": "transport",
    "TimeoutError": "deadline", "ReadDeadlineExceeded": "deadline",
    "network_stopped": "stop_active", "process_rate_stopped": "stop_active",
    "verification_pending": "stop_pending", "retry_pending": "stop_pending",
    "network_gate_busy": "stop_busy", "network_gate_unavailable": "stop_unknown",
    "stopped": "cancelled", "interrupted": "interrupted",
    "selection_changed": "selection_changed",
}
_LOG = logging.getLogger(__name__)
_LOG_LOCK = Lock()
_UI_LOG_SLOT = Lock()
_FORMAT = "pixivvault-comm-failure-v1"
_LIMIT = 1024 * 1024


def diagnostic_root(services):
    return getattr(services, "preferences_root", None)


def _append(root, stage, category):
    from .legacy_metadata_export import _reject_links
    root = Path(root)
    if not root.is_absolute() or not root.is_dir():
        raise ValueError("diagnostic root unavailable")
    _reject_links(root)
    path = root / "pixiv-comm-failure-log.jsonl"
    line = (json.dumps(dict(format=_FORMAT, time_utc=datetime.now(timezone.utc).isoformat(),
                           stage=stage, category=category), ensure_ascii=True) + "\n").encode("ascii")
    flags = os.O_RDWR | os.O_APPEND | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    if not _LOG_LOCK.acquire(blocking=False):
        return
    try:
        _reject_links(path)
        try:
            fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
            created = True
        except FileExistsError:
            fd = os.open(path, flags, 0o600)
            created = False
        try:
            opened = os.fstat(fd)
            _reject_links(path)
            actual = path.lstat()
            if ((opened.st_dev, opened.st_ino) != (actual.st_dev, actual.st_ino) or
                    not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or
                    getattr(opened, "st_file_attributes", 0) & 0x400 or
                    opened.st_size + len(line) > _LIMIT):
                raise ValueError("diagnostic log is unavailable")
            if not created:
                os.lseek(fd, 0, os.SEEK_SET)
                first = os.read(fd, 4096).split(b"\n", 1)[0]
                header = json.loads(first)
                if type(header) is not dict or header.get("format") != _FORMAT:
                    raise ValueError("diagnostic log is not owned")
            if os.write(fd, line) != len(line):
                raise OSError("diagnostic log append was incomplete")
        finally:
            os.close(fd)
    finally:
        _LOG_LOCK.release()


def _category(reason):
    if type(reason) is str:
        return _BATCH_CODES.get(reason, "unknown")
    from .acquisition_stop import stop_code
    from .pixiv_read_client import (AuthenticationMissing, HTTPStatusRejected,
        InvalidPayload, ReadDeadlineExceeded, TransportFailed)
    stopped = stop_code(reason)
    if stopped in _BATCH_CODES:
        return _BATCH_CODES[stopped]
    if isinstance(reason, HTTPStatusRejected):
        return {401: "http_401", 403: "http_403", 404: "not_found", 429: "http_429"}.get(
            reason.status_code, "http_other")
    if isinstance(reason, AuthenticationMissing):
        return "auth"
    if isinstance(reason, (ReadDeadlineExceeded, TimeoutError)):
        return "deadline"
    if isinstance(reason, TransportFailed):
        return "transport"
    if isinstance(reason, InvalidPayload):
        return "invalid_payload"
    return "unknown"


def record_failure(stage, reason, *, root=None):
    try:
        if type(stage) is str and stage in _STAGES:
            category = _category(reason)
            _LOG.info("pv_comm_failure stage=%s category=%s", stage, category)
            if root is not None:
                _append(root, stage, category)
    except Exception:
        # Optional evidence must never interrupt user-facing failure handling.
        pass


def record_ui_failure(stage, reason, services):
    # At most one in-flight UI diagnostic; never queue behind slow disk.
    if not _UI_LOG_SLOT.acquire(blocking=False):
        return

    def write():
        try:
            record_failure(stage, reason, root=diagnostic_root(services))
        except Exception:
            pass
        finally:
            _UI_LOG_SLOT.release()
    try:
        Thread(target=write, name="pv-comm-diagnostic", daemon=True).start()
    except Exception:
        _UI_LOG_SLOT.release()


def record_batch_event(event, *, root=None):
    stage = event.get("event")
    if stage == "author_failed":
        record_failure("batch_author", event.get("error_code"), root=root)
    elif stage == "run_paused":
        record_failure("batch_pause", event.get("reason"), root=root)
    elif stage == "run_end" and event.get("outcome") in ("failed", "stopped", "interrupted"):
        record_failure("batch_end", event.get("error_code") or event.get("outcome"), root=root)
