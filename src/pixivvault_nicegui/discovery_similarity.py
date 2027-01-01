"""In-memory tag and history index for a pinned saved-library snapshot."""

from contextlib import contextmanager

from .library_filters import normalize_tag
from .saved_media_guard import verification_state
from .similar_saved import SimilaritySourceError, SearchCancelled


class SimilaritySourceChanged(SimilaritySourceError):
    """Retry the whole attempt when a catalog or index read moves."""


def retry_changed(call, *, verified=True):
    """Retry a changed catalog or index, never a cancellation or a store failure."""
    for _ in range(3):
        try:
            return call()
        except SimilaritySourceChanged:
            continue
    if verified:
        raise SimilaritySourceError()
    raise SimilaritySourceChanged()


def verified_pages(snapshot, verification):
    """Select only pages whose current receipt has a shared verification proof."""
    if verification is None:
        return set()
    return _pages(_generations(snapshot, verification))


def _pages(generations):
    return frozenset((wid, page + 1) for wid, (_, _, pages) in generations.items() for page in pages)


def _generations(snapshot, state, used=None):
    generations = {}
    for relative, receipt, digest in snapshot.receipts:
        wid = receipt['work_id']
        if used is not None and wid not in used:
            continue
        if state is None or state.is_verified_generation('image', wid, (relative, digest)):
            generations[wid] = (relative, digest, tuple(snapshot.source_pages[wid]))
    return generations


@contextmanager
def verified_catalog(writer, excluded, *, allowed_page_keys=None):
    """Retry changed dependencies without admitting a damaged work on retry."""
    state = verification_state(writer)
    if writer is None or (allowed_page_keys is None and state is None):
        raise SimilaritySourceError()
    ranking = getattr(writer, '_ranking_snapshot', None) if state is not None else None

    def read(*, provisional=False):
        snapshot = (ranking(provisional=provisional) if ranking is not None
                    else writer.catalog_snapshot_tolerant(verify_pages=False, verified_only=True))
        excluded.update(item.work_id for item in getattr(snapshot, 'unreadable', ()))
        return snapshot

    snapshot = read(provisional=not excluded)
    before = _generations(snapshot, state)
    allowed = _pages(before) if state is not None else allowed_page_keys
    if state is not None and allowed_page_keys is not None:
        allowed = allowed & allowed_page_keys
    if excluded:
        allowed = frozenset(key for key in allowed if key[0] not in excluded)
    used = set()
    try:
        yield snapshot, allowed, used
    except SimilaritySourceChanged:
        moved = True
    else:
        moved = False

    later = read()
    if verification_state(writer) is not state or used & excluded:
        raise SimilaritySourceChanged()
    # A provisional catalog may also have counted works outside the tag filter.
    dependencies = before.keys() if ranking is not None else used
    after = _generations(later, state, dependencies)
    if moved or any(before[wid] != after.get(wid) for wid in dependencies if wid in before):
        raise SimilaritySourceChanged()


def ranking_works(allowed, candidates, work_id, author_ids):
    ids = {wid for wid, _ in allowed}
    if candidates is None:
        return ids
    return ids & (set(candidates) | {str(work_id), *(str(wid) for wid in author_ids or ())})


class SimilarityFilterIndex:
    """Build once per snapshot; the caller supplies only verified works."""

    def __init__(self, artworks, *, ai_tags=None):
        self._all = set()
        self._tags = {}
        self._viewed = set()
        for artwork in artworks:
            work_id = artwork.work_id
            if work_id in self._all:
                raise ValueError('duplicate work in similarity filter snapshot')
            self._all.add(work_id)
            if artwork.viewed is True:
                self._viewed.add(work_id)
            for tag in artwork.tags:
                normalized = normalize_tag(tag)
                if normalized:
                    self._tags.setdefault(normalized, set()).add(work_id)
            if ai_tags is not None:
                for tag, _confidence in ai_tags.get(work_id, ()):
                    normalized = normalize_tag(tag)
                    if normalized:
                        self._tags.setdefault(normalized, set()).add(work_id)

    def candidates(self, filters):
        """Use the existing AND, exclusion and unknown-history semantics."""
        if filters.mode != 'and':
            raise ValueError('similarity filters require AND semantics')
        result = self._all.copy()
        for tag in filters.include:
            result.intersection_update(self._tags.get(tag, ()))
        for tag in filters.exclude:
            result.difference_update(self._tags.get(tag, ()))
        if filters.unread_only:
            result.difference_update(self._viewed)
        return result


