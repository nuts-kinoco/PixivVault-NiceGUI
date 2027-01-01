"""Bounded, GET-only Pixiv reader for explicitly supplied Netscape cookies.

No network or application configuration is consulted at construction. An
explicit native coordinator can persist verified expiry extensions. An
optional injected transport lets all behavior be tested without HTTP.
"""

from __future__ import annotations

import copy
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
import io
import json
import math
from html.parser import HTMLParser
from http.client import IncompleteRead
from http.cookiejar import CookieJar, DefaultCookiePolicy, MozillaCookieJar
from pathlib import Path
import re
from threading import RLock
import time
import warnings
import zlib
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, quote, unquote, parse_qsl
from urllib.request import (
    HTTPRedirectHandler, ProxyHandler, Request, build_opener,
)

from .media_parity_policy import (
    MediaPayloadRejected, NovelDocument, parse_novel_detail,
)
from .owned_https import OwnedHTTPSHandler, OwnedHTTPSPool, _EarlyObservedHTTPResponse, status_line_unverified
from .verification_page import PREFIX_LIMIT, challenge_headers, decode_prefix, is_html, verification_markers
from .retry_after import observe_retry_after
from . import home_verification


COOKIE_LIMIT = 1024 * 1024
JSON_LIMIT = 2 * 1024 * 1024
# Neither a verified session nor a well-formed JSON error proves a work-only
# denial. Keep every route on the immediate STOP path; do not probe after 403.
_SINGLE_WORK_KINDS = frozenset()
HTML_LIMIT = 8 * 1024 * 1024
MAX_IDENTITY_META = 1
MAX_IDENTITY_SCRIPTS = 1
# Flet imposed no image limit; 256 MiB comfortably covers observed 10+ MB images.
# Downloads are serial; display allows up to 10 concurrent images: 10 x 256 MiB
# = 2.5 GiB of encoded payload alone, plus copies and decoded pixels.
IMAGE_LIMIT = 256 * 1024 * 1024
MAX_HEADER_BYTES = 65536
MAX_URL_LENGTH = 4096
MAX_REQUEST_SECONDS = 10.0
MAX_OPERATION_SECONDS = 120.0
# Original PixivVault uses inactivity timeouts for large CDN payloads (15 s for
# download_image, 30 s for download_ugoira_zip_data) with no short total cap.
# Keep a generous emergency ceiling so an infinite Slowloris trickle still ends.
IMAGE_IDLE_TIMEOUT_SECONDS = 15.0
UGOIRA_ZIP_IDLE_TIMEOUT_SECONDS = 30.0
LARGE_MEDIA_MAX_SECONDS = 3600.0
MAX_ROUTE_PAGES = 1100
MAX_BOOKMARKS_PER_ROUTE = 50000
MAX_ARTWORK_PAGES = 1000
MAX_AUTHOR_WORKS = 50000
MAX_FOLLOWED_AUTHORS = 10000
FOLLOWING_PAGE_SIZE = 100
BOOKMARK_PAGE_SIZE = 48
API_ORIGIN = "https://www.pixiv.net"
CDN_HOST = "i.pximg.net"
_ID = re.compile(r"[1-9][0-9]{0,19}\Z")
_SESSION_ID = re.compile(r"([1-9][0-9]{0,19})_[^\s;]+")
_BOOKMARK_PATH = re.compile(
    r"/ajax/user/([1-9][0-9]{0,19})/(illusts|novels)/bookmarks\Z"
)
_PAGES_PATH = re.compile(r"/ajax/illust/([1-9][0-9]{0,19})/pages\Z")
_AUTHOR_ALL_PATH = re.compile(r"/ajax/user/([1-9][0-9]{0,19})/profile/all\Z")
_AUTHOR_DETAILS_PATH = re.compile(r"/ajax/user/([1-9][0-9]{0,19})/profile/illusts\Z")
_FOLLOWING_PATH = re.compile(r"/ajax/user/([1-9][0-9]{0,19})/following\Z")
_DETAIL_PATH = re.compile(r"/ajax/illust/([1-9][0-9]{0,19})\Z")
_NOVEL_DETAIL_PATH = re.compile(r"/ajax/novel/([1-9][0-9]{0,19})\Z")
_ORIGINAL_IMAGE_PATH = re.compile(
    r"/img-original/img/[0-9]{4}/[0-9]{2}/[0-9]{2}/"
    r"[0-9]{2}/[0-9]{2}/[0-9]{2}/([1-9][0-9]{0,19})(?:-[0-9a-f]{32})?_p(0|[1-9][0-9]*)"
    r"\.(?:jpg|jpeg|png|gif|webp)\Z"
)
_JSON_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": API_ORIGIN + "/",
    "Accept": "application/json",
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
    "Accept-Encoding": "identity",
}


class PixivReadError(Exception):
    """Safe-to-display error; no destination, payload or credential included."""

    message = "Pixiv read failed"

    def __init__(self):
        super().__init__(self.message)


class CookieSourceRejected(PixivReadError):
    message = "Cookie source rejected"


class _ReadCookieAdvanced(PixivReadError):
    """A prepared GET became stale before the first wire send."""


class DestinationRejected(PixivReadError):
    message = "Destination rejected"


class ReadDeadlineExceeded(PixivReadError):
    message = "Read deadline exceeded"


_BOOKMARK_SYNC_IDS = ContextVar("bookmark_sync_ids", default=None)
_READ_DEADLINE = ContextVar('pixivvault_read_deadline', default=None)
_CAPTURE_COOKIE_RESPONSE = ContextVar('pixivvault_capture_cookie_response', default=False)
_STARTUP_AUTH_OWNER = ContextVar('pixivvault_startup_auth_owner', default=None)
_LIST_IDENTITY_OWNER = ContextVar('pixivvault_list_identity_owner', default=None)


@contextmanager
def _startup_auth_owner(reader, policy):
    """Same selected reader, with the ordinary header's existing auth lane."""
    token = _STARTUP_AUTH_OWNER.set((reader, reader._transport, policy))
    try:
        yield
    finally:
        _STARTUP_AUTH_OWNER.reset(token)


def _primary_list_owner(reader, services):
    from .native_startup import NativeProfileBinding

    binding = getattr(services, 'native_profile', None)
    if (type(reader) is not LivePixivReadClient or type(binding) is not NativeProfileBinding
            or getattr(reader, '_launch_identity_lock', None) is None):
        return None
    launch = binding.launch_snapshot
    owner = binding._ordinary_startup_owner(launch.cookie_file) if launch and launch.cookie_file else None
    return owner if owner and owner[0] is services and owner[1] is reader else None


@dataclass(frozen=True)
class _ListIdentityLease:
    check: Callable[[], None]
    verify_selection: Callable[[], None]


@contextmanager
def _reuse_list_identity(reader, services, account, kind, *, startup_pin=None, following_store=None):
    """Lend one sealed reader's server proof only to this exact list operation."""
    from .request_policy import request_checkpoint, request_scope

    owner = _primary_list_owner(reader, services)
    proof = getattr(reader, '_list_identity_proof', None)
    if startup_pin is not None:
        pinned_owner, pinned_proof = startup_pin
        if (owner is None or any(a is not b for a, b in zip(owner, pinned_owner))
                or pinned_proof is None):
            raise AuthenticationMissing()
        proof = pinned_proof
    if owner is None:
        yield None
        return
    _services, _reader, launch, _local, _shared, coordinator, transport = owner

    def check():
        current = _primary_list_owner(reader, services)
        credential = coordinator.published_list_credential()
        # No lock or disk access under STOP admissions. The wire still checks
        # both STOP gates and the durable profile selection for every GET.
        if (current is None or any(a is not b for a, b in zip(current, owner))
                or credential is None or credential[1] != launch
                or credential[0][0].cookie_file != transport.cookie_path
                or proof is None or proof[0] is not credential[2] or proof[1] != account
                or reader._verified_identity != account or reader._auth_epoch != proof[2]
                or (following_store is not None and services.following_sync is not following_store)):
            raise AuthenticationMissing()

    def verify_selection():
        with coordinator.lock:
            check()
            coordinator.ensure_current(reader)
            check()

    try:
        check()
    except AuthenticationMissing:
        if startup_pin is not None:
            raise
        # No operation-local authorization: retain independent route checks.
        yield None
        return

    request_checkpoint()
    active = True

    def dispatch_check():
        if not active:
            raise AuthenticationMissing()
        check()

    context = _LIST_IDENTITY_OWNER.set((reader, account, kind, dispatch_check))
    try:
        with request_scope(checkpoint=dispatch_check, before_send=dispatch_check):
            dispatch_check()
            yield _ListIdentityLease(check, verify_selection)
            dispatch_check()
    finally:
        active = False
        _LIST_IDENTITY_OWNER.reset(context)


@contextmanager
def read_deadline_scope(deadline):
    """Bound this operation's actual HTTP reads without mutating a shared client."""
    if (type(deadline) not in (int, float) or not math.isfinite(deadline)
            or time.monotonic() >= deadline):
        raise ReadDeadlineExceeded()
    inherited = _READ_DEADLINE.get()
    effective = deadline if inherited is None else min(deadline, inherited)
    token = _READ_DEADLINE.set(effective)
    try:
        yield
    finally:
        _READ_DEADLINE.reset(token)


class ResponseRejected(PixivReadError):
    message = "HTTP response rejected"


class HomeVerificationPending(ResponseRejected):
    message = "Pixiv home verification pending"


class HTTPStatusRejected(ResponseRejected):
    """HTTP status preserved for conservative failure classification only."""

    def __init__(self, status_code: int, *, single_work_denied=False):
        if type(status_code) is not int or not 100 <= status_code <= 599:
            raise ValueError('invalid HTTP status')
        self.status_code = status_code
        self.single_work_denied = single_work_denied
        super().__init__()


class ArtworkNotFound(HTTPStatusRejected):
    """A 404 from the explicit artwork lookup, not identity verification."""

    def __init__(self):
        super().__init__(404)


class ArtworkDetailUnconfirmed(HTTPStatusRejected):
    """A detail 404 alone proves neither work absence nor session expiry."""

    def __init__(self):
        super().__init__(404)


class AuthorNotFound(HTTPStatusRejected):
    """The requested author's profile endpoint returned 404."""

    def __init__(self):
        super().__init__(404)


class ResponseLimitExceeded(PixivReadError):
    message = "Response limit exceeded"


class _HeaderLimitExceeded(ResponseLimitExceeded):
    """The header budget was exhausted before any body was read."""


class UgoiraResponseLimitExceeded(ResponseLimitExceeded):
    """The bounded ugoira archive response was too large."""


class InvalidPayload(PixivReadError):
    message = "Pixiv payload invalid"


class ArtworkUnavailable(InvalidPayload):
    """A known per-artwork restriction/type, never a malformed API envelope."""
    message = "Pixiv artwork unavailable for this operation"


class ArtworkUnsupported(ArtworkUnavailable):
    """The artwork exists but is unsupported by this direct download."""


class ApiRejected(PixivReadError):
    message = "Pixiv API rejected the read"


class AuthenticationMissing(PixivReadError):
    message = "Pixiv identity not verified"


class ClientClosed(PixivReadError):
    message = "Pixiv client closed"


class _PeerRateStopped(PixivReadError):
    """A shared 429 stopped this GET before dispatch, without an HTTP response."""


class TransportFailed(PixivReadError):
    message = "Pixiv transport failed"
    retryable = True


class _InterruptedRead(TransportFailed):
    """A transport failure that the configured retry loop must not repeat."""

    retryable = False


class _PooledConnectionLost(_InterruptedRead):
    """The reused connection disconnected before any HTTP response bytes."""


class _ReadBodyCancelled(PixivReadError):
    """Confirmed-200 body read interrupted by a non-blocking cancel checkpoint."""

    def __init__(self, cause: BaseException):
        super().__init__()
        self.cause = cause


def _media_idle_timeout(kind: str) -> float | None:
    if kind == "image":
        return IMAGE_IDLE_TIMEOUT_SECONDS
    if kind == "ugoira_zip":
        return UGOIRA_ZIP_IDLE_TIMEOUT_SECONDS
    return None


def _cdn_media_idle_timeout(parsed) -> float | None:
    port = parsed.port or 443
    if parsed.netloc != CDN_HOST or port != 443:
        return None
    if parsed.path.startswith("/img-zip-ugoira/"):
        return UGOIRA_ZIP_IDLE_TIMEOUT_SECONDS
    return IMAGE_IDLE_TIMEOUT_SECONDS


def _check_body_cancellation() -> None:
    from .job_service import JobRequestPaused
    from .request_policy import _SCOPE, _run_checkpoint

    for _, probe in _SCOPE.get().checkpoints:
        try:
            _run_checkpoint(probe)
        except JobRequestPaused:
            pass
        except PixivReadError:
            raise
        except Exception as error:
            raise _ReadBodyCancelled(error) from None


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


class _FrozenCookiePolicy(DefaultCookiePolicy):
    def set_ok(self, cookie, request):
        return False

    def return_ok(self, cookie, request):
        # stdlib return_ok logs cookie.name and cookie.value when its global
        # debug flag is on. Keep the same checks without logging credentials.
        for name in ('version', 'verifiability', 'secure', 'expires', 'port', 'domain'):
            if not getattr(self, 'return_ok_' + name)(cookie, request):
                return False
        return True


def _identifier(value: object) -> str:
    if type(value) not in (str, int):
        raise InvalidPayload()
    result = str(value)
    if not _ID.fullmatch(result):
        raise InvalidPayload()
    return result


def _payload_unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InvalidPayload()
        result[key] = value
    return result


def _payload_invalid_constant(_value):
    raise InvalidPayload()


def _discovery_record(row):
    """Normalize only supplied metadata; unknown counts/classification stay unknown."""
    if type(row) is not dict or row.get('isMasked',False) is not False:
        raise InvalidPayload()
    wid,aid=_identifier(row.get('id')),_identifier(row.get('userId'))
    title,name=row.get('title'),row.get('userName')
    if any(type(v) is not str or len(v)>512 or any(ord(c)<32 for c in v) for v in (title,name)):
        raise InvalidPayload()
    tags=row.get('tags',[])
    if type(tags) is dict:tags=tags.get('tags')
    if type(tags) is not list or len(tags)>100:raise InvalidPayload()
    tags=[t.get('tag') if type(t) is dict else t for t in tags]
    if any(type(t) is not str or len(t)>128 or any(ord(c)<32 for c in t) for t in tags):raise InvalidPayload()
    thumb=row.get('url','')
    if not thumb and type(row.get('urls')) is dict:
        thumb=row['urls'].get('small') or row['urls'].get('regular') or row['urls'].get('mini') or ''
    if type(thumb) is not str:raise InvalidPayload()
    if thumb:_validate_destination(thumb,'image')
    result=dict(id=wid,user_id=aid,title=title,user_name=name,tags=tags,
                thumbnail_url=thumb,is_masked=False)
    # Some already-fetched illustration detail payloads carry the complete
    # description. Keep it when supplied, without initiating a detail GET.
    # List/ranking payloads with no description remain explicitly unknown.
    if "description" in row and row["description"] is not None:
        body = row["description"]
        if type(body) is not str or len(body) > 131072:
            raise InvalidPayload()
        result["description"] = body
    for source,target in [('pageCount','page_count'),('illustType','illust_type'),('xRestrict','x_restrict'),
                          ('aiType','ai_type'),('bookmarkCount','bookmark_count'),('width','width'),('height','height')]:
        if source in row:
            value=row[source]
            if type(value) is not int or value<0:raise InvalidPayload()
            if source in ('illustType','xRestrict','aiType') and value not in (0,1,2):raise InvalidPayload()
            if source=='pageCount' and not 1<=value<=MAX_ARTWORK_PAGES:raise InvalidPayload()
            result[target]=value
    if 'illust_type' in result:result['type']=result['illust_type']
    for source,target in [('createDate','create_date'),('updateDate','update_date')]:
        if source in row:
            value=row[source]
            if type(value) is not str or len(value)>128 or any(ord(c)<32 for c in value):raise InvalidPayload()
            result[target]=value
    return result


