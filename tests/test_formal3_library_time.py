from datetime import datetime
from types import SimpleNamespace

from pixivvault_nicegui.ui.library_view import LibraryView


def test_library_page_card_uses_local_saved_date():
    view = LibraryView.__new__(LibraryView)
    view._image_provider = SimpleNamespace(url=lambda *args: None, can_open=lambda *args: False)
    view.services = SimpleNamespace(desktop=None)
    view.similarity = None
    stamp = '2026-03-04T23:34:56+00:00'
    work = SimpleNamespace(last_backup=stamp, work_id='123', work_type='illust', saved_source_pages=(), display_only_pages=(),
                           artwork=SimpleNamespace(title='work', bookmark_count=None))
    page = SimpleNamespace(work=work, page_no=0, legacy_page_no=1)
    expected = datetime.fromisoformat(stamp).astimezone().strftime('%Y-%m-%d')
    assert view._make_page_card(page)['info'] == f'p.1 ／ {expected}'
    work.last_backup = 'bad'
    assert view._make_page_card(page)['info'] == 'p.1 ／ 保存日 不明'
