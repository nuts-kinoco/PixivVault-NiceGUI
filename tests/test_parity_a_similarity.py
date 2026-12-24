import asyncio
from types import SimpleNamespace

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.library_view import LibraryView


@pytest.mark.asyncio
@pytest.mark.parametrize('entry', ['page', 'author', 'bookmarks', 'combined_bookmarks'])
async def test_similarity_result_keeps_list_and_opens_saved_work(monkeypatch, entry):
    import pixivvault_nicegui.discovery_similarity as discovery

    class Search:
        def __init__(self, source, writer, snapshot, **kwargs):
            self.snapshot = snapshot
        def available_tags(self):
            return ['blue'] if self.snapshot().works else []
        def search(self, *_args, **_kwargs):
            result = {'status': 'ok', 'pool_size': 2, 'results': [(('demo-0059', 1), .9)]}
            return ('demo-0060', result) if _kwargs.get('author_ids') else result
        def page_available(self, *_args):
            return True

    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    monkeypatch.setattr(discovery, 'VerifiedSimilaritySearch', Search)
    services = ApplicationServices(120)
    services.similarity_source = SimpleNamespace(close=lambda: None)
    if 'bookmarks' in entry:
        monkeypatch.setattr(services, 'bookmark_remote_snapshot', lambda: (services.library_snapshot().works[0].artwork,))
    client = Client(ui.page('/_parity_similarity_' + entry))
    try:
        with client:
            navigation = 'bookmarks' if entry == 'bookmarks' else (None if entry == 'combined_bookmarks' else 'downloaded')
            view = LibraryView(services, navigation_view=navigation, opening_bookmarks=entry == 'bookmarks')
            if entry == 'combined_bookmarks':
                view.show_subview('bookmarks')
            if 'bookmarks' in entry:
                work_id = next(iter(view.bookmarks.cards))
                await view.search_bookmark_similar(work_id)
            elif entry == 'author':
                await view.search_similar_author('demo-author-01', view._author_session)
            else:
                view.open_author('demo-author-01')
                await view.search_similar('demo-0060', 0, view.state.generation, view._page_session)
            similar = view.similarity
            card = similar.results.props['cards'][0]
            assert card['src'] and not card['disabled']
            assert card['title'] == services.library_snapshot().work_for_id('demo-0059').artwork.title
            assert similar.filter_include.options == ['blue']
            similar.filter_unread.set_value(True)
            await similar._filter_changed(None)
            await similar.select('demo-0059', 1, generation=similar.generation)
            assert view._viewer_state.viewer_open
            view.close_viewer()
            assert similar.dialog.value
            assert similar._valid()
            assert similar.filter_unread.value
            assert similar.results.props['cards'][0]['artwork_id'] == 'demo-0059'
            old_generation = similar.generation
            view.set_active(False)
            assert not similar._valid()
            assert not similar.dialog.value
            await similar.select('demo-0059', 1, generation=old_generation)
            assert not view._viewer_state.viewer_open
    finally:
        client.delete()
        services.close()
