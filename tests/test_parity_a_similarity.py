import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.library_view import LibraryView


def similarity_view(services, entry, monkeypatch):
    import pixivvault_nicegui.discovery_similarity as discovery

    class Search:
        def __init__(self, source, writer, snapshot, **kwargs):
            self.snapshot = snapshot
        def available_tags(self):
            return ['blue'] if self.snapshot().works else []
        def search(self, work, page, filters, **_kwargs):
            results = [(('demo-0059', 1), .9), (('demo-0058', 1), .8), (('demo-0057', 1), .7)]
            result = {'status': 'ok', 'pool_size': 3, 'results': results[:2] if filters.unread_only else results}
            return ('demo-0060', result) if _kwargs.get('author_ids') else result
        def page_available(self, *_args):
            return True

    monkeypatch.setattr(discovery, 'VerifiedSimilaritySearch', Search)
    services.similarity_source = SimpleNamespace(close=lambda: None)
    if 'bookmarks' in entry:
        monkeypatch.setattr(services, 'bookmark_remote_snapshot', lambda: (services.library_snapshot().works[0].artwork,))
    navigation = 'bookmarks' if entry == 'bookmarks' else (None if entry == 'combined_bookmarks' else 'downloaded')
    view = LibraryView(services, navigation_view=navigation, opening_bookmarks=entry == 'bookmarks')
    if entry == 'combined_bookmarks':
        view.show_subview('bookmarks')
    elif entry == 'page':
        view.open_author('demo-author-01')
    return view


async def _search(view, entry):
    if 'bookmarks' in entry:
        await view.search_bookmark_similar(next(iter(view.bookmarks.cards)))
    elif entry == 'author':
        await view.search_similar_author('demo-author-01', view._author_session)
    else:
        await view.search_similar('demo-0060', 0, view.state.generation, view._page_session)


@pytest.mark.asyncio
@pytest.mark.parametrize('entry', ['page', 'author', 'bookmarks', 'combined_bookmarks'])
async def test_similarity_result_keeps_list_and_opens_saved_work(monkeypatch, entry):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = ApplicationServices(120)
    client = Client(ui.page('/_parity_similarity_' + entry))
    try:
        with client:
            view = similarity_view(services, entry, monkeypatch)
            await _search(view, entry)
            similar = view.similarity
            card = similar.results.props['cards'][0]
            assert card['src'] and not card['disabled']
            assert card['title'] == services.library_snapshot().work_for_id('demo-0059').artwork.title
            assert similar.filter_include.options == ['blue']
            similar.filter_unread.set_value(True)
            await similar._filter_changed(None)
            generation = similar.generation
            await similar.select('demo-0059', 1, generation=generation)
            assert view._viewer_state.viewer_open
            assert not similar.dialog.visible
            await similar.select('demo-0058', 1, generation=generation)
            assert view._viewer_state.selected_id == 'demo-0059'
            view.close_viewer()
            assert similar.dialog.value and similar.dialog.visible
            assert similar.generation == generation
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


@pytest.mark.asyncio
@pytest.mark.parametrize('entry', ['page', 'author', 'bookmarks', 'combined_bookmarks'])
async def test_similarity_return_rejects_retired_source(monkeypatch, entry):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = ApplicationServices(120)
    client = Client(ui.page('/_similarity_retired_' + entry))
    try:
        with client:
            view = similarity_view(services, entry, monkeypatch)
            await _search(view, entry)
            similar = view.similarity
            generation = similar.generation
            await similar.select('demo-0059', 1, generation=generation)
            assert view._viewer_state.viewer_open
            if entry == 'author':
                # A count update from viewing the first result keeps the author card.
                work = services.library.work_for_id('demo-0059')
                services.library = services.library.with_history_updates({
                    work.work_id: replace(work, view_count=work.view_count + 1)})
                view.refresh_view_history()
                view.close_viewer()
                await asyncio.wait_for(view._history_refresh_task, timeout=5)
                assert view.state.snapshot is services.library
                await similar.select('demo-0058', 1, generation=generation)
                assert view._viewer_state.viewer_open and view._viewer_state.selected_id == 'demo-0058'
                view.state.set_query('no such author')
                view.render_authors()
            elif entry == 'bookmarks':
                epoch = view.bookmark_state.begin_fetch()
                assert view.bookmark_state.cancel_fetch(epoch)
            elif entry == 'page':
                view.reload()
            else:
                view.show_subview('downloaded')
            if view._viewer_state.viewer_open:
                view.close_viewer()
            assert not similar.dialog.value
            assert not similar._valid(generation)
    finally:
        client.delete()
        services.close()
