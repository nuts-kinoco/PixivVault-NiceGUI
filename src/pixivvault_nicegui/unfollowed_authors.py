"""One explicit GET-only, complete bookmark/following comparison."""
from contextlib import nullcontext
from dataclasses import dataclass
import time

from .bookmark_remote_adapter import positive_id, thumbnail_url, KINDS, VISIBILITIES, MAX_ITEMS_PER_ROUTE
from .job_service import JobCancelled
from .managed_network_stop_gate import (
    ManagedNetworkGateBusy,
    ManagedNetworkGateStorageError,
    ManagedNetworkStopped,
    _carry_gate_cleanup,
)
from .pixiv_read_client import (
    AuthenticationMissing,
    CookieSourceRejected,
    HTTPStatusRejected,
    ReadDeadlineExceeded,
    ResponseLimitExceeded,
)
from .request_policy import (
    EXPLICIT_GATE_WAIT_SECONDS,
    _SerialGetNotSent,
    bookmark_page_scope,
    explicit_gate_wait,
    request_scope,
    serial_get_wait,
)


@dataclass(frozen=True)
class UnfollowedAuthor:
    author_id: str
    name: str
    work_id: str
    kind: str
    thumbnail: str
    work_title: str = '無題'
    profile_img_url: str = ''


@dataclass(frozen=True)
class UnfollowedAuthors:
    account_id: str
    authors: tuple[UnfollowedAuthor, ...]


class UnfollowedAuthorsCancelled(Exception):
    """Internal cancellation signal raised when a fetch is no longer current."""


class UnfollowedAuthorFetchError(ValueError):
    """Safe failure preserving stage and sanitized classification without secrets."""

    def __init__(self, *, stage: str, error_type: str, status_code: int | None = None,
                 category: str = 'other'):
        self.stage = stage
        self.error_type = error_type
        self.status_code = (status_code if type(status_code) is int and 100 <= status_code <= 599
                            else None)
        self.category = category
        super().__init__('unfollowed-author-fetch-failed')


def classify_unfollowed_error(error: Exception) -> tuple[str, int | None, str]:
    error_type = type(error).__name__
    raw_status = getattr(error, 'status_code', None)
    status = raw_status if type(raw_status) is int and 100 <= raw_status <= 599 else None
    if isinstance(error, ManagedNetworkStopped):
        return error_type, status, 'stopped'
    if isinstance(error, ManagedNetworkGateBusy):
        return error_type, None, 'gate_busy'
    if isinstance(error, ManagedNetworkGateStorageError):
        return error_type, None, 'gate_storage'
    if isinstance(error, (AuthenticationMissing, CookieSourceRejected)):
        return error_type, None, 'auth'
    if isinstance(error, (UnfollowedAuthorsCancelled, JobCancelled)):
        return error_type, None, 'cancelled'
    if isinstance(error, ReadDeadlineExceeded):
        return error_type, None, 'timeout'
    if isinstance(error, ResponseLimitExceeded):
        return error_type, None, 'limit'
    if isinstance(error, HTTPStatusRejected):
        return error_type, status, 'stopped' if status == 429 else 'other'
    return error_type, None, 'other'


def fetch_unfollowed_authors(reader, *, kinds=KINDS, visibilities=VISIBILITIES,
                            is_current=lambda:True, max_items_per_route=MAX_ITEMS_PER_ROUTE,
                            checkpoint=None, progress=None, network_stop=None):
    """No cache writes; a partial route is never presented as a complete list."""
    stage = 'validate'

    def report(name: str):
        nonlocal stage
        stage = name
        if progress is not None:
            progress(name)

    def fetch_checkpoint():
        if not is_current():
            raise UnfollowedAuthorsCancelled()
        if checkpoint is not None:
            checkpoint()

    def identifier(value):
        parsed=positive_id(value)
        if parsed is None:raise ValueError()
        return str(int(parsed))

    page_progress = getattr(checkpoint, 'page_progress', None)
    if page_progress is None and progress is not None:
        page_progress = lambda: progress('page')

    try:
        if (not kinds or not visibilities or not set(kinds)<=set(KINDS)
                or not set(visibilities)<=set(VISIBILITIES)
                or len(kinds)!=len(set(kinds)) or len(visibilities)!=len(set(visibilities))
                or type(max_items_per_route) is not int or not 1<=max_items_per_route<=MAX_ITEMS_PER_ROUTE):
            raise ValueError()
        with (request_scope(checkpoint=fetch_checkpoint),
              explicit_gate_wait(),
              bookmark_page_scope(page_progress) if page_progress is not None else nullcontext()):
            report('identity')
            fetch_checkpoint()
            if network_stop is not None:
                try:
                    with serial_get_wait(time.monotonic() + EXPLICIT_GATE_WAIT_SECONDS, fetch_checkpoint):
                        network_stop.require_allowed()
                except _SerialGetNotSent as refusal:
                    raise _carry_gate_cleanup(refusal, refusal.error) from None
            account=identifier(reader.verify_identity())
            def check():
                fetch_checkpoint()
                if identifier(reader.require_identity())!=account:raise AuthenticationMissing()
            def bounded(rows):
                for index,row in enumerate(rows):
                    check()
                    if index>=max_items_per_route:raise ResponseLimitExceeded()
                    if not isinstance(row,dict):raise ValueError()
                    yield row
                check()
            candidates=[]
            report('bookmarks')
            for kind in kinds:
                method=reader.get_bookmarked_works if kind=='illustration' else reader.get_bookmarked_novels
                for rest in visibilities:
                    check()
                    for row in bounded(method(account,rest_type=rest)):
                        raw=positive_id(row.get('user_id'))
                        name=row.get('user_name') or ''
                        # The old UI omits inaccessible/deleted authors.
                        if raw is None or name=='-----':continue
                        candidates.append((identifier(raw),name,row,kind))
            authors={}
            if candidates:
                following=set()
                report('following')
                for rest in VISIBILITIES:
                    check()
                    for row in bounded(reader.get_following_users(account,rest_type=rest)):
                        following.add(identifier(row.get('user_id')))
                report('filter')
                for aid,name,row,kind in candidates:
                    check()
                    if aid in following:continue
                    if type(name) is not str or len(name)>256 or any(ord(ch)<32 for ch in name):raise ValueError()
                    wid=identifier(row.get('id'))
                    preview=thumbnail_url(row['thumb_url']) if row.get('thumb_url') else ''
                    if aid not in authors or (not authors[aid].thumbnail and preview):
                        title = row.get('title') or '無題'
                        if type(title) is not str:
                            raise ValueError()
                        try:
                            profile = thumbnail_url(row['profile_img_url']) if row.get('profile_img_url') else ''
                        except ValueError:
                            profile = ''
                        authors[aid]=UnfollowedAuthor(aid,name,wid,kind,preview,title,profile)
            check()
            return UnfollowedAuthors(account,tuple(authors.values()))
    except UnfollowedAuthorFetchError:
        raise
    except Exception as error:
        error_type, status_code, category = classify_unfollowed_error(error)
        raise UnfollowedAuthorFetchError(stage=stage, error_type=error_type,
                                         status_code=status_code, category=category) from None