def _author_unavailable_record(row):
    """Keep a positively identified inaccessible author work, never its preview.

    Unavailable rows may omit display fields. Every supplied known field still
    passes the normal discovery validator; malformed metadata is not absence.
    This path is restricted to author browsing, never complete DL inventories.
    """
    masked, deleted = row.get('isMasked', False), row.get('isDeleted', False)
    if type(masked) is not bool or type(deleted) is not bool or not (masked or deleted):
        raise InvalidPayload()
    candidate = dict(row, isMasked=False)
    candidate.setdefault('title', '')
    candidate.setdefault('userName', '')
    result = _discovery_record(candidate)
    result.update(is_masked=True, is_deleted=deleted, thumbnail_url='')
    return result


def _unavailable_inventory_record(row, wid, uid):
    """Presence of an inaccessible work; no placeholder text or revision is kept."""
    kind, count = row.get('illustType'), row.get('pageCount')
    return {'id': wid, 'user_id': uid, 'title': '', 'user_name': '',
            'type': kind if type(kind) is int and kind in (0, 1, 2) else 0,
            'page_count': count if type(count) is int and 1 <= count <= MAX_ARTWORK_PAGES else 1,
            'update_date': '', 'create_date': '', 'is_masked': True}


def _read_cookies(path: str | Path) -> tuple[CookieJar, str | None]:
    try:
        if not isinstance(path, (str, Path)) or not str(path).strip():
            raise CookieSourceRejected()
        file = Path(path)
        if not file.is_absolute() or not file.is_file() or file.is_symlink():
            raise CookieSourceRejected()
        with file.open("rb") as stream:
            raw = stream.read(COOKIE_LIMIT + 1)
        if not raw or len(raw) > COOKIE_LIMIT:
            raise CookieSourceRejected()
        source = MozillaCookieJar()
        # Malformed Netscape cookies can cause library warnings with raw
        # cookie text. Do not let parser diagnostics escape to stderr.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            source._really_load(
                io.StringIO(raw.decode("utf-8-sig"), newline=None),
                "<memory>", ignore_discard=True, ignore_expires=False,
            )
        cookies = CookieJar(policy=_FrozenCookiePolicy())
        claimed_id: str | None = None
        now = time.time()
        for cookie in source:
            domain = cookie.domain.lower().lstrip(".")
            if domain not in {"pixiv.net", "www.pixiv.net"}:
                continue
            if cookie.is_expired(now):
                continue
            if not cookie.name or not cookie.value:
                continue
            if cookie.name == "PHPSESSID":
                match = _SESSION_ID.fullmatch(cookie.value)
                if match:
                    candidate = match.group(1)
                    if claimed_id is not None and claimed_id != candidate:
                        raise CookieSourceRejected()
                    claimed_id = candidate
            cookies.set_cookie(copy.copy(cookie))
        if not list(cookies):
            raise CookieSourceRejected()
        return cookies, claimed_id
    except CookieSourceRejected:
        raise
    except Exception:
        # The underlying cookie parser may include its filename or contents.
        raise CookieSourceRejected() from None


@dataclass
class _ReadBudget:
    until: float


def _check_time(deadline: float | _ReadBudget | Callable[[], float]) -> None:
    if isinstance(deadline, _ReadBudget):
        deadline = deadline.until
    elif callable(deadline):
        deadline = deadline()
    if time.monotonic() >= deadline:
        raise ReadDeadlineExceeded()


def _validate_destination(url: str, kind: str) -> None:
    if (type(url) is not str or not 0 < len(url) <= MAX_URL_LENGTH
            or any(ord(char) <= 32 or ord(char) == 127 for char in url)):
        raise DestinationRejected()
    try:
        parsed = urlsplit(url)
        allowed_host = CDN_HOST if kind in ("image", "ugoira_zip") else "www.pixiv.net"
        if (parsed.scheme != "https" or parsed.netloc != allowed_host
                or parsed.fragment or not parsed.path.startswith("/")
                or parsed.path.startswith("//") or "\\" in parsed.path):
            raise DestinationRejected()
        if kind == "ugoira_zip":
            if not re.fullmatch(r"/img-zip-ugoira/[A-Za-z0-9_./-]+\.zip", parsed.path) or ".." in parsed.path.split("/"):
                raise DestinationRejected()
        elif kind == "ugoira_meta":
            if not re.fullmatch(r"/ajax/illust/[1-9][0-9]{0,19}/ugoira_meta", parsed.path) or parsed.query:
                raise DestinationRejected()
        elif kind == "image":
            if not parsed.path or parsed.path == "/":
                raise DestinationRejected()
        elif kind == "ranking":
            parameters=parse_qsl(parsed.query,keep_blank_values=True,strict_parsing=True)
            if parsed.path!='/ranking.php' or len(parameters) not in (4,5):raise DestinationRejected()
            expected=['mode','content','format','p']+(['date'] if len(parameters)==5 else [])
            if [k for k,v in parameters]!=expected:raise DestinationRejected()
            values=dict(parameters)
            if (values['mode'] not in {'daily','weekly','monthly','rookie','daily_r18','weekly_r18'}
                    or values['content'] not in {'illust','manga','ugoira'} or values['format']!='json'
                    or not re.fullmatch(r'[1-9][0-9]*',values['p']) or parsed.query!=urlencode(parameters)):
                raise DestinationRejected()
            if 'date' in values:
                from datetime import datetime
                if not re.fullmatch(r'[0-9]{8}',values['date']):raise DestinationRejected()
                datetime.strptime(values['date'],'%Y%m%d')
        elif kind == "novel_ranking":
            # A different public JSON route. Never widen ranking.php's artwork
            # content allowlist: its contents format uses illust_id.
            parameters=parse_qsl(parsed.query,keep_blank_values=True,strict_parsing=True)
            expected=['mode','p']+(['date'] if len(parameters)==4 else [])+['lang']
            if (parsed.path!='/ajax/ranking/novel' or len(parameters) not in (3,4)
                    or [k for k,_ in parameters]!=expected):
                raise DestinationRejected()
            values=dict(parameters)
            if (values['mode'] not in {'daily','weekly','monthly','rookie','weekly_ai'}
                    or values['lang']!='ja'
                    or not re.fullmatch(r'[1-9][0-9]*', values['p'])
                    or parsed.query!=urlencode(parameters)):
                raise DestinationRejected()
            if 'date' in values:
                from datetime import datetime
                if not re.fullmatch(r'[0-9]{8}', values['date']):
                    raise DestinationRejected()
                datetime.strptime(values['date'],'%Y%m%d')
        elif kind in ("tag_search", "recommendation_search"):
            parameters=parse_qsl(parsed.query,keep_blank_values=True,strict_parsing=True)
            if [k for k,v in parameters]!=['word','order','mode','p','s_mode','type','lang']:raise DestinationRejected()
            values=dict(parameters);word=values['word']
            if (not word or len(word)>256 or any(ord(c)<32 or ord(c)==127 for c in word)
                    or parsed.path!='/ajax/search/artworks/'+quote(word,safe='')
                    or values['order']!='date_d' or values['mode'] not in ({'safe','r18'} if kind=='tag_search' else {'all','safe','r18'})
                    or not re.fullmatch(r'[1-9][0-9]*',values['p'])
                    or (kind=='tag_search' and values['p']!='1') or values['s_mode']!='s_tag' or values['type']!='all' or values['lang']!='ja'
                    or parsed.query!=urlencode(parameters)):
                raise DestinationRejected()
        elif kind == "related_authors":
            if (not re.fullmatch(r'/ajax/user/[1-9][0-9]{0,19}/recommends',parsed.path)
                    or not re.fullmatch(r'userNum=10&workNum=4&isR18=(true|false)&lang=ja',parsed.query)):
                raise DestinationRejected()
        elif kind == "home":
            if url != API_ORIGIN + "/":
                raise DestinationRejected()
        elif kind == "identity":
            if parsed.path != "/ajax/user/extra" or parsed.query:
                raise DestinationRejected()
        elif kind == "bookmarks":
            if not _BOOKMARK_PATH.fullmatch(parsed.path):
                raise DestinationRejected()
            # URL is built internally, but verify the complete query shape.
            query = re.fullmatch(
                r"tag=&offset=(0|[1-9][0-9]*)&limit=([1-9][0-9]*)&rest=(show|hide)&lang=ja",
                parsed.query,
            )
            if query is None or not 1 <= int(query.group(2)) <= BOOKMARK_PAGE_SIZE:
                raise DestinationRejected()
        elif kind == "pages":
            if not _PAGES_PATH.fullmatch(parsed.path) or parsed.query:
                raise DestinationRejected()
        elif kind == "author_all":
            if not _AUTHOR_ALL_PATH.fullmatch(parsed.path) or parsed.query:
                raise DestinationRejected()
        elif kind == 'following':
            if not _FOLLOWING_PATH.fullmatch(parsed.path):
                raise DestinationRejected()
            if not re.fullmatch(
                    r'offset=(0|[1-9][0-9]*)&limit=(24|100)&rest=(show|hide)&lang=ja',
                    parsed.query):
                raise DestinationRejected()
        elif kind == "author_novel_details":
            if not re.fullmatch(r'/ajax/user/[1-9][0-9]{0,19}/profile/novels', parsed.path):
                raise DestinationRejected()
            parameters = parse_qsl(parsed.query, keep_blank_values=True)
            if (not 2 <= len(parameters) <= 49 or parameters[0] not in
                    [('is_first_page', '0'), ('is_first_page', '1')]
                    or any(k != 'ids[]' or not _ID.fullmatch(v) for k,v in parameters[1:])
                    or len({v for _,v in parameters[1:]}) != len(parameters)-1):
                raise DestinationRejected()
        elif kind in ("author_details", "artwork_revision"):
            if not _AUTHOR_DETAILS_PATH.fullmatch(parsed.path):
                raise DestinationRejected()
            # Internal construction: one bounded batch of unique IDs, in order.
            parameters = parse_qsl(parsed.query, keep_blank_values=True)
            if (not 3 <= len(parameters) <= BOOKMARK_PAGE_SIZE + 2
                    or (kind == "artwork_revision" and len(parameters) != 3)
                    or parameters[:2] not in
                    ([('work_category', 'illustManga'), ('is_first_page', '1')],
                     [('work_category', 'illustManga'), ('is_first_page', '0')])
                    or any(key != 'ids[]' or not _ID.fullmatch(value)
                           for key, value in parameters[2:])
                    or len({value for _key, value in parameters[2:]}) != len(parameters) - 2):
                raise DestinationRejected()
        elif kind == "artwork":
            if not _DETAIL_PATH.fullmatch(parsed.path) or parsed.query:
                raise DestinationRejected()
        elif kind == "novel":
            if (not _NOVEL_DETAIL_PATH.fullmatch(parsed.path)
                    or url != API_ORIGIN + parsed.path):
                raise DestinationRejected()
        else:
            raise DestinationRejected()
    except (ValueError, UnicodeError):
        raise DestinationRejected() from None


HOME_BODY_KINDS = ('logged_in', 'logged_in_widget', 'logged_out', 'strong', 'widget', 'widget_login',
                   'jsd', 'unreadable', 'oversized', 'truncated', 'empty', 'other')
_HOME_WIDGET_KINDS = frozenset(('widget', 'widget_login', 'logged_in_widget'))


def classify_home(status, body, *, durable=False):
    """The single decision for a Pixiv home (/) response.

    Returns 'permanent' (durable STOP), 'hold' (this process only), 'fail' (the
    ordinary HTTP/transport failure), 'unauth' (logged out) or 'ok'. A status
    other than 200 with any verification widget is never ok, fail or unauth.
    """
    if body not in HOME_BODY_KINDS:
        raise ValueError('unknown home body kind')
    if body == 'strong' or durable or status in (401, 403):
        return 'permanent'
    if status == 200:
        if body in ('logged_in', 'logged_in_widget'):
            return 'ok'
        if body in ('logged_out', 'widget_login'):
            return 'unauth'
        if body == 'truncated':
            return 'fail'
        return 'hold'
    if body in _HOME_WIDGET_KINDS or body in ('unreadable', 'oversized'):
        return 'hold'
    return 'fail'


def _home_gzip_prefix(data, *, cut):
    """Distinguish an interrupted error response from a deliberate prefix cut."""
    if not data:
        return b'', 'empty'
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        output = decoder.decompress(data, PREFIX_LIMIT)
    except zlib.error:
        return b'', 'unreadable'
    if not decoder.eof and not cut and len(output) < PREFIX_LIMIT:
        return output, 'truncated'
    return output, None if output else 'empty'


@dataclass(frozen=True)
class _ReadResponse:
    body: bytes = field(repr=False)
    set_cookie: tuple[str, ...] = field(repr=False)
    sent_cookies: tuple = field(default=(), repr=False)
    cookie_generation: object = field(default=None, repr=False)
    auth_epoch: int | None = field(default=None, repr=False)


