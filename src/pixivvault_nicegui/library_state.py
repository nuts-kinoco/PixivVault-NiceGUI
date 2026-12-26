"""1 clientに閉じるDL済み作者・全作品ページの状態モデル。I/O・UI依存なし。"""

from __future__ import annotations

from itertools import count
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from .library_filters import LibraryFilters

from .library_models import AuthorSummary, LibrarySnapshot, PageRef


_generations = count(1)  # 状態インスタンスを作り直しても古いUI callbackを再利用させない。
_SORT_KEYS = frozenset({"view_count", "last_backup", "capacity"})
_JST = timezone(timedelta(hours=9))


class LibraryState:
    def __init__(self, snapshot: LibrarySnapshot, page_size: int = 50) -> None:
        if not isinstance(snapshot, LibrarySnapshot):
            raise TypeError("snapshot must be LibrarySnapshot")
        if type(page_size) is not int or page_size < 1:
            raise ValueError("page_size must be a positive integer")
        self.snapshot = snapshot
        self._ai_tags = {}
        self._new_unread_ids = frozenset()
        self._new_unread_only = False
        self.page_size = page_size
        self.query = ""
        self.filters = LibraryFilters()
        self.sort_key = "view_count"
        self.sort_directions = {"view_count": True, "last_backup": True, "capacity": True}
        self.selected_author_id: str | None = None
        self._all_authors = snapshot.authors
        self._by_author = {author.author_id: author for author in self._all_authors}
        self._matched_authors: tuple[AuthorSummary, ...] = ()
        self._pages: tuple[PageRef, ...] = ()
        self._page_limit = page_size
        self._author_limit = page_size
        self.generation = next(_generations)
        self.closed = False
        self._refresh_matches()

    @property
    def descending(self) -> bool:
        return self.sort_directions[self.sort_key]

    @property
    def total_author_count(self) -> int:
        return len(self._all_authors)

    @property
    def matched_author_count(self) -> int:
        return len(self._matched_authors)

    @property
    def visible_authors(self) -> tuple[AuthorSummary, ...]:
        return self._matched_authors[:self._author_limit]

    @property
    def has_more_authors(self) -> bool:
        return self.shown_author_count < self.matched_author_count

    def load_more_authors(self) -> bool:
        if self.closed or self.selected_author_id is not None or not self.has_more_authors:
            return False
        self._author_limit = min(self._author_limit + self.page_size, self.matched_author_count)
        return True

    @property
    def shown_author_count(self) -> int:
        return len(self.visible_authors)

    @property
    def selected_author(self) -> AuthorSummary | None:
        return self._by_author.get(self.selected_author_id) if self.selected_author_id is not None else None

    @property
    def visible_pages(self) -> tuple[PageRef, ...]:
        return self._pages[:self._page_limit]

    @property
    def total_page_count(self) -> int:
        return len(self._pages)

    @property
    def shown_page_count(self) -> int:
        return len(self.visible_pages)

    @property
    def has_more_pages(self) -> bool:
        return self.shown_page_count < self.total_page_count

    @property
    def unknown_page_work_count(self) -> int:
        author = self.selected_author
        return sum(not work.page_count_known for work in author.works) if author else 0

    def _invalidate(self) -> None:
        self.generation = next(_generations)

    def _matches_artwork(self, artwork, **kwargs):
        created = artwork.create_date
        if (self.filters.date_from or self.filters.date_to) and created:
            try:
                parsed = datetime.fromisoformat(created.replace('Z', '+00:00'))
                if parsed.tzinfo is not None:
                    artwork = replace(artwork, create_date=parsed.astimezone(_JST).date().isoformat())
            except (ValueError, TypeError, OverflowError):
                pass
        return self.filters.matches_artwork(artwork, **kwargs)

    def _matches(self, author: AuthorSummary, needle: str) -> bool:
        if self.filters.unread_only and author.representative.artwork.viewed is True:
            return False
        if needle and type(author.name) is str:
            author_match = needle in author.name.casefold()
            for work in author.works:
                if not self.filters.include_r18 and work.artwork.x_restrict != 0:
                    continue
                if self._new_unread_only and work.work_id not in self._new_unread_ids:
                    continue
                artwork = work.artwork
                ai_tags = tuple(name for name, _ in self._ai_tags.get(work.work_id, ())) if self.filters.include_ai_tags else ()
                tags = (*artwork.tags, *ai_tags) if ai_tags else artwork.tags
                values = (work.work_id, artwork.title, work.display_author_name, artwork.description)
                # Legacy or hand-built DTOs may contain malformed text. Preserve
                # the original filter-first short circuit for those inputs.
                if (type(tags) in (tuple, list) and
                        all(type(value) is str for value in values) and
                        all(type(tag) is str for tag in tags)):
                    if not author_match and not any(needle in value.casefold() for value in (*values, *tags)):
                        continue
                    if self._matches_artwork(artwork, author_id=work.author_id, apply_unread=False, ai_tags=ai_tags):
                        return True
                elif self._matches_artwork(artwork, author_id=work.author_id, apply_unread=False, ai_tags=ai_tags) and (
                        author_match or any(needle in value.casefold() for value in (*values, *tags))):
                    return True
            return False
        return any(
            (not self._new_unread_only or work.work_id in self._new_unread_ids) and
            (self.filters.include_r18 or work.artwork.x_restrict == 0) and
            self._matches_artwork(work.artwork, author_id=work.author_id, apply_unread=False,
                ai_tags=tuple(name for name, _ in self._ai_tags.get(work.work_id, ()))) and (
                not needle or needle in author.name.casefold() or
                any(needle in value.casefold() for value in (
                    work.work_id, work.artwork.title, work.display_author_name,
                    work.artwork.description, *work.artwork.tags,
                    *(tuple(name for name, _ in self._ai_tags.get(work.work_id, ())) if self.filters.include_ai_tags else ()),
                ))
            )
            for work in author.works
        )

    def set_ai_tags(self, tags):
        current = {str(wid): tuple(values) for wid, values in tags.items()}
        if self.closed or current == self._ai_tags:
            return False
        self._ai_tags = current
        if self.filters.include_ai_tags:
            self._refresh_matches()
            self._invalidate()
        return True

    def set_new_unread(self, work_ids, *, enabled):
        if type(enabled) is not bool:
            raise ValueError('invalid new-unread filter')
        current = frozenset(str(wid) for wid in work_ids)
        if self.closed or (current == self._new_unread_ids and enabled == self._new_unread_only):
            return False
        self._new_unread_ids, self._new_unread_only = current, enabled
        self._author_limit = self.page_size
        self._leave_detail()
        self._refresh_matches()
        self._invalidate()
        return True

    def _refresh_matches(self) -> None:
        needle = self.query.strip().casefold()
        matching = (author for author in self._all_authors
                    if self._matches(author, needle))
        if not self.filters.include_r18:
            matching = (replace(author, representative=max(
                (work for work in author.works if work.artwork.x_restrict == 0),
                key=lambda work: work.last_backup or '')) for author in matching)
        # Preserve original Flet capacity tuple ordering, including unknowns.
        key = {"view_count": lambda author: author.view_count,
               "last_backup": lambda author: author.last_backup or "",
               "capacity": lambda author: (author.capacity_bytes is not None,
                   author.capacity_bytes if author.capacity_bytes is not None else -1)}[self.sort_key]
        self._matched_authors = tuple(sorted(matching, key=key, reverse=self.descending))

    def _leave_detail(self) -> None:
        self.selected_author_id = None
        self._pages = ()
        self._page_limit = self.page_size

    def set_query(self, query: str) -> bool:
        if not isinstance(query, str):
            raise TypeError("query must be str")
        if self.closed or self.query == query:
            return False
        self.query = query
        self._author_limit = self.page_size
        self._leave_detail()
        self._refresh_matches()
        self._invalidate()
        return True

    def set_filters(self, filters: LibraryFilters) -> bool:
        if not isinstance(filters, LibraryFilters):
            raise TypeError("filters must be LibraryFilters")
        if self.closed or self.filters == filters:
            return False
        self.filters = filters
        self._author_limit = self.page_size
        self._leave_detail()
        self._refresh_matches()
        self._invalidate()
        return True

    def select_sort(self, key: str) -> bool:
        if not isinstance(key, str) or key not in _SORT_KEYS:
            raise ValueError("unsupported library sort key")
        if self.closed:
            return False
        if self.sort_key == key:
            self.sort_directions[key] = not self.sort_directions[key]
        else:
            self.sort_key = key
        self._author_limit = self.page_size
        self._leave_detail()
        self._refresh_matches()
        self._invalidate()
        return True

    def open_author(self, author_id: str, *, restore=False) -> bool:
        # A retained detail can move behind the first page after sorting.
        eligible = self._matched_authors if restore else self.visible_authors
        if (self.closed or self.selected_author_id is not None or not any(
                author.author_id == author_id for author in eligible)):
            return False
        author = next(author for author in eligible if author.author_id == author_id)
        # 代表と作者数は検索前の全作品。詳細も検索条件を引き継がない。
        ordered = sorted(author.works, key=lambda work: work.last_backup or "", reverse=True)
        if not self.filters.include_r18:
            ordered = [work for work in ordered if work.artwork.x_restrict == 0]
        if self._new_unread_only:
            ordered = [work for work in ordered if work.work_id in self._new_unread_ids]
        self.selected_author_id = author_id
        self._pages = tuple(PageRef(work, page_no)
                            for work in ordered for page_no in range(work.page_count))
        self._page_limit = self.page_size
        self._invalidate()
        return True

    def load_more_pages(self) -> bool:
        if self.closed or self.selected_author is None or not self.has_more_pages:
            return False
        # 既存カードとその世代を維持する。追加分だけが描画対象になる。
        self._page_limit = min(self._page_limit + self.page_size, self.total_page_count)
        return True

    def close_author(self) -> bool:
        if self.closed or self.selected_author_id is None:
            return False
        self._leave_detail()
        self._invalidate()
        return True

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._leave_detail()
            self._invalidate()
