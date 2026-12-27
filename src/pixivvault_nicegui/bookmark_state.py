"""Pure per-client state for the synthetic My Bookmarks view.

Callers own fetching and persistence. A failed fetch never replaces a successful
remote cache; an empty successful fetch deliberately replaces it.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from itertools import count
from typing import Iterable

from .models import Artwork
from .library_filters import LibraryFilters, normalize_tag


_DEFAULT_FILTERS = LibraryFilters()
_EMPTY_FROZENSET: frozenset[str] = frozenset()


_epochs = count(1)
_bookmark_observer = ContextVar('bookmark_observer', default=None)
BOOKMARK_WAIT_MESSAGES = {
    'saved': '保存済みのブックマークを確認しています',
    'lock': 'ブックマークを読み込む準備をしています',
    'identity': '現在のログイン状態を確認しています',
    'network': 'ブックマーク一覧を取得しています',
    'local': '取得したブックマークを整理しています',
    'publish': 'ブックマーク一覧を反映しています',
    'cache': '取得した一覧を保存しています',
}
BOOKMARK_TIMEOUT_MESSAGE = '時間内にブックマーク一覧の取得を確かめられませんでした。'


@contextmanager
def observe_bookmark_refresh(observer):
    token = _bookmark_observer.set(observer)
    try:
        yield
    finally:
        _bookmark_observer.reset(token)


def report_bookmark_refresh(stage):
    observer = _bookmark_observer.get()
    if observer is not None:
        observer(stage)


@dataclass(frozen=True, slots=True)
class BookmarkCard:
    artwork: Artwork
    downloaded: bool

    @property
    def work_id(self) -> str:
        return self.artwork.work_id


class BookmarkState:
    """UI-independent cache, selection, pagination and fetch coordination."""

    def __init__(
        self,
        local: Iterable[Artwork] = (),
        cached_remote: Iterable[Artwork] | None = None,
        page_size: int = 50,
        *,
        known_artworks: Iterable[Artwork] = (),
        viewed_ids: Iterable[str] | None = None,
        viewed_authoritative: bool = False,
    ) -> None:
        if type(page_size) is not int or page_size < 1:
            raise ValueError("page_size must be a positive integer")
        self.page_size = page_size
        self._local = self._unique(local)
        self._remote = None if cached_remote is None else self._unique(cached_remote)
        self._known = self._unique(known_artworks)
        self._viewed_ids: frozenset[str] | None = None if viewed_ids is None else frozenset(viewed_ids)
        self._viewed_authoritative = bool(viewed_authoritative)
        self.selected_ids: set[str] = set()
        self.shown_count = page_size
        self.query = ""
        self.filters = LibraryFilters()
        self.fetch_failed = False
        self.fetch_refusal_notice: str | None = None
        self.fetch_stage: str | None = None
        self.loaded_at: str | None = None
        self.loading = False
        self.silent_fetch = False
        self.active = True
        self.closed = False
        self.epoch = next(_epochs)
        self._pending: int | None = None
        self._items_cache: tuple[
            tuple[Artwork, ...],
            tuple[Artwork, ...] | None,
            tuple[Artwork, ...],
            frozenset[str] | None,
            bool,
            tuple[BookmarkCard, ...],
            frozenset[str],
        ] | None = None
        self._search_texts_cache: tuple[tuple[BookmarkCard, ...], tuple[str, ...]] | None = None
        self._normalized_tags_cache: tuple[tuple[BookmarkCard, ...], tuple[frozenset[str], ...]] | None = None
        self._matched_cache: tuple[
            tuple[BookmarkCard, ...], str, LibraryFilters, tuple[BookmarkCard, ...]
        ] | None = None

    @staticmethod
    def _unique(items: Iterable[Artwork]) -> tuple[Artwork, ...]:
        by_id: dict[str, Artwork] = {}
        for item in items:
            if not isinstance(item, Artwork):
                raise TypeError("bookmarks must contain Artwork")
            by_id.setdefault(item.work_id, item)
        return tuple(by_id.values())

    @property
    def has_remote_cache(self) -> bool:
        return self._remote is not None

    @property
    def remote_cache(self) -> tuple[Artwork, ...] | None:
        return self._remote

    def _items_and_ids(self) -> tuple[tuple[BookmarkCard, ...], frozenset[str]]:
        cache = self._items_cache
        if (cache is not None and cache[0] is self._local
                and cache[1] is self._remote and cache[2] is self._known
                and cache[3] == self._viewed_ids and cache[4] == self._viewed_authoritative):
            return cache[5], cache[6]
        # Original _merge_bookmarks iterates remote only; local marks downloaded.
        remote = self._remote or ()
        if not remote:
            result: tuple[BookmarkCard, ...] = ()
            item_ids: frozenset[str] = _EMPTY_FROZENSET
        else:
            local = {item.work_id: item for item in self._local} if self._local else {}
            known = {item.work_id: item for item in self._known} if self._known else {}
            viewed_ids = self._viewed_ids
            authoritative = self._viewed_authoritative
            cards = []
            ids = []
            for item in remote:
                wid = item.work_id
                ids.append(wid)
                local_item = local.get(wid)
                downloaded = local_item is not None
                artwork = local_item if downloaded else item
                source = known.get(wid) if known else None
                # UI IDs already namespace novels as novel:<id>. This enriches
                # metadata only; remote membership and the local DL flag stay put.
                if artwork.bookmark_count is None:
                    count = source.bookmark_count if source is not None else None
                    if count is None:
                        count = item.bookmark_count
                    if count is not None:
                        artwork = replace(artwork, bookmark_count=count)
                if viewed_ids is not None:
                    viewed = (wid in viewed_ids) if authoritative else (True if wid in viewed_ids else artwork.viewed)
                elif artwork.viewed is None and source is not None:
                    viewed = source.viewed
                else:
                    viewed = artwork.viewed
                if artwork.viewed is not viewed:
                    artwork = replace(artwork, viewed=viewed)
                cards.append(BookmarkCard(artwork, downloaded))
            result = tuple(cards)
            item_ids = frozenset(ids)
        self._items_cache = (self._local, self._remote, self._known,
                             self._viewed_ids, self._viewed_authoritative, result, item_ids)
        self._search_texts_cache = None
        self._normalized_tags_cache = None
        self._matched_cache = None
        return result, item_ids

    @property
    def items(self) -> tuple[BookmarkCard, ...]:
        return self._items_and_ids()[0]

    def _search_texts(self, items: tuple[BookmarkCard, ...]) -> tuple[str, ...]:
        cache = self._search_texts_cache
        if cache is not None and cache[0] is items:
            return cache[1]
        texts = tuple(
            " ".join((card.work_id, card.artwork.title, card.artwork.author, *card.artwork.tags)).lower()
            for card in items
        )
        self._search_texts_cache = (items, texts)
        return texts

    def _normalized_tags(self, items: tuple[BookmarkCard, ...]) -> tuple[frozenset[str], ...]:
        cache = self._normalized_tags_cache
        if cache is not None and cache[0] is items:
            return cache[1]
        tag_memo: dict[object, str | None] = {}
        out: list[frozenset[str]] = []
        for card in items:
            tags = card.artwork.tags
            if not tags:
                out.append(_EMPTY_FROZENSET)
                continue
            normalized = []
            for tag in tags:
                value = tag_memo.get(tag)
                if value is None and tag not in tag_memo:
                    value = normalize_tag(tag)
                    tag_memo[tag] = value
                if value:
                    normalized.append(value)
            out.append(frozenset(normalized) if normalized else _EMPTY_FROZENSET)
        result = tuple(out)
        self._normalized_tags_cache = (items, result)
        return result

    @property
    def visible_items(self) -> tuple[BookmarkCard, ...]:
        return self.matched_items[:self.shown_count]

    @property
    def matched_items(self) -> tuple[BookmarkCard, ...]:
        items = self.items
        query = self.query
        filters = self.filters
        cache = self._matched_cache
        if (cache is not None and cache[0] is items
                and (cache[1] is query or cache[1] == query)
                and (cache[2] is filters or cache[2] == filters)):
            return cache[3]
        if not items:
            result: tuple[BookmarkCard, ...] = ()
        elif type(filters) is LibraryFilters:
            is_default = filters == _DEFAULT_FILTERS
            needle = query.lower()
            if not needle and is_default:
                result = items
            elif is_default:
                texts = self._search_texts(items)
                result = tuple(card for card, text in zip(items, texts) if needle in text)
            else:
                include = filters.include
                exclude = filters.exclude
                mode_and = filters.mode == "and"
                authors = filters.authors
                date_from = filters.date_from
                date_to = filters.date_to
                bookmark_min = filters.bookmark_min
                exclude_r18 = not filters.include_r18
                exclude_ai = filters.exclude_ai
                unread_only = filters.unread_only
                unfetched_only = filters.unfetched_only
                norm_tags = self._normalized_tags(items) if (include or exclude) else None
                texts = self._search_texts(items) if needle else None
                matched: list[BookmarkCard] = []
                for idx, card in enumerate(items):
                    if texts is not None and needle not in texts[idx]:
                        continue
                    artwork = card.artwork
                    if unfetched_only and card.downloaded is True:
                        continue
                    if authors and artwork.author_id not in authors:
                        continue
                    if bookmark_min and (artwork.bookmark_count is None or artwork.bookmark_count < bookmark_min):
                        continue
                    if exclude_r18 and (artwork.x_restrict or 0) != 0:
                        continue
                    if exclude_ai and (artwork.ai_type or 0) == 2:
                        continue
                    if unread_only and artwork.viewed is True:
                        continue
                    if date_from or date_to:
                        created = (artwork.create_date or "")[:10]
                        if date_from and created < date_from:
                            continue
                        if date_to and created > date_to:
                            continue
                    if norm_tags is not None:
                        actual = norm_tags[idx]
                        if include:
                            if mode_and:
                                if not include.issubset(actual):
                                    continue
                            elif not (include & actual):
                                continue
                        if exclude and (exclude & actual):
                            continue
                    matched.append(card)
                result = tuple(matched)
        else:
            needle = query.lower()
            if needle:
                texts = self._search_texts(items)
                result = tuple(
                    card for card, text in zip(items, texts)
                    if filters.matches_artwork(card.artwork, downloaded=card.downloaded)
                    and needle in text
                )
            else:
                result = tuple(
                    card for card in items
                    if filters.matches_artwork(card.artwork, downloaded=card.downloaded)
                )
        self._matched_cache = (items, query, filters, result)
        return result

    def set_filters(self, filters: LibraryFilters) -> bool:
        if not isinstance(filters, LibraryFilters):
            raise TypeError("filters must be LibraryFilters")
        if self.closed or self.filters == filters:
            return False
        self.filters = filters
        self.shown_count = self.page_size
        return True

    def set_query(self, query: str) -> bool:
        if self.closed or not self.active or not isinstance(query, str) or query == self.query:
            return False
        self.query = query
        self.shown_count = self.page_size
        return True

    @property
    def has_more(self) -> bool:
        matched = self.matched_items
        if self.shown_count >= 0:
            return self.shown_count < len(matched)
        return len(matched[:self.shown_count]) < len(matched)

    @property
    def status(self) -> str:
        if self.fetch_failed:
            return "fetch_failed"
        if self.loading and not self.silent_fetch:
            return "loading"
        items = self.items
        if not items and self.has_remote_cache:
            return "empty"
        if not items and not self.has_remote_cache:
            return "unloaded"
        if items and not self.matched_items:
            return "no_match"
        return "ready"

    def load_more(self) -> bool:
        if self.closed or not self.active:
            return False
        matched = self.matched_items
        total = len(matched)
        has_more = self.shown_count < total if self.shown_count >= 0 else len(matched[:self.shown_count]) < total
        if not has_more:
            return False
        self.shown_count = min(self.shown_count + self.page_size, total)
        return True

    def select(self, work_id: str) -> bool:
        if self.closed or not self.active or work_id in self.selected_ids:
            return False
        _, item_ids = self._items_and_ids()
        if work_id not in item_ids:
            return False
        self.selected_ids.add(work_id)
        return True

    def deselect(self, work_id: str) -> bool:
        if self.closed or not self.active or work_id not in self.selected_ids:
            return False
        self.selected_ids.remove(work_id)
        return True

    def begin_fetch(self, *, silent: bool = False) -> int | None:
        """Start or retry a fetch; the returned epoch must accompany its result."""
        if self.closed or not self.active:
            return None
        self.epoch = next(_epochs)
        self._pending = self.epoch
        self.loading = True
        self.silent_fetch = silent
        self.fetch_failed = False
        self.fetch_refusal_notice = None
        self.fetch_stage = None
        return self.epoch

    def update_fetch_stage(self, epoch: int, stage: str) -> bool:
        if (self.closed or not self.active or not self.loading or epoch != self._pending
                or stage not in BOOKMARK_WAIT_MESSAGES or stage == self.fetch_stage):
            return False
        self.fetch_stage = stage
        return True

    def complete_fetch(self, epoch: int, remote: Iterable[Artwork], *, ok: bool,
                       refusal_notice: str | None = None) -> bool:
        """Return False for an obsolete/cancelled response without reading its payload."""
        if (self.closed or not self.active or not self.loading
                or type(epoch) is not int or epoch != self._pending):
            return False
        if type(ok) is not bool:
            raise TypeError("ok must be bool")
        new_remote = self._unique(remote) if ok else None
        self.loading = False
        self.silent_fetch = False
        self._pending = None
        self.fetch_failed = not ok
        self.fetch_refusal_notice = None if ok else refusal_notice
        if ok:
            self._remote = new_remote
            self.shown_count = self.page_size
            if self.selected_ids:
                self.selected_ids.intersection_update(self._items_and_ids()[1])
        return True

    def cancel_fetch(self, epoch: int) -> bool:
        if self.closed or not self.active or self._pending != epoch:
            return False
        self.loading = False
        self.silent_fetch = False
        self._pending = None
        return True

    def replace_local(self, local: Iterable[Artwork]) -> bool:
        if self.closed:
            return False
        self._local = self._unique(local)
        if self.selected_ids:
            self.selected_ids.intersection_update(self._items_and_ids()[1])
        return True

    def adopt_cache(self, remote: Iterable[Artwork], local: Iterable[Artwork], loaded_at: str | None) -> None:
        """Adopt a completed service snapshot, retaining selection where possible."""
        self._remote = self._unique(remote)
        self._local = self._unique(local)
        self.loaded_at = loaded_at
        self.fetch_failed = False
        self.fetch_refusal_notice = None
        if self.selected_ids:
            self.selected_ids.intersection_update(self._items_and_ids()[1])

    def replace_known(self, known_artworks: Iterable[Artwork]) -> bool:
        if self.closed:
            return False
        self._known = self._unique(known_artworks)
        return True

    def set_view_history(self, viewed_ids: Iterable[str] | None, *, authoritative: bool = False) -> bool:
        if self.closed:
            return False
        new_ids = None if viewed_ids is None else frozenset(viewed_ids)
        new_auth = bool(authoritative)
        if new_ids == self._viewed_ids and new_auth == self._viewed_authoritative:
            return False
        self._viewed_ids = new_ids
        self._viewed_authoritative = new_auth
        return True

    def revisit(self, active: bool) -> None:
        """A tab switch keeps visible data and selection, invalidating old fetches."""
        if type(active) is not bool:
            raise TypeError("active must be bool")
        if self.closed:
            return
        if self.active != active:
            self.active = active
            self.epoch = next(_epochs)
            self._pending = None
            self.loading = False

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.active = False
            self.loading = False
            self._pending = None
            self.epoch = next(_epochs)
