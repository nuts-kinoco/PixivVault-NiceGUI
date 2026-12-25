"""Pure read-only bridge from the legacy Pixiv bookmark client to UI records.

This module never constructs an HTTP client, reads cookies, writes a database,
or downloads thumbnails. The caller supplies an authenticated, read-only
client. Four complete fetch routes are required before an existing cache can
be replaced; one failed route invalidates the entire candidate snapshot.
"""

from __future__ import annotations

from dataclasses import dataclass, InitVar
from typing import Iterable, Protocol
from urllib.parse import urlsplit
import re

from .bookmark_state import BookmarkState
from .models import Artwork


_POSITIVE_ID = re.compile(r"[0-9]{1,20}\Z")
KINDS = ("illustration", "novel")
VISIBILITIES = ("show", "hide")
MAX_ITEMS_PER_ROUTE = 50000


class BookmarkReadClient(Protocol):
    def get_bookmarked_works(self, my_user_id: str, rest_type: str): ...
    def get_bookmarked_novels(self, my_user_id: str, rest_type: str): ...


def positive_id(value: object) -> str | None:
    if type(value) not in {str, int}:
        return None
    result = str(value)
    return result if _POSITIVE_ID.fullmatch(result) and int(result) > 0 else None


def borrowed_work_unavailable(raw):
    return (raw.get('is_masked') is True or raw.get('is_deleted') is True
            or raw.get('visible') is False)


def thumbnail_url(value: object) -> str:
    return _pximg_url(value, ("i.pximg.net",))


def profile_image_url(value: object) -> str:
    """Profile metadata may use the static default-avatar CDN as well."""
    return _pximg_url(value, ("i.pximg.net", "s.pximg.net"))


def _pximg_url(value: object, allowed_hosts: tuple[str, ...]) -> str:
    if type(value) is not str:
        raise ValueError("thumbnail must be a string")
    if (value != value.strip() or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError("bookmark thumbnail contains unsafe whitespace/control characters")
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or parsed.netloc not in allowed_hosts
            or not parsed.path.startswith("/") or parsed.username or parsed.password
            or parsed.port is not None or parsed.fragment):
        raise ValueError("bookmark thumbnail is not a permitted Pixiv CDN URL")
    return value


class _ObservedScalars:
    __slots__ = ('_observed_ai',)


class _ObservedAI:
    # A local hint, not a member of legacy dataclass/asdict wire schemas.
    # Using an InitVar with a readable descriptor also preserves the hint
    # when dataclasses.replace constructs another in-memory selection.
    def __get__(self, instance, owner=None):
        return None if instance is None else instance._observed_ai


@dataclass(frozen=True, slots=True)
class RemoteBookmark(_ObservedScalars):
    remote_id: str
    kind: str
    visibility: str
    title: str
    author_id: str
    author_name: str
    tags: tuple[str, ...]
    thumbnail: str
    created_at: str
    page_count: int
    illustration_type: int | None
    x_restrict: int | None
    page_count_known: bool = True
    viewed: bool | None = None
    bookmark_count: int | None = None
    first_view_url: str | None = None
    ai_type: InitVar[int | None] = _ObservedAI()

    def __post_init__(self, ai_type):
        object.__setattr__(self, '_observed_ai', ai_type if type(ai_type) is int and ai_type in (0, 1, 2) else None)

    @property
    def work_id(self) -> str:
        # Distinguish novel and artwork ID namespaces in NiceGUI state.
        return self.remote_id if self.kind == "illustration" else f"novel:{self.remote_id}"

    def as_artwork(self) -> Artwork:
        # Lossy rendering projection only. Raw ID, visibility,
        # novel kind and access restrictions remain in RemoteBookmark.
        return Artwork(self.work_id, self.title, self.author_name,
                       page_count=self.page_count, tags=self.tags, author_id=self.author_id,
                       create_date=self.created_at, x_restrict=self.x_restrict, ai_type=self.ai_type, viewed=self.viewed,
                       bookmark_count=self.bookmark_count, thumbnail_url=self.thumbnail or None)

    @property
    def legacy_identity(self) -> tuple[str, bool]:
        """DB adapters store raw id and separate is_novel, never novel:<id>."""
        return self.remote_id, self.kind == "novel"


@dataclass(frozen=True, slots=True)
class RouteFailure:
    kind: str
    visibility: str
    error_type: str


@dataclass(frozen=True, slots=True)
class BookmarkFetch:
    ok: bool
    records: tuple[RemoteBookmark, ...]
    failures: tuple[RouteFailure, ...] = ()

    def apply_to_state(self, state: BookmarkState, epoch: int) -> bool:
        # Never feed partially fetched records to the overwrite path.
        if self.ok:
            return state.complete_fetch(
                epoch, (record.as_artwork() for record in self.records), ok=True
            )
        return state.complete_fetch(epoch, (), ok=False)


def optional_bookmark_count(value: object) -> int | None:
    """Preserve measured zero; malformed optional source metadata is unknown."""
    if type(value) is int:
        return value if value >= 0 else None
    if type(value) is str and value.isascii() and value.isdecimal():
        try:
            return int(value)
        except ValueError:
            pass
    return None


