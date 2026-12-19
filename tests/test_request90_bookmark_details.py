from types import SimpleNamespace

from nicegui import Client, ui

from pixivvault_nicegui.ui.managed_download_view import ManagedDownloadView
from pixivvault_nicegui.ui.unified_download_view import UnifiedDownloadView
from test_managed_download_view import FakeServices


async def test_bookmark_details_reopens_in_requested_mode():
    client = Client(ui.page('/_request90_bookmark_details'))
    try:
        with client:
            managed = ManagedDownloadView(FakeServices(()))
            managed.set_active(False)
            opened = []
            view = SimpleNamespace(closed=False, active=True, legacy=managed, managed=managed,
                                   bookmark_open_button=object(), details_button=object(),
                                   dialog=SimpleNamespace(open=lambda: opened.append(True)))
            view.services = SimpleNamespace(media_startup=SimpleNamespace(ready=False))
            view._starting = lambda: UnifiedDownloadView._starting(view)
            assert not UnifiedDownloadView.open_details(view, 'bookmark') and not opened
            view.services.media_startup.ready = True
            view._ensure_legacy = lambda: None
            view._mirror_to_legacy = lambda: None
            view._set_legacy_active = lambda: UnifiedDownloadView._set_legacy_active(view)

            assert UnifiedDownloadView.open_details(view, 'bookmark')
            assert opened and managed.target_mode == 'bookmark'
            assert managed.bookmark_panel.visible and not managed.author_panel.visible
    finally:
        client.delete()
