"""P3-1: おすすめのカード右クリック 12 項目（元 recommend_tab.py:815-876、FL-L05）。

元版の項目と、カード下からメニューに移した操作を確かめる。通信なし。
"""
import asyncio
import sqlite3
from types import SimpleNamespace as NS

import pytest
from nicegui import Client, background_tasks, core, ui

from pixivvault_nicegui.recommendation_state import (
    FrozenRecommendationSource, RecommendationController, RecommendationGroup, RecommendationPreferences,
    RecommendationSnapshot, RecommendationWork)
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.recommend_view import RecommendView
from test_x_ctx_ranking_20261118 import FakeActions, click as legacy_click, label_of as legacy_label_of

FULL = ['ブックマークする', '好み（保存する）', '取り下げる', '出さない', '出さない（理由をつける）',
        'ダウンロードキューへ積む', 'この作者をもっと見る', 'この作者を出さない', 'このタグで検索',
        '作者の作品一覧へ飛ぶ', 'pixivでフォローする', 'pixivで作品ページを開く']
SUPERLIKE_SAVE = '好み（保存してSuperLikeから取り下げる）'


def test_frozen_hidden_lists_keep_legacy_titles_with_id_fallback(tmp_path):
    path = tmp_path / 'frozen.sqlite3'
    with sqlite3.connect(path) as db:
        db.executescript('''
            CREATE TABLE discovery_hidden_works(work_id TEXT, title TEXT);
            INSERT INTO discovery_hidden_works VALUES('12', '保存された題名'), ('13', NULL);
            CREATE TABLE discovery_hidden_authors(author_id TEXT, display_name TEXT);
            INSERT INTO discovery_hidden_authors VALUES('91', '保存された作者名');
        ''')
    db.close()
    before = path.read_bytes()
    controller = RecommendationController(FrozenRecommendationSource(path))
    data = controller.refresh()
    assert data['hidden_work_titles'] == {'12': '保存された題名'}
    assert data['hidden_author_names'] == {'91': '保存された作者名'}
    assert data['hidden_works'] == ('12', '13')
    assert path.read_bytes() == before


def make(tmp_path, writable=True):
    sl = RecommendationWork('11', 'SL作品', '91', '作者', tags=('猫', '犬'))
    ce = RecommendationWork('12', '確実作品', '92', '別作者', tags=('空',))
    source = NS(load=lambda: RecommendationSnapshot(
        sections=(('superlike', (RecommendationGroup('g', 'SuperLike', (sl,)),)),
                  ('certain', (RecommendationGroup('c', '確実', (ce,)),))),
        unavailable=()))
    services = ApplicationServices(1)
    prefs = RecommendationPreferences(tmp_path / 'prefs') if writable else None
    services.recommendations = RecommendationController(source, prefs)
    return services


class GridMenuItem:
    """Drive the real CardGrid event boundary used by the browser menu."""

    def __init__(self, binding, card, entry, sequence, state):
        self.binding, self.card, self.entry, self.sequence = binding, card, entry, sequence
        dynamic = state.get(entry['key']) if entry['key'] in ('bookmark', 'follow') else None
        self.label = (dynamic or {}).get('label') or entry['label']
        self.enabled = bool((dynamic or {}).get('enabled')) if dynamic is not None else bool(entry['enabled'])
        self.props = {'data-testid': entry['testid'], 'href': entry['href'],
                      'data-action-token': (dynamic or {}).get('token', '')}


def label_of(menu_item):
    return menu_item.label if isinstance(menu_item, GridMenuItem) else legacy_label_of(menu_item)


async def click(menu_item, *, args=None):
    if not isinstance(menu_item, GridMenuItem):
        return await legacy_click(menu_item, args=args)
    binding, card = menu_item.binding, menu_item.card
    token = args if isinstance(args, str) else menu_item.props['data-action-token']
    event = dict(action=menu_item.entry['key'], epoch=binding.grid.render_epoch,
                 card_key=card['key'], work_id=card['work_id'],
                 value=dict(sequence=menu_item.sequence, token=token,
                            origin=f'{binding.grid.html_id}-recommend-origin-{menu_item.sequence}'))
    before = set(background_tasks.running_tasks)
    binding.handle(NS(args=event))
    pending = set(background_tasks.running_tasks) - before
    if pending:
        await asyncio.gather(*pending)
    await asyncio.sleep(0)


