"""In-memory tag and history index for a pinned saved-library snapshot."""

from .library_filters import normalize_tag
from .saved_media_guard import verification_state
from .similar_saved import SimilaritySourceError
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

    def __init__(self, artworks):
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

    def __init__(self, source, writer, library_snapshot):
        self.source = source
        self.writer = writer
        self.library_snapshot = library_snapshot
        self._index_cache = None

    @staticmethod
    def _proof(snapshot, state):
        pages = verified_pages(snapshot, state)
        work_ids = {wid for wid, _ in pages}
        receipts = frozenset((receipt['work_id'], relative, digest)
                             for relative, receipt, digest in snapshot.receipts
                             if receipt['work_id'] in work_ids)
        return snapshot.revision, frozenset(pages), receipts

    def available_tags(self):
        if self.writer is None:
            raise SimilaritySourceError()
        state = verification_state(self.writer)
        if state is None:
            raise SimilaritySourceError()
        library = self.library_snapshot()
        proof = self._proof(self.writer.catalog_snapshot_tolerant(verify_pages=False, verified_only=True), state)
        verified_ids = {wid for wid, _ in proof[1]}
        labels = {}
        for work in library.works:
            if work.artwork.work_id in verified_ids:
                for tag in work.artwork.tags:
                    normalized = normalize_tag(tag)
                    if normalized:
                        labels.setdefault(normalized, str(tag).strip())
        if (self.library_snapshot() is not library or verification_state(self.writer) is not state
                or self._proof(self.writer.catalog_snapshot_tolerant(verify_pages=False, verified_only=True), state) != proof):
            raise SimilaritySourceError()
        return [labels[key] for key in sorted(labels)]

    def page_available(self, work_id, page):
        if self.writer is None or verification_state(self.writer) is None:
            return False
        state = verification_state(self.writer)
        snapshot = self.writer.catalog_snapshot_tolerant(verify_pages=False, verified_only=True)
        return (verification_state(self.writer) is state
                and (work_id, page) in verified_pages(snapshot, state))

    def search(self, work_id, page, filters, *, author_ids=None):
        if self.writer is None:
            raise SimilaritySourceError()
        state = verification_state(self.writer)
        if state is None:
            raise SimilaritySourceError()
        library = self.library_snapshot()
        catalog = self.writer.catalog_snapshot_tolerant(verify_pages=False, verified_only=True)
        proof = self._proof(catalog, state)
        allowed = proof[1]
        verified_ids = {wid for wid, _ in allowed}
        filtered = bool(filters.include or filters.exclude or filters.unread_only)
        candidates = None
        if filtered:
            cached = self._index_cache
            if cached is None or cached[0] is not library or cached[1] != proof:
                index = SimilarityFilterIndex(work.artwork for work in library.works
                                              if work.artwork.work_id in verified_ids)
                self._index_cache = (library, proof, index)
            else:
                index = cached[2]
            candidates = index.candidates(filters)
        options = dict(candidate_work_ids=candidates, allowed_page_keys=allowed, verified_only=True)
        if author_ids is None:
            result = self.source.search(work_id, page, **options)
        else:
            result = self.source.search_author(author_ids, work_id, **options)
        if (self.library_snapshot() is not library or verification_state(self.writer) is not state
                or self._proof(self.writer.catalog_snapshot_tolerant(verify_pages=False, verified_only=True), state) != proof):
            raise SimilaritySourceError()
        if author_ids is not None:
            chosen, payload = result
            return chosen, dict(payload, query_verified=(chosen, 1) in allowed)
        return dict(result, query_verified=(str(work_id), page) in allowed)
