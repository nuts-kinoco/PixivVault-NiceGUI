"""Actual NiceGUI controls, synthetic fetch, no browser/server/API startup."""
import asyncio
from threading import Event
from nicegui import Client,ui
import pytest
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ranking_source import RankingSource
from pixivvault_nicegui.ui.ranking_view import RankingView
from test_ranking_source import Reader,row

class Pin:
    def __init__(self,records):self.records=records;self.closed=False
    def url(self,wid,page=0,variant='view'):return f'/media/{wid}/{page}/{variant}.png'
    def can_open(self,wid):return True
    def needs_metadata(self,wid):return False
    def close(self):self.closed=True

def setup():
    services=ApplicationServices(1);reader=Reader();services.ranking_source=RankingSource(reader);pins=[]
    def acquire(records):
        pin=Pin(records);pins.append(pin);return pin
    services.acquire_ranking_images=acquire
    return services,reader,pins


@pytest.mark.asyncio
async def test_manual_date_is_drafted_in_calendar_until_applied():
    services, _, _ = setup()
    client = Client(ui.page('/_ranking_date_draft'))
    try:
        with client:
            view = RankingView(services)
            view.active = True
            assert not any(e.props.get('data-testid') == 'ranking-date' for e in view.root.descendants())
            view.open_calendar()
            token = view._calendar_token
            field = next(e for e in view.calendar_dialog.descendants()
                         if e.props.get('data-testid') == 'ranking-date')
            field.set_value('20070230')
            view._submit_calendar_text(token, field)
            assert view.calendar_dialog.value and view.query().date is None
            assert field.props.get('error')
            field.set_value('20070102')
            view._dismiss_calendar(token)
            view._submit_calendar_text(token, field)
            assert view.query().date is None
            view.open_calendar()
            field = next(e for e in view.calendar_dialog.descendants()
                         if e.props.get('data-testid') == 'ranking-date')
            field.set_value('20070102')
            view._submit_calendar_text(view._calendar_token, field)
            assert view.calendar_dialog is None
            assert view.query().date == '20070102'
            assert view.date_button.text == '2007-01-02…'
            task = view._condition_task
            view.close()
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['monthly', 'rookie'])
async def test_unsupported_r18_explanation_survives_successful_period_fetch(mode):
    services,reader,pins=setup();client=Client(ui.page('/_ranking_r18_reason_'+mode))
    try:
        with client:
            view=RankingView(services);view.set_active(True)
            # Unit-test the settled, successful response without scheduling a
            # second concurrent synthetic request from the select callback.
            view._syncing_controls=True
            view.mode.set_value(mode)
            view._syncing_controls=False
            view.changed(refresh=False)
            assert not view.r18.enabled
            await view.load()
            assert view.page.query.mode==mode
            assert 'R-18 指定を利用できません' in view.notice.text
            assert len(pins)==1 and not pins[0].closed
            view.close()
    finally:
        client.delete();services.close()

@pytest.mark.asyncio
async def test_empty_append_sort_refresh_keep_control_lifetime():
    services,reader,pins=setup();client=Client(ui.page('/_ranking_unit'))
    try:
        with client:
            view=RankingView(services);view.set_active(True)
            assert reader.calls==[]
            await view.load()
            first=view.gallery.cards['123'];more=view.gallery.more_button
            assert not more.is_deleted and view.gallery.more_cell.visible
            reader.rows=[row(124)]
            await view.load(append=True)
            assert view.gallery.cards['123'] is first and len(view.gallery.cards)==2
            assert pins[0].closed and not pins[-1].closed
            view.sort.set_value('view_count');view.render()
            assert not view.gallery.more_button.is_deleted
            reader.rows=[]
            await view.load(append=True)
            assert view.page.exhausted and not view.gallery.more_cell.visible
            await view.load()
            assert view.gallery.state.total_count==0 and view.gallery.empty.visible
            assert view.gallery.more_button.enabled
            view.close()
            assert pins[-1].closed
    finally:
        client.delete();services.close()

