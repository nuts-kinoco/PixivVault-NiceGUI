"""Read-only estimates from already published local records."""

from dataclasses import dataclass
from threading import Lock


@dataclass(frozen=True)
class EstimateSelection:
    authors: tuple = ()
    works: tuple = ()
    visibility: tuple = ()
    target_type: str = 'both'

    def __bool__(self):
        return bool(self.authors or self.works or self.visibility)


@dataclass(frozen=True, eq=False)
class EstimateSources:
    catalog: object = None
    library: object = None
    bookmarks: tuple = ()
    revision: int = 0
    complete_artworks: bool = False
    minimum_gap: float | None = None

    @property
    def generation(self):
        return (id(self.catalog), id(self.library), id(self.bookmarks), self.revision,
                self.complete_artworks, self.minimum_gap)


@dataclass(frozen=True)
class DownloadEstimate:
    authors: int
    known: int
    verified: int
    unknown: int
    new: int
    complete_selection: bool
    new_pages: int
    estimated_bytes: int | None
    pages_incomplete: bool


def _record_kind(record):
    if record.kind == 'illustration' and record.illustration_type not in (0, 1):
        return 'unverified-illustration'
    return record.kind


class DownloadEstimator:
    """Share the local index and last aggregation across views of one service."""

    def __init__(self):
        self._lock = Lock()
        self._sources = None
        self._result = None

    def calculate(self, selection, sources):
        with self._lock:
            if self._sources is None or sources.generation != self._sources.generation:
                self._index(sources)
                self._sources = sources
                self._result = None
            if self._result is not None and self._result[0] == selection:
                return self._result[1]
            result = self._calculate(selection, sources)
            self._result = selection, result
            return result

    def _index(self, sources):
        self._saved, self._uncertain, self._authors, self._visibility = set(), set(), {}, {}
        self._pages = {}
        sample_bytes = sample_count = 0

        def remember(wid, author, kind):
            self._authors.setdefault(author, {})[wid] = kind

        if sources.catalog is not None:
            for _, receipt, _ in sources.catalog.receipts:
                wid = receipt['work_id']
                remember(wid, receipt['author_id'], 'illustration')
                pages = sources.catalog.source_pages.get(wid, ())
                if receipt.get('illustration_type') in (0, 1):
                    for page in pages:
                        files = receipt.get('files', ())
                        if 0 <= page < len(files):
                            size = files[page].get('bytes')
                            if type(size) is int and size > 0:
                                sample_bytes += size
                                sample_count += 1
                (self._saved if len(pages) == receipt['page_count'] and pages else self._uncertain).add(wid)
            self._uncertain.update(item.work_id for item in sources.catalog.unreadable)
        if sources.library is not None:
            for work in sources.library.works:
                remember(work.work_id, work.author_id, 'novel' if work.work_type == 'novel' else 'illustration')
                if work.work_id not in self._saved:
                    self._uncertain.add(work.work_id)
        for record in sources.bookmarks:
            kind = _record_kind(record)
            if kind == 'illustration' and record.page_count_known and type(record.page_count) is int and record.page_count > 0:
                self._pages[record.work_id] = record.page_count
            remember(record.work_id, record.author_id, kind)
            self._visibility.setdefault(record.visibility, {})[record.work_id] = kind
        self._sample_bytes, self._sample_count = sample_bytes, sample_count

    def _calculate(self, selection, sources):
        pages = {}
        for record in selection.works:
            if _record_kind(record) == 'illustration' and record.page_count_known and type(record.page_count) is int and record.page_count > 0:
                pages[record.work_id] = record.page_count
            else:
                pages[record.work_id] = None
        authors = frozenset(selection.authors)
        works = {record.work_id: _record_kind(record) for record in selection.works}
        for author in authors:
            works.update((wid, kind) for wid, kind in self._authors.get(author, {}).items()
                         if selection.target_type == 'both'
                         or (kind == 'novel') == (selection.target_type == 'novel'))
        for visibility in selection.visibility:
            works.update(self._visibility.get(visibility, {}))
        verified = sum(kind == 'illustration' and wid in self._saved for wid, kind in works.items())
        new = 0
        if sources.complete_artworks:
            # Only this catalog has a complete in-memory absence proof. Keep
            # other formats and legacy entries uncertain without a full ledger.
            new = sum(kind == 'illustration' and wid not in self._saved and wid not in self._uncertain
                      for wid, kind in works.items())
        new_ids = {wid for wid, kind in works.items() if sources.complete_artworks
                   and kind == 'illustration' and wid not in self._saved and wid not in self._uncertain}
        counts = {wid: pages.get(wid, self._pages.get(wid)) for wid in new_ids}
        new_pages = sum(count or 0 for count in counts.values())
        incomplete = bool(authors or selection.visibility or len(works) - verified - new
                          or any(count is None for count in counts.values()))
        size = (round(new_pages * self._sample_bytes / self._sample_count)
                if self._sample_count and (new_pages or not incomplete) else None)
        return DownloadEstimate(len(authors), len(works), verified, len(works) - verified - new,
                                new, not authors and not selection.visibility, new_pages, size, incomplete)