def _read_bounded_body(response, headers, request, limit, deadline, owner, *, verify_framing=False,
                       status=200, expected='json', observe_status=None, error_only=False):
    """Read once under the caller's fence. Inspect rejected responses only up to PREFIX_LIMIT."""
    def challenge():
        if expected == 'shaft':
            from .external_vault import VaultError
            raise VaultError('shaft-verification')
        if observe_status is not None:
            observe_status(403)
        _EarlyObservedHTTPResponse._observe_stop(403)
        raise HTTPStatusRejected(403)

    def home_decide(body):
        outcome = classify_home(status, body)
        if outcome == 'permanent':
            challenge()
        if outcome == 'hold':
            home_verification.hold(status if error_only else None)

    inspect = expected is not None and not verify_framing
    if inspect and challenge_headers(status, headers):
        challenge()
    if sum(len(str(k)) + len(str(v)) for k, v in headers.items()) > MAX_HEADER_BYTES:
        raise _HeaderLimitExceeded()
    encoding = headers.get("Content-Encoding", "").strip().lower()
    if len(getattr(headers, "get_all", lambda *_: [])("Content-Encoding", [])) > 1:
        if expected == 'home':
            home_decide('unreadable')
        raise ResponseRejected()
    length = headers.get("Content-Length")
    if verify_framing:
        lengths = headers.get_all("Content-Length", [])
        encodings = headers.get_all("Transfer-Encoding", [])
        if (headers.defects or len(lengths) > 1
                or (encodings and (lengths or [v.strip().lower() for v in encodings] != ["chunked"]))):
            raise ResponseRejected()
        if owner is not None and not lengths and not encodings:
            raise IncompleteRead(b'')
    if length is not None:
        if not re.fullmatch(r"[0-9]{1,12}", length.strip()):
            raise ResponseRejected()
        length = int(length)
    oversized = length is not None and length > limit
    # Some home responses arrive compressed even with the CSRF request's
    # identity preference. Apply the same wire and expansion limits as JSON.
    gzip_ok = (encoding == "gzip" and request is not None
               and (expected == 'home' or request.get_header("Accept-encoding") == "gzip"))
    unsupported = encoding not in ("", "identity") and not gzip_ok
    probe = error_only or oversized or unsupported
    if probe and not inspect:
        if oversized:
            raise ResponseLimitExceeded()
        raise ResponseRejected()

    read = getattr(response, "read1", None)
    if not callable(read):
        read = getattr(getattr(response, "fp", None), "read1", None)
    single_read = not callable(read)
    if single_read:
        read = response.read  # Compatibility for explicitly injected responses.
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if gzip_ok and not probe else None
    data = io.BytesIO()
    wire_bytes = 0
    cap = PREFIX_LIMIT if probe else limit + 1
    checked = not inspect
    expect_json = expected in ('json', 'shaft')
    gzip_failure = None
    home_widget = False

    def inspect_prefix():
        nonlocal checked, home_widget, gzip_failure
        checked = True
        if probe:
            if expected == 'home' and encoding == 'gzip':
                prefix, gzip_failure = _home_gzip_prefix(data.getvalue(), cut=wire_bytes >= cap)
            else:
                prefix = decode_prefix(data.getvalue(), encoding)
            if not is_html(prefix, headers, expect_json=expect_json):
                return False
        else:
            # Do not copy the start of every ordinary image or archive.
            if not is_html(data.getbuffer(), headers, expect_json=expect_json):
                return False
            prefix = data.getvalue()[:PREFIX_LIMIT]
        strong, widget, placeholder = verification_markers(prefix)
        if expected == 'home':
            if strong:
                home_decide('strong')
            home_widget = widget or placeholder
            return False
        if strong or widget or placeholder or status == 200:
            # A 200 HTML page where JSON, an image or an archive was expected.
            challenge()
        return True

    try:
        while wire_bytes < cap:
            _check_time(deadline)
            if owner is not None:
                owner.check()
                if getattr(owner, "idle_timeout", None) is not None:
                    _check_body_cancellation()
            size = cap - wire_bytes
            if not single_read:
                size = min(65536, size)
                if not checked and not probe:
                    size = min(size, PREFIX_LIMIT - data.tell())
            interrupted = None
            try:
                chunk = read(size)
            except IncompleteRead as error:
                interrupted = error
                chunk = error.partial
            wire_bytes += len(chunk)
            if decoder is None:
                data.write(chunk)
            else:
                # Stop expansion at the inspection boundary even if a small
                # compressed chunk represents many MiB of unexpected HTML.
                target = limit + 1 if checked else min(PREFIX_LIMIT, limit + 1)
                data.write(decoder.decompress(chunk, target - data.tell()))
            if not checked and not probe and data.tell() >= PREFIX_LIMIT:
                if inspect_prefix() and (length is None or wire_bytes < length):
                    raise ResponseLimitExceeded()
                if decoder is not None and decoder.unconsumed_tail and data.tell() <= limit:
                    data.write(decoder.decompress(decoder.unconsumed_tail, limit + 1 - data.tell()))
            if interrupted is not None:
                raise interrupted
            _check_time(deadline)
            if owner is not None:
                owner.check()
                if chunk:
                    owner.note_progress()
            if not chunk or single_read:
                break
            if not probe and (data.tell() > limit or wire_bytes > limit):
                if not checked and decoder is None and is_html(data.getbuffer(), headers, expect_json=expect_json):
                    cap = PREFIX_LIMIT  # Chunked POST with no declared length.
                else:
                    raise ResponseLimitExceeded()
            if decoder is not None and decoder.unused_data:
                if expected == 'home':
                    raise zlib.error('unexpected trailing data')
                raise ResponseRejected()
    finally:
        if not checked:
            inspect_prefix()
    if expected == 'home':
        if error_only and length is not None and wire_bytes < min(length, cap):
            return b''
        if oversized or data.tell() > limit or wire_bytes > limit:
            home_decide('oversized')
        if unsupported:
            home_decide('unreadable')
        if error_only:
            # Only a complete read (or a deliberate prefix cut) can establish
            # ambiguity. An interrupted error body retains its HTTP failure.
            home_decide(gzip_failure or ('widget' if home_widget else 'other'))
            if 300 <= status < 400 and _LOGIN_TARGET.fullmatch(headers.get('Location', '').strip()):
                raise AuthenticationMissing()
        elif length is not None and wire_bytes != length:
            raise IncompleteRead(b'')
        elif decoder is not None and (not decoder.eof or not data.tell()):
            raise IncompleteRead(b'')
    if error_only:
        return b''
    if oversized or data.tell() > limit or wire_bytes > limit:
        raise ResponseLimitExceeded()
    if unsupported or (decoder is not None and (not decoder.eof or decoder.unused_data)):
        raise ResponseRejected()
    if (verify_framing or request is None) and length is not None and wire_bytes != length:
        raise IncompleteRead(b'')
    if getattr(response, "length", None) not in (None, 0):
        raise ResponseRejected()
    # The logged-in record can follow a widget beyond the inspected prefix.
    if expected == 'home':
        # Every 200 home, HTML or not, must be a recognized home (or it is held).
        home_decide(_home_body_kind(data.getvalue(), widget=home_widget))
    return data.getvalue()


def _verify_single_work_403(response, headers, request, limit, deadline, owner):
    """Keep only the structured error proof, never the Pixiv message or body."""
    if headers is None or challenge_headers(403, headers):
        return False
    media_types = headers.get_all('Content-Type', [])
    if len(media_types) != 1:
        return False
    media_type = media_types[0].split(';', 1)[0].strip().lower()
    if media_type != 'application/json' and not re.fullmatch(r"application/[a-z0-9!#$%&'*.^_+-]+\+json", media_type):
        return False
    try:
        body = _read_bounded_body(response, headers, request, min(limit, 65536),
                                  deadline, owner, verify_framing=True)
        packet = json.loads(body, object_pairs_hook=_payload_unique_keys,
                            parse_constant=_payload_invalid_constant)
    except (ValueError, UnicodeError, RecursionError, zlib.error,
            ResponseRejected, ResponseLimitExceeded, InvalidPayload):
        return False
    return type(packet) is dict and packet.get('error') is True


def _read_response(opener, request: Request, timeout: float,
                   limit: int, deadline: float, *, owner=None,
                   observe_status=None, capture_cookies=False):
    """Read a bounded response without redirects, retries or proxies."""
    expected = ('home' if request.full_url == API_ORIGIN + '/' else
                'media' if urlsplit(request.full_url).hostname == CDN_HOST else 'json')

    def check_error_page(status, stream, headers):
        from .request_policy import durable_stop_status
        if status == 429 and owner is None:
            observe_retry_after(headers)
        minimum = 201 if expected == 'home' else 300
        if (type(status) is not int or not minimum <= status <= 599
                or durable_stop_status(status) or stream is None or headers is None):
            return
        try:
            _read_bounded_body(stream, headers, request, limit, deadline, owner, status=status,
                               expected=expected, observe_status=observe_status, error_only=True)
        except HTTPStatusRejected:
            raise
        except (ResponseRejected, ResponseLimitExceeded, OSError, IncompleteRead, zlib.error):
            return  # Preserve the original HTTP status for unreadable bodies.

    try:
        response = opener.open(request, timeout=timeout)
        # Capture the status BEFORE owner registration, deadline validation or
        # cleanup can replace a fatal 401/403/429 with an unrelated error.
        # Only a numeric status is passed to the owned transport; never a URL,
        # Cookie, request header, response body or account identifier.
        response_status = response.getcode()
        if (observe_status is not None and type(response_status) is int
                and 100 <= response_status <= 599):
            observe_status(response_status)
        if owner is not None:
            owner.response(response)
        # The default transport owns close under its SocketFence cleanup gate.
        # An early context-manager close could hide a failed fp alias close.
        with (nullcontext(response) if owner is not None else response) as response:
            _check_time(deadline)
            if response_status != 200:
                status=response_status
                check_error_page(status, response, getattr(response, 'headers', None))
                if type(status) is int and 100<=status<=599:raise HTTPStatusRejected(status)
                raise ResponseRejected()
            if owner is not None:
                owner.check()
                owner.note_progress()
            headers = response.headers
            try:
                data = _read_bounded_body(response, headers, request, limit, deadline, owner,
                                          expected=expected, observe_status=observe_status)
            except _HeaderLimitExceeded:
                raise
            except (ResponseLimitExceeded, zlib.error):
                if expected == 'home':
                    home_verification.hold()
                raise
            if not capture_cookies and not _CAPTURE_COOKIE_RESPONSE.get():
                return data
            get_all = getattr(headers, 'get_all', None)
            values = (get_all('Set-Cookie', []) if callable(get_all) else
                      ([headers['Set-Cookie']] if headers.get('Set-Cookie') is not None else []))
            if (type(values) not in (list, tuple) or len(values) > 128
                    or any(type(value) is not str or len(value) > MAX_HEADER_BYTES for value in values)
                    or sum(len(value) for value in values) > MAX_HEADER_BYTES):
                raise ResponseLimitExceeded()
            return _ReadResponse(data, tuple(values))
    except PixivReadError:
        raise
    except zlib.error:
        raise ResponseRejected() from None
    except HTTPError as exc:
        status = exc.code
        if (observe_status is not None and type(status) is int
                and 100 <= status <= 599):
            observe_status(status)
        if owner is not None:
            owner.response(exc)
        from .request_policy import _SINGLE_WORK_403
        denied = incomplete = False
        try:
            check_error_page(status, exc.fp, exc.headers)
            if (status == 403 and _SINGLE_WORK_403.get() and exc.fp is not None
                    and (owner is None or owner.status_line_complete)):
                denied = _verify_single_work_403(exc.fp, exc.headers, request, limit, deadline, owner)
        except (OSError, IncompleteRead, ReadDeadlineExceeded):
            incomplete = True
        finally:
            if owner is None:
                try:
                    exc.close()
                except Exception:
                    denied = False
        if type(status) is int and 100 <= status <= 599:
            rejected = HTTPStatusRejected(status, single_work_denied=denied)
            if incomplete:
                rejected._single_work_403_incomplete = True
            raise rejected from None
        raise ResponseRejected() from None
    except (URLError, OSError, ValueError) as error:
        if getattr(owner, '_single_work_403_headers_incomplete', False):
            # The 403 status was recorded, but opening the response failed
            # before the body could supply evidence.
            rejected = HTTPStatusRejected(403)
            rejected._single_work_403_incomplete = True
            raise rejected from None
        # The owned HTTPS socket timeout is derived from this attempt's
        # absolute deadline. On Windows it can fire a few milliseconds before
        # monotonic() crosses that boundary, while the watchdog still owns
        # cancellation. Preserve that deadline classification instead of
        # reporting a generic transport failure. Borrowed/injected openers
        # do not have the same timeout contract.
        if owner is not None and (
                isinstance(error, TimeoutError)
                or (isinstance(error, URLError)
                    and isinstance(error.reason, TimeoutError))):
            raise ReadDeadlineExceeded() from None
        raise TransportFailed() from None


# Request headers include only API cookies (never image cookies).
# The injected transport receives a prepared urllib.Request and cannot
# redirect or alter the client-side URL allowlist.
Transport = Callable[[Request, float, int, float], bytes]


class _OwnedReadTransport(OwnedHTTPSPool):
    """Owned I/O for an already-admitted GET; public route checks stay upstream."""
    def __call__(self, request, timeout, limit, deadline):
        try:
            parsed = urlsplit(request.full_url)
            port = parsed.port or 443
            if (request.get_method() != "GET" or request.data is not None
                    or parsed.scheme != "https" or not parsed.hostname
                    or parsed.username or parsed.password or parsed.fragment):
                raise DestinationRejected()
        except (AttributeError, TypeError, ValueError):
            raise DestinationRejected() from None
        if (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0
                or type(deadline) not in (int, float) or not math.isfinite(deadline)
                or type(limit) is not int or limit <= 0):
            raise ResponseRejected()
        media_idle = _cdn_media_idle_timeout(parsed)
        request_cap = LARGE_MEDIA_MAX_SECONDS if media_idle is not None else MAX_REQUEST_SECONDS
        timeout_cap = media_idle if media_idle is not None else MAX_REQUEST_SECONDS
        effective_deadline = min(deadline, time.monotonic() + request_cap)
        effective_timeout = min(timeout, timeout_cap)
        from .request_policy import (
            _FRESH_GET, _SINGLE_WORK_403, read_request_accounts_for_pause, record_request_rate_stop,
            request_checkpoint, request_send_checkpoint, serial_get_checkpoint, serial_get_is_managed,
        )
        api = parsed.netloc == "www.pixiv.net" and port == 443
        keep_alive = api and not _FRESH_GET.get()
        single_work_403 = api and bool(_SINGLE_WORK_403.get())
        if api and limit == JSON_LIMIT:
            request.add_header("Accept-Encoding", "gzip")
        fatal_status_seen = None
        response_status_seen = False
        owner = None

        def observe_status(status, *, complete=True):
            nonlocal fatal_status_seen, response_status_seen
            if complete and type(status) is int and 200 <= status <= 599:
                response_status_seen = True
            if type(status) is int and status in (401, 403, 429):
                fatal_status_seen = status
                if status != 403 or not single_work_403:
                    record_request_rate_stop(status)

        def before_send():
            if serial_get_is_managed() or read_request_accounts_for_pause():
                serial_get_checkpoint(effective_deadline)
            else:
                request_checkpoint()
                request_send_checkpoint()

        try:
            with self.session(
                    timeout=effective_timeout, deadline=effective_deadline,
                    host=parsed.hostname, port=port, keep_alive=keep_alive,
                    idle_timeout=effective_timeout if media_idle is not None else None) as owner:
                from .managed_network_stop_cdn_batch import _ACTIVE_CDN_EXCHANGE
                exchange = _ACTIVE_CDN_EXCHANGE.get()
                if exchange is not None:
                    exchange.attach(owner)
                owner._defer_single_work_403 = single_work_403
                owner._single_work_403_headers_incomplete = False
                owner._http_status_observer = observe_status
                owner._before_send = before_send
                opener = build_opener(ProxyHandler({}), _NoRedirects(), OwnedHTTPSHandler(owner))
                token = _CAPTURE_COOKIE_RESPONSE.set(True)
                try:
                    return _read_response(
                        opener, request, owner.remaining(), limit, owner.deadline,
                        owner=owner, observe_status=observe_status)
                finally:
                    _CAPTURE_COOKIE_RESPONSE.reset(token)
        except Exception as error:
            try:
                self._raise_read_error(error, owner, fatal_status_seen, effective_deadline)
            except PixivReadError as rejected:
                if single_work_403 and owner is not None and owner.send_started:
                    rejected._single_work_get_sent = True
                if self.revocation_unverified:
                    rejected.cleanup_failed = True
                if isinstance(rejected, HTTPStatusRejected) and (
                        getattr(rejected, 'cleanup_failed', False)
                        or getattr(rejected, 'gate_cleanup_errors', ())):
                    rejected.single_work_denied = False
                # A clean local teardown does not settle an HTTP request
                # already handed to the socket. Ordinary timeouts keep their
                # existing retry classification when the pool is not closing.
                shutdown_after_send = self.closed and getattr(owner, 'send_started', False)
                if (fatal_status_seen is None and not response_status_seen
                        and (status_line_unverified(owner) or shutdown_after_send)):
                    rejected.stop_status_unverified = True
                raise

    def _raise_read_error(self, error, owner, fatal_status_seen, effective_deadline):
        from .managed_network_stop_gate import (
            ManagedNetworkGateStorageError, _attach_gate_cleanup, _carry_gate_cleanup,
        )
        if fatal_status_seen is not None:
            # This takes priority over ClientClosed, cleanup uncertainty,
            # and deadline errors: an already-observed fatal HTTP response
            # must reach the durable STOP gate, even if teardown fails.
            if isinstance(error, HTTPStatusRejected) and error.status_code == fatal_status_seen:
                raise error
            rejected = _carry_gate_cleanup(error, HTTPStatusRejected(fatal_status_seen))
            if isinstance(error, ManagedNetworkGateStorageError):
                _attach_gate_cleanup(rejected, error)
            raise rejected from None
        from .job_service import JobCancelled, JobRequestPaused
        if isinstance(error, (JobCancelled, JobRequestPaused, _ReadBodyCancelled)):
            raise error
        if isinstance(error, _PeerRateStopped):
            raise error
        if isinstance(error, ManagedNetworkGateStorageError) and error.authority is not None:
            raise error
        if self.closed:
            raise _carry_gate_cleanup(error, ClientClosed()) from None
        if self.revocation_unverified:
            # Cleanup uncertainty is not a transient GET eligible for retry.
            raise _carry_gate_cleanup(error, ResponseRejected()) from None
        _check_time(effective_deadline)
        if owner is not None and time.monotonic() >= owner.active_deadline():
            raise _carry_gate_cleanup(error, ReadDeadlineExceeded()) from None
        if isinstance(error, TimeoutError):
            # Timeout during DNS/connect/TLS/fence checks is likewise
            # bounded by this owner's absolute request deadline.
            raise _carry_gate_cleanup(error, ReadDeadlineExceeded()) from None
        from .request_policy import _SerialGetNotSent
        if isinstance(error, _SerialGetNotSent):
            raise error
        if isinstance(error, PixivReadError) and not isinstance(error, TransportFailed):
            raise error
        if getattr(owner, "reused_disconnect", False):
            raise _carry_gate_cleanup(error, _PooledConnectionLost()) from None
        if getattr(owner, "response_started", False) or getattr(owner, "reused_dispatch", False):
            raise _carry_gate_cleanup(error, _InterruptedRead()) from None
        if isinstance(error, PixivReadError):
            raise error
        raise _carry_gate_cleanup(error, TransportFailed()) from None