@pytest.mark.asyncio
async def test_stale_and_closed_results_do_not_publish_images():
    services,reader,pins=setup();client=Client(ui.page('/_ranking_stale'))
    entered,release=Event(),Event()
    original=reader.get_ranking
    def delayed(**kwargs):
        entered.set();assert release.wait(5);return original(**kwargs)
    reader.get_ranking=delayed
    try:
        with client:
            view=RankingView(services);view.set_active(True)
            task=asyncio.create_task(view.load())
            assert await asyncio.to_thread(entered.wait,5)
            view.changed();release.set();await task
            assert pins==[] and view.page is None and not view.busy
            entered.clear();release.clear()
            task=asyncio.create_task(view.load())
            assert await asyncio.to_thread(entered.wait,5)
            view.close();release.set();await task
            assert pins==[] and view.closed
    finally:
        release.set();client.delete();services.close()

@pytest.mark.asyncio
async def test_render_failure_releases_unadopted_catalog():
    services,reader,pins=setup();client=Client(ui.page('/_ranking_failure'))
    try:
        with client:
            view=RankingView(services);view.set_active(True)
            def fail():raise RuntimeError('synthetic render fault')
            view.render=fail
            await view.load()
            assert len(pins)==1 and pins[0].closed and view.pin is None
            assert not view.busy and view.fetch_button.enabled
    finally:client.delete();services.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('close_after_select', [False, True])
async def test_delayed_metadata_cannot_replace_newer_selection_or_reopen_closed_view(monkeypatch, close_after_select):
    import pixivvault_nicegui.ui.ranking_view as ranking_module
    services,reader,pins=setup();reader.rows=[row(123),row(124)]
    client=Client(ui.page('/_ranking_late_metadata'))
    entered,release=Event(),Event();tasks=[];create=asyncio.create_task
    monkeypatch.setattr(ranking_module.asyncio, 'create_task', lambda coro: tasks.append(create(coro)) or tasks[-1])
    try:
        with client:
            view=RankingView(services);view.set_active(True);await view.load()
            pin=pins[-1]
            pin.needs_metadata=lambda wid:wid=='123'
            def prepare(wid):
                entered.set();assert release.wait(5)
                return next(a for a in view.gallery.state.artworks if a.work_id==wid)
            pin.prepare_artwork=prepare
            view.gallery.open('123')
            assert await asyncio.to_thread(entered.wait,5)
            view.gallery.open('124')
            assert view.gallery.state.selected_artwork.work_id=='124'
            if close_after_select:view.gallery.close_viewer()
            release.set();await tasks[-1]
            if close_after_select:assert not view.gallery.state.viewer_open
            else:assert view.gallery.state.selected_artwork.work_id=='124'
    finally:
        release.set();client.delete();services.close()


@pytest.mark.asyncio
async def test_same_ranking_query_keeps_pending_metadata_open():
    services, reader, pins = setup()
    reader.rows = [row(123)]
    client = Client(ui.page('/_ranking_pending_search'))
    entered, release = Event(), Event()
    tasks = set()
    try:
        with client:
            view = RankingView(services)
            view.set_active(True)
            await view.load()
            pin = pins[-1]
            pin.needs_metadata = lambda _: True

            def prepare(work_id):
                entered.set()
                assert release.wait(5)
                return next(art for art in view.gallery.state.artworks if art.work_id == work_id)

            pin.prepare_artwork = prepare
            before = asyncio.all_tasks()
            view.gallery.open('123')
            tasks = asyncio.all_tasks() - before
            assert await asyncio.to_thread(entered.wait, 5)
            view.gallery.search(view.gallery.state.query)
            pin.needs_metadata = lambda _: False
            release.set()
            await asyncio.gather(*tasks)
            assert view.gallery.state.selected_id == '123'
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_validated_ranking_cards_publish_while_preference_read_is_pending(monkeypatch):
    services, reader, pins = setup()
    client = Client(ui.page('/_ranking_media_before_preferences'))
    entered, release = Event(), Event()

    def read_preferences():
        entered.set()
        assert release.wait(5)

    try:
        with client:
            view = RankingView(services)
            view.set_active(True)
            monkeypatch.setattr(view, '_rebuild_preferred', read_preferences)
            pending = asyncio.create_task(view.load())
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                assert list(view.gallery.cards) == ['123']
                assert view.gallery.cards['123'].data['src'].startswith('/media/')
                assert pins and not pins[0].closed
            finally:
                release.set()
                await pending
                view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_ranking_borrow_failure_has_no_route_choice_buttons():
    from pixivvault_nicegui.premium_read import BorrowedReadUnavailable
    services, _, _ = setup()
    client = Client(ui.page('/_ranking_borrow_notice_only'))
    try:
        with client:
            view = RankingView(services)
            def fail(*args, **kwargs):
                raise BorrowedReadUnavailable('busy', may_use_own=True)
            services.ranking_source.fetch = fail
            view.active = True
            await view.load()
            assert view.notice.text == BorrowedReadUnavailable('busy').message()
            buttons = [e for e in view.root.descendants() if isinstance(e, ui.button)]
            assert not any(e.text in ('借用で再試行', '今回だけ自分の Cookie で開く') for e in buttons)
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_borrowed_ranking_view_cancels_pre_send_after_conditions_change():
    from threading import Event
    from pixivvault_nicegui.request_policy import request_checkpoint
    from test_premium_borrow_routes import ConfiguredPremium

    services, reader, pins = setup()
    entered, release = Event(), Event()
    sends = []

    class PendingRank(ConfiguredPremium):
        def ranking(self, **kwargs):
            entered.set()
            assert release.wait(5)
            request_checkpoint()
            sends.append(kwargs)
            return {'illusts': []}

    services.ranking_source.vault = PendingRank()
    client = Client(ui.page('/_ranking_borrow_pre_send'))
    try:
        with client:
            view = RankingView(services)
            view.active = True
            pending = asyncio.create_task(view.load())
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                view.set_active(False)
            finally:
                release.set()
                await pending
            assert not sends and not reader.calls and view.page is None
            view.close()
    finally:
        client.delete()
        services.close()

