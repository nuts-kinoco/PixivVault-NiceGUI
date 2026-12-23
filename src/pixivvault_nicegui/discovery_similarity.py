"""In-memory tag and history index for a pinned saved-library snapshot."""

from .library_filters import normalize_tag
from .managed_similarity import SimilaritySourceChanged, _SOURCE_CHANGED_ATTEMPTS
from .saved_media_guard import CORRUPT, verification_state
from .similar_saved import SimilaritySourceError, SearchCancelled
def verified_pages(snapshot, verification):
    """Select only pages whose current receipt has a shared verification proof."""
    if verification is None:
        return set()
    pages = set()
    for relative, receipt, digest in snapshot.receipts:
        work_id = receipt['work_id']
        if verification.is_verified_generation('image', work_id, (relative, digest)):
            pages.update((work_id, page + 1) for page in snapshot.source_pages[work_id])
    return pages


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
    def _proof(snapshot, state):
        pages = verified_pages(snapshot, state)
        work_ids = {wid for wid, _ in pages}
        receipts = frozenset((receipt['work_id'], relative, digest)
                             for relative, receipt, digest in snapshot.receipts
                             if receipt['work_id'] in work_ids)
        return snapshot.revision, frozenset(pages), receipts

    @staticmethod
    def _proof_contained(before, after):
        """A download only adds works; a removed or changed work invalidates."""
        if before == after:
            return True
        _, pages, receipts = before
        if not receipts <= after[2]:
            return False
        work_ids = {wid for wid, _ in pages}
        return {key for key in after[1] if key[0] in work_ids} == pages

    @staticmethod
    def _library_view(library, work_ids):
        return {work.artwork.work_id: (tuple(work.artwork.tags), work.artwork.viewed)
                for work in library.works if work.artwork.work_id in work_ids}

    def _derived_snapshot(self):
        return {wid: tuple(tags) for wid, tags in self.derived_tags().items()}

    def _capture(self, include_ai):
        if self.writer is None:
            raise SimilaritySourceError()
        state = verification_state(self.writer)
        if state is None:
            raise SimilaritySourceError()
        library = self.library_snapshot()
        proof = self._proof(self.writer.catalog_snapshot_tolerant(verify_pages=False, verified_only=True), state)
        return state, library, proof, self._derived_snapshot() if include_ai else {}

    def _check_current(self, state, library, proof, derived, include_ai, relied):
        """The answer stands while what it was built from is still current.

        Works added meanwhile (a finished download) were not part of it and do
        not invalidate it; a removed or regenerated work, or changed tags or
        history of a work it used, makes the caller retry.
        """
        if verification_state(self.writer) is not state:
            raise SimilaritySourceChanged()
        work_ids = {wid for wid, _ in proof[1]}
        snapshot = self.writer.catalog_snapshot_tolerant(verify_pages=False, verified_only=True)
        # Checked after that read: it can be what discovers the damage.
        self._fail_on_damage(snapshot, state, relied)
        later = self._proof(snapshot, state)
        if not self._proof_contained(proof, later):
            raise SimilaritySourceChanged()
        current_library = self.library_snapshot()
        if current_library is not library:
            before = self._library_view(library, work_ids)
            if self._library_view(current_library, set(before)) != before:
                raise SimilaritySourceChanged()
        if include_ai:
            current_derived = self._derived_snapshot()
            if ({wid: tags for wid, tags in current_derived.items() if wid in work_ids}
                    != {wid: tags for wid, tags in derived.items() if wid in work_ids}):
                raise SimilaritySourceChanged()

    @staticmethod
    def _fail_on_damage(snapshot, state, relied):
        """A work the search relied on turning out damaged is an integrity
        failure, not a moving target: do not answer again without it. Damage to
        works the search never used does not matter."""
        unreadable = {item.work_id for item in getattr(snapshot, 'unreadable', ())}
        status = getattr(state, 'status', None)
        if relied & unreadable or (status is not None
                                   and any(status('image', wid) == CORRUPT for wid in relied)):
            raise SimilaritySourceError()

    @staticmethod
    def _retry(call):
        for attempt in range(_SOURCE_CHANGED_ATTEMPTS):
            try:
                return call()
            except SimilaritySourceChanged:
                if attempt == _SOURCE_CHANGED_ATTEMPTS - 1:
                    raise SimilaritySourceError() from None

    def available_tags(self, *, include_ai=False):
        return self._retry(lambda: self._available_tags_once(include_ai))

    def _available_tags_once(self, include_ai):
        state, library, proof, derived = self._capture(include_ai)
        verified_ids = {wid for wid, _ in proof[1]}
        labels = {}
        for work in library.works:
            if work.artwork.work_id in verified_ids:
                for tag in work.artwork.tags:
                    normalized = normalize_tag(tag)
                    if normalized:
                        labels.setdefault(normalized, str(tag).strip())
        if include_ai:
            for work_id, predictions in derived.items():
                if work_id in verified_ids:
                    for tag, _confidence in predictions:
                        normalized = normalize_tag(tag)
                        if normalized and normalized not in labels:
                            labels[normalized] = (str(tag).strip(), True)
        self._check_current(state, library, proof, derived, include_ai, verified_ids)
        if include_ai:
            return {(value[0] if isinstance(value, tuple) else value):
                    f'{value[0]}（AI予測）' if isinstance(value, tuple) else value
                    for key in sorted(labels) for value in (labels[key],)}
        return [labels[key] for key in sorted(labels)]

    def page_available(self, work_id, page):
        if self.writer is None or verification_state(self.writer) is None:
            return False
        state = verification_state(self.writer)
        snapshot = self.writer.catalog_snapshot_tolerant(verify_pages=False, verified_only=True)
        return (verification_state(self.writer) is state
                and (work_id, page) in verified_pages(snapshot, state))

    def search(self, work_id, page, filters, *, author_ids=None, include_ai=False, cancelled=None):
        if author_ids is not None:
            author_ids = tuple(author_ids)
        relied = set()          # works an attempt of this search could rank or start from

        def attempt(page_search, author_search, is_cancelled):
            if is_cancelled is not None and is_cancelled():
                raise SearchCancelled()
            if self.writer is None:
                raise SimilaritySourceError()
            state = verification_state(self.writer)
            if state is None:
                raise SimilaritySourceError()
            library = self.library_snapshot()
            snapshot = self.writer.catalog_snapshot_tolerant(verify_pages=False, verified_only=True)
            self._fail_on_damage(snapshot, state, relied)
            proof = self._proof(snapshot, state)
            derived = self._derived_snapshot() if include_ai else {}
            allowed = proof[1]
            candidates = None
            if filters.include or filters.exclude or filters.unread_only:
                verified_ids = {wid for wid, _ in allowed}
                derived_key = tuple(sorted(derived.items()))
                cached = self._index_cache
                if cached is None or cached[0] is not library or cached[1] != proof or cached[2] != derived_key:
                    index = SimilarityFilterIndex((work.artwork for work in library.works
                                                   if work.artwork.work_id in verified_ids), ai_tags=derived)
                    self._index_cache = (library, proof, derived_key, index)
                else:
                    index = cached[3]
                candidates = index.candidates(filters)
            if is_cancelled is not None and is_cancelled():
                raise SearchCancelled()
            origins = {str(work_id), *(str(wid) for wid in author_ids or ())}
            relied.update({wid for wid, _ in allowed}
                          & (origins | (set(candidates) if candidates is not None
                                        else {wid for wid, _ in allowed})))
            options = dict(candidate_work_ids=candidates, allowed_page_keys=allowed, verified_only=True)
            if is_cancelled is not None:
                options['cancelled'] = is_cancelled
            if author_ids is None:
                result = page_search(work_id, page, **options)
            else:
                result = author_search(author_ids, work_id, **options)
            if is_cancelled is not None and is_cancelled():
                raise SearchCancelled()
            self._check_current(state, library, proof, derived, include_ai, relied)
            if is_cancelled is not None and is_cancelled():
                raise SearchCancelled()
            if author_ids is not None:
                chosen, payload = result
                return chosen, dict(payload, query_verified=(chosen, 1) in allowed)
            return dict(result, query_verified=(str(work_id), page) in allowed)

        run_ordered = getattr(self.source, 'run_verified_search', None)
        if run_ordered is not None:
            try:
                return run_ordered(attempt, cancelled=cancelled)
            except SimilaritySourceChanged:
                raise SimilaritySourceError() from None
        return self._retry(lambda: attempt(getattr(self.source, 'search', None),
                                           getattr(self.source, 'search_author', None), cancelled))