class VerifiedSimilaritySearch:
    """Bind one local search to both its library and verified media generation."""

    def __init__(self, source, writer, library_snapshot, *, derived_tags=lambda: {}):
        self.source = source
        self.writer = writer
        self.library_snapshot = library_snapshot
        self.derived_tags = derived_tags
        self._index_cache = None

    @staticmethod
    def _library_view(library, work_ids):
        return {work.artwork.work_id: (tuple(work.artwork.tags), work.artwork.viewed)
                for work in library.works if work.artwork.work_id in work_ids}

    def _derived_snapshot(self):
        return {wid: tuple(tags) for wid, tags in self.derived_tags().items()}

    def _check_metadata(self, library, derived, used):
        current = self.library_snapshot()
        if (current is not library
                and self._library_view(current, used) != self._library_view(library, used)):
            raise SimilaritySourceChanged()
        if derived is not None:
            later = self._derived_snapshot()
            if any(later.get(wid) != derived.get(wid) for wid in used):
                raise SimilaritySourceChanged()

    def available_tags(self, *, include_ai=False):
        excluded = set()

        def attempt():
            library = self.library_snapshot()
            with verified_catalog(self.writer, excluded) as (_, allowed, used):
                derived = self._derived_snapshot() if include_ai else None
                tags = self._tag_options(library, allowed, derived, used)
            self._check_metadata(library, derived, used)
            return tags

        return retry_changed(attempt)

    @staticmethod
    def _tag_options(library, allowed, derived, used):
        verified_ids = {wid for wid, _ in allowed}
        labels = {}
        for work in library.works:
            wid = work.artwork.work_id
            if wid in verified_ids:
                for tag in work.artwork.tags:
                    normalized = normalize_tag(tag)
                    if normalized and normalized not in labels:
                        labels[normalized] = str(tag).strip()
                        used.add(wid)
        if derived is not None:
            for wid, predictions in derived.items():
                if wid in verified_ids:
                    for tag, _confidence in predictions:
                        normalized = normalize_tag(tag)
                        if normalized and normalized not in labels:
                            labels[normalized] = (str(tag).strip(), True)
                            used.add(wid)
            return {(value[0] if isinstance(value, tuple) else value):
                    f'{value[0]}（AI予測）' if isinstance(value, tuple) else value
                    for key in sorted(labels) for value in (labels[key],)}
        return [labels[key] for key in sorted(labels)]

    def page_available(self, work_id, page):
        if self.writer is None or verification_state(self.writer) is None:
            return False
        state = verification_state(self.writer)
        ranking = getattr(self.writer, '_ranking_snapshot', None)
        snapshot = (ranking() if ranking is not None
                    else self.writer.catalog_snapshot_tolerant(verify_pages=False, verified_only=True))
        return (verification_state(self.writer) is state
                and (work_id, page) in verified_pages(snapshot, state))

    def search(self, work_id, page, filters, *, author_ids=None, include_ai=False, cancelled=None,
               with_tags=False):
        if author_ids is not None:
            author_ids = tuple(author_ids)
        excluded = set()
        run_ordered = getattr(self.source, 'run_verified_search', None)

        def attempt(page_search, author_search, is_cancelled):
            if is_cancelled is not None and is_cancelled():
                raise SearchCancelled()
            library = self.library_snapshot()
            with verified_catalog(self.writer, excluded) as (snapshot, allowed, used):
                derived = self._derived_snapshot() if include_ai else None
                # Tag contributors and ranking inputs must survive the same
                # post-search verification, including any retry.
                extra = {}
                if with_tags:
                    extra['tag_options'] = self._tag_options(library, allowed, derived, used)
                candidates = None
                if filters.include or filters.exclude or filters.unread_only:
                    cached = self._index_cache
                    if (cached is None or cached[0] is not library
                            or cached[1] != allowed or cached[2] != derived):
                        verified_ids = {wid for wid, _ in allowed}
                        index = SimilarityFilterIndex((work.artwork for work in library.works
                                                       if work.artwork.work_id in verified_ids), ai_tags=derived)
                        self._index_cache = (library, allowed, derived, index)
                    else:
                        index = cached[3]
                    candidates = index.candidates(filters)
                if is_cancelled is not None and is_cancelled():
                    raise SearchCancelled()
                used.update(ranking_works(allowed, candidates, work_id, author_ids))
                options = dict(candidate_work_ids=candidates, allowed_page_keys=allowed, verified_only=True)
                if run_ordered is not None:
                    options['catalog'] = snapshot
                if is_cancelled is not None:
                    options['cancelled'] = is_cancelled
                if author_ids is None:
                    result = page_search(work_id, page, **options)
                else:
                    result = author_search(author_ids, work_id, **options)
                if is_cancelled is not None and is_cancelled():
                    raise SearchCancelled()
            self._check_metadata(library, derived, used)
            if is_cancelled is not None and is_cancelled():
                raise SearchCancelled()
            if author_ids is not None:
                chosen, payload = result
                return chosen, dict(payload, query_verified=(chosen, 1) in allowed, **extra)
            return dict(result, query_verified=(str(work_id), page) in allowed, **extra)

        if run_ordered is not None:
            return run_ordered(attempt, cancelled=cancelled)
        return retry_changed(lambda: attempt(getattr(self.source, 'search', None),
                                             getattr(self.source, 'search_author', None), cancelled))
