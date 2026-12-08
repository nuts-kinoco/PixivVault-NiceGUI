from nicegui import Client, ui

from pixivvault_nicegui.ui.ranking_view import RankingView
from test_ranking_ui import setup


def test_ranking_conditions_are_visible_initially():
    services, _, _ = setup()
    client = Client(ui.page('/_request93_ranking_conditions'))
    try:
        with client:
            view = RankingView(services)
            try:
                details = view.mode.parent_slot.parent.parent_slot.parent
                assert details.props.get('open') is True
            finally:
                view.close()
    finally:
        client.delete()
        services.close()
