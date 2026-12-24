"""P3-1: ランキングのカード右クリック（元 ranking_tab.py:763-790）と「出さない一覧」の管理（FL-J09/FL-J10）。

実 NiceGUI の部品・偽の Pixiv 書き込み/保存キュー・隔離した専用設定のみ。通信なし。
"""
import asyncio
from contextlib import closing
from inspect import isawaitable
from types import SimpleNamespace as NS

import pytest
from nicegui import Client, background_tasks, core, ui

from pixivvault_nicegui.recommendation_state import (
    EmptyRecommendationSource, RecommendationController, RecommendationGroup,
    RecommendationPreferences, RecommendationSnapshot, RecommendationWork)
from pixivvault_nicegui.ranking_source import RankingSource
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.ranking_view import RankingView
from pixivvault_nicegui.ui.recommend_view import RecommendView
from test_ranking_source import Reader, row
from test_ranking_ui import Pin

MENU = ['ブックマークする', 'ダウンロードキューへ積む', '出さない', 'この作者をもっと見る', 'pixivで作品ページを開く']


def make(tmp_path, source=None):
    services = ApplicationServices(1)
    reader = Reader()
    services.ranking_source = RankingSource(reader)
    services.acquire_ranking_images = lambda records: Pin(records)
    prefs = RecommendationPreferences(tmp_path / 'prefs')
    services.recommendations = RecommendationController(source or EmptyRecommendationSource(), prefs)
    services.recommendations.refresh()
    return services, reader


def items_of(card):
    return [node for node in card.descendants() if isinstance(node, ui.menu_item)]


def label_of(item):
    return next(n.text for n in item.descendants() if isinstance(n, ui.item_section))


def by_key(card, work_id, key):
    return next(item for item in card.data['menu'] if item['testid'] == f'ranking-ctx-{work_id}-{key}')


async def card_click(view, work_id, action, *, epoch=None):
    gallery = view.gallery
    await gallery.dispatch_card_event(dict(work_id=work_id, action=action,
        epoch=gallery.grid.render_epoch if epoch is None else epoch))


async def click(item, *, args=None):
    handler = next(e.handler for e in item._event_listeners.values()
                   if e.type == 'click' and (args is None or e.js_handler))
    before = set(background_tasks.running_tasks)
    response = handler(NS(args=args))
    if isawaitable(response):
        await response
    pending = set(background_tasks.running_tasks) - before
    if pending:
        await asyncio.gather(*pending)
    await asyncio.sleep(0)


async def settle(view):
    for _ in range(5):
        await asyncio.sleep(0)
    task = view._hm().task
    if task is not None:
        await task




