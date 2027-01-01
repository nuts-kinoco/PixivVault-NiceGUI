"""Logical page groups, independent of visual binding and input direction."""


def spread_pages(count: int, anchor: int, *, cover: bool, singles=()) -> tuple[int, ...]:
    if not 0 <= anchor < count:
        return ()
    if (cover and anchor == 0) or anchor in singles:
        return (anchor,)
    start = anchor - (anchor - int(cover)) % 2
    pair = (start, start + 1)
    if pair[1] >= count or any(page in singles for page in pair):
        return (anchor,)
    return pair
