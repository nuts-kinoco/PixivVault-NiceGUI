"""P7: 作者ブラウザ・ライブラリ作者詳細の右クリック、ビューア詳細の保存済み表示、おすすめ・閲覧履歴の前後作品送り。"""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.models import Artwork
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.artwork_viewer import ArtworkViewer
from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView
from pixivvault_nicegui.ui.gallery import GalleryView
from pixivvault_nicegui.ui.library_view import LibraryView
from pixivvault_nicegui.ui.recommendation_viewer import RecommendationViewer
from pixivvault_nicegui.ui.view_history_view import ViewHistoryView
from test_ranking_source import row as ranking_row
from test_ranking_ui import setup as setup_ranking


def _art(work_id: str, title: str = '', author_id: str = '500') -> Artwork:
    return Artwork(
        work_id=work_id,
        title=title or f'作品 {work_id}',
        author='作者A',
        author_id=author_id,
        page_count=2,
        tags=('tag1',),
        description='desc',
        create_date='2026-11-28',
        bookmark_count=10,
    )


@pytest.mark.asyncio
async def test_author_browse_view_has_default_context_menu_when_no_custom_builder():
    services, reader, _ = setup_ranking()
    author_rows = [
        dict(id='9001', user_id='777', user_name='作者777', title='作者作品1', tags=['猫'],
             create_date='2026-11-28', page_count=1, illust_type=0, x_restrict=0,
             thumbnail_url='https://i.pximg.net/c/250x250/img/9001_p0.jpg'),
        dict(id='9002', user_id='777', user_name='作者777', title='作者作品2', tags=['犬'],
             create_date='2026-11-28', page_count=1, illust_type=0, x_restrict=0,
             thumbnail_url='https://i.pximg.net/c/250x250/img/9002_p0.jpg'),
    ]
    reader.require_identity = lambda: '99'
    reader.get_user_works = lambda uid, lane='interactive': list(author_rows) if str(uid) == '777' else []
    client = Client(ui.page('/_p7_author_browse_ctx'))
    try:
        with client:
            browser = AuthorBrowseView(services, reader)
            await browser.show('777', '作者777')
            assert '9001' in browser.gallery.cards
            card = browser.gallery.cards['9001'].data
            assert card['menu_id']
            keys = [entry['key'] for entry in card['menu']]
            assert {'bookmark', 'queue', 'hide', 'boost', 'hide-author', 'follow', 'pixiv'}.issubset(set(keys))
            browser.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_library_page_card_has_context_menu_and_dispatches_similar():
    js_path = Path(__file__).resolve().parents[1] / 'src' / 'pixivvault_nicegui' / 'ui' / 'card_grid.js'
    js_source = js_path.read_text(encoding='utf-8')
    # library-page レイアウトに @contextmenu が配線されていること
    page_section = js_source.split("layout === 'library-page'", 1)[1].split("layout === 'bookmark'", 1)[0]
    assert '@contextmenu="contextMenu($event, card)"' in page_section

    services = ApplicationServices(count=6)
    client = Client(ui.page('/_p7_library_page_ctx'))
    try:
        with client:
            view = LibraryView(services)
            first_author = view.state.visible_authors[0]
            assert view.state.open_author(first_author.author_id)
            view.render_pages()
            cards = view.page_grid.props['cards']
            assert cards
            first_card = cards[0]
            assert first_card.get('menu_id')
            menu_keys = [entry['key'] for entry in first_card.get('menu', ())]
            assert 'similar' in menu_keys
            assert 'external' in menu_keys
            assert 'pixiv' in menu_keys

            dispatched = []
            async def fake_similar(work_id, page_no, generation, session):
                dispatched.append(('similar', work_id, page_no))
            view.similarity = object()
            view.active = True
            view.render_pages()
            first_card = view.page_grid.props['cards'][0]
            view.search_similar = fake_similar
            await view._page_grid_event({
                'work_id': first_card['work_id'],
                'action': 'similar',
                'epoch': view.page_grid.render_epoch,
            })
            assert dispatched == [('similar', first_card['artwork_id'], first_card['page_no'])]
    finally:
        client.delete()
        services.close()


