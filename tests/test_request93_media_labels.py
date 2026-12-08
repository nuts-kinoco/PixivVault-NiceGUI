from nicegui import ui
from nicegui.client import Client
from test_author_media_view import parent
from pixivvault_nicegui.ui.author_media_view import AuthorMediaView


def test_media_selects_reserve_space_for_labels():
    p, _ = parent()
    client = Client(ui.page('/_request93_media'))
    with client:
        view = AuthorMediaView(p)
        for control in (view.novel_format, view.ugoira_format, view.target_setting_choice):
            assert control._style.get('min-width') == '12rem'