@pytest.mark.asyncio
@pytest.mark.parametrize('fail', [False, True])
async def test_empty_ranking_is_hidden_while_followup_response_is_pending(fail):
    services, reader, _ = setup()
    reader.rows = []
    client = Client(ui.page(f'/_ranking_pending_empty_{fail}'))
    started = asyncio.Event()
    release = Event()
    task = None
    try:
        with client:
            view = RankingView(services)
            view.active = True
            await view.load()
            assert view.gallery.empty.visible and '該当' in view.gallery.empty.text
            previous = reader.get_ranking
            loop = asyncio.get_running_loop()

            def hold(**kwargs):
                loop.call_soon_threadsafe(started.set)
                assert release.wait(5)
                if fail:
                    raise RuntimeError('synthetic failure')
                return previous(**kwargs)

            reader.get_ranking = hold
            task = asyncio.create_task(view.load())
            await asyncio.wait_for(started.wait(), 5)
            assert view.notice.text == '取得中…'
            assert not view.gallery.empty.visible
            release.set()
            await task
            assert view.gallery.empty.visible
            assert '前の一覧を保持' in view.notice.text if fail else '0 件' in view.notice.text
    finally:
        release.set()
        if task is not None:
            await task
        client.delete()
        services.close()


@pytest.mark.parametrize('mode', ['daily', 'weekly', 'monthly', 'rookie'])
async def test_official_ranking_shows_fetch_time_on_confirmed_result(mode, monkeypatch):
    from datetime import datetime
    from pixivvault_nicegui.ui import ranking_view

    services, _, _ = setup()
    client = Client(ui.page('/_ranking_fetch_time'))
    monkeypatch.setattr(ranking_view, 'datetime', type('Clock', (datetime,), {
        'now': staticmethod(lambda: datetime(2026, 12, 5, 9, 7)),
    }))
    try:
        with client:
            view = RankingView(services)
            view.active = True
            view._syncing_controls = True
            view.mode.set_value(mode)
            view._syncing_controls = False
            await view.load()
            assert '取得時刻: 09:07' in view.notice.text
    finally:
        client.delete()
        services.close()


async def test_public_ranking_keeps_official_numbers_after_hiding_and_sorting(monkeypatch):
    services, reader, _ = setup()
    reader.rows = [row(123), dict(row(124), rank=3, view_count=90), dict(row(125), rank=7)]
    client = Client(ui.page('/_ranking_official_numbers'))
    hidden = set()
    try:
        with client:
            view = RankingView(services)
            view.active = True
            monkeypatch.setattr(view, 'hidden_work_ids', lambda: frozenset(hidden))
            await view.load()
            hidden.add('123')
            view.render()
            view.sort.set_value('view_count')
            assert list(view.gallery.cards) == ['124', '125']
            assert [card.data['rank'] for card in view.gallery.cards.values()] == ['#3', '#7']
    finally:
        client.delete()
        services.close()


