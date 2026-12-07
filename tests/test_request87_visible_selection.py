from types import SimpleNamespace

from pixivvault_nicegui.ui.unified_download_view import UnifiedDownloadView


def test_page_selection_and_header_only_cover_visible_rows():
    view = object.__new__(UnifiedDownloadView)
    view.authors = [{'user_id': str(i), 'name': str(i)} for i in range(1, 121)]
    view.query = ''
    view.favorite_only = False
    view.work_counts = {}
    view.sort_key = 'name'
    view.sort_reverse = False
    view.page = 0
    view.targets = []
    view.run_state = 'idle'
    view.after_targets_changed = lambda **kwargs: None
    view.select_all_shown()
    assert len(view.targets) == 50
    assert view.header_check_state() == 'all'
    view.page = 1
    assert view.header_check_state() == 'empty'
    view.select_all_shown()
    assert len(view.targets) == 100
    view.deselect_all_shown()
    assert len(view.targets) == 50
    view.page = 0
    assert view.header_check_state() == 'all'
