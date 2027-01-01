from nicegui import Client, ui
from nicegui.element import Element

from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.personal_ranking_view import PersonalRankingView


def test_unchanged_personal_error_does_not_update_notice(monkeypatch):
    services = ApplicationServices(1)
    client = Client(ui.page('/_d4_personal_poll'))
    try:
        with client:
            view = PersonalRankingView(services)
            try:
                view._search_failure_notice = 'test'
                view.availability(update_notice=False, observe_stop=False)
                updates = []
                original = Element.update

                def record(element):
                    updates.append(element)
                    return original(element)

                monkeypatch.setattr(Element, 'update', record)
                view.availability(update_notice=False, observe_stop=False)
                assert updates == []
                view._search_failure_notice = None
                view.availability(update_notice=False, observe_stop=False)
                assert view.notice.props.get('data-error') is None
            finally:
                view.close()
    finally:
        client.delete()
