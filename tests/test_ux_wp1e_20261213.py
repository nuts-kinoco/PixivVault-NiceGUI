from nicegui import Client, ui

from pixivvault_nicegui.models import Artwork
from pixivvault_nicegui.ui.artwork_viewer import ArtworkViewer
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.library_view import LibraryView
from pixivvault_nicegui.ui.similar_view import SimilarView


def test_viewer_page_controls_follow_page_count():
    client = Client(ui.page('/_ux_wp1e_viewer'))
    try:
        with client:
            viewer = ArtworkViewer(lambda: None, lambda: None, lambda: None, lambda: None, lambda: None)
            assert viewer.root._style.get('position') == 'fixed'
            viewer.set_metadata(Artwork('1', '作品', '作者', page_count=1), 0)
            assert not viewer.previous_page.visible
            assert not viewer.next_page.visible
            viewer.set_metadata(Artwork('2', '作品', '作者', page_count=2), 0)
            assert viewer.previous_page.visible and viewer.next_page.visible
            assert not viewer.previous_page.enabled and viewer.next_page.enabled
    finally:
        client.delete()


def test_library_filter_shows_only_actionable_seats():
    services = ApplicationServices(count=2)
    client = Client(ui.page('/_ux_wp1e_library'))
    try:
        with client:
            view = LibraryView(services, navigation_view='downloaded')
            testids = {element._props.get('data-testid') for element in client.elements.values()}
            assert 'library-filter-seat-date' in testids
            assert 'library-filter-seat-exclude' in testids
            assert 'library-filter-seat-sort' not in testids
            assert 'library-filter-seat-per_author' not in testids
            assert 'library-scope-pending' not in testids
            view.active = True
            view.search('見つからない検索語')
            assert view.empty_clear.visible
            view.clear_empty_conditions()
            assert not view.state.query
            assert not view.empty_clear.visible
    finally:
        client.delete()
        services.close()


def test_similar_dialog_places_close_in_header_and_groups_analysis():
    client = Client(ui.page('/_ux_wp1e_similar'))
    try:
        with client:
            view = SimilarView(object(), lambda *_: None)
            elements = list(client.elements.values())
            close = next(e for e in elements if e._props.get('data-testid') == 'similar-close')
            assert close.parent_slot.parent is view.title.parent_slot.parent
            assert any(e._props.get('data-testid') == 'similar-analysis-management' for e in elements)
            assert all(not button.enabled for button in (view.start_button, view.pause_button,
                       view.resume_button, view.reset_button, view.rescan_button))
    finally:
        client.delete()
