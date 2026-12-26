import pytest
from datetime import date, timedelta

from pixivvault_nicegui.library_filters import LibraryFilters
from pixivvault_nicegui.library_models import LibrarySnapshot, LibraryWork
from pixivvault_nicegui.library_state import LibraryState
from pixivvault_nicegui.models import Artwork


@pytest.mark.parametrize('created,day', [
    ('2026-01-01T15:30:00+00:00', '2026-01-02'),
    ('2026-01-02T00:30:00+14:00', '2026-01-01'),
    ('2026-01-02T00:30:00+09:00', '2026-01-02'),
    ('2026-01-02', '2026-01-02'),
])
def test_library_date_filter_uses_japan_calendar_day(created, day):
    art = Artwork('1', 'work', 'author', author_id='9', create_date=created, x_restrict=0)
    state = LibraryState(LibrarySnapshot((LibraryWork(art, '9'),)))
    state.set_filters(LibraryFilters(date_from=day, date_to=day))
    assert state.matched_author_count == 1
    next_day = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    state.set_filters(LibraryFilters(date_from=next_day))
    assert state.matched_author_count == 0
