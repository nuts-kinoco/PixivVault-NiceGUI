"""Author shelf progress and bounded, local-only look-ahead selection."""
from dataclasses import dataclass
import hashlib
import json
import re

_WORK_ID = re.compile(r'(?:novel:)?[0-9]{1,24}')
_AUTHOR_ID = re.compile(r'[0-9]{1,24}')


@dataclass(frozen=True, slots=True)
class ShelfReadingPosition:
    source_page: int
    identity: str

    def __post_init__(self):
        if (type(self.source_page) is not int or self.source_page < 0
                or type(self.identity) is not str or not 1 <= len(self.identity) <= 128):
            raise ValueError('invalid shelf position')


def shelf_position_key(author_id, work_id):
    if (type(author_id) is not str or not _AUTHOR_ID.fullmatch(author_id)
            or type(work_id) is not str or not _WORK_ID.fullmatch(work_id)):
        raise ValueError('invalid author/work identity')
    return author_id + '/' + work_id


def shelf_identity(source, token):
    """Hash the pinned source receipt, never store the filesystem path itself."""
    if token is None:
        return None
    data = json.dumps([source, token], separators=(',', ':'), ensure_ascii=True).encode('ascii')
    return hashlib.sha256(data).hexdigest()


def resolve_shelf_page(position, source_pages, token_at):
    if position is None:
        return None
    try:
        index = tuple(source_pages).index(position.source_page)
    except ValueError:
        return None
    return index if token_at(index) == position.identity else None


def shelf_neighbors(work_id, current, page_counts, order):
    count = page_counts.get(work_id, 0)
    if not 0 <= current < count or work_id not in order:
        return ()
    i = order.index(work_id)
    ahead = order[i + 1] if i + 1 < len(order) else None
    result = []
    if current + 1 < count:
        result.append((work_id, current + 1))
    elif page_counts.get(ahead, 0):
        result.append((ahead, 0))
    if current > 0:
        result.append((work_id, current - 1))
    if current + 1 < count and page_counts.get(ahead, 0):
        result.append((ahead, 0))
    return tuple(result)
