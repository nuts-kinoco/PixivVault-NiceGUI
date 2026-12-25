"""Process-only Pixiv home hold. Never store credentials, page text or the hold on disk."""
from contextlib import contextmanager
from threading import Lock, local


_lock = Lock()
_pending = None
_confirming = False
_draft = local()


def pending():
    return _pending is not None


def hold(status=None):
    from .pixiv_read_client import HomeVerificationPending, HTTPStatusRejected

    global _pending
    with _lock:
        _pending = object()
    if status is not None:
        # Keep the original status, in particular the existing terminal 429 policy.
        error = HTTPStatusRejected(status)
        error.verification_pending = True
        raise error
    raise HomeVerificationPending()


def require_open(*, confirmation=False):
    """Shared admission for workers, queue admission and the final wire checkpoint."""
    token = _pending
    if token is not None and not (confirmation and getattr(_draft, 'sending', None) is token):
        from .pixiv_read_client import HomeVerificationPending
        raise HomeVerificationPending()


def settings_confirmation(check):
    """Reserve one settings check without allowing any other worker to send."""
    global _confirming, _pending
    with _lock:
        if _confirming:
            from .pixiv_read_client import HomeVerificationPending
            raise HomeVerificationPending()
        _confirming = True
        _draft.token = _pending
    try:
        result, identity = check()
        with _lock:
            if result.ok and identity is not None and _pending is _draft.token:
                _pending = None
        return result, identity
    finally:
        with _lock:
            _confirming = False
        _draft.token = None


def verify_draft(reader):
    """Called only for a fresh selected-cookie reader, including durable STOP recovery."""
    from .request_policy import request_scope

    if getattr(_draft, 'token', None) is None:
        return reader.require_identity()
    _draft.reader = reader
    _draft.requests = iter(('home', 'identity'))
    try:
        with request_scope(allow_retry=False):
            identity = reader.require_identity()
        if next(_draft.requests, None) is not None:
            # A cached proof cannot release a hold.
            require_open()
        return identity
    finally:
        _draft.reader = None


@contextmanager
def read_attempt(reader, kind, *, csrf_home):
    if not pending():
        yield
        return
    # Destination validation binds these kinds to / and /ajax/user/extra.
    # A different reader, POST, CSRF fetch or a repeated GET cannot borrow the slot.
    if (csrf_home or getattr(_draft, 'sending', None) is not None or reader is not getattr(_draft, 'reader', None)
            or kind != next(_draft.requests, None)):
        require_open()
    _draft.sending = getattr(_draft, 'token', None)
    try:
        require_open(confirmation=True)
        yield
    finally:
        _draft.sending = None
