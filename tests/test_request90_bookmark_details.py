from types import SimpleNamespace

from pixivvault_nicegui.ui.managed_download_view import ManagedDownloadView
from pixivvault_nicegui.ui.unified_download_view import UnifiedDownloadView


def test_bookmark_details_reopens_in_requested_mode():
    managed = SimpleNamespace(active=False, closed=False, epoch=0,
                              target_mode='author', root=SimpleNamespace(props={}))
    managed._valid = lambda: ManagedDownloadView._valid(managed)
    managed._sync_target_mode = lambda: None
    managed.set_target_mode = lambda mode: ManagedDownloadView.set_target_mode(managed, mode)
    managed.set_active = lambda active: setattr(managed, 'active', active)
    opened = []
    view = SimpleNamespace(closed=False, active=True, legacy=managed, managed=managed,
                           bookmark_open_button=object(), details_button=object(),
                           dialog=SimpleNamespace(open=lambda: opened.append(True)))
    view._ensure_legacy = lambda: None
    view._mirror_to_legacy = lambda: None
    view._set_legacy_active = lambda: UnifiedDownloadView._set_legacy_active(view)

    assert UnifiedDownloadView.open_details(view, 'bookmark')
    assert opened and managed.target_mode == 'bookmark'
