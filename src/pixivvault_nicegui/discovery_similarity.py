"""In-memory tag and history index for a pinned saved-library snapshot."""

from .library_filters import normalize_tag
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
