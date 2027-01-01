import pytest

from test_library_view import library  # noqa: F401


@pytest.mark.asyncio
async def test_position_uses_complete_stable_author_order(library):
    view, _, _ = library
    view.open_author('demo-author-01')
    works = tuple(dict.fromkeys(page.work.work_id for page in view.state._pages))
    view.open_page(works[2], 0)
    assert view.viewer.work_position.text == f'· 作品 3 / {len(works)}'
    assert view.viewer.counter.props['title'].endswith(f'作品 3 / {len(works)}')


@pytest.mark.asyncio
async def test_calendar_picker_gets_group_name_and_keeps_the_opener_name(library):
    view, _, client = library
    panel = view.filter_panel
    with client:
        panel.toggle()
        panel.open_calendar('date_from')
    assert panel.date_from_button.props['aria-label'] == '開始日のカレンダーを開く…'
    assert panel.calendar_picker.props['role'] == 'group'
    assert panel.calendar_picker.props['aria-label'] == '開始日を選択'