def ctx_items(view, kind, work_id):
    for binding in view._action_bindings.get(kind, ()):
        grid = getattr(binding, 'grid', None)
        if grid is None:
            continue
        card = next((row for row in grid.props['cards'] if row['work_id'] == work_id), None)
        if card is None:
            continue
        sequence = binding.latest + 1
        binding.handle(NS(args=dict(action='menu-open', epoch=grid.render_epoch,
                                    card_key=card['key'], work_id=work_id, value=sequence)))
        state = grid.props['recommend_menu_state']
        return [GridMenuItem(binding, card, entry, sequence, state) for entry in card['menu']]
    menu = next(n for n in view.body.descendants()
                if n.props.get('data-testid') == f'recommend-pixiv-context-{kind}-{work_id}')
    return [n for n in menu.descendants() if isinstance(n, ui.menu_item)]


def item(view, kind, work_id, label):
    return next(i for i in ctx_items(view, kind, work_id) if label_of(i) == label)


async def open_view(services, **kw):
    view = RecommendView(services, **kw)
    view.active = True
    await view.refresh()
    return view


@pytest.mark.asyncio
async def test_superlike_menu_keeps_the_original_items_and_the_existing_save_action(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = make(tmp_path)
    client = Client(ui.page('/_x_ctx_rec_items'))
    try:
        with client:
            view = await open_view(services, on_enqueue=lambda *a, **k: None)
            with_save = [FULL[0], SUPERLIKE_SAVE, '保存する', *FULL[2:]]
            assert [label_of(i) for i in ctx_items(view, 'superlike', '11')] == with_save
            # 取り下げるは SuperLike の棚だけ。
            assert [label_of(i) for i in ctx_items(view, 'certain', '12')] == [x for x in FULL if x != '取り下げる']
            link = item(view, 'superlike', '11', 'pixivで作品ページを開く')
            assert link.props['href'] == 'https://www.pixiv.net/artworks/11'
            assert link.props['data-testid'] == 'recommend-pixiv-link-superlike-11'
            assert item(view, 'superlike', '11', '作者の作品一覧へ飛ぶ').props['data-testid'] == 'recommend-author-superlike-11'
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_former_inline_actions_are_reachable_on_the_same_menu(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = make(tmp_path)
    client = Client(ui.page('/_x_ctx_rec_inline'))
    try:
        with client:
            view = await open_view(services, on_enqueue=lambda *a, **k: None, on_open=lambda w: None)
            texts = {b.text for b in view.body.descendants() if isinstance(b, ui.button)}
            entries = {label_of(i) for i in ctx_items(view, 'superlike', '11')}
            for expected in ('保存済みを開く', '保存する', '取り下げる', '出さない', 'この作者を出さない',
                             'この作者をもっと見る', 'ブックマークする', 'pixivでフォローする'):
                assert expected in entries and expected not in texts, expected
            ids = {n.props.get('data-testid') for n in view.body.descendants()}
            for binding in view._action_bindings['superlike']:
                grid = getattr(binding, 'grid', None)
                if grid is not None:
                    for card in grid.props['cards']:
                        ids.add(f"recommend-open-{card['kind']}-{card['work_id']}")
                        ids.update(entry['testid'] for entry in card['menu'])
            assert {'recommend-open-superlike-11', 'recommend-ctx-dismiss-superlike-11',
                    'recommend-action-superlike-11-bookmark'} <= ids
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_hide_items_write_the_shared_hidden_data(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = make(tmp_path)
    client = Client(ui.page('/_x_ctx_rec_hide'))
    try:
        with client:
            view = await open_view(services)
            await click(item(view, 'certain', '12', '出さない'))
            assert '12' in services.recommendations.snapshot()['hidden_works']
            assert view.undo_button.visible  # 元の「取り消し」導線
            await click(item(view, 'superlike', '11', 'この作者を出さない'))
            assert '91' in services.recommendations.snapshot()['hidden_authors']
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_management_menu_and_lists_stay_available_when_all_recommendations_are_hidden(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = make(tmp_path)
    client = Client(ui.page('/_x_ctx_rec_restore_all'))
    try:
        with client:
            view = await open_view(services)

            def find(testid):
                return next(node for node in client.elements.values()
                            if node.props.get('data-testid') == testid)

            def label_in_panel(text):
                return any(isinstance(node, ui.label) and node.text == text
                           for node in find('recommend-management-dialog').descendants())

            async def open_list(kind):
                await click(find('recommend-management-open'))
                assert find('recommend-management-menu').value
                await click(find(f'recommend-management-{kind}'))
                assert find('recommend-management-dialog').value

            await open_list('works')
            assert label_in_panel('出さない登録された作品はありません。')
            await click(find('recommend-management-close'))
            await click(item(view, 'certain', '12', '出さない'))
            await click(item(view, 'superlike', '11', 'この作者を出さない'))
            assert find('recommend-management-badge').text == '2'
            for kind, key, label, empty in (
                ('works', 'hidden_works', '確実作品', '出さない登録された作品はありません。'),
                ('authors', 'hidden_authors', '作者', '出さない登録された作者はいません。'),
            ):
                await open_list(kind)
                assert label_in_panel(label)
                assert find('recommend-management-restore').enabled
                await click(find('recommend-management-restore'))
                assert not services.recommendations.snapshot()[key]
                assert label_in_panel(empty)
                await click(find('recommend-management-close'))
            assert not find('recommend-management-badge').visible
            await click(item(view, 'certain', '12', 'この作者をもっと見る'))
            await open_list('boosted')
            assert label_in_panel('別作者')
            await click(find('recommend-management-restore'))
            assert not services.recommendations.snapshot()['boosted']
            assert label_in_panel('もっと見る登録中の作者はいません。')
            assert item(view, 'certain', '12', '出さない')
            assert item(view, 'superlike', '11', 'この作者を出さない')
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(('kind', 'menu', 'shelf', 'work_id'), [
    ('works', '出さない', 'certain', '12'),
    ('authors', 'この作者を出さない', 'superlike', '11'),
])
async def test_management_restore_consumes_visible_undo(tmp_path, monkeypatch, kind, menu, shelf, work_id):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = make(tmp_path)
    client = Client(ui.page('/_recommend_restore_undo'))
    try:
        with client:
            view = await open_view(services)

            def find(testid):
                return next(node for node in client.elements.values()
                            if node.props.get('data-testid') == testid)

            await click(item(view, shelf, work_id, menu))
            assert view.undo_button.visible
            await click(find('recommend-management-open'))
            await click(find(f'recommend-management-{kind}'))
            restore = find('recommend-management-restore')
            before = services.recommendations.snapshot()['revision']
            restore_hidden = view.hide
            first_done = asyncio.Event()
            started = 0

            async def deliver_restore(*args, **kwargs):
                nonlocal started
                started += 1
                if started == 2:
                    await first_done.wait()
                    return await restore_hidden(*args, **kwargs)
                try:
                    return await restore_hidden(*args, **kwargs)
                finally:
                    first_done.set()

            monkeypatch.setattr(view, 'hide', deliver_restore)
            await asyncio.gather(click(restore), click(restore))
            state = services.recommendations.snapshot()
            assert started == 2
            assert state[f'hidden_{kind}'] == ()
            assert state['revision'] == before + 1
            assert view.notice.text == '出さないを取り消しました。'
            assert not view.undo_button.visible
            await view.undo_hide()
            await view.refresh()
            reloaded = services.recommendations.snapshot()
            assert reloaded['revision'] == state['revision']
            assert [work.work_id for group in reloaded['sections'][shelf]
                    for work in group.works].count(work_id) == 1
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_management_restoring_another_row_keeps_last_hide_reversible(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = make(tmp_path)
    client = Client(ui.page('/_recommend_restore_other_then_undo'))
    try:
        with client:
            view = await open_view(services)
            await click(item(view, 'certain', '12', '出さない'))
            await click(item(view, 'superlike', '11', 'この作者を出さない'))
            await view.hide('work', '12', False)
            await asyncio.gather(view.undo_hide(), view.undo_hide())
            state = services.recommendations.snapshot()
            assert state['hidden_works'] == ()
            assert state['hidden_authors'] == ()
            assert not view.undo_button.visible
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_folding_a_shelf_keeps_last_hide_reversible(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = make(tmp_path)
    client = Client(ui.page('/_recommend_fold_then_undo'))
    try:
        with client:
            view = await open_view(services)
            await click(item(view, 'certain', '12', '出さない'))
            await view.collapse('certain')
            assert view.undo_button.visible
            await click(view.undo_button)
            state = services.recommendations.snapshot()
            assert state['hidden_works'] == ()
            assert 'certain' in state['collapsed']
            assert not view.undo_button.visible
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_hide_with_reason_item_opens_reason_dialog_without_hiding(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = make(tmp_path)
    client = Client(ui.page('/_x_ctx_rec_reason'))
    try:
        with client:
            view = await open_view(services)
            card = next(n for n in view.body.descendants()
                        if n.props.get('data-testid') == 'recommend-open-certain-12')
            await click(item(view, 'certain', '12', '出さない（理由をつける）'), args=True)
            assert view.hide_dialog.value and view._pending_hide[0] == '12'
            assert view.hide_dialog.props['data-pv-focus-origin'] == card.html_id
            assert '12' not in services.recommendations.snapshot()['hidden_works']
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_boost_tag_search_queue_and_prefer(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = make(tmp_path)
    queued, tags = [], []
    waiting, committed = asyncio.Event(), asyncio.Event()
    save = None

    async def enqueue(work_id, operation, *, is_current=None):
        queued.append(work_id)
        return NS(work_id=work_id, operation=operation)

    async def wait_for_save(job):
        assert job.work_id == '11'
        waiting.set()
        await committed.wait()
        return True

    monkeypatch.setattr(services, 'wait_for_explicit_save', wait_for_save)
    client = Client(ui.page('/_x_ctx_rec_actions'))
    try:
        with client:
            view = await open_view(services, on_enqueue=enqueue, on_search_tag=tags.append)
            await click(item(view, 'certain', '12', 'この作者をもっと見る'))
            assert dict(services.recommendations.snapshot()['boosted']).get('92') == '別作者'
            await click(item(view, 'superlike', '11', 'このタグで検索'))
            assert tags == ['猫']  # 元と同じく先頭のタグ
            await click(item(view, 'certain', '12', 'ダウンロードキューへ積む'))
            assert queued == ['12']
            save = asyncio.create_task(click(item(view, 'superlike', '11', SUPERLIKE_SAVE)))
            await asyncio.wait_for(waiting.wait(), timeout=3)
            assert queued == ['12', '11']
            shelf = lambda: {w.work_id for g in view.data['sections']['superlike'] for w in g.works}
            assert shelf() == {'11'}
            committed.set()
            await save
            assert not {w.work_id for g in services.recommendations.snapshot()['sections']['superlike'] for w in g.works}
            async with asyncio.timeout(3):
                while shelf():
                    await asyncio.sleep(.01)
            assert view.undo_button.visible
            view.close()
    finally:
        committed.set()
        if save is not None:
            await asyncio.gather(save, return_exceptions=True)
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_recommend_queue_reports_a_definite_refusal_after_success(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = make(tmp_path)
    accepted = []

    async def enqueue(work_id, operation, *, is_current):
        assert is_current()
        if work_id == '12':
            return None
        accepted.append(work_id)
        return NS(work_id=work_id, operation=operation)

    client = Client(ui.page('/_x_ctx_rec_queue_result'))
    try:
        with client:
            view = await open_view(services, on_enqueue=enqueue)
            label = 'ダウンロードキューへ積む'
            await click(item(view, 'superlike', '11', label))
            assert view.notice.text == 'ダウンロードキューへ積みました。'
            await click(item(view, 'certain', '12', label))
            assert view.notice.text == 'キューへ積めませんでした。'
            assert accepted == ['11']
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(('observed', 'operations'), [
    (False, (('ブックマークする', 'bookmark_add'), ('pixivでフォローする', 'follow'))),
    (True, (('ブックマークを解除する', 'bookmark_delete'), ('pixivでフォローを解除する', 'unfollow'))),
])
async def test_bookmark_and_follow_menu_items_keep_the_existing_action_selection(tmp_path, monkeypatch, observed, operations):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    # 偽の書き込み調停役にはクライアント共有の定期更新が要らない（ここはメニューの結線だけを見る）。
    hub = NS(add=lambda _: None, remove=lambda _: None, refresh=lambda: None)
    monkeypatch.setattr('pixivvault_nicegui.ui.pixiv_action_buttons._client_hub', lambda s, c: hub)
    services = make(tmp_path)
    services.pixiv_actions = FakeActions(observed)
    client = Client(ui.page('/_x_ctx_rec_write'))
    try:
        with client:
            view = await open_view(services)
            for label, action in operations:
                control = item(view, 'superlike', '11', label)
                assert control.props['data-action-token']
                await click(control, args=control.props['data-action-token'])
            assert [(i.action, i.target_id, i.author_id) for i in services.pixiv_actions.intents] == [
                (operations[0][1], '11', '91'), (operations[1][1], '91', '91')]
            assert next(n for n in view.body.descendants()
                        if n.props.get('data-testid') == 'recommend-action-superlike-11-status').visible
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_dismiss_item_withdraws_only_from_superlike_shelf(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = make(tmp_path)
    client = Client(ui.page('/_x_ctx_rec_dismiss'))
    try:
        with client:
            view = await open_view(services)
            await click(item(view, 'superlike', '11', '取り下げる'))
            assert not [w for g in view.data['sections']['superlike'] for w in g.works]
            assert '11' not in services.recommendations.snapshot()['hidden_works']
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_items_without_their_prerequisites_are_disabled_and_keyboard_opens_menu(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = make(tmp_path, writable=False)
    client = Client(ui.page('/_x_ctx_rec_disabled'))
    try:
        with client:
            view = await open_view(services)
            for label in ('出さない', '出さない（理由をつける）', 'この作者を出さない', 'この作者をもっと見る',
                          'ブックマークする', 'pixivでフォローする', 'ダウンロードキューへ積む', 'このタグで検索'):
                assert not item(view, 'certain', '12', label).enabled, label
            assert item(view, 'certain', '12', '作者の作品一覧へ飛ぶ').enabled
            assert item(view, 'certain', '12', 'pixivで作品ページを開く').enabled
            card = next(n for n in view.body.descendants()
                        if n.props.get('data-testid') == 'recommend-open-certain-12')
            listener = next(e for e in card._event_listeners.values()
                            if e.type == 'keydown' and e.js_handler and 'F10' in e.js_handler)
            menu = next(n for n in view.body.descendants()
                        if n.props.get('data-testid') == 'recommend-pixiv-context-certain-12')
            opened = []
            monkeypatch.setattr(menu, 'open', lambda: opened.append(1))
            listener.handler(NS(args=None))
            assert opened == [1]
            view.close()
    finally:
        client.delete()
        services.close()

@pytest.mark.asyncio
async def test_author_overlay_menu_has_eleven_items_and_uses_the_overlay_card(tmp_path, monkeypatch):
    from test_p3_viewer_author import Images, Reader

    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = make(tmp_path)
    services.live_client = Reader()
    services.live_client.close = lambda: None
    monkeypatch.setattr(services, 'acquire_ranking_images', lambda records: Images())
    queued, tags = [], []

    async def enqueue(work_id, operation, *, is_current=None):
        assert is_current()
        queued.append(work_id)
        return object()

    client = Client(ui.page('/_ctx_recommend_author_overlay'))
    try:
        with client:
            view = await open_view(services, on_enqueue=enqueue, on_search_tag=tags.append)
            await click(item(view, 'certain', '12', '作者の作品一覧へ飛ぶ'))
            overlay = view._author_browser
            card = overlay.gallery.cards['101']
            entries = card.data['menu']
            assert [entry['label'] for entry in entries] == [label for label in FULL if label != '取り下げる']
            by_label = {entry['label']: entry['key'] for entry in entries}
            epoch = overlay.gallery.grid.render_epoch
            async def select(label):
                await overlay.gallery.dispatch_card_event(dict(
                    work_id='101', action=by_label[label], epoch=epoch))
            await select('ダウンロードキューへ積む')
            await select('このタグで検索')
            await select('出さない（理由をつける）')
            assert view.hide_dialog.value and view._pending_hide[0] == '101'
            assert queued == ['101'] and tags == ['blue']
            overlay.hide()
            await select('ダウンロードキューへ積む')
            assert queued == ['101']
            view.close()
    finally:
        client.delete()
        services.close()

@pytest.mark.asyncio
async def test_learning_guidance_is_available_when_empty_shelves_are_unconnected(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = ApplicationServices(1)
    source = NS(load=lambda: RecommendationSnapshot(unavailable=('trend', 'certain', 'boosted')))
    services.recommendations = RecommendationController(source, RecommendationPreferences(tmp_path / 'prefs'))
    destinations = []
    client = Client(ui.page('/_recommend_empty_learning'))
    try:
        with client:
            view = await open_view(services, on_navigate_to_learning=lambda: destinations.append('learning'))
            assert '確認できない' in view.notice.text
            assert any(getattr(element, 'text', '') ==
                       '学習タブで好み・嫌いを判定すると、ここにおすすめが表示されます。'
                       for element in view.body.descendants())
            button = next(element for element in view.body.descendants()
                          if element.props.get('data-testid') == 'recommend-go-learning')
            await click(button)
            assert destinations == ['learning']
            assert not view.update_button.enabled

            services.recommendations.source = make_source_with_saved_card()
            await view.refresh()
            assert not any(element.props.get('data-testid') == 'recommend-go-learning'
                           for element in view.body.descendants())
    finally:
        client.delete()
        services.close()


def make_source_with_saved_card():
    work = RecommendationWork('11', '合成作品', '91', '作者')
    group = RecommendationGroup('g', 'SuperLike', (work,))
    return NS(load=lambda: RecommendationSnapshot(sections=(('superlike', (group,)),), unavailable=('trend',)))
