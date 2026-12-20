"""One explicitly selected discovery artwork description, never images or metadata.

This adapter owns no reader lifecycle. Only the pre-existing bounded, identity-
verified GET method is called, with both selected work/author IDs supplied.
"""
from __future__ import annotations

import logging

from .discovery_description import MAX_DESCRIPTION, layout
from .pixiv_read_client import HTTPStatusRejected
from .managed_network_stop_gate import ManagedNetworkStopped


class SummaryFetchFailed(ValueError):
    """Public failure without source bytes, account details, URLs or HTTP body."""


class SummaryNotFound(SummaryFetchFailed):
    """The selected illustration detail returned HTTP 404."""


def fetch_summary(reader, work_id: str, author_id: str) -> str:
    """Return verified HTML source text; a truly empty description is ``''``.

    Missing, None, non-string or oversized descriptions are failures, not
    equivalent to an artwork whose author deliberately supplied empty text.
    """
    if (type(work_id) is not str or not work_id.isascii() or not work_id.isdecimal()
            or not work_id or work_id[0] == '0' or
            type(author_id) is not str or not author_id.isascii()
            or not author_id.isdecimal() or not author_id or author_id[0] == '0'):
        raise SummaryFetchFailed('invalid selected work')
    method = getattr(reader, 'get_artwork_metadata_raw', None)
    if not callable(method):
        raise SummaryFetchFailed('description reader unavailable')
    stage = 'read'
    try:
        from .request_policy import explicit_gate_wait, request_checkpoint
        with explicit_gate_wait():
            request_checkpoint()
            raw = method(work_id, author_id)
            request_checkpoint()
        stage = 'validate'
        if (type(raw) is not dict or str(raw.get('id')) != work_id
                or str(raw.get('userId')) != author_id or 'description' not in raw):
            raise SummaryFetchFailed('description identity or field unavailable')
        description = raw['description']
        if type(description) is not str or len(description) > MAX_DESCRIPTION:
            raise SummaryFetchFailed('description invalid')
        # Validation uses the existing safe HTML-as-text/link parser; neither
        # the untrusted HTML nor arbitrary reader exceptions enter UI/logs.
        layout(description, 24.0, 12)
        return description
    except Exception as error:
        status = error.status_code if isinstance(error, (HTTPStatusRejected, ManagedNetworkStopped)) else None
        if type(status) is not int or not 100 <= status <= 599:
            status = None
        logging.getLogger(__name__).warning('summary failure stage=%s type=%s status=%s',
                                           stage, type(error).__name__, status)
        if stage == 'read' and isinstance(error, HTTPStatusRejected) and status == 404:
            raise SummaryNotFound('description unavailable') from None
        raise SummaryFetchFailed('description unavailable') from None
