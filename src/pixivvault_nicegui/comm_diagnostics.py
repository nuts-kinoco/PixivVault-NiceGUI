"""Bounded diagnostics: only fixed stages and categories are logged."""
import logging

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


def record_failure(stage, reason):
    if type(stage) is str and stage in _STAGES:
        _LOG.info("pv_comm_failure stage=%s category=%s", stage, _category(reason))


def record_batch_event(event):
    stage = event.get("event")
    if stage == "author_failed":
        record_failure("batch_author", event.get("error_code"))
    elif stage == "run_paused":
        record_failure("batch_pause", event.get("reason"))
    elif stage == "run_end" and event.get("outcome") in ("failed", "stopped", "interrupted"):
        record_failure("batch_end", event.get("error_code") or event.get("outcome"))