async def test_ranking_loading_does_not_show_a_previous_empty_result_count():
    services, reader, _ = setup()
    reader.rows = []
    client = Client(ui.page('/_ranking_loading_after_empty'))
    entered, release = Event(), Event()
    fetch = reader.get_ranking

    def delayed(**query):
        entered.set()
        assert release.wait(5)
        return fetch(**query)

    try:
        with client:
            view = RankingView(services)
            view.active = True
            await view.load()
            assert view.gallery.counter.visible and view.gallery.empty.visible
            reader.get_ranking = delayed
            task = asyncio.create_task(view.load())
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                assert view.notice.text == '取得中…'
                assert not view.gallery.empty.visible
                assert not view.gallery.counter.visible
            finally:
                release.set()
                await task
            assert view.gallery.counter.visible and view.gallery.empty.visible
    finally:
        client.delete()
        services.close()


@pytest.mark.parametrize('missing', [None, 0])
async def test_official_ranking_does_not_label_a_missing_rank_as_first(missing):
    services, reader, _ = setup()
    reader.rows = [dict(row(123), rank=missing, view_count=5), dict(row(124), rank=1, view_count=90)]
    client = Client(ui.page('/_ranking_unknown_rank'))
    try:
        with client:
            view = RankingView(services)
            view.active = True
            await view.load()
            assert list(view.gallery.cards) == ['123', '124']
            assert view.gallery.cards['123'].data['rank'] == ''
            assert view.gallery.cards['124'].data['rank'] == '#1'
            view.sort.set_value('view_count')
            assert list(view.gallery.cards) == ['124', '123']
            assert view.gallery.cards['124'].data['rank'] == '#1'
            assert view.gallery.cards['123'].data['rank'] == ''
    finally:
        client.delete()
        services.close()


@pytest.mark.parametrize('outcome', ['failed-refresh', 'empty-append', '404-append', 'duplicate-append', 'hidden-append'])
async def test_ranking_retains_the_previous_fetch_time_without_new_results(outcome, monkeypatch):
    from datetime import datetime
    from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected
    from pixivvault_nicegui.ui import ranking_view

    services, reader, _ = setup()
    client = Client(ui.page('/_ranking_retained_fetch_time'))
    minute = 7
    monkeypatch.setattr(ranking_view, 'datetime', type('Clock', (datetime,), {
        'now': staticmethod(lambda: datetime(2026, 12, 5, 9, minute)),
    }))
    try:
        with client:
            view = RankingView(services)
            view.active = True
            await view.load()
            assert '取得時刻: 09:07' in view.notice.text

            minute = 8
            if outcome == 'failed-refresh':
                reader.failure = HTTPStatusRejected(503)
            elif outcome == '404-append':
                reader.failure = HTTPStatusRejected(404)
            elif outcome == 'empty-append':
                reader.rows = []
            elif outcome == 'hidden-append':
                monkeypatch.setattr(view, 'hidden_work_ids', lambda: frozenset({'126'}))
                reader.rows = [dict(row(126), rank=3)]
            await view.load(append=outcome != 'failed-refresh')

            assert list(view.gallery.cards) == ['123']
            assert '取得時刻: 09:07' in view.notice.text
            if outcome == 'failed-refresh':
                assert '前の一覧を保持' in view.notice.text
            elif outcome in ('empty-append', '404-append'):
                assert 'これ以上のページはありません' in view.notice.text
            elif outcome == 'hidden-append':
                assert view.page.page == 2 and not view.page.exhausted
                assert [item.record.work_id for item in view.page.items] == ['123', '126']

            reader.failure = None
            reader.rows = [row(124)]
            minute = 9
            await view.load()
            assert '取得時刻: 09:09' in view.notice.text
            assert list(view.gallery.cards) == ['124']

            reader.rows = [dict(row(125), rank=2)]
            minute = 10
            await view.load(append=True)
            assert '取得時刻: 09:10' in view.notice.text
            assert list(view.gallery.cards) == ['124', '125']
    finally:
        client.delete()
        services.close()
