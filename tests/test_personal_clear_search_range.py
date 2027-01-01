"""UC-0538 / UC-0541: clearing filters removes the server-side search dates."""
from types import SimpleNamespace

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.personal_ranking import normalize_personal_filters
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.personal_ranking_view import PersonalRankingView


@pytest.mark.parametrize('testid', ['personal-clear-filters', 'personal-chips-clear'])
@pytest.mark.parametrize(
    ('start', 'end'),
    [('2026-01-02', '2026-11-03'), ('2026-01-02', ''), ('', '2026-11-03')],
    ids=['both-dates', 'start-only', 'end-only'],
)
def test_personal_clear_removes_search_range(monkeypatch, testid, start, end):
    services = ApplicationServices(0)
    client = Client(ui.page('/_test_clear_personal_search_range'))
    try:
        assert services.artworks == ()
        with client:
            view = PersonalRankingView(services)
            view.active = True
            view._toggle_filters()
            assert view.source is None  # No account, remote request, or work data.
            view.start_date.set_value(start)
            view.end_date.set_value(end)
            view.include.set_value('filter')
            assert view._server_dates() == (start, end)
            assert view._server_key()[-1] == (start, end)

            research = []
            monkeypatch.setattr(view, '_research', lambda: research.append(view._server_dates()))
            button = next(e for e in view.root.descendants() if e.props.get('data-testid') == testid)
            click = next(e.handler for e in button._event_listeners.values() if e.type == 'click')
            click(SimpleNamespace(args=None))

            assert (view.start_date.value, view.end_date.value) == ('', '')
            assert view._server_dates() == ('', '')
            assert len(view._server_key()) == 5  # No date tuple in the next server key.
            assert view.current_filters() == normalize_personal_filters({})
            assert research == [('', '')]  # Existing refresh path sees the cleared range.
            view.close()
    finally:
        client.delete()
        services.close()
