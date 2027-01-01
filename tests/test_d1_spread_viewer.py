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


@pytest.mark.asyncio
async def test_spread_turn_waits_for_dimensions_and_uses_latest_direction(library):
    import asyncio

    view, _, _ = library
    view.open_author('demo-author-01')
    view.open_page('demo-0060', 1)
    view._spread_resize(SimpleNamespace(args=True))
    view._change_spread('viewer_layout', 'spread')
    request = view.viewer_image.props['request_id']
    peer = view.viewer_image.props['pair_src']
    view.move_page(1)
    view.move_page(-1)
    assert view._viewer_state.selected_page == 1
    view._image_loaded(SimpleNamespace(args=view._image_url))
    view._spread_result(SimpleNamespace(args={'owner': request, 'source': peer, 'status': 'ready'}))
    await asyncio.sleep(0)
    assert view._viewer_state.selected_page == 0


@pytest.mark.asyncio
async def test_spread_rejects_queued_save_after_pane_selection(library, monkeypatch):
    view, _, _ = library
    view.open_author('demo-author-01')
    view.open_page('demo-0060', 1)
    view._spread_resize(SimpleNamespace(args=True))
    view._change_spread('viewer_layout', 'spread')
    request = view.viewer_image.props['request_id']
    view._image_loaded(SimpleNamespace(args=view._image_url))
    view._spread_result(SimpleNamespace(args={'owner': request, 'source': view.viewer_image.props['pair_src'],
                                              'status': 'ready'}))
    old_click = str(view._request_serial)
    view._select_spread_page({'owner': request, 'page': 3})
    saves = []

    async def save(work_id, page, *_args, **_kwargs):
        saves.append((work_id, page))

    monkeypatch.setattr(view._viewer_save, 'save_page', save)
    await view._save_visible_work(SimpleNamespace(args=old_click))
    assert not saves
    await view._save_visible_work(SimpleNamespace(args={'serial': old_click, 'page': '2'}))
    assert saves == [('demo-0060', 2)]
    assert view._viewer_state.selected_page == 1


@pytest.mark.asyncio
async def test_last_spread_disables_next_in_a_single_work(library):
    view, _, _ = library
    assert view.open_saved_work('demo-0060', 2)
    view._spread_resize(SimpleNamespace(args=True))
    view._change_spread('viewer_layout', 'spread')
    view._image_loaded(SimpleNamespace(args=view._image_url))
    view._spread_result(SimpleNamespace(args={'owner': view.viewer_image.props['request_id'],
                                              'source': view.viewer_image.props['pair_src'], 'status': 'ready'}))
    assert view.previous_page.enabled
    assert not view.next_page.enabled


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