def parse_bookmark(source: object, *, kind: str, visibility: str, legacy_mask: bool = False, for_save=False) -> RemoteBookmark | None:
    """Map a single legacy entry without modifying it or following its URL."""
    if kind not in KINDS or visibility not in VISIBILITIES:
        raise ValueError("invalid bookmark route")
    if not isinstance(source, dict):
        raise ValueError("invalid bookmark record")
    # The legacy view omits deleted/private entries without a preview URL.
    preview = source.get("thumb_url")
    if for_save and (not positive_id(source.get('user_id')) or source.get('user_name') == '-----'):
        return None
    if not preview:
        if not for_save or (kind != 'novel' and source.get('type') not in (2, 'ugoira')):
            return None
        preview = ''
    elif legacy_mask and type(preview) is str and preview.partition('?')[0] in (
        'https://s.pximg.net/common/images/limit_unknown_360.png',
        'https://s.pximg.net/common/images/limit_unknown_s.png',
    ):
        # Pixiv's fixed unavailable-image markers carry no artwork image.
        # Preserve the bookmark without fetching the marker.
        preview = ''
    else:
        preview = thumbnail_url(preview)
    remote_id = positive_id(source.get("id"))
    if remote_id is None:
        raise ValueError("invalid remote bookmark ID")
    title = source.get("title") or ""
    name = source.get("user_name") or ""
    author_id = source.get("user_id")
    if type(title) is not str or type(name) is not str:
        raise ValueError("invalid bookmark metadata")
    if author_id is None:
        author_id = ""
    if type(author_id) not in {str, int}:
        raise ValueError("invalid author ID")
    raw_tags = source.get("tags") or []
    if not isinstance(raw_tags, (list, tuple)) or any(type(t) is not str for t in raw_tags):
        raise ValueError("invalid bookmark tags")
    count = 1 if kind == "novel" else source.get("page_count", 1)
    if (type(count) not in {str, int} or not str(count).isascii()
            or not str(count).isdecimal() or not (1 <= int(count) <= 1000)):
        raise ValueError("invalid page count")
    created = source.get("create_date") or ""
    if type(created) is not str:
        raise ValueError("invalid creation date")
    raw_type = source.get("type", 0) if kind == "illustration" else None
    if raw_type == 'ugoira':
        raw_type = 2
    if raw_type is not None and (type(raw_type) is not int or raw_type not in (0, 1, 2)):
        raise ValueError("invalid illustration type")
    raw_restriction = source.get("x_restrict", 0)
    if type(raw_restriction) is not int or raw_restriction not in (0, 1, 2):
        raise ValueError("invalid content restriction")
    from .saved_ai_metadata import known
    return RemoteBookmark(remote_id, kind, visibility, title, str(author_id),
                          name, tuple(raw_tags), preview, created, int(count),
                          raw_type, raw_restriction,
                          bookmark_count=optional_bookmark_count(source.get("bookmark_count")),
                          ai_type=known(source.get("ai_type", source.get("aiType"))))


def fetch_all_bookmarks(
    client: BookmarkReadClient, my_user_id: str, *, max_items_per_route: int = MAX_ITEMS_PER_ROUTE,
    kinds=KINDS, visibilities=VISIBILITIES, for_save=False
) -> BookmarkFetch:
    """Read every requested route, rejecting partial data on any error.

    A route is successful only if iteration finishes, not simply if it yields
    one entry. The client is never asked to add, remove, or update anything.
    """
    if positive_id(my_user_id) != my_user_id:
        return BookmarkFetch(False, (), (RouteFailure("identity", "", "InvalidUserId"),))
    if type(max_items_per_route) is not int or max_items_per_route < 1:
        raise ValueError("max_items_per_route must be positive")
    from .request_policy import request_checkpoint
    from .acquisition_stop import stop_code
    from .job_service import JobCancelled, JobRequestPaused
    from .managed_network_stop_gate import ManagedNetworkStopped, ManagedNetworkGateStorageError
    from .pixiv_read_client import AuthenticationMissing, ReadDeadlineExceeded, CookieSourceRejected, ClientClosed
    found: list[RemoteBookmark] = []
    failures: list[RouteFailure] = []
    if (not kinds or not visibilities or not set(kinds) <= set(KINDS)
            or not set(visibilities) <= set(VISIBILITIES)):
        raise ValueError('invalid bookmark routes')
    for visibility in visibilities:
        for kind in kinds:
            request_checkpoint()
            try:
                method = (client.get_bookmarked_works if kind == "illustration"
                          else client.get_bookmarked_novels)
                save_rows = getattr(client, 'bookmark_save_rows', None) if for_save else None
                iterable: Iterable[object] = (save_rows(my_user_id, visibility, novel=kind == 'novel')
                                              if callable(save_rows) else method(my_user_id, rest_type=visibility))
                for i, item in enumerate(iterable):
                    if i % 64 == 0:
                        request_checkpoint()
                    if i >= max_items_per_route:
                        raise OverflowError("bookmark result limit exceeded")
                    record = parse_bookmark(item, kind=kind, visibility=visibility, for_save=for_save)
                    if record is not None:
                        found.append(record)
            except (ManagedNetworkStopped, ManagedNetworkGateStorageError, AuthenticationMissing,
                    CookieSourceRejected, ClientClosed, JobCancelled, JobRequestPaused, ReadDeadlineExceeded):
                raise
            except Exception as exc:
                if stop_code(exc) == 'process_rate_stopped':
                    raise
                request_checkpoint()
                # Error classes, never exception strings: messages can contain
                # account identifiers, response bodies, or cookies.
                failures.append(RouteFailure(kind, visibility, type(exc).__name__))
    if failures:
        return BookmarkFetch(False, (), tuple(failures))
    unique: dict[str, RemoteBookmark] = {}
    for record in found:
        unique.setdefault(record.work_id, record)
    return BookmarkFetch(True, tuple(unique.values()))


__all__ = ["BookmarkFetch", "RemoteBookmark", "RouteFailure",
           "fetch_all_bookmarks", "parse_bookmark"]
