from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nicegui import Client, ui

from required_network_guard import no_network  # noqa: F401
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.artwork_viewer import ArtworkViewer
from pixivvault_nicegui.ui.gallery import GalleryView
from pixivvault_nicegui.ui.library_view import LibraryView
from test_library_view import library  # noqa: F401


@pytest.mark.parametrize('author_id', ['91', None, ''])
def test_viewer_author_menu_destinations_and_disabled_state(author_id):
    services = ApplicationServices(1)
    client = Client(ui.page('/_viewer_author_context'))
    try:
        with client:
            viewer = ArtworkViewer(lambda: None, lambda: None, lambda: None, lambda: None, lambda: None)
            viewer.set_context_target(replace(services.artworks[0], author_id=author_id),
                                      hide_ok=True, folder_ok=False)
        inside = viewer.context_items['author']
        external = viewer.context_items['pixiv_author']
        assert inside.props.get('href') is None
        assert inside.enabled is bool(author_id)
        assert external.enabled is bool(author_id)
        assert external.props.get('href', '') == ('https://www.pixiv.net/users/91' if author_id else '')
        assert viewer.context_items['pixiv'].props.get('target') == '_blank'
        assert viewer.context_items['hide'].enabled and not viewer.context_items['folder'].enabled
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('reader', [None, object()])
async def test_saved_viewer_author_navigation_prefers_local(reader):
    art = SimpleNamespace(author_id='91')
    view = SimpleNamespace(subview='downloaded', _viewer_active=True,
                           _viewer_state=SimpleNamespace(selected_artwork=art, viewer_open=True),
                           state=SimpleNamespace(selected_author_id=None, visible_authors=()),
                           _viewer_reader=lambda: reader, services=SimpleNamespace(),
                           _open_author_art=AsyncMock())
    await LibraryView._open_author(view)
    view._open_author_art.assert_awaited_once_with(art, saved_first=True)


@pytest.mark.asyncio
async def test_saved_viewer_returns_to_current_author_shelf():
    closed = []
    view = SimpleNamespace(subview='downloaded', _viewer_active=True,
                           _viewer_state=SimpleNamespace(selected_artwork=SimpleNamespace(author_id='91'), viewer_open=True),
                           state=SimpleNamespace(selected_author_id='91'),
                           close_viewer=lambda **kw: closed.append(kw))
    await LibraryView._open_author(view)
    assert closed == [{'restore_focus': False}]


@pytest.mark.asyncio
async def test_author_card_context_opens_existing_shelf(library):
    view, _, _ = library
    author_id = next(iter(view.author_cards))
    await view._author_grid_event({'work_id': author_id, 'action': 'author',
                                   'epoch': view.author_grid.render_epoch})
    assert view.state.selected_author_id == author_id
    assert view.state._pages


@pytest.mark.asyncio
async def test_viewer_menu_invokes_existing_author_navigation(monkeypatch):
    services = ApplicationServices(1)
    services.live_client = object()
    art = replace(services.artworks[0], author_id='91')
    services.artworks = (art,)
    client = Client(ui.page('/_viewer_author_navigation'))
    try:
        with client:
            view = GalleryView(services)
            view.open(art.work_id)
            calls = []
            async def navigate(selected, **kwargs):
                calls.append(selected)
            monkeypatch.setattr(view, '_open_author_art', navigate)
            item = view.viewer.context_items['author']
            click = next(listener for listener in item._event_listeners.values()
                         if getattr(listener.handler, '__name__', '') == '_open_author')
            await click.handler(None)
            assert calls == [art]
            assert view._card_menu(art)[1][0].key == 'author'
            view.close()
    finally:
        client.delete()
        services.live_client = None
        services.close()