_LOGIN_TARGET = re.compile(
    r'(?:(?:https:)?//(?:www|accounts)\.pixiv\.net)?/(?:[a-z]{2}(?:-[a-z]{2})?/)?login(?:\.php)?/?(?:[?#].*)?', re.I)
_LOGIN_SCRIPT = re.compile(
    r"""\blocation\s*(?:(?:\.\s*href\s*)?=|\.\s*(?:replace|assign)\s*\()\s*(['"])([^'"]+)\1""", re.I)


class _UserDataParser(HTMLParser):
    """Only the logged-in global user record is valid identity evidence."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.matches: list[str] = []
        self.scripts: list[str] = []
        self._capture = False
        self._script_chunks: list[str] = []
        self.malformed = False
        self.login_link = False

    def _identity_attributes(self, attrs, expected_id):
        ids = [value for key, value in attrs if key == "id"]
        if expected_id not in ids:
            return None
        keys = [key for key, _value in attrs]
        if ids != [expected_id] or len(keys) != len(set(keys)):
            self.malformed = True
            return None
        return dict(attrs)

    def handle_starttag(self, tag, attrs):
        if self._capture:
            self.malformed = True
        if tag in ("a", "form"):
            target = dict(attrs).get("href" if tag == "a" else "action")
            if target and _LOGIN_TARGET.fullmatch(target.strip()):
                self.login_link = True
        elif tag == "meta":
            attributes = self._identity_attributes(attrs, "meta-global-data")
            if attributes is not None:
                self.matches.append(attributes.get("content", ""))
        elif tag == "script" and self._identity_attributes(attrs, "__NEXT_DATA__") is not None:
            if self._capture:
                self.malformed = True
            self._capture = True
            self._script_chunks = []

    def handle_startendtag(self, tag, attrs):
        if tag == "meta":
            # META is a void element: legacy XHTML-style '/>' is valid.
            self.handle_starttag(tag, attrs)
        elif tag == "script" and any(key == "id" and value == "__NEXT_DATA__"
                                      for key, value in attrs):
            self.malformed = True

    def handle_data(self, data):
        if self._capture:
            self._script_chunks.append(data)
        elif self.cdata_elem == 'script':
            if any(_LOGIN_TARGET.fullmatch(m[2]) for m in _LOGIN_SCRIPT.finditer(data)):
                self.login_link = True

    def handle_endtag(self, tag):
        if self._capture and tag == "script":
            self.scripts.append("".join(self._script_chunks))
            self._capture = False


def _identity_json(content: str):
    """Reject conflicting/duplicate authentication keys rather than taking the last."""
    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise AuthenticationMissing()
            result[key] = value
        return result

    def invalid_constant(_value):
        raise AuthenticationMissing()

    if type(content) is not str:
        raise AuthenticationMissing()
    return json.loads(content, object_pairs_hook=unique_keys, parse_constant=invalid_constant)


def _next_identity(content: str) -> str:
    document = _identity_json(content)
    if type(document) is not dict or type(document.get("props")) is not dict:
        raise AuthenticationMissing()
    page = document["props"].get("pageProps")
    if type(page) is not dict or page.get("isLoggedIn") is not True:
        raise AuthenticationMissing()
    user = page.get("gaUserData")
    if type(user) is not dict:
        raise AuthenticationMissing()
    candidates = [user[k] for k in ("id", "userId", "user_id") if k in user]
    if len(candidates) != 1:
        raise AuthenticationMissing()
    return _identifier(candidates[0])


def _parse_home(data: bytes, *, prefix=False) -> _UserDataParser:
    try:
        if type(data) is not bytes or len(data) > HTML_LIMIT:
            raise AuthenticationMissing()
        parser = _UserDataParser()
        parser.feed(data.decode("utf-8", errors="replace" if prefix else "strict"))
        parser.close()
        return parser
    except (ValueError, TypeError, UnicodeError, RecursionError, AssertionError):
        raise AuthenticationMissing() from None


def _home_body_kind(data: bytes, *, widget):
    if not data.strip():
        return 'empty'
    try:
        parser = _parse_home(data)
        try:
            _parsed_identity(parser)
            return 'logged_in_widget' if widget else 'logged_in'
        except AuthenticationMissing:
            pass
        if parser.login_link:
            return 'widget_login' if widget else 'logged_out'
        if not parser.malformed and len(parser.matches) == 1 and not parser.scripts:
            record = _identity_json(parser.matches[0])
            if type(record) is dict and record.get('userData', False) is None:
                return 'logged_out'
        if not parser.malformed and len(parser.scripts) == 1 and not parser.matches:
            record = _identity_json(parser.scripts[0])
            props = record.get('props') if type(record) is dict else None
            page = props.get('pageProps') if type(props) is dict else None
            if type(page) is dict and page.get('isLoggedIn') is False:
                return 'logged_out'
    except (AuthenticationMissing, ValueError, RecursionError):
        pass
    return 'widget' if widget else 'other'


def _identity_from_home(data: bytes) -> str:
    return _parsed_identity(_parse_home(data))


def _parsed_identity(parser: _UserDataParser) -> str:
    try:
        if (parser.malformed or parser._capture or
                len(parser.matches) > MAX_IDENTITY_META or
                len(parser.scripts) > MAX_IDENTITY_SCRIPTS or
                not (parser.matches or parser.scripts)):
            raise AuthenticationMissing()
        identities = []
        if parser.matches:
            global_data = _identity_json(parser.matches[0])
            if type(global_data) is not dict or type(global_data.get("userData")) is not dict:
                raise AuthenticationMissing()
            identities.append(_identifier(global_data["userData"].get("id")))
        if parser.scripts:
            identities.append(_next_identity(parser.scripts[0]))
        if len(set(identities)) != 1:
            raise AuthenticationMissing()
        return identities[0]
    except (ValueError, TypeError, UnicodeError, InvalidPayload, RecursionError, AssertionError):
        raise AuthenticationMissing() from None


class LivePixivReadClient:
    """Explicit-cookie Pixiv reader; all requests are strictly bounded GETs.

    verify_identity establishes the logged-in account from the homepage
    meta-global-data.userData.id or strictly logged-in Next.js page props,
    then checks /ajax/user/extra for success.
    Cookie/PHPSESSID and API IDs, when present, must match that server ID.
    An anonymous home or empty API response alone never proves identity.
    """

    _transport: Transport | None = None

    def __init__(self, cookie_path: str | Path, *, transport: Transport | None = None):
        self._cookies, self._cookie_user_id = _read_cookies(cookie_path)
        self._owned_transport = _OwnedReadTransport() if transport is None else None
        self._transport: Transport = transport if transport is not None else self._owned_transport
        self._verified_identity: str | None = None
        # A service-owned live client can receive bookmark refresh, original
        # download and explicit detail requests on different worker threads.
        # Protect the entire identity transition, not just individual fields.
        self._identity_lock = RLock()
        self._auth_epoch = 0
        self._single_work_403_breaker = None
        self._identity_owner = None
        self._list_identity_proof = None
        self._closed = False
        self._expiry_coordinator = None
        self._expiry_cancel_lock = RLock()

    def __enter__(self):
        self._ensure_open()
        return self

    def __exit__(self, *_args):
        self.close()

    def close(self) -> None:
        # Revoke only this client's default I/O; injected transports are borrowed.
        # The request worker remains responsible for draining its owned aliases.
        # An admitted POST has the final response check inside this fence.
        # Release it before taking the identity lock: expiry adoption may own
        # the identity lock while waiting for the same local write fence.
        with (getattr(self, '_expiry_cancel_lock', None) or nullcontext()):
            self._closed = True
        with self._identity_lock:
            self._invalidate_identity_locked()
        if self._retry_policy is not None:
            self._retry_policy.unregister_notice_reader(self)
        owned = getattr(self, "_owned_transport", None)
        if owned is not None:
            owned.close()
        self._cookie_user_id = None
        self._cookies.clear()

    @property
    def shutdown_unverified(self) -> bool:
        owned = getattr(self, "_owned_transport", None)
        return bool(owned is not None and owned.revocation_unverified)

    def _ensure_open(self, *, confirming=False) -> None:
        if self._closed:
            raise ClientClosed()
        from .gate_refusal_state import gate_request_route, pending_refusal_check, record_gate_refusal
        from .managed_network_stop_gate import _attach_gate_cleanup, _gate_cleanup_failure

        transport = self._transport
        gates = getattr(transport, '_notice_gates', None)
        authority = getattr(transport, 'resource_authority', None)
        with (nullcontext() if confirming else gate_request_route(gates)):
            with pending_refusal_check(authority):
                if not self.shutdown_unverified:
                    return
                record_gate_refusal(authority)
            failure = _gate_cleanup_failure(
                'owned HTTPS cleanup unverified', authority=authority, recheckable=False,
            )
        if self._retry_policy is not None:
            self._retry_policy.report_preflight_cleanup(
                failure, notice_gates=gates,
                checks_selection=getattr(transport, '_checks_notice_selection', False))
        error = ClientClosed()
        _attach_gate_cleanup(error, failure)
        raise error

    def set_request_admission(self, admission):
        if not callable(admission):raise ValueError('request admission must be callable')
        self._request_admission=admission

    _retry_policy = None

    def set_retry_policy(self, policy, *, replaces=None):
        from .request_policy import RequestRetryPolicy
        if policy is not None and not isinstance(policy, RequestRetryPolicy):
            raise TypeError('request retry policy required')
        previous = self._retry_policy
        if previous is not None and previous is not policy:
            previous.unregister_notice_reader(self)
        self._retry_policy = policy
        if policy is not None:
            policy.register_notice_reader(self, replaces=replaces)

    def _confirm_gate_admission(self):
        coordinator = getattr(self, '_expiry_coordinator', None)
        with (coordinator.lock if coordinator is not None else nullcontext()):
            self._ensure_open(confirming=True)
            if coordinator is not None:
                coordinator.ensure_current(self)
            confirm = getattr(self._transport, '_confirm_admission', None)
            if confirm is not None:
                proof = confirm()
                self._ensure_open(confirming=True)
                return proof
            return None

    def _get(self, kind: str, url: str, *, deadline: float | _ReadBudget, capture_cookies=False, display_cdn=False):
        from .request_policy import read_attempt_pending, read_request_scope, request_checkpoint

        budget = deadline if isinstance(deadline, _ReadBudget) else _ReadBudget(deadline)
        gates = getattr(self._transport, '_notice_gates', None)
        with read_request_scope(budget, clock=time.monotonic, hard_deadline=_READ_DEADLINE.get(),
                                gates=gates, policy=self._retry_policy, account_pause=not display_cdn) as read:
            while True:
                try:
                    return LivePixivReadClient._get_with_policy(
                        self, kind, url, deadline=read, capture_cookies=capture_cookies, display_cdn=display_cdn)
                except _ReadCookieAdvanced as error:
                    if (getattr(error, 'gate_cleanup_errors', ())
                            or getattr(error, 'cleanup_failed', False)
                            or getattr(error, 'stop_status_unverified', False)):
                        raise
                    # Cookie preparation can be repeated once the unsent
                    # request's durable intent has unwound.
                    read_attempt_pending(read)
                    request_checkpoint()

    def _get_with_policy(self, kind, url, *, deadline, capture_cookies, display_cdn):
        from .gate_refusal_state import gate_request_route
        from .job_service import JobRequestPaused
        from .request_policy import execute_single_get, read_attempt_pending, request_checkpoint, request_scope

        coordinator = getattr(self, '_expiry_coordinator', None)
        cdn = getattr(self._transport, 'cdn', None) if display_cdn and kind == 'image' else None

        def prepare():
            if coordinator is not None:
                with coordinator.lock:
                    epoch = getattr(self, '_auth_epoch', 0)
                    try:
                        coordinator.ensure_current(self)
                    except CookieSourceRejected:
                        if kind not in ('image', 'ugoira_zip'):
                            self._invalidate_identity(epoch)
                        raise
            options = ({'display_cdn': True, 'display_transport': cdn}
                       if display_cdn and kind == 'image' else {})
            return self._get_once(kind, url, deadline=deadline, capture_cookies=capture_cookies, **options)

        def attempt():
            while True:
                try:
                    return prepare()
                except JobRequestPaused as error:
                    if (not getattr(error, '_serial_get_unsent', False)
                            or getattr(error, 'gate_cleanup_errors', ())
                            or getattr(error, 'cleanup_failed', False)
                            or getattr(error, 'stop_status_unverified', False)):
                        raise
                    # Wait after unwinding gate locks and the durable intent.
                    read_attempt_pending(deadline)
                    request_checkpoint()

        with request_scope(checkpoint=self._ensure_open):
            owner = _STARTUP_AUTH_OWNER.get()
            policy = (owner[2] if owner is not None and owner[0] is self
                      else self._retry_policy)
            gates = getattr(self._transport, '_notice_gates', None)
            if policy is None:
                with gate_request_route(gates):
                    return execute_single_get(attempt, deadline=deadline)
            return policy.execute(attempt, deadline=deadline, notice_gates=gates,
                                  checks_selection=getattr(self._transport, '_checks_notice_selection', False))

    def _get_once(self, kind: str, url: str, *, deadline: float | Callable[[], float], capture_cookies=False,
                  csrf_home=False, display_cdn=False, display_transport=None):
        from .managed_network_stop_gate import _account_tag, _stop_account
        from .native_get_drain import owns_shared_get
        transport = self._transport if display_transport is None else display_transport
        gates = getattr(transport, '_notice_gates', None)
        # The returned transport can still own a deferred 403 intent. Keep
        # the Native close lease through its settlement and STOP transfer.
        lifetime = owns_shared_get() if gates is not None and gates[1] is not None else nullcontext()
        uid = (getattr(self, '_verified_identity', None) or getattr(self, '_identity_owner', None)
               or getattr(self, '_cookie_user_id', None))
        with (home_verification.read_attempt(self, kind, csrf_home=csrf_home), lifetime,
              _stop_account(_account_tag(uid)) if uid is not None else nullcontext()):
            return self._get_once_impl(kind, url, deadline=deadline, capture_cookies=capture_cookies,
                                       csrf_home=csrf_home, display_cdn=display_cdn,
                                       display_transport=display_transport)

    def _get_once_impl(self, kind: str, url: str, *, deadline: float | Callable[[], float], capture_cookies=False,
                       csrf_home=False, display_cdn=False, display_transport=None):
        from .job_service import JobCancelled, JobRequestPaused
        from .managed_network_stop_gate import (
            ManagedNetworkGateStorageError, ManagedNetworkStopped, _attach_gate_cleanup,
            _carry_gate_cleanup, _serial_stop_turn, _trip_before_admission,
        )
        from .managed_network_stop_shared_scope import ManagedUserNetworkStopGate
        from .request_policy import (
            _DEFAULT_SAVED_IMAGE_ADMISSION, _SerialGetNotSent, _SingleWork403Breaker,
            _deadline_value, dispatch_serial_get, freeze_read_deadline, is_single_work_denial,
            read_request_accounts_for_pause, request_checkpoint, request_scope, request_send_checkpoint,
            serial_get_checkpoint, single_work_403_scope,
        )
        scoped_deadline = _READ_DEADLINE.get()
        if scoped_deadline is not None and not callable(deadline):
            deadline = min(deadline, scoped_deadline)
        request_checkpoint()
        self._ensure_open()
        _validate_destination(url, kind)
        _check_time(deadline)
        admission=getattr(self, '_request_admission', None)
        if not display_cdn and (kind == 'image' or admission is not None):
            if kind == 'image':
                wait = getattr(admission, 'wait_for_saved_image',
                               _DEFAULT_SAVED_IMAGE_ADMISSION.wait_for_saved_image)
                wait(deadline)
            else:
                admission(deadline)
            request_send_checkpoint()
            self._ensure_open()
            _check_time(deadline)
        headers = _JSON_HEADERS
        if csrf_home:
            if kind != "home":
                raise DestinationRejected()
            headers = dict(_JSON_HEADERS, **{
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36",
                "Accept": "*/*",
            })
        request = Request(url, method="GET", headers=headers)
        sent_cookies = ()
        coordinator = jar = generation = epoch = None
        if kind in ("image", "ugoira_zip"):
            request.remove_header("Accept")
            request.add_header("Accept", "image/avif,image/webp,image/*")
        else:
            # Construct a frozen snapshot of the Cookie header, rather than
            # allowing any Set-Cookie response to mutate authentication.
            coordinator = getattr(self, '_expiry_coordinator', None)
            with (coordinator.lock if coordinator is not None else nullcontext()):
                epoch = getattr(self, '_auth_epoch', 0)
                if coordinator is not None:
                    try:
                        generation = coordinator.generation_token(self)
                    except CookieSourceRejected:
                        self._invalidate_identity(epoch)
                        raise
                jar = self._cookies
                jar.add_cookie_header(request)
                if capture_cookies and coordinator is not None:
                    sent_cookies = tuple((cookie.domain.lower(), cookie.path, cookie.name, cookie.value)
                        for cookie in jar._cookies_for_request(request))
            cookie_header = request.get_header("Cookie") or ""
            if (len(cookie_header) > 16384
                    or any(ord(char) < 32 or ord(char) == 127 for char in cookie_header)):
                raise CookieSourceRejected()
        if request.get_method() != "GET" or request.full_url != url:
            raise DestinationRejected()
        if kind in ("image", "ugoira_zip") and request.has_header("Cookie"):
            raise DestinationRejected()
        transport = self._transport if display_transport is None else display_transport
        # Managed serial admission can drain a live display batch first. The
        # owned wire starts its per-request clock after the gate is acquired.
        notice_gates = getattr(transport, '_notice_gates', None)
        managed_serial = display_transport is None and notice_gates is not None
        per_request_deadline = deadline
        from .ugoira_archive import MAX_ARCHIVE_BYTES
        limit = (MAX_ARCHIVE_BYTES if kind == "ugoira_zip" else IMAGE_LIMIT if kind == "image" else
                 HTML_LIMIT if kind == "home" else JSON_LIMIT)
        def verify_frozen_cookie():
            # This also runs under transport admission. Taking the coordinator
            # lock here would invert the order used by Cookie adoption.
            if self._closed:
                raise ClientClosed()
            if epoch != getattr(self, '_auth_epoch', 0):
                raise AuthenticationMissing()
            if jar is not self._cookies or (coordinator is not None and
                    not coordinator.matches_generation(generation)):
                raise _ReadCookieAdvanced()

        breaker = None
        if (kind in _SINGLE_WORK_KINDS and epoch is not None and cookie_header
                and type(self._owned_transport) is _OwnedReadTransport and managed_serial
                and type(notice_gates[1]) is ManagedUserNetworkStopGate):
            with self._identity_lock:
                if self._verified_identity is not None and epoch == self._auth_epoch:
                    if self._single_work_403_breaker is None:
                        self._single_work_403_breaker = _SingleWork403Breaker()
                    breaker = self._single_work_403_breaker
        fence = request_scope(before_send=verify_frozen_cookie) if epoch is not None else nullcontext()

        media_idle = _media_idle_timeout(kind)
        request_cap = LARGE_MEDIA_MAX_SECONDS if media_idle is not None else MAX_REQUEST_SECONDS
        timeout_cap = media_idle if media_idle is not None else MAX_REQUEST_SECONDS

        def dispatch():
            nonlocal per_request_deadline
            if not managed_serial:
                if read_request_accounts_for_pause():
                    request_checkpoint()
                    serial_get_checkpoint(deadline)
                _check_time(deadline)
                per_request_deadline = min(freeze_read_deadline(deadline), time.monotonic() + request_cap)
            timeout = max(0.001, min(timeout_cap, _deadline_value(per_request_deadline) - time.monotonic()))
            return transport(request, timeout, limit, per_request_deadline)

        try:
            with fence, single_work_403_scope(breaker):
                request_send_checkpoint()
                response = (dispatch_serial_get(dispatch, deadline=deadline, ensure_open=self._ensure_open)
                            if managed_serial else dispatch())
        except (JobCancelled, JobRequestPaused):
            raise
        except _SerialGetNotSent as refusal:
            error = _carry_gate_cleanup(refusal, refusal.error)
            error._serial_get_unsent = True
            if isinstance(error, ManagedNetworkStopped) and error.status_code == 401 and epoch is not None:
                self._invalidate_identity(epoch)
            raise error from None
        except ManagedNetworkStopped as error:
            # A durable STOP also fences single-work and CDN responses. Only
            # an authenticated request can prove loss of this reader's account.
            # A pre-existing 403 has no endpoint provenance.
            account_forbidden = (
                error.status_code == 403 and getattr(error, 'observed_response', False)
                and (kind not in _SINGLE_WORK_KINDS or (breaker is not None and breaker.escalated))
            )
            if epoch is not None and (error.status_code == 401 or account_forbidden):
                self._invalidate_identity(epoch)
            raise
        except HTTPStatusRejected as error:
            settled_here = (breaker is not None
                            and getattr(error, '_single_work_403_allowed', None) is breaker)
            if settled_here:
                local, shared = notice_gates
                shared._settle_single_work_403(error)
            if settled_here and not is_single_work_denial(error):
                # Gate lock or owner cleanup can fail after the shared
                # decision. Publish STOP before this error reaches the queue.
                from .managed_network_stop_shared_transport import _transfer_known_stop

                stopped = _carry_gate_cleanup(error, ManagedNetworkStopped(
                    403, authority='shared' if local is None else 'both'))
                stopped.observed_response = True
                self._invalidate_identity(epoch)
                with _serial_stop_turn():
                    if local is not None:
                        _transfer_known_stop(local, shared, stopped)
                    else:
                        try:
                            _trip_before_admission(shared.trip, stopped)
                        except ManagedNetworkGateStorageError as failure:
                            _attach_gate_cleanup(stopped, failure)
                raise stopped from None
            if not settled_here:
                error.single_work_denied = False
                error._single_work_403_allowed = None
            if error.status_code in (401, 403) and epoch is not None and not settled_here:
                self._invalidate_identity(epoch)
            raise
        except ManagedNetworkGateStorageError as error:
            if epoch is not None and (error.observed_http_stop in (401, 403)
                                      or (breaker is not None and breaker.escalated)):
                self._invalidate_identity(epoch)
            raise
        except _ReadBodyCancelled as cancelled:
            raise _carry_gate_cleanup(cancelled, cancelled.cause) from None
        except PixivReadError:
            raise
        except HTTPError as error:
            status=error.code
            if status == 429:
                observe_retry_after(error.headers)
            try:error.close()
            except Exception:pass
            if type(status) is int and 100 <= status <= 599:
                if status in (401, 403) and epoch is not None:
                    self._invalidate_identity(epoch)
                raise HTTPStatusRejected(status) from None
            raise ResponseRejected() from None
        except Exception as error:
            if getattr(error, 'gate_cleanup_errors', ()):
                raise _carry_gate_cleanup(error, TransportFailed()) from None
            raise TransportFailed() from None
        _check_time(per_request_deadline)
        if type(response) is bytes:
            response = _ReadResponse(response, ())
        if (type(response) is not _ReadResponse or type(response.body) is not bytes
                or type(response.set_cookie) is not tuple or len(response.set_cookie) > 128
                or any(type(value) is not str for value in response.set_cookie)
                or sum(len(value) for value in response.set_cookie) > MAX_HEADER_BYTES):
            raise ResponseRejected()
        if len(response.body) > limit:
            raise ResponseLimitExceeded()
        request_checkpoint()
        self._ensure_open()
        if epoch is not None:
            if coordinator is not None:
                with coordinator.lock:
                    try:
                        coordinator.ensure_current(self)
                    except CookieSourceRejected:
                        self._invalidate_identity(epoch)
                        raise
            if epoch != getattr(self, '_auth_epoch', 0):
                raise AuthenticationMissing()
        if capture_cookies and kind not in ('image', 'ugoira_zip'):
            return _ReadResponse(response.body, response.set_cookie, sent_cookies, generation, epoch)
        return response.body

    def _json(self, kind: str, url: str, *, deadline: float, _deferred=None) -> object:
        response = self._get(kind, url, deadline=deadline, capture_cookies=True)
        try:
            packet = json.loads(
                response.body, object_pairs_hook=_payload_unique_keys,
                parse_constant=_payload_invalid_constant,
            )
        except (ValueError, UnicodeError):
            raise InvalidPayload() from None
        if type(packet) is not dict:
            raise InvalidPayload()
        if packet.get("error") is not False:
            raise ApiRejected()
        if "body" not in packet:
            raise InvalidPayload()
        if response.set_cookie:
            if _deferred is not None:
                _deferred.append((url, response))
            else:
                self._observe_expiry(url, response)
        return packet["body"]

    def _observe_expiry(self, url, response):
        coordinator = getattr(self, '_expiry_coordinator', None)
        if coordinator is None:
            return
        from .request_policy import request_checkpoint
        request_checkpoint()
        with coordinator.lock, self._identity_lock:
            identity = self._verified_identity
            if identity is not None and response.auth_epoch == getattr(self, '_auth_epoch', 0):
                coordinator.observe(self, url, response.set_cookie, response.sent_cookies,
                                    generation=response.cookie_generation, verified_identity=identity)

    def _identity_snapshot(self):
        with self._identity_lock:
            self._ensure_open()
            return self._verified_identity, getattr(self, '_auth_epoch', 0)

    def _invalidate_identity_locked(self):
        self._verified_identity = None
        self._auth_epoch = getattr(self, '_auth_epoch', 0) + 1
        self._list_identity_proof = None
        self._single_work_403_breaker = None

    def _invalidate_identity(self, epoch):
        with self._identity_lock:
            if getattr(self, '_auth_epoch', 0) == epoch:
                self._invalidate_identity_locked()

    @contextmanager
    def _verified_read(self):
        identity, epoch = self._identity_snapshot()
        if identity is None:
            raise AuthenticationMissing()
        yield identity, epoch
        if (identity, epoch) != self._identity_snapshot():
            raise AuthenticationMissing()

    def verify_identity(self) -> str:
        return self._verify_identity()

    def require_identity(self) -> str:
        """Use the committed proof, or establish the first proof for this reader."""
        identity, epoch = self._identity_snapshot()
        if identity is not None:
            return identity
        lock = getattr(self, '_launch_identity_lock', None)
        if lock is None or epoch != 0:
            return self._verify_identity()

        # Only the primary sealed Native reader has a first-proof lock.
        # Never hold the identity/generation lock while waiting or doing I/O.
        from .request_policy import request_checkpoint
        end = time.monotonic() + MAX_OPERATION_SECONDS
        inherited = _READ_DEADLINE.get()
        if inherited is not None:
            end = min(end, inherited)
        with read_deadline_scope(end):
            while True:
                request_checkpoint()
                _check_time(end)
                self._ensure_open()
                if lock.acquire(timeout=min(0.05, max(0, end - time.monotonic()))):
                    break
            try:
                request_checkpoint()
                _check_time(end)
                current, current_epoch = self._identity_snapshot()
                if current_epoch != epoch:
                    raise AuthenticationMissing()
                return current if current is not None else self._verify_identity()
            finally:
                lock.release()

    def _verify_identity(self, *, deadline=None) -> str:
        from .job_service import JobCancelled, JobRequestPaused
        from .managed_network_stop_gate import ManagedNetworkStopped

        identity, epoch = self._identity_snapshot()
        try:
            return self._probe_identity(identity, epoch, deadline=deadline)
        except (JobCancelled, JobRequestPaused, ReadDeadlineExceeded):
            raise
        except ManagedNetworkStopped as error:
            # GET already handles an observed account 403. A gate refusal
            # before verification (for example after a single-work 403) says
            # nothing new about the account.
            if error.status_code == 401:
                self._invalidate_identity(epoch)
            raise
        except BaseException:
            self._invalidate_identity(epoch)
            raise

    def _probe_identity(self, identity, epoch, *, deadline=None):
        from .request_policy import request_checkpoint

        coordinator = getattr(self, '_expiry_coordinator', None)
        # Only the sealed primary Native reader can later lend an operation-
        # local proof. Bind it to the generation that both server checks saw.
        credential = (coordinator.published_list_credential() if coordinator is not None
                      and getattr(self, '_launch_identity_lock', None) is not None else None)
        deadline = _ReadBudget(time.monotonic() + MAX_OPERATION_SECONDS) if deadline is None else deadline
        homepage = self._get("home", API_ORIGIN + "/", deadline=deadline)
        actual = _identity_from_home(homepage)
        # A different principal given by the server revokes the old proof
        # before awaiting any further response.
        with self._identity_lock:
            self._ensure_open()
            if getattr(self, '_auth_epoch', 0) != epoch:
                raise AuthenticationMissing()
            for expected in (identity, self._verified_identity, getattr(self, '_identity_owner', None),
                             self._cookie_user_id):
                if expected is not None and expected != actual:
                    self._invalidate_identity_locked()
                    raise AuthenticationMissing()
        pending_expiry = []
        # Even an opaque session has a known principal by the second GET.
        # This is only a constraint on recovery, not proof of authentication.
        from .managed_network_stop_gate import _account_tag, _stop_account
        with _stop_account(_account_tag(actual)):
            body = self._json("identity", API_ORIGIN + "/ajax/user/extra", deadline=deadline,
                              _deferred=pending_expiry)
        if not isinstance(body, dict):
            raise AuthenticationMissing()
        # Some API variants expose a user ID; the legacy endpoint is also
        # known to return account statistics without an ID.
        claimed = [body[key] for key in ("userId", "id") if key in body]
        if isinstance(body.get("user"), dict):
            claimed.extend(body["user"][key] for key in ("userId", "id")
                           if key in body["user"])
        try:
            response_ids = {_identifier(value) for value in claimed}
        except InvalidPayload:
            raise AuthenticationMissing() from None
        if len(response_ids) > 1:
            raise AuthenticationMissing()
        response_id = next(iter(response_ids), None)
        if response_id is not None and response_id != actual:
            raise AuthenticationMissing()
        request_checkpoint()
        coordinator = getattr(self, '_expiry_coordinator', None)
        with (coordinator.lock if coordinator is not None else nullcontext()), self._identity_lock:
            self._ensure_open()
            if (getattr(self, '_auth_epoch', 0) != epoch
                    or self._verified_identity not in (None, actual)):
                raise AuthenticationMissing()
            if coordinator is not None:
                coordinator.ensure_current(self)
                coordinator.bind_identity(actual)
                if pending_expiry:
                    url, response = pending_expiry[0]
                    coordinator.observe(self, url, response.set_cookie, response.sent_cookies,
                                        generation=response.cookie_generation, verified_identity=actual)
            self._identity_owner = self._verified_identity = actual
            current_credential = coordinator.published_list_credential() if coordinator is not None else None
            self._list_identity_proof = (
                (credential[2], actual, epoch) if credential is not None and current_credential is not None
                and coordinator is self._expiry_coordinator and credential[2] is current_credential[2] else None)
        on_verified = getattr(self, '_on_identity_verified', None)
        if callable(on_verified):
            try:
                on_verified()
            except Exception:
                pass
        return actual

    def _assert_identity(self, my_user_id: str, *, list_kind=None) -> str:
        try:
            requested = _identifier(my_user_id)
        except InvalidPayload:
            raise AuthenticationMissing() from None
        owner = _LIST_IDENTITY_OWNER.get()
        if owner is not None and owner[0] is self and owner[2] == list_kind:
            owner[3]()
            actual = owner[1]
        else:
            actual = self.verify_identity()
        if requested != actual:
            raise AuthenticationMissing()
        return requested

    @contextmanager
    def capture_bookmark_ids(self):
        """Collect the IDs of the full sync, including entries hidden in the library."""
        ids = set()
        token = _BOOKMARK_SYNC_IDS.set((self, ids))
        try:
            yield ids
        finally:
            _BOOKMARK_SYNC_IDS.reset(token)

    def _bookmarks(self, my_user_id: str, rest_type: str, *, novel: bool,
                   start_offset=0, max_results=None, for_save=False):
        from .bookmark_state import report_bookmark_refresh
        from .request_policy import bookmark_page_is_monitored, bookmark_page_completed
        self._ensure_open()
        if rest_type not in ("show", "hide"):
            raise DestinationRejected()
        report_bookmark_refresh('identity')
        uid = self._assert_identity(my_user_id, list_kind='bookmark')
        report_bookmark_refresh('network')
        deadline = _ReadBudget(time.monotonic() + MAX_OPERATION_SECONDS)
        category = "novels" if novel else "illusts"
        seen: set[str] = set()
        total = 0
        emitted = 0
        next_offset = start_offset
        for page_no in range(MAX_ROUTE_PAGES):
            if bookmark_page_is_monitored():
                deadline.until = time.monotonic() + MAX_OPERATION_SECONDS
            _check_time(deadline)
            offset = page_no * BOOKMARK_PAGE_SIZE if max_results is None else next_offset
            if max_results is not None and offset >= MAX_BOOKMARKS_PER_ROUTE:
                return
            page_size = (BOOKMARK_PAGE_SIZE if max_results is None else
                         min(BOOKMARK_PAGE_SIZE, max_results - emitted, MAX_BOOKMARKS_PER_ROUTE - offset))
            query = urlencode({
                "tag": "", "offset": offset, "limit": page_size,
                "rest": rest_type, "lang": "ja",
            })
            url = f"{API_ORIGIN}/ajax/user/{uid}/{category}/bookmarks?{query}"
            body = self._json("bookmarks", url, deadline=deadline)
            if not isinstance(body, dict) or type(body.get("works")) is not list:
                raise InvalidPayload()
            works = body["works"]
            if len(works) > page_size:
                raise InvalidPayload()
            if not works:
                bookmark_page_completed()
                return
            novel_count = 0
            for position, work in enumerate(works):
                if not isinstance(work, dict):
                    raise InvalidPayload()
                if "isMasked" in work and type(work["isMasked"]) is not bool:
                    raise InvalidPayload()
                wid = _identifier(work.get("id"))
                if wid in seen:
                    continue
                seen.add(wid)
                capture = _BOOKMARK_SYNC_IDS.get()
                if capture is not None and capture[0] is self:
                    capture[1].add(('novel' if novel else 'illust', wid))
                total += 1
                novel_count += 1
                if total > MAX_BOOKMARKS_PER_ROUTE:
                    raise ResponseLimitExceeded()
                # Unavailable/private/deleted entries may now carry a static
                # placeholder URL and author ID zero. They are not viewable
                # works: never fetch that placeholder or invent an identity.
                # Count their stable IDs above so an all-masked page still
                # advances pagination, and a repeated page still fails closed.
                if work.get("isMasked") is True:
                    continue
                thumb = work.get("url")
                if thumb is None or thumb == "":
                    if not for_save or not (novel or work.get('illustType', work.get('type')) in (2, 'ugoira')):
                        continue  # The library requires previews, media saving does not.
                    thumb = ''
                if type(thumb) is not str:
                    raise InvalidPayload()
                tags = work.get("tags") or []
                if isinstance(tags, dict):
                    tags = tags.get("tags") or []
                if not isinstance(tags, list):
                    raise InvalidPayload()
                tag_names = []
                for tag in tags:
                    if isinstance(tag, str):
                        tag_names.append(tag)
                    elif isinstance(tag, dict) and isinstance(tag.get("tag", tag.get("name")), str):
                        tag_names.append(tag.get("tag", tag.get("name")))
                    else:
                        raise InvalidPayload()
                if for_save and (work.get('userId') in (0, '0') or work.get('userName') == '-----'):
                    continue
                try:
                    aid = _identifier(work.get("userId"))
                except InvalidPayload:
                    raise InvalidPayload() from None
                title = work.get("title") or ""
                user_name = work.get("userName") or ""
                created = work.get("createDate") or ""
                if any(type(s) is not str for s in (title, user_name, thumb, created)):
                    raise InvalidPayload()
                if thumb:
                    _validate_destination(thumb, "image")
                restrict = work.get("xRestrict", 0)
                if type(restrict) is not int or restrict not in (0, 1, 2):
                    raise InvalidPayload()
                row = {
                    "id": wid, "title": title, "user_id": aid, "user_name": user_name,
                    "tags": tag_names, "thumb_url": thumb, "create_date": created,
                    "x_restrict": restrict,
                }
                if type(work.get('aiType')) is int and work['aiType'] in (0, 1, 2):
                    row['ai_type'] = work['aiType']
                if not for_save and work.get("profileImageUrl"):
                    try:
                        _validate_destination(work["profileImageUrl"], "image")
                    except DestinationRejected:
                        pass  # An unavailable avatar must not discard the bookmark.
                    else:
                        row["profile_img_url"] = work["profileImageUrl"]
                if not novel:
                    illust_type = work.get("illustType", work.get("type", 0))
                    if illust_type == 'ugoira':
                        illust_type = 2
                    pages = work.get("pageCount", 1)
                    if type(illust_type) is not int or illust_type not in (0, 1, 2):
                        raise InvalidPayload()
                    if type(pages) not in (str, int) or not str(pages).isascii() or not str(pages).isdecimal():
                        raise InvalidPayload()
                    if not 1 <= int(pages) <= MAX_ARTWORK_PAGES:
                        raise InvalidPayload()
                    row["type"] = illust_type
                    row["page_count"] = int(pages)
                else:
                    row["type"] = "novel"
                emitted += 1
                yield (row, offset + position + 1) if max_results is not None else row
                if max_results is not None and emitted >= max_results:
                    return
            if novel_count == 0:
                # Repeated pages must never masquerade as a completed crawl.
                raise InvalidPayload()
            bookmark_page_completed()
            if max_results is not None:
                next_offset = offset + len(works)
        raise ResponseLimitExceeded()

    def bookmark_save_rows(self, my_user_id, rest_type, *, novel):
        return self._bookmarks(my_user_id, rest_type, novel=novel, for_save=True)

    def get_bookmarked_works(self, my_user_id: str, rest_type: str = "show"):
        yield from self._bookmarks(my_user_id, rest_type, novel=False)

    def get_bookmarked_novels(self, my_user_id: str, rest_type: str = "show"):
        yield from self._bookmarks(my_user_id, rest_type, novel=True)

    def get_bookmarked_novels_page(self, my_user_id: str, rest_type: str, *, offset: int):
        if type(offset) is not int or not 0 <= offset <= MAX_BOOKMARKS_PER_ROUTE:
            raise DestinationRejected()
        yield from self._bookmarks(my_user_id, rest_type, novel=True,
                                   start_offset=offset, max_results=256)

    def get_following_users(self, my_user_id: str, rest_type: str = 'show') -> tuple[dict, ...]:
        """Bounded GET-only list of the verified account's followed authors."""
        return self._following_users(my_user_id, rest_type, detailed=False)

    def get_following_users_detailed(self, my_user_id: str, rest_type: str = 'show') -> tuple[dict, ...]:
        """Same bounded GET route with validated fields for the owned S03 store."""
        return self._following_users(my_user_id, rest_type, detailed=True)

    def _following_users(self, my_user_id: str, rest_type: str, *, detailed: bool) -> tuple[dict, ...]:
        from .request_policy import bookmark_page_is_monitored, bookmark_page_completed
        if rest_type not in ('show', 'hide'):
            raise DestinationRejected()
        uid = self._assert_identity(my_user_id, list_kind='following')
        deadline = _ReadBudget(time.monotonic() + MAX_OPERATION_SECONDS)
        found: list[dict] = []
        seen: set[str] = set()
        offset = 0
        page_size = FOLLOWING_PAGE_SIZE
        for page in range((MAX_FOLLOWED_AUTHORS // 24) + 3):
            if bookmark_page_is_monitored():
                deadline.until = time.monotonic() + MAX_OPERATION_SECONDS
            _check_time(deadline)
            query = urlencode({'offset': offset,
                               'limit': page_size, 'rest': rest_type,
                               'lang': 'ja'})
            try:
                body = self._json('following', f'{API_ORIGIN}/ajax/user/{uid}/following?{query}',
                                  deadline=deadline)
            except ApiRejected:
                if offset or page_size != FOLLOWING_PAGE_SIZE:
                    raise
                page_size = 24
                continue
            if type(body) is not dict or type(body.get('users')) is not list:
                raise InvalidPayload()
            users = body['users']
            if len(users) > page_size:
                raise InvalidPayload()
            if not users:
                bookmark_page_completed()
                return tuple(found)
            progress = 0
            for entry in users:
                if type(entry) is not dict:
                    raise InvalidPayload()
                author_id = _identifier(entry.get('userId'))
                name = entry.get('userName')
                if (type(name) is not str or len(name) > 256 or
                        any(ord(char) < 32 or ord(char) == 127 for char in name)):
                    raise InvalidPayload()
                if author_id in seen:
                    continue
                progress += 1
                seen.add(author_id)
                record = {'user_id': author_id, 'name': name}
                if detailed:
                    from .bookmark_remote_adapter import profile_image_url
                    account = entry.get('userAccount')
                    profile = entry.get('profileImageUrl')
                    account = '' if account is None else account
                    profile = '' if profile is None else profile
                    if (type(account) is not str or len(account) > 256
                            or any(ord(char) < 32 or ord(char) == 127
                                   or 0xD800 <= ord(char) <= 0xDFFF for char in account)
                            or type(profile) is not str or len(profile) > MAX_URL_LENGTH):
                        raise InvalidPayload()
                    if profile:
                        try:
                            profile_image_url(profile)
                        except (ValueError, TypeError):
                            raise InvalidPayload() from None
                    record.update(account=account, profile_img=profile)
                found.append(record)
                if len(found) > MAX_FOLLOWED_AUTHORS:
                    raise ResponseLimitExceeded()
            if progress == 0:
                raise InvalidPayload()  # Repeated nonempty page cannot end a crawl.
            bookmark_page_completed()
            offset += len(users)
        raise ResponseLimitExceeded()

    def get_author_artworks(self, user_id: str) -> tuple[dict, ...]:
        """Read an author's illustration/manga metadata with one bounded GET batch.

        Returns no partial result if a detail batch is missing or malformed.
        This reader does not decide whether an artwork needs downloading.
        """
        return self._get_author_artworks(user_id, require_complete=False)

    def get_author_artworks_complete(self, user_id: str) -> tuple[dict, ...]:
        """Require explicit complete illustration/manga buckets and detail pages.

        Uses exactly the existing author profile/all and profile/illusts GETs.
        No partial inventory is returned when a bucket or detail is invisible.
        """
        return self._get_author_artworks(user_id, require_complete=True)

    def get_user_works(self, user_id, early_exit_checker=None, lane=None, *, _on_batch=None):
        """Original discovery author lane; an early exit is never a complete inventory."""
        if early_exit_checker is not None and not callable(early_exit_checker):
            raise ValueError('invalid early exit checker')
        from .request_policy import lane_scope
        with lane_scope(lane):
            return self._get_author_artworks(user_id, require_complete=False,
                discovery=True, early_exit_checker=early_exit_checker, on_batch=_on_batch)

    def get_user_work_batches(self, user_id, on_batch, *, lane=None):
        """Publish validated discovery batches in the same order as get_user_works."""
        if not callable(on_batch):
            raise ValueError('invalid author batch callback')
        return self.get_user_works(user_id, lane=lane, _on_batch=on_batch)

    def get_author_artworks_with_unavailable(self, user_id: str, *, early_exit_checker=None) -> tuple[dict, ...]:
        """Complete inventory for the save diff; inaccessible works stay as marked rows.

        `get_author_artworks_complete` keeps rejecting such an inventory for its
        other callers.
        """
        if early_exit_checker is not None and not callable(early_exit_checker):
            raise ValueError('invalid early exit checker')
        return self._get_author_artworks(
            user_id,
            require_complete=early_exit_checker is None,
            keep_unavailable=True,
            early_exit_checker=early_exit_checker,
        )

    def _get_author_artworks(self, user_id: str, *, require_complete: bool, keep_unavailable=False,
                            discovery=False, early_exit_checker=None, on_batch=None) -> tuple[dict, ...]:
        self._ensure_open()
        try:
            uid = _identifier(user_id)
        except InvalidPayload:
            raise DestinationRejected() from None
        expected_identity, _ = self._identity_snapshot()
        if expected_identity is None:
            expected_identity = self.verify_identity()
        deadline = _ReadBudget(time.monotonic() + MAX_OPERATION_SECONDS)
        try:
            body = self._json('author_all',
                              f'{API_ORIGIN}/ajax/user/{uid}/profile/all', deadline=deadline)
        except HTTPStatusRejected as error:
            if error.status_code == 404:
                if self._verify_identity(deadline=deadline) != expected_identity:
                    raise AuthenticationMissing()
                raise AuthorNotFound() from None
            raise
        if type(body) is not dict:
            raise InvalidPayload()
        ids: set[str] = set()
        for field in ('illusts', 'manga'):
            bucket = body.get(field)
            # Empty arrays are an explicit zero-count bucket for both reader
            # modes. A non-empty array remains malformed and never supplies IDs.
            if type(bucket) is list and not bucket:
                bucket = {}
            if require_complete:
                # Some response variants may encode an explicitly empty
                # category as []; only that exact empty list proves zero.
                # Missing/null buckets and non-empty arrays remain incomplete.
                if type(bucket) is list:
                    if bucket:
                        raise InvalidPayload()
                    bucket = {}
                elif type(bucket) is not dict:
                    raise InvalidPayload()
            if bucket is None:
                bucket = {}
            if type(bucket) is not dict:
                raise InvalidPayload()
            for raw_id in bucket:
                ids.add(_identifier(raw_id))
                if len(ids) > MAX_AUTHOR_WORKS:
                    raise ResponseLimitExceeded()
        ordered = sorted(ids, key=int, reverse=True)
        records: list[dict] = []
        for offset in range(0, len(ordered), BOOKMARK_PAGE_SIZE):
            _check_time(deadline)
            chunk = ordered[offset:offset + BOOKMARK_PAGE_SIZE]
            query = urlencode([
                ('work_category', 'illustManga'),
                ('is_first_page', '1' if offset == 0 else '0'),
                *(("ids[]", wid) for wid in chunk),
            ])
            details = self._json('author_details',
                                 f'{API_ORIGIN}/ajax/user/{uid}/profile/illusts?{query}',
                                 deadline=deadline)
            if type(details) is not dict or type(details.get('works')) is not dict:
                raise InvalidPayload()
            works = details['works']
            batch_start = len(records)
            if set(works) != set(chunk):
                raise InvalidPayload()
            for wid in chunk:
                entry = works[wid]
                if type(entry) is not dict or _identifier(entry.get('id')) != wid:
                    raise InvalidPayload()
                if any(type(entry.get(key, False)) is not bool for key in ('isMasked', 'isDeleted')):
                    raise InvalidPayload()
                if keep_unavailable and (entry.get('isMasked') is True or entry.get('isDeleted') is True):
                    # The requested author inventory proves ownership. Pixiv can
                    # replace the owner of an inaccessible row with a zero marker.
                    owner = entry.get('userId')
                    if owner is None or (type(owner) in (int, str) and str(owner) in ('0', '')):
                        entry = dict(entry, userId=uid)
                if _identifier(entry.get('userId')) != uid:
                    raise InvalidPayload()
                if (require_complete or keep_unavailable) and (entry.get('isMasked', False) is not False
                                                               or entry.get('isDeleted', False) is not False):
                    if not keep_unavailable or not (entry.get('isMasked') is True or entry.get('isDeleted') is True):
                        raise InvalidPayload()
                    normalized = _unavailable_inventory_record(entry, wid, uid)
                    if early_exit_checker is not None and early_exit_checker(normalized):
                        return tuple(records)
                    records.append(normalized)
                    continue
                if discovery and (entry.get('isMasked', False) is not False
                                  or entry.get('isDeleted', False) is not False):
                    normalized = _author_unavailable_record(entry)
                    if early_exit_checker is not None and early_exit_checker(normalized):
                        return tuple(records)
                    records.append(normalized)
                    continue
                kind = entry.get('illustType')
                count = entry.get('pageCount')
                if (type(kind) is not int or kind not in (0, 1, 2)
                        or type(count) not in (int, str) or not str(count).isascii()
                        or not str(count).isdecimal()
                        or not 1 <= int(count) <= MAX_ARTWORK_PAGES):
                    raise InvalidPayload()
                title, name = entry.get('title'), entry.get('userName')
                # Missing updateDate cannot prove an existing work is current;
                # pass the empty marker to the conservative diff classifier.
                updated, created = entry.get('updateDate', ''), entry.get('createDate', '')
                if (any(type(s) is not str or len(s) > 512
                        for s in (title, name, updated, created))):
                    raise InvalidPayload()
                if discovery:
                    normalized = _discovery_record(entry)
                    if early_exit_checker is not None and early_exit_checker(normalized):
                        return tuple(records)
                    records.append(normalized)
                    continue
                record = {'id': wid, 'user_id': uid, 'title': title,
                          'user_name': name, 'type': kind, 'page_count': int(count),
                          'update_date': updated, 'create_date': created}
                if early_exit_checker is not None and early_exit_checker(record):
                    return tuple(records)
                records.append(record)
            if on_batch is not None:
                on_batch(tuple(records[batch_start:]))
        return tuple(records)

    def get_artwork_download_record(self, work_id: str, *, include_ugoira=False):
        """Resolve one explicitly requested illustration ID without bookmarking it.

        The full detail endpoint is read-only. Caller must first establish a
        verified identity; the returned DTO is usable only for an explicit
        managed download and is not evidence that this work is bookmarked.
        Only the failed-list dispatcher opts in to classifying ugoira here.
        """
        self._ensure_open()
        try:
            wid = _identifier(work_id)
        except InvalidPayload:
            raise DestinationRejected() from None
        expected_identity, epoch = self._identity_snapshot()
        if expected_identity is None:
            raise AuthenticationMissing()
        deadline = time.monotonic() + MAX_OPERATION_SECONDS
        try:
            with self._verified_read():
                body = self._json("artwork", f"{API_ORIGIN}/ajax/illust/{wid}", deadline=deadline)
        except (HTTPStatusRejected, ApiRejected) as error:
            if isinstance(error, HTTPStatusRejected):
                if error.status_code == 404:
                    from .managed_network_stop_gate import _carry_gate_cleanup
                    # A raw detail 404 is item-local. Do not issue another GET
                    # to re-prove the account. The failure path skips the
                    # context manager's ordinary post-read identity check.
                    if (expected_identity, epoch) != self._identity_snapshot():
                        raise _carry_gate_cleanup(error, AuthenticationMissing()) from None
                    raise _carry_gate_cleanup(error, ArtworkDetailUnconfirmed()) from None
                if error.status_code != 403:
                    raise
            # Preserve rejection as a work-level outcome only if the same
            # account can still be proved through the existing STOP gate.
            if self._verify_identity(deadline=deadline) != expected_identity:
                raise AuthenticationMissing()
            raise ArtworkUnavailable() from None
        if type(body) is dict and body.get('isMasked') is True:
            raise ArtworkUnavailable()
        if type(body) is not dict or ("isMasked" in body and body["isMasked"] is not False):
            raise InvalidPayload()
        try:
            if _identifier(body.get("id")) != wid:
                raise InvalidPayload()
            author_id = _identifier(body.get("userId"))
        except InvalidPayload:
            raise InvalidPayload() from None
        art_type = body.get("illustType")
        count = body.get("pageCount")
        restrict = body.get("xRestrict", 0)
        if type(art_type) is int and art_type == 2 and not include_ugoira:
            # Ugoira is an understood but unsupported direct-static target;
            # unknown types and malformed identities remain shared failures.
            raise ArtworkUnsupported()
        if (type(art_type) is not int or art_type not in (0, 1, 2) or
                type(count) not in (int, str) or not str(count).isascii() or
                not str(count).isdecimal() or not 1 <= int(count) <= MAX_ARTWORK_PAGES or
                type(restrict) is not int or restrict not in (0, 1, 2)):
            raise InvalidPayload()
        title, author, created = (body.get("title"), body.get("userName"),
                                  body.get("createDate", ""))
        for value, maximum in ((title, 256), (author, 256), (created, 128)):
            if (type(value) is not str or len(value) > maximum or
                    any(ord(char) < 32 or ord(char) == 127 for char in value)):
                raise InvalidPayload()
        tag_data = body.get("tags", {})
        tags_raw = tag_data.get("tags") if type(tag_data) is dict else None
        if type(tags_raw) is not list or len(tags_raw) > 100:
            raise InvalidPayload()
        tags = []
        for item in tags_raw:
            tag = item.get("tag") if type(item) is dict else None
            if (type(tag) is not str or len(tag) > 128 or
                    any(ord(char) < 32 or ord(char) == 127 for char in tag)):
                raise InvalidPayload()
            tags.append(tag)
        urls = body.get("urls", {})
        if type(urls) is not dict:
            raise InvalidPayload()
        thumb = urls.get("small") or ""
        if type(thumb) is not str:
            raise InvalidPayload()
        if thumb:
            try:
                _validate_destination(thumb, "image")
            except DestinationRejected:
                raise InvalidPayload() from None
        from .bookmark_remote_adapter import RemoteBookmark, optional_bookmark_count
        from .saved_ai_metadata import known
        return RemoteBookmark(wid, "illustration", "show", title, author_id,
                              author, tuple(tags), thumb, created, int(count),
                              art_type, restrict,
                              bookmark_count=optional_bookmark_count(body.get("bookmarkCount")),
                              ai_type=known(body.get("aiType")))

    def get_artwork_metadata_raw(self, work_id: str, expected_author_id: str) -> dict:
        """Read a saved illustration's detail metadata; never writes any catalog.

        The explicit caller supplies both IDs from an immutable managed receipt.
        Identity must already be verified. HTTP status remains typed so a 404
        can be distinguished from auth/rate-limit/server failures without
        inspecting messages or response bodies.
        """
        self._ensure_open()
        try:
            author_id = _identifier(expected_author_id)
        except InvalidPayload:
            raise DestinationRejected() from None
        return self._get_artwork_metadata(work_id, author_id)

    def get_artwork_metadata_by_id(self, work_id: str) -> dict:
        """Resolve the author from a verified read of this work's detail."""
        self._ensure_open()
        return self._get_artwork_metadata(work_id, None)

    def _get_artwork_metadata(self, work_id: str, author_id: str | None) -> dict:
        try:
            wid = _identifier(work_id)
        except InvalidPayload:
            raise DestinationRejected() from None
        with self._verified_read():
            from .request_policy import request_scope
            with request_scope(allow_retry=False):
                body = self._json("artwork", f"{API_ORIGIN}/ajax/illust/{wid}",
                                  deadline=time.monotonic() + MAX_OPERATION_SECONDS)
        if type(body) is not dict or body.get("isMasked") is True:
            raise InvalidPayload()
        try:
            if _identifier(body.get("id")) != wid:
                raise InvalidPayload()
            actual_author = _identifier(body.get("userId"))
            if author_id is not None and actual_author != author_id:
                raise InvalidPayload()
        except InvalidPayload:
            raise InvalidPayload() from None
        return body

    def get_ranking(self, *, mode='daily', content='illust', page=1, date=None):
        """One explicit public-ranking page; no retry or implicit next-page GET."""
        if type(page) is not int or page<1:raise DestinationRejected()
        params={'mode':mode,'content':content,'format':'json','p':page}
        if date is not None:params['date']=date
        url=API_ORIGIN+'/ranking.php?'+urlencode(params)
        _validate_destination(url,'ranking')
        self.require_identity()
        response=self._get('ranking',url,deadline=time.monotonic()+MAX_OPERATION_SECONDS,capture_cookies=True)
        try:packet=json.loads(response.body,object_pairs_hook=_payload_unique_keys,parse_constant=_payload_invalid_constant)
        except (ValueError,UnicodeError):raise InvalidPayload() from None
        if type(packet) is not dict or type(packet.get('contents')) is not list:raise InvalidPayload()
        if packet.get('error'):raise ApiRejected()
        if response.set_cookie:
            self._observe_expiry(url, response)
        return packet['contents']

    def get_novel_ranking(self, *, mode='daily', page=1, date=None):
        """One explicit public GET from /ajax/ranking/novel, never ranking.php.

        The published schema has body.display_a.rank_a. No Cookie file,
        original media, response body, or raw exception is logged here.
        """
        if (type(mode) is not str or mode not in {'daily','weekly','monthly','rookie','weekly_ai'}
                or type(page) is not int or not 1 <= page <= MAX_ROUTE_PAGES):
            raise DestinationRejected()
        if date is not None:
            if (type(date) is not str or not re.fullmatch(r'[0-9]{8}',date)):
                raise DestinationRejected()
            from datetime import datetime
            try:
                datetime.strptime(date,'%Y%m%d')
            except ValueError:
                raise DestinationRejected() from None
        params=dict(mode=mode,p=page)
        if date is not None:params['date']=date
        params['lang']='ja'
        url=API_ORIGIN+'/ajax/ranking/novel?'+urlencode(params)
        _validate_destination(url,'novel_ranking')
        self.require_identity()
        body=self._json('novel_ranking',url,deadline=time.monotonic()+MAX_OPERATION_SECONDS)
        if type(body) is not dict or type(body.get('display_a')) is not dict:
            raise InvalidPayload()
        display=body['display_a']
        rows=display.get('rank_a')
        if type(rows) is dict:
            # Weekly AI was observed as a sparse, numeric-index object,
            # including missing positions between 0 and 49. Never use
            # insertion order or arbitrary object keys as a ranking order.
            if (len(rows)>50 or any(type(key) is not str or
                    not re.fullmatch(r'(0|[1-9][0-9]*)',key) or
                    int(key)>49 for key in rows)):
                raise InvalidPayload()
            rows=[value for key,value in sorted(rows.items(),key=lambda entry:int(entry[0]))]
        if (type(rows) is not list or len(rows)>50
                or type(display.get('page')) is not int
                or display['page']!=page
                or any(type(row) is not dict for row in rows)):
            raise InvalidPayload()
        return rows

    def search_illusts(self, word, *, page=1, order='date_d', mode='safe'):
        """Original non-premium single-page tag search, explicitly labelled by UI."""
        if type(word) is not str or type(page) is not int:raise DestinationRejected()
        params=dict(word=word,order=order,mode=mode,p=page,s_mode='s_tag',type='all',lang='ja')
        url=API_ORIGIN+'/ajax/search/artworks/'+quote(word,safe='')+'?'+urlencode(params)
        _validate_destination(url,'tag_search')
        self.require_identity()
        body=self._json('tag_search',url,deadline=time.monotonic()+MAX_OPERATION_SECONDS)
        if type(body) is not dict or type(body.get('illustManga')) is not dict:raise InvalidPayload()
        raw=body['illustManga'].get('data')
        if type(raw) is not list:raise InvalidPayload()
        works=[]
        for row in raw:
            if type(row) is not dict:raise InvalidPayload()
            if row.get('isMasked') is True:continue
            if 'id' not in row:continue
            tags=row.get('tags',[])
            if type(tags) is not list or any(type(t) is not str for t in tags):raise InvalidPayload()
            work=dict(id=_identifier(row.get('id')),user_id=_identifier(row.get('userId')),
                title=row.get('title',''),user_name=row.get('userName',''),tags=tags,
                thumbnail_url=row.get('url'),is_masked=False)
            for source,target in [('pageCount','page_count'),('illustType','illust_type'),('xRestrict','x_restrict'),('aiType','ai_type')]:
                if source in row:work[target]=row[source]
            works.append(work)
        return {'works':works}

    def search_recommendation_illusts(self, word, *, page=1, mode='all', order='date_d', lane=None):
        """One explicit original recommendation page; no retry or auto-pagination."""
        if type(word) is not str or type(page) is not int or page < 1:
            raise DestinationRejected()
        params=dict(word=word,order=order,mode=mode,p=page,s_mode='s_tag',type='all',lang='ja')
        url=API_ORIGIN+'/ajax/search/artworks/'+quote(word,safe='')+'?'+urlencode(params)
        _validate_destination(url,'recommendation_search')
        from .request_policy import lane_scope
        with lane_scope(lane):
            self.require_identity()
            body=self._json('recommendation_search',url,deadline=time.monotonic()+MAX_OPERATION_SECONDS)
        if type(body) is not dict or type(body.get('illustManga')) is not dict:
            raise InvalidPayload()
        result=body['illustManga'];raw=result.get('data');total=result.get('total')
        if type(raw) is not list or len(raw)>60 or type(total) is not int or total<0:
            raise InvalidPayload()
        works=[_discovery_record(row) for row in raw if not
               (type(row) is dict and (row.get('isMasked') is True or 'id' not in row))]
        related=body.get('relatedTags',[])
        if type(related) is not list:raise InvalidPayload()
        return dict(works=works,total=total,related_tags=related)

    def get_recommended_users(self, user_id, user_num=10, work_num=4, include_r18=True, lane=None):
        uid=_identifier(user_id)
        if type(user_num) is not int or user_num!=10 or type(work_num) is not int or work_num!=4 or type(include_r18) is not bool:
            raise DestinationRejected()
        params=dict(userNum=user_num,workNum=work_num,isR18=str(include_r18).lower(),lang='ja')
        url=f'{API_ORIGIN}/ajax/user/{uid}/recommends?'+urlencode(params)
        _validate_destination(url,'related_authors')
        self.require_identity()
        from .request_policy import lane_scope
        with lane_scope(lane):
            body=self._json('related_authors',url,deadline=time.monotonic()+MAX_OPERATION_SECONDS)
        if type(body) is not dict or type(body.get('users')) is not list or type(body.get('thumbnails')) is not dict:
            raise InvalidPayload()
        raw=body['thumbnails'].get('illust');users=[]
        if type(raw) is not list or len(body['users'])>10 or len(raw)>40:raise InvalidPayload()
        for row in body['users']:
            if type(row) is not dict or type(row.get('name')) is not str or type(row.get('isFollowed')) is not bool:
                raise InvalidPayload()
            users.append(dict(user_id=_identifier(row.get('userId')),name=row['name'],is_followed=row['isFollowed']))
        return dict(users=users,works=[_discovery_record(row) for row in raw
                    if not (type(row) is dict and row.get('isMasked') is True)])

    def get_discovery_work(self, work_id):
        wid=_identifier(work_id)
        self.require_identity()
        body=self._json('artwork',f'{API_ORIGIN}/ajax/illust/{wid}',deadline=time.monotonic()+MAX_OPERATION_SECONDS)
        if (type(body) is dict and (body.get('isMasked') is True or body.get('isDeleted') is True
                                   or body.get('visible') is False)
                and _identifier(body.get('id')) == wid):
            raise ArtworkUnavailable()
        record=_discovery_record(body)
        if record['id']!=wid:raise InvalidPayload()
        urls = body.get('urls')
        if (record.get('illust_type') in (0, 1) and 'page_count' in record
                and body.get('isDeleted', False) is False and type(urls) is dict):
            regular = urls.get('regular')
            try:
                _validate_destination(regular, 'image')
            except DestinationRejected:
                pass  # The normal page-list lookup still works without this optional URL.
            else:
                record['first_view_url'] = regular
        return record

    def get_recommendation_work(self, work_id):
        """Allow an explicitly empty body while retaining identity and payload checks."""
        wid=_identifier(work_id)
        self.require_identity()
        body=self._json('artwork',f'{API_ORIGIN}/ajax/illust/{wid}',deadline=time.monotonic()+MAX_OPERATION_SECONDS)
        if body is None or body == {}:return None
        record=_discovery_record(body)
        if record['id']!=wid:raise InvalidPayload()
        return record

    def get_work_info(self, work_id):
        """Selected ranking work AI classification; missing evidence fails closed."""
        wid=_identifier(work_id)
        self.require_identity()
        body=self._json('artwork',f'{API_ORIGIN}/ajax/illust/{wid}',deadline=time.monotonic()+MAX_OPERATION_SECONDS)
        if (type(body) is not dict or _identifier(body.get('id'))!=wid or body.get('isMasked') is True
                or type(body.get('aiType')) is not int or body['aiType'] not in (0,1,2)):
            raise InvalidPayload()
        return {'ai_type':body['aiType']}

    def get_author_novel_ids(self, author_id: str) -> tuple[str, ...]:
        """Reuse the adopted profile/all route, with no partial-list success."""
        expected_identity = self.require_identity()
        uid = _identifier(author_id)
        deadline = time.monotonic() + MAX_OPERATION_SECONDS
        try:
            body = self._json('author_all', f'{API_ORIGIN}/ajax/user/{uid}/profile/all', deadline=deadline)
        except HTTPStatusRejected as error:
            if error.status_code == 404:
                if self._verify_identity(deadline=deadline) != expected_identity:
                    raise AuthenticationMissing()
                raise AuthorNotFound() from None
            raise
        if type(body) is not dict or 'novels' not in body:
            raise InvalidPayload()
        novels = body['novels']
        if novels == []:
            return ()
        if type(novels) is not dict or len(novels) > 256:
            raise InvalidPayload()
        return tuple(_identifier(wid) for wid in novels)

    def get_user_novels(self, user_id, early_exit_checker=None):
        """Original newest-first 48-item novel metadata batches; partial on early exit."""
        if early_exit_checker is not None and not callable(early_exit_checker):
            raise ValueError('invalid early exit checker')
        uid = _identifier(user_id)
        ids = sorted(self.get_author_novel_ids(uid), key=int, reverse=True)
        deadline = _ReadBudget(time.monotonic() + MAX_OPERATION_SECONDS)
        output = []
        for offset in range(0, len(ids), 48):
            _check_time(deadline)
            chunk = ids[offset:offset+48]
            query = urlencode([('is_first_page', '1' if offset == 0 else '0'),
                               *[('ids[]', wid) for wid in chunk]])
            body = self._json('author_novel_details',
                f'{API_ORIGIN}/ajax/user/{uid}/profile/novels?{query}', deadline=deadline)
            if type(body) is not dict or type(body.get('works')) is not dict or set(body['works']) != set(chunk):
                raise InvalidPayload()
            for wid in chunk:
                row = body['works'][wid]
                if (type(row) is not dict or _identifier(row.get('id')) != wid
                        or any(type(row.get(key, False)) is not bool for key in ('isMasked', 'isDeleted'))):
                    raise InvalidPayload()
                owner = row.get('userId')
                if row.get('isMasked', False) or row.get('isDeleted', False):
                    missing_owner = owner is None or (type(owner) in (int, str) and str(owner) in ('0', ''))
                    if not missing_owner and _identifier(owner) != uid:
                        raise InvalidPayload()
                    output.append(dict(id=wid,user_id=uid,type='novel',title='',update_date='',is_masked=True))
                    continue
                if 'userId' in row and _identifier(owner) != uid:
                    raise InvalidPayload()
                # One odd label or a missing revision must not lose the inventory.
                # Without a revision the item stays undecided.
                title, date = row.get('title'), row.get('updateDate', '')
                if date is None:
                    date = ''
                if any(type(v) is not str or len(v)>512 or any(ord(c)<32 for c in v) for v in (title,date)):
                    raise InvalidPayload()
                record = dict(id=wid,user_id=uid,type='novel',title=title,update_date=date)
                if early_exit_checker is not None and early_exit_checker(record):
                    return tuple(output)
                output.append(record)
        return tuple(output)

    def resolve_novel_author(self, work_id: str) -> str:
        """Resolve an explicit novel ID without weakening the saved author pin.

        Caller verifies its identity first. Validate the complete same-route
        novel response, return only its author ID, and retain no payload cache.
        Subsequent get_novel_payload still requires that explicit author pin.
        """
        self._ensure_open()
        try:
            wid = _identifier(work_id)
        except InvalidPayload:
            raise DestinationRejected() from None
        with self._verified_read():
            body = self._json("novel", f"{API_ORIGIN}/ajax/novel/{wid}",
                              deadline=time.monotonic() + MAX_OPERATION_SECONDS)
        try:
            if type(body) is not dict:
                raise InvalidPayload()
            author_id = _identifier(body.get('userId'))
            parse_novel_detail(body, work_id=wid, expected_author_id=author_id)
            return author_id
        except (InvalidPayload, MediaPayloadRejected):
            raise InvalidPayload() from None

    def get_novel_payload(self, work_id: str, expected_author_id: str) -> dict:
        """Read one explicit novel after identity verification and pin its author.

        Reuse the existing JSON byte/time budgets and pure media parser. This
        does not enumerate a series, fetch embedded images, or save content.
        """
        self._ensure_open()
        try:
            wid = _identifier(work_id)
            author_id = _identifier(expected_author_id)
        except InvalidPayload:
            raise DestinationRejected() from None
        with self._verified_read():
            body = self._json("novel", f"{API_ORIGIN}/ajax/novel/{wid}",
                              deadline=time.monotonic() + MAX_OPERATION_SECONDS)
        try:
            parse_novel_detail(body, work_id=wid, expected_author_id=author_id)
            return body
        except MediaPayloadRejected:
            raise InvalidPayload() from None

    def get_novel_detail(self, work_id: str, expected_author_id: str) -> NovelDocument:
        """PR33-compatible DTO API over the same bounded, author-pinned GET."""
        return parse_novel_detail(self.get_novel_payload(work_id, expected_author_id),
                                  work_id=work_id, expected_author_id=expected_author_id)

    def get_artwork_update_revision(self, work_id: str, author_id: str, *, ugoira=False) -> dict:
        """Reconfirm author, page/type and remote generation before v2 saving.

        Use the legacy author's `profile/illusts` detail endpoint, which
        actually supplies updateDate. The unrelated `/ajax/illust/{id}` detail
        can omit that field. Missing generations fail closed.
        """
        try:
            wid = _identifier(work_id)
            uid = _identifier(author_id)
        except InvalidPayload:
            raise DestinationRejected() from None
        with self._verified_read():
            query = urlencode([
                ('work_category', 'illustManga'), ('is_first_page', '1'),
                ('ids[]', wid),
            ])
            body = self._json('artwork_revision',
                              f'{API_ORIGIN}/ajax/user/{uid}/profile/illusts?{query}',
                              deadline=time.monotonic() + MAX_OPERATION_SECONDS)
        if (type(body) is not dict or type(body.get('works')) is not dict
                or set(body['works']) != {wid}):
            raise InvalidPayload()
        entry = body['works'][wid]
        if type(entry) is not dict or entry.get('isMasked', False) is not False:
            raise InvalidPayload()
        try:
            if _identifier(entry.get('id')) != wid:
                raise InvalidPayload()
            if _identifier(entry.get('userId')) != uid:
                raise InvalidPayload()
        except InvalidPayload:
            raise InvalidPayload() from None
        kind = entry.get('illustType')
        count = entry.get('pageCount')
        update = entry.get('updateDate', '')
        if (type(kind) is not int or kind not in ((2,) if ugoira else (0, 1))
                or type(count) not in (str, int) or not str(count).isascii()
                or not str(count).isdecimal() or not 1 <= int(count) <= MAX_ARTWORK_PAGES
                or type(update) is not str or len(update) > 128
                or any(ord(char) < 32 or ord(char) == 127 for char in update)):
            raise InvalidPayload()
        return {'work_id': wid, 'author_id': uid, 'illustration_type': kind,
                'page_count': int(count), 'update_date': update}

    def get_artwork_pages(self, work_id: str) -> tuple[str, ...]:
        self._ensure_open()
        try:
            wid = _identifier(work_id)
        except InvalidPayload:
            raise DestinationRejected() from None
        deadline = time.monotonic() + MAX_OPERATION_SECONDS
        body = self._json("pages", f"{API_ORIGIN}/ajax/illust/{wid}/pages",
                          deadline=deadline)
        if type(body) is not list or not 1 <= len(body) <= MAX_ARTWORK_PAGES:
            raise InvalidPayload()
        urls = []
        seen = set()
        for entry in body:
            if not isinstance(entry, dict) or not isinstance(entry.get("urls"), dict):
                raise InvalidPayload()
            url = entry["urls"].get("regular")
            _validate_destination(url, "image")
            if url in seen:
                raise InvalidPayload()
            seen.add(url)
            urls.append(url)
        return tuple(urls)

    def get_artwork_original_pages(self, work_id: str) -> tuple[str, ...]:
        """Return verified, ordered original-size pages suitable for saving.

        The regular-size viewer API intentionally remains independent.
        """
        self._ensure_open()
        try:
            wid = _identifier(work_id)
        except InvalidPayload:
            raise DestinationRejected() from None
        deadline = time.monotonic() + MAX_OPERATION_SECONDS
        body = self._json("pages", f"{API_ORIGIN}/ajax/illust/{wid}/pages",
                          deadline=deadline)
        if type(body) is not list or not 1 <= len(body) <= MAX_ARTWORK_PAGES:
            raise InvalidPayload()
        urls: list[str] = []
        seen: set[str] = set()
        for page_no, entry in enumerate(body):
            if type(entry) is not dict or type(entry.get("urls")) is not dict:
                raise InvalidPayload()
            url = entry["urls"].get("original")
            try:
                _validate_destination(url, "image")
            except DestinationRejected:
                raise InvalidPayload() from None
            parsed = urlsplit(url)
            match = _ORIGINAL_IMAGE_PATH.fullmatch(parsed.path)
            if (match is None or match.group(1) != wid
                    or match.group(2) != str(page_no) or parsed.query
                    or url in seen):
                raise InvalidPayload()
            seen.add(url)
            urls.append(url)
        return tuple(urls)

    def get_ugoira_manifest(self, work_id):
        from .media_parity_policy import parse_ugoira_manifest
        self.require_identity()
        wid=_identifier(work_id)
        body=self._json('ugoira_meta',f'{API_ORIGIN}/ajax/illust/{wid}/ugoira_meta',deadline=time.monotonic()+MAX_OPERATION_SECONDS)
        return parse_ugoira_manifest(body,work_id=wid)

    def get_ugoira_archive(self, manifest):
        from .media_parity_policy import UgoiraManifest, parse_ugoira_manifest
        if type(manifest) is not UgoiraManifest: raise DestinationRejected()
        checked=parse_ugoira_manifest(dict(originalSrc=manifest.archive_url,frames=[dict(file=f.filename,delay=f.delay_ms) for f in manifest.frames]),work_id=manifest.work_id)
        if checked!=manifest: raise DestinationRejected()
        self.require_identity()
        try:
            return self._get('ugoira_zip',manifest.archive_url,deadline=time.monotonic()+LARGE_MEDIA_MAX_SECONDS)
        except ResponseLimitExceeded:
            raise UgoiraResponseLimitExceeded() from None

    def get_image_bytes(self, url: str) -> bytes:
        """Read one image for saving via the paced, serial transport."""
        self._ensure_open()
        deadline = time.monotonic() + LARGE_MEDIA_MAX_SECONDS
        data = self._get("image", url, deadline=deadline)
        if not data:
            raise InvalidPayload()
        return data


    def set_display_image_concurrency(self, limit: int) -> None:
        from .managed_network_stop_cdn_batch import ParallelCdnRequests

        cdn = getattr(self._transport, 'cdn', None)
        if isinstance(cdn, ParallelCdnRequests):
            cdn.concurrency.resize(limit)

    def get_display_image_bytes(self, url: str) -> bytes:
        """Read display media with the shared parallel STOP boundary when bound."""
        self._ensure_open()
        data = self._get("image", url, deadline=time.monotonic() + LARGE_MEDIA_MAX_SECONDS,
                         display_cdn=True)
        if not data:
            raise InvalidPayload()
        return data


class PublicImageReadClient:
    """CDN-only viewer media; no Cookie source or API capability."""
    def __init__(self, *, transport=None):
        self._closed=False
        self._owned_transport = _OwnedReadTransport() if transport is None else None
        self._transport = transport if transport is not None else self._owned_transport
    _ensure_open=LivePixivReadClient._ensure_open
    shutdown_unverified=LivePixivReadClient.shutdown_unverified
    set_request_admission=LivePixivReadClient.set_request_admission
    set_retry_policy=LivePixivReadClient.set_retry_policy
    _confirm_gate_admission=LivePixivReadClient._confirm_gate_admission
    _retry_policy=LivePixivReadClient._retry_policy
    _get_once=LivePixivReadClient._get_once
    _get_once_impl=LivePixivReadClient._get_once_impl
    get_display_image_bytes=LivePixivReadClient.get_display_image_bytes
    set_display_image_concurrency=LivePixivReadClient.set_display_image_concurrency
    get_image_bytes=LivePixivReadClient.get_image_bytes
    def get_ugoira_archive(self, url):
        try:
            return self._get('ugoira_zip',url,deadline=time.monotonic()+LARGE_MEDIA_MAX_SECONDS)
        except ResponseLimitExceeded:
            raise UgoiraResponseLimitExceeded() from None

    def _get(self,kind,url,*,deadline,display_cdn=False):
        if kind not in ('image', 'ugoira_zip'):raise DestinationRejected()
        return LivePixivReadClient._get(self,kind,url,deadline=deadline,display_cdn=display_cdn)
    def close(self):
        self._closed=True
        if self._retry_policy is not None:
            self._retry_policy.unregister_notice_reader(self)
        owned = getattr(self, "_owned_transport", None)
        if owned is not None:
            owned.close()


class VaultImageReader:
    def __init__(self,vault,images):self.vault=vault;self.images=images
    def get_image_bytes(self,url):return self.images.get_image_bytes(url)
    def get_display_image_bytes(self,url):return self.images.get_display_image_bytes(url)
    def get_artwork_pages(self,work_id):return self.vault.get_artwork_pages(work_id)


def read_saved_image(reader, url):
    """Select the paced image method on the reader or an offline adapter."""
    return reader.get_image_bytes(url)


def read_display_image(reader, url):
    display = getattr(reader, 'get_display_image_bytes', None)
    return (display if callable(display) else reader.get_image_bytes)(url)


__all__ = [
    "LivePixivReadClient", "PixivReadError", "CookieSourceRejected",
    "DestinationRejected", "ReadDeadlineExceeded", "ResponseRejected", "HTTPStatusRejected",
    "ResponseLimitExceeded", "InvalidPayload", "ApiRejected",
    "AuthenticationMissing", "ClientClosed", "TransportFailed",
]