@pytest.mark.asyncio
async def test_ranking_card_menu_has_the_five_original_items_in_order(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services, reader = make(tmp_path)
    client = Client(ui.page('/_x_ctx_rank_items'))
    try:
        with client:
            view = RankingView(services)
            view.set_active(True)
            await settle(view)
            await view.load()
            card = view.gallery.cards['123']
            assert [item['label'] for item in card.data['menu']] == MENU
            assert by_key(card, '123', 'pixiv')['href'] == 'https://www.pixiv.net/artworks/123'
            assert card.data['work_id'] == '123'
            assert view.root.props['data-testid'] == 'ranking-view'
            assert view.fetch_button.props['data-testid'] == 'ranking-fetch'
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_card_menu_packet_uses_one_listener_and_rejects_stale_epoch(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services, reader = make(tmp_path)
    reader.rows = [row(123), row(124)]
    client = Client(ui.page('/_x_ctx_rank_keys'))
    try:
        with client:
            view = RankingView(services)
            view.set_active(True)
            await view.load()
            grid = view.gallery.grid
            assert [entry.type for entry in grid._event_listeners.values()] == ['cardAction']
            epoch = grid.render_epoch
            view.render()
            assert grid.render_epoch == epoch

            reader.rows = [row(124), row(123)]
            await view.load()
            assert tuple(view.gallery.cards) == ('124', '123')
            assert grid.render_epoch != epoch
            await card_click(view, '123', 'hide', epoch=epoch)
            assert '123' in view.gallery.cards and not view.hidden_work_ids()
            await card_click(view, '123', 'hide')
            assert '123' not in view.gallery.cards and view.hidden_work_ids() == {'123'}
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_hide_removes_card_lists_it_and_restores_shared_with_recommend(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    work = RecommendationWork('123', '作品', '91', '作者')
    other = RecommendationWork('777', '別作品', '92', '別作者')
    source = type('S', (), {'load': lambda self: RecommendationSnapshot(
        sections=(('superlike', (RecommendationGroup('g', 'SuperLike', (work, other)),)),),
        unavailable=('certain', 'boosted'))})()
    services, reader = make(tmp_path, source)
    reader.rows = [row(123), row(124)]
    client = Client(ui.page('/_x_ctx_rank_hide'))
    try:
        with client:
            view = RankingView(services)
            view.set_active(True)
            await settle(view)
            await view.load()
            assert set(view.gallery.cards) == {'123', '124'}
            assert not view.manage_badge.visible
            await card_click(view, '123', 'hide')
            # 同じ非表示データ（おすすめと共有）に入る。
            assert '123' in services.recommendations.snapshot()['hidden_works']
            assert set(view.gallery.cards) == {'124'}
            assert view.manage_badge.visible and view.manage_badge.text == '1'
            assert view.manage_label.text == '出さない一覧（1件）'
            assert view.action_status.text == '次回から表示しません。'
            assert view.undo_button.visible
            assert not any(e.props.get('data-testid') == 'ranking-hidden-dialog'
                           for e in client.elements.values())
            # おすすめ側にも反映（共有）。
            rec = RecommendView(services)
            rec.active = True
            await rec.refresh()
            shown = {w.work_id for g in rec.data['sections']['superlike'] for w in g.works}
            assert shown == {'777'}
            rec.close()
            # 一覧に出る → 取り消す。
            view.open_hidden_overlay()
            rows = [n for n in view.hidden_rows.descendants()
                    if n.props.get('data-testid') == 'ranking-hidden-row-123']
            assert len(rows) == 1 and not view.hidden_empty.visible
            undo = next(n for n in view.hidden_rows.descendants()
                        if n.props.get('data-testid') == 'ranking-hidden-undo-123')
            assert any(isinstance(n, ui.label) and n.text == '作品' for n in rows[0].descendants())
            await click(undo)
            assert '123' not in services.recommendations.snapshot()['hidden_works']
            assert set(view.gallery.cards) == {'123', '124'}
            assert not view.manage_badge.visible and view.hidden_empty.visible
            assert view.action_status.text == '元に戻しました。'
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_undo_button_after_hide_and_hidden_in_recommend_filtered_from_ranking(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services, reader = make(tmp_path)
    reader.rows = [row(123), row(124)]
    client = Client(ui.page('/_x_ctx_rank_undo'))
    try:
        with client:
            view = RankingView(services)
            view.set_active(True)
            await settle(view)
            await view.load()
            await card_click(view, '124', 'hide')
            assert set(view.gallery.cards) == {'123'}
            await click(view.undo_button)
            assert set(view.gallery.cards) == {'123', '124'} and not view.undo_button.visible
            # おすすめ側で出さない→ランキングを開き直すと取り込まれる。
            state = services.recommendations.snapshot()
            services.recommendations.hide('work', '123', True, state['revision'])
            view.set_active(False)
            view.set_active(True)
            await settle(view)
            assert set(view.gallery.cards) == {'124'}
            assert view.manage_badge.text == '1'
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_hide_without_writable_store_reports_and_keeps_card(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services, _ = make(tmp_path)
    services.recommendations = RecommendationController(EmptyRecommendationSource())  # 閲覧のみ
    services.recommendations.refresh()
    client = Client(ui.page('/_x_ctx_rank_readonly'))
    try:
        with client:
            view = RankingView(services)
            view.set_active(True)
            await view.load()
            await card_click(view, '123', 'hide')
            assert set(view.gallery.cards) == {'123'}
            assert '保存先が未指定' in view.action_status.text
            view.close()
    finally:
        client.delete()
        services.close()


class FakeActions:
    def __init__(self, observed=None):
        self.cached_verified_account_id = '7'
        self.observed = observed
        self.intents = []
        self.shutdown_unverified = False

    def close(self):
        return True

    def state(self, account, kind, target):
        return NS(pending=False, unknown=False, observed=self.observed) if self.observed is not None else None

    async def verify_account(self, **kw):
        return '7'

    async def execute(self, intent, **kw):
        self.intents.append(intent)
        return NS(status='confirmed', local_warning=False)


@pytest.mark.asyncio
async def test_bookmark_item_only_adds_through_pixiv_actions_and_never_removes(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services, _ = make(tmp_path)
    services.pixiv_actions = FakeActions()
    client = Client(ui.page('/_x_ctx_rank_bm'))
    try:
        with client:
            view = RankingView(services)
            view.set_active(True)
            await view.load()
            item = by_key(view.gallery.cards['123'], '123', 'bookmark')
            assert item['enabled']
            await card_click(view, '123', item['key'])
            assert [(i.action, i.target_id, i.author_id, i.account_id) for i in services.pixiv_actions.intents] == [
                ('bookmark_add', '123', '91', '7')]
            assert view.action_status.text == 'ブックマークしました。'
            # 既に登録済みなら何も送らず、解除もしない。
            services.pixiv_actions = FakeActions(observed=True)
            view._hm().actions = None
            await card_click(view, '123', 'bookmark')
            assert services.pixiv_actions.intents == []
            assert '既に' in view.action_status.text
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_bookmark_and_queue_disabled_without_their_services(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services, _ = make(tmp_path)
    client = Client(ui.page('/_x_ctx_rank_disabled'))
    try:
        with client:
            view = RankingView(services)
            view.set_active(True)
            await view.load()
            card = view.gallery.cards['123']
            assert not by_key(card, '123', 'bookmark')['enabled']
            assert not by_key(card, '123', 'queue')['enabled']
            assert by_key(card, '123', 'hide')['enabled'] and by_key(card, '123', 'boost')['enabled']
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_queue_item_uses_existing_explicit_save_with_stable_operation(tmp_path, monkeypatch):
    from pixivvault_nicegui.explicit_queue import QueueAdmission

    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services, _ = make(tmp_path)
    accepted = []

    async def queue(work_id, operation, *, is_current, explicit_retry_id=None):
        accepted.append((work_id, operation, is_current(), explicit_retry_id))
        return QueueAdmission(NS(job_id='opaque-job', state='queued'), len(accepted) == 1, operation)

    services.managed_downloads = NS(close=lambda: None)
    services.queue_explicit_work = queue
    client = Client(ui.page('/_x_ctx_rank_queue'))
    try:
        with client:
            view = RankingView(services)
            view.set_active(True)
            await view.load()
            item = by_key(view.gallery.cards['123'], '123', 'queue')
            assert item['enabled']
            await card_click(view, '123', item['key'])
            assert view.action_status.text == 'ダウンロードキューへ積みました。'
            await card_click(view, '123', item['key'])
            assert [a[0] for a in accepted] == ['123', '123'] and accepted[0][1] == accepted[1][1]
            assert accepted[0][2] is accepted[1][2] is True
            assert accepted[0][3] is None and accepted[1][3] not in (None, accepted[0][1])
            assert view.action_status.text == '既存のキュー項目を使用します。新規追加はありません。'
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.parametrize(('change', 'expected'), [
    ('non-target-rerender', True),
    ('same-query-reload', True),
    ('selection-retargeted', False),
    ('conditions-changed', False),
    ('route-changed', False),
    ('view-closed', False),
])
def test_pending_queue_pins_logical_ranking_scope_not_render_objects(change, expected):
    from dataclasses import replace

    from pixivvault_nicegui.ranking_source import RankingItem, RankingPage, RankingQuery

    current_query = RankingQuery()
    raw = NS(work_id='1', remote_id='1', author_id='2', kind='illustration', visibility='public',
             created_at='', x_restrict=0, illustration_type=0, page_count=1, page_count_known=True)
    card = NS(work_id='1', author_id='2')
    source = NS(reader=object(), vault=None)
    view = object.__new__(RankingView)
    view.closed = False
    view.services = NS(ranking_source=source)
    view.gallery = NS(_card_artworks={'1': card}, _unavailable_works=set())
    view.query = lambda: current_query
    view.page = page = RankingPage(current_query, 1, (RankingItem(raw, rank=1),), False, '')
    allowed = view._queue_selection_current(card)
    assert allowed()

    if change == 'non-target-rerender':
        view.gallery._card_artworks = {'1': NS(**vars(card))}
    elif change == 'same-query-reload':
        view.page = replace(page, items=(RankingItem(NS(**vars(raw)), rank=7),))
        view.gallery._card_artworks = {'1': NS(**vars(card))}
    elif change == 'selection-retargeted':
        updated = NS(**{**vars(raw), 'x_restrict': 1})
        view.page = replace(page, items=(RankingItem(updated, rank=1),))
    elif change == 'conditions-changed':
        current_query = RankingQuery(mode='weekly')
        view.page = replace(page, query=current_query)
    elif change == 'route-changed':
        view.page = replace(page, route='borrowed')
    else:
        view.closed = True
    assert allowed() is expected


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['default', 'retry_txt', 'no_writer', 'changed_author',
                                  'managed_stop', 'process_stop', 'change_format', 'pending',
                                  'replay_during_stop'])
async def test_novel_card_queues_only_the_selected_novel(tmp_path, monkeypatch, mode):
    from pixivvault_nicegui.managed_novel_jobs import PinnedNovelSource
    from test_managed_download_services import terminal

    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    reader = Reader()
    reader.close = lambda: None
    reader.get_novel_ranking = lambda **kwargs: [dict(
        id='123', user_id='98', title='小説', user_name='作者', rank=1,
        bookmark_count=10, tag_a=[], url='https://i.pximg.net/cover.jpg',
        restrict='0', x_restrict='0', ai_type='1')]
    reads = []

    def payload(wid, aid):
        reads.append((wid, aid))
        if mode == 'retry_txt' and len(reads) == 1:
            raise OSError('fixture failure')
        return dict(id=wid, userId=aid, userName='作者', title='小説', content='本文')

    reader.get_novel_payload = payload
    options = {} if mode == 'no_writer' else dict(
        novel_fixture_root=tmp_path / 'novels', novel_fixture_source=PinnedNovelSource(reader, {}))
    services = ApplicationServices(live_client=reader, pixiv_download_root=tmp_path / 'managed',
                                   preferences_root=tmp_path / 'prefs', **options)
    if mode == 'retry_txt':
        services.preferences.update({'novel_save_format': 'txt'},
                                    expected_revision=services.preferences.snapshot().revision)
    services.ranking_source = RankingSource(reader)
    services.acquire_ranking_images = lambda records: Pin(records)
    client = Client(ui.page('/_ranking_novel_queue_' + mode))
    try:
        with client, closing(RankingView(services)) as view:
            view.content.set_value('novel')
            view.set_active(True)
            await view.load()
            work_id = 'novel:123'
            link = by_key(view.gallery.cards[work_id], work_id, 'pixiv')
            assert link['enabled'] and link['href'] == 'https://www.pixiv.net/novel/show.php?id=123'
            enabled = by_key(view.gallery.cards[work_id], work_id, 'queue')['enabled']
            if mode == 'no_writer':
                assert not enabled
                await card_click(view, work_id, 'queue')
                assert not services.static_jobs.snapshot() and not reads
                return
            assert enabled
            if mode in ('managed_stop', 'process_stop'):
                from pixivvault_nicegui.acquisition_stop import RemoteRateStopped
                from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopGate, ManagedNetworkStopped
                from pixivvault_nicegui.managed_novel_jobs import NovelJobIntent
                from pixivvault_nicegui.ui.network_stop_message import PROCESS_RATE_STOP_MESSAGE, FORBIDDEN_NOTICE

                if mode == 'managed_stop':
                    gate = ManagedNetworkStopGate(tmp_path / 'stop' / 'gate.sqlite3')
                    gate.trip(403)
                    monkeypatch.setattr(services, 'managed_network_stop', gate)
                    expected, message = ManagedNetworkStopped, FORBIDDEN_NOTICE
                else:
                    monkeypatch.setattr(services, '_request_retry', NS(_rate_stopped=True))
                    expected, message = RemoteRateStopped, PROCESS_RATE_STOP_MESSAGE
                await card_click(view, work_id, 'queue')
                assert view.action_status.text == message
                with pytest.raises(expected):
                    services.enqueue_novel_export(NovelJobIntent('123', '98'), 'direct')
                assert not services.novel_jobs.jobs.accepted_operations() and not reads
                return
            if mode == 'pending':
                def fail_activation(*args):
                    raise OSError('fixture publication failure')
                monkeypatch.setattr(services.novel_jobs, '_activate', fail_activation)
            if mode == 'changed_author':
                from dataclasses import replace
                item, = view.page.items
                changed = replace(item, record=replace(item.record, author_id='99'))
                view.page = replace(view.page, items=(changed,))
                await card_click(view, work_id, 'queue')
                assert not services.jobs.snapshot() and not reads
                return
            await card_click(view, work_id, 'queue')
            assert view.action_status.text == 'ダウンロードキューへ積みました。'
            job, = services.novel_jobs.jobs.snapshot()
            fmt = 'TXT' if mode == 'retry_txt' else 'EPUB'
            assert (job.kind, job.target_id) == ('novel-export', '123:' + fmt)
            if mode == 'pending':
                jobs = services.novel_jobs.jobs
                await asyncio.to_thread(terminal, jobs, job.job_id, 'error')
                assert services.novel_jobs._journal['jobs'][job.job_id]['pending']
                operation, = jobs.operation_ids(job.job_id)
                await card_click(view, work_id, 'queue')
                assert view.action_status.text == '既存のキュー項目は失敗または停止済みです。キューを確認してください。'
                assert view._card_actions()._save_operations[work_id] == operation
                assert jobs.operation_count == 1 and reads == [('123', '98')]
                return
            if mode == 'retry_txt':
                await asyncio.to_thread(terminal, services.novel_jobs.jobs, job.job_id, 'error')
                await card_click(view, work_id, 'queue')
                job, failed = services.novel_jobs.jobs.snapshot()
                assert failed.state == 'error'
            await asyncio.to_thread(terminal, services.novel_jobs.jobs, job.job_id)
            assert services.novel_jobs.current('123', fmt).author_id == '98'
            if mode == 'default':
                from pixivvault_nicegui.ui.job_views import QueueView
                with closing(QueueView(services)) as queue:
                    assert job.job_id in queue.rows
            if mode == 'change_format':
                services.preferences.update({'novel_save_format': 'txt'},
                                            expected_revision=services.preferences.snapshot().revision)
            if mode == 'replay_during_stop':
                monkeypatch.setattr(services, '_request_retry', NS(_rate_stopped=True))
            await card_click(view, work_id, 'queue')
            assert view.action_status.text == '既存のキュー項目を使用します。新規追加はありません。'
            count = 2 if mode == 'retry_txt' else 1
            assert len(services.novel_jobs.jobs.snapshot()) == count
            assert reads == [('123', '98')] * count
            assert not services.static_jobs.snapshot()
    finally:
        client.delete()
        await asyncio.to_thread(services.close)


@pytest.mark.asyncio
async def test_ranking_queue_accepts_new_save_after_previous_job_fails(tmp_path, monkeypatch):
    from test_f37_library_bulk_download import DetailSource
    from test_managed_download_services import terminal

    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    source = DetailSource()
    source.fail_images = True
    managed_root = tmp_path / 'managed'
    services = ApplicationServices(live_client=source, pixiv_download_root=managed_root)
    reader = Reader()
    reader.rows = [row(202)]
    services.ranking_source = RankingSource(reader)
    services.acquire_ranking_images = lambda records: Pin(records)
    client = Client(ui.page('/_x_ctx_rank_retry'))
    try:
        await services.refresh_bookmark_cache()
        source.detail = services.download_candidates()[0]
        with client, closing(RankingView(services)) as view:
            view.set_active(True)
            await view.load()
            await card_click(view, '202', 'queue')
            failed, = services.static_jobs.snapshot()
            await asyncio.to_thread(terminal, services.static_jobs, failed.job_id, 'error')
            assert not services.managed_downloads.saved_receipts()

            source.fail_images = False
            await card_click(view, '202', 'queue')
            retried, previous = services.static_jobs.snapshot()
            assert previous.job_id == failed.job_id and previous.state == 'error'
            result = await asyncio.to_thread(terminal, services.static_jobs, retried.job_id)
            assert result.done == result.total == 2
            assert view.action_status.text == 'ダウンロードキューへ積みました。'
            saved, = services.managed_downloads.saved_receipts()
            assert saved[0] == result.result
    finally:
        client.delete()
        await asyncio.to_thread(services.close)

    with closing(ApplicationServices(live_client=DetailSource(), pixiv_download_root=managed_root)) as reopened:
        receipt, = reopened.managed_downloads.saved_receipts()
        assert receipt == saved


@pytest.mark.asyncio
async def test_boost_author_registers_in_shared_recommend_boost_list(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services, _ = make(tmp_path)
    client = Client(ui.page('/_x_ctx_rank_boost'))
    try:
        with client:
            view = RankingView(services)
            view.set_active(True)
            await view.load()
            await card_click(view, '123', 'boost')
            assert dict(services.recommendations.snapshot()['boosted']).get('91') == '作者'
            assert view.action_status.text == '「作者」をもっと見るに追加しました。'
            view.close()
    finally:
        client.delete()
        services.close()
