from types import SimpleNamespace

import pytest

from test_library_view import library  # noqa: F401


@pytest.mark.parametrize('count', range(2, 8))
@pytest.mark.parametrize('cover', [False, True])
def test_spread_partition_is_symmetric(count, cover):
    from pixivvault_nicegui.ui.viewer_spread import spread_pages

    groups = list(dict.fromkeys(spread_pages(count, page, cover=cover) for page in range(count)))
    assert [page for group in groups for page in group] == list(range(count))
    assert all(spread_pages(count, page, cover=cover) == group for group in groups for page in group)
    assert groups[0] == ((0,) if cover else (0, 1))


def test_wide_pages_split_a_pair_without_losing_a_page():
    from pixivvault_nicegui.ui.viewer_spread import spread_pages

    singles = {2}
    assert spread_pages(7, 1, cover=True, singles=singles) == (1,)
    assert spread_pages(7, 2, cover=True, singles=singles) == (2,)
    assert spread_pages(7, 3, cover=True, singles=singles) == (3, 4)
    assert spread_pages(7, 4, cover=True, singles=singles) == (3, 4)


@pytest.mark.asyncio
async def test_viewer_keeps_anchor_when_switching_layout_and_binding(library):
    view, _, _ = library
    view.open_author('demo-author-01')
    work = next(page.work for page in view.state._pages if page.work.page_count >= 3)
    view.open_page(work.work_id, 1)
    view._spread_resize(SimpleNamespace(args=True))
    view._change_spread('viewer_layout', 'spread')
    assert view._viewer_state.selected_page == 1
    assert view.viewer_image.props['pair_page'] == 3
    view._change_spread('viewer_binding', 'left')
    assert view.viewer_image.props['spread_rtl'] is False
    view._spread_resize(SimpleNamespace(args=False))
    assert not view.viewer_image.props['pair_src']
    assert view._viewer_state.selected_page == 1


def test_spread_preferences_round_trip(tmp_path):
    from pixivvault_nicegui.preferences import PreferencesStore

    path = tmp_path / 'preferences.sqlite'
    settings = PreferencesStore(path)
    assert settings.get_setting('viewer_layout') == 'single'
    settings.update({'viewer_layout': 'spread', 'viewer_binding': 'left', 'viewer_cover': '0'},
                    expected_revision=settings.snapshot().revision)
    settings.close()
    settings = PreferencesStore(path)
    try:
        assert [settings.get_setting(key) for key in ('viewer_layout', 'viewer_binding', 'viewer_cover')] == [
            'spread', 'left', '0']
    finally:
        settings.close()