def test_viewer_detail_panel_displays_saved_or_unsaved_status():
    client = Client(ui.page('/_p7_viewer_saved_status'))
    try:
        with client:
            viewer = ArtworkViewer(lambda: None, lambda: None, lambda: None, lambda: None, lambda: None)
            viewer.set_detail_values('説明', ('tag',), date='2026-11-28', bookmarks=42, views=100,
                                     width=800, height=600, saved=False)
            assert '未保存' in viewer.numbers.text
            assert '保存済み' not in viewer.numbers.text

            viewer.set_saved_status(True)
            assert '保存済み' in viewer.numbers.text
            assert '未保存' not in viewer.numbers.text

            viewer.set_detail_values('更新', ('tag',), date='2026-11-28', bookmarks=42, views=100,
                                     width=800, height=600, saved=True)
            assert '保存済み' in viewer.numbers.text
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_recommendation_viewer_supports_prev_next_work_navigation():
    services = ApplicationServices(count=4)
    a1, a2, a3 = _art('101', '作品1'), _art('102', '作品2'), _art('103', '作品3')
    artworks = {'101': a1, '102': a2, '103': a3}
    selected_calls = []
    client = Client(ui.page('/_p7_recommend_viewer_nav'))
    try:
        with client:
            host = ui.column()
            viewer = RecommendationViewer(services, host, on_close=lambda: None)

            async def select_work(work_id):
                selected_calls.append(work_id)
                sel = SimpleNamespace(closed=False, artwork=artworks[work_id], images=services.images, close=lambda: None)
                viewer.show(sel, card_size='large', work_ids=('101', '102', '103'), on_select_work=select_work)

            await select_work('101')
            assert viewer.viewer.previous_work.visible is True
            assert viewer.viewer.next_work.visible is True
            assert viewer.viewer.previous_work.enabled is False
            assert viewer.viewer.next_work.enabled is True

            viewer.move_work(1)
            await asyncio.sleep(0.02)
            assert selected_calls[-1] == '102'
            assert viewer._viewer_state.selected_artwork.work_id == '102'
            assert viewer.viewer.previous_work.enabled is True
            assert viewer.viewer.next_work.enabled is True

            viewer.move_work(-1)
            await asyncio.sleep(0.02)
            assert selected_calls[-1] == '101'
            assert viewer._viewer_state.selected_artwork.work_id == '101'

            # PageDown / PageUp キーでも前後作品送りできること
            viewer._on_key(SimpleNamespace(args='pagedown'))
            await asyncio.sleep(0.02)
            assert selected_calls[-1] == '102'
            viewer._on_key(SimpleNamespace(args='pageup'))
            await asyncio.sleep(0.02)
            assert selected_calls[-1] == '101'
            viewer.close()
    finally:
        client.delete()
        services.close()


def test_gallery_viewer_exposes_prev_next_work_buttons_and_moves_work():
    services = ApplicationServices(count=3)
    client = Client(ui.page('/_p7_gallery_viewer_nav'))
    try:
        with client:
            view = GalleryView(services)
            first_id = view.state.matching_items[0].work_id
            second_id = view.state.matching_items[1].work_id
            view.open(first_id)
            assert view.viewer.previous_work.visible is True
            assert view.viewer.previous_work.enabled is False
            assert view.viewer.next_work.enabled is True
            view.move_work(1)
            assert view.state.selected_artwork.work_id == second_id
            assert view.viewer.previous_work.enabled is True
            view.close()
    finally:
        client.delete()
        services.close()


def test_recommend_view_and_view_history_pass_work_ids_to_viewer():
    ui_dir = Path(__file__).resolve().parents[1] / 'src' / 'pixivvault_nicegui' / 'ui'
    rec_src = (ui_dir / 'recommend_view.py').read_text(encoding='utf-8')
    hist_src = (ui_dir / 'view_history_view.py').read_text(encoding='utf-8')
    assert 'work_ids=' in rec_src
    assert 'on_select_work=' in rec_src
    assert 'work_ids=' in hist_src
    assert 'on_select_work=' in hist_src


@pytest.mark.asyncio
async def test_view_history_open_work_moves_prev_and_next_works():
    services = ApplicationServices(count=3)
    w0, w1, w2 = [a.work_id for a in services.artworks[:3]]
    client = Client(ui.page('/_p7_view_history_nav'))
    try:
        with client:
            parent = SimpleNamespace(
                services=services,
                root=ui.column(),
                _images=services.images,
                state=SimpleNamespace(generation=0),
                discovery=None,
                status=SimpleNamespace(set_text=lambda _t: None),
                active=True,
                _can_open_learning_work=lambda: True,
            )
            vh = ViewHistoryView(parent, storage=None)
            vh.rows = [
                {'work_id': w0, 'title': 't0', 'open_count': 1, 'last_opened_at': '2026-11-28'},
                {'work_id': w1, 'title': 't1', 'open_count': 1, 'last_opened_at': '2026-11-28'},
                {'work_id': w2, 'title': 't2', 'open_count': 1, 'last_opened_at': '2026-11-28'},
            ]
            await vh.open_work(w0, record=False)
            assert vh.viewer._viewer_state.selected_artwork.work_id == w0
            assert vh.viewer.viewer.previous_work.visible is True
            assert vh.viewer.viewer.previous_work.enabled is False
            assert vh.viewer.viewer.next_work.enabled is True

            vh.viewer.move_work(1)
            await asyncio.sleep(0.02)
            assert vh.viewer._viewer_state.selected_artwork.work_id == w1
            assert vh.viewer.viewer.previous_work.enabled is True
            assert vh.viewer.viewer.next_work.enabled is True

            vh.viewer.move_work(-1)
            await asyncio.sleep(0.02)
            assert vh.viewer._viewer_state.selected_artwork.work_id == w0
            vh.close()
    finally:
        client.delete()
        services.close()
