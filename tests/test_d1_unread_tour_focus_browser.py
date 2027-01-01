"""D1: closing the new-unread tour with Esc returns focus to the button that started it."""
import sys
from types import SimpleNamespace

import pytest

from test_d1_viewer_browser import viewer_page as _viewer_page  # noqa: F401  (fixture template)
import test_d1_viewer_browser as base


def serve(port):
    from nicegui import ui
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ui.shell import DemoShell
    from pixivvault_nicegui.ui.theme import CSS

    services = ApplicationServices(120)
    unread = [work.work_id for work in services.library_snapshot().works[:4]]
    ids = set(unread)
    services._unread_account = lambda: 'user-a'
    services._unread_revision = 0
    services.new_unread_snapshot = lambda: tuple(unread)
    services.verified_saved_first_page = lambda wid: 0 if wid in ids else None

    def record(identity):
        if identity.work_id in unread:
            unread.remove(identity.work_id)
            services._unread_revision += 1
    services.record_saved_display = record

    services.live_client = SimpleNamespace(close=lambda: None)
    from pixivvault_nicegui.ui import media_views

    class OtherMedia:
        """Stands in for the novel/ugoira pages; only the shared media tabs matter here."""
        def __init__(self, services):
            self.root = ui.column()

        def set_active(self, active):
            pass

        def close(self):
            pass

    media_views.NovelLibraryView = media_views.UgoiraLibraryView = OtherMedia
    services.saved_library_media = lambda: ('illustration', 'novel', 'ugoira')

    @ui.page('/')
    def index():
        ui.add_head_html('<style>' + CSS + '</style>')
        shell = DemoShell(services)

        def show_library():
            shell.show('library')
            view = shell.library.views['illustration'] if hasattr(shell.library, 'views') else shell.library
            view._saved_display_identity = lambda wid, _page: SimpleNamespace(work_id=wid)
            ui.timer(0.5, view._refresh_new_unread, once=True)
        ui.timer(0.2, show_library, once=True)

    ui.run(host='127.0.0.1', port=port, show=False, reload=False, storage_secret=None, favicon='data:,')


@pytest.fixture
def tour_page(tmp_path, request, monkeypatch):
    monkeypatch.setattr(base, '__file__', __file__)
    yield from base.viewer_page.__wrapped__(tmp_path, request)


@pytest.mark.parametrize('keyboard', [True, False])
@pytest.mark.parametrize('steps', [0, 1, 3])
def test_escape_returns_focus_to_the_tour_button(tour_page, steps, keyboard):
    from playwright.sync_api import expect

    page = tour_page[0]
    button = page.get_by_test_id('library-new-unread-tour')
    expect(button).to_be_enabled(timeout=15000)
    if keyboard:
        button.press('Enter')
    else:
        button.click()
    viewer = page.get_by_test_id('library-viewer')
    expect(viewer).to_have_attribute('aria-hidden', 'false')
    expect(viewer.get_by_test_id('viewer-close')).to_be_focused()
    image = viewer.locator('img[data-pv-displayed=true]').first
    expect(image).to_be_visible()
    for _ in range(steps):
        previous_src = image.get_attribute('src')
        assert previous_src
        page.keyboard.press('PageDown')
        expect(image).not_to_have_attribute('src', previous_src)
        expect(image).to_be_visible()
    page.keyboard.press('Escape')
    expect(viewer).to_have_attribute('aria-hidden', 'true')
    expect(button).to_be_focused()


if __name__ == '__main__':
    serve(int(sys.argv[1]))
