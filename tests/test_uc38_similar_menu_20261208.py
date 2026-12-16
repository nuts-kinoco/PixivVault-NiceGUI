from nicegui import Client, ui

from pixivvault_nicegui.bookmark_state import BookmarkState
from pixivvault_nicegui.models import Artwork
from pixivvault_nicegui.ui.bookmark_view import BookmarkView


def test_similar_menu_explains_unavailable_and_enables_when_configured():
    client = Client(ui.page('/_uc38_menu'))
    try:
        with client:
            state = BookmarkState(cached_remote=(Artwork('123', 'Example', 'Author'),))
            view = BookmarkView(state)
            view.render()
            menu = view.cards['123']['menu']
            entry = next(item for item in menu if item['key'] == 'similar')
            assert not entry['enabled'] and entry['disabled_reason']
            view.on_similar = lambda work_id: None
            view.refresh()
            entry = next(item for item in view.cards['123']['menu'] if item['key'] == 'similar')
            assert entry['enabled']
    finally:
        client.delete()
