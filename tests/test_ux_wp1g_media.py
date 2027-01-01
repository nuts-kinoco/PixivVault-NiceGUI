from types import SimpleNamespace

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.ui import media_views
from pixivvault_nicegui.ui.ugoira_view import UgoiraLibraryView
from pixivvault_nicegui.ui.novel_save_view import NovelLibraryView


class StubView:
    def __init__(self, *args, **kwargs):
        self.root = ui.column()

    def set_active(self, active):
        self.active = active

    def close(self):
        pass


def test_media_selection_is_independent_of_focus(monkeypatch):
    monkeypatch.setattr(media_views, 'NovelDownloadView', StubView)
    monkeypatch.setattr(media_views, 'UgoiraDownloadView', StubView)
    client = Client(ui.page('/_wp1g_media'))
    try:
        with client:
            view = media_views.MediaView(SimpleNamespace(managed_downloads=None, novel_jobs=object(), ugoira=object()))
            view.set_active(True)
            view.select('ugoira')
            view.set_active(False)
            view.set_active(True)
            assert view.tab_buttons['ugoira'].props['aria-pressed'] == 'true'
            assert 'pv-tab-active' in view.tab_buttons['ugoira'].classes
            assert view.tab_buttons['novel'].props['aria-pressed'] == 'false'
            assert 'pv-tab-active' not in view.tab_buttons['novel'].classes
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_player_toggle_uses_actual_browser_state():
    client = Client(ui.page('/_wp1g_player'))
    try:
        with client:
            view = UgoiraLibraryView(SimpleNamespace(ugoira=object()))
            view.active = True
            view.dialog.open()
            async def paused_result(*args, **kwargs):
                return True
            view.client.run_javascript = paused_result
            view._set_play_state(False)
            assert view.play_button.text == '一時停止'
            await view.toggle()
            assert view.play_button.text == '再生'
            assert view.play_button.props['aria-pressed'] == 'false'
    finally:
        client.delete()


def test_reader_pager_renders_and_resets_scroll(monkeypatch):
    monkeypatch.setattr('pixivvault_nicegui.ui.novel_save_view.NovelSavePresentation',
                        lambda services, **kwargs: SimpleNamespace(practical=False))
    client = Client(ui.page('/_wp1g_reader'))
    try:
        with client:
            view = NovelLibraryView(SimpleNamespace(novel_jobs=object()))
            view.active = True
            view.reader_entry = object()
            view.reader_text = 'a' * (view.PAGE_CHARS + 1)
            commands = []
            view.client.run_javascript = lambda command: commands.append(command)
            view._render_reader()
            view._set_reader_page(2)
            assert view.reader_body.text == 'a'
            assert 'scrollTo(0, 0)' in commands[-1]
            nav = view.reader_navigation.default_slot.children[0]
            assert nav.default_slot.children[1].text == '2 / 2'
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_empty_ugoira_library_displays_empty_message():
    client = Client(ui.page('/_wp1g_empty'))
    try:
        with client:
            view = UgoiraLibraryView(SimpleNamespace(ugoira=SimpleNamespace(library=lambda: ())))
            view.active = True
            await view.refresh()
            assert any(getattr(element, 'text', None) == '保存済みのうごイラはありません'
                       for element in view.rows.default_slot.children)
    finally:
        client.delete()
