"""Headless regressions for the six selected findings."""

import asyncio
from threading import Event
from types import SimpleNamespace

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.external_vault_transport import ShaftTransport
from pixivvault_nicegui.job_service import JobAdmissionDeferred, JobService
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopGate, _display_stop_turn
from pixivvault_nicegui.media_jobs import MediaJobs
from pixivvault_nicegui.premium_read import unavailable_message
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.job_views import QueueView
from pixivvault_nicegui.ui.library_view import LibraryView
from pixivvault_nicegui.ui.network_stop_message import refusal_message
from pixivvault_nicegui.ui.personal_ranking_view import PersonalRankingView
from pixivvault_nicegui.ui.recommend_view import RecommendView
from pixivvault_nicegui.ui.shell import DemoShell
from pixivvault_nicegui.ui.view_history_view import ViewHistoryView

from test_managed_download_services import FakeSource
from test_recommend_refusal_20261217 import make_controller, refusal
from test_uc036_037_queue_order import _order_event
from z_learning_support_20261118 import open_discovery_view


@pytest.mark.parametrize('reopen', [False, True])
async def test_personal_header_observes_stop_off_loop(tmp_path, monkeypatch, reopen):
    gate = ManagedNetworkStopGate(tmp_path / 'personal-stop.sqlite')
    gate.trip(403)
    entered, release = Event(), Event()
    inspecting = Event()

    def hold_display():
        with _display_stop_turn():
            entered.set()
            assert release.wait(4)

    def forbidden_request(*args, **kwargs):
        pytest.fail('header poll attempted a request')

    transport = ShaftTransport(forbidden_request, local_constants=SimpleNamespace())
    transport._pixiv_stop_bound = True
    transport._pixiv_shared_stop = SimpleNamespace(gate=gate, _check_owner=inspecting.set)
    status = dict(open=True, mode='nana7mi', transport_available=True, oauth_review_required=False)
    vault = SimpleNamespace(transport=None, status=lambda: status, ranking_preferences=dict,
                            save_ranking_preferences=lambda *args: None)
    services = ApplicationServices(1)
    services.external_vault = vault
    client = Client(ui.page(f'/_findings_personal_{reopen}'))
    view, observation = None, None
    display = asyncio.create_task(asyncio.to_thread(hold_display))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        with client:
            view = PersonalRankingView(services)
            monkeypatch.setattr(view, '_start_context_refresh', lambda: None)
            view.set_active(True)
            view.add_tag('cat')
            vault.transport = transport
            shell = SimpleNamespace(closed=False, services=services, personal_view=view,
                                    borrow_switch=ui.switch(), borrow_dialog=None, library=None)
            DemoShell.sync_borrow(shell)
            observation = view._stop_observation_task
            assert await asyncio.to_thread(inspecting.wait, 2)
            assert not observation.done()
            assert shell.borrow_switch.value
            DemoShell.sync_borrow(shell)
            assert view._stop_observation_task is observation
            if reopen:
                view.set_active(False)
                view.set_active(True)
            release.set()
            await asyncio.wait_for(observation, 3)
            stopped = unavailable_message('pixiv-network-stopped')
            if reopen:
                assert view._network_stop_notice is None
                DemoShell.sync_borrow(shell)
                await asyncio.wait_for(view._stop_observation_task, 3)
            assert view.access_notice.text == stopped
            assert not view.fetch_button.enabled

            transport._pixiv_shared_stop.gate = ManagedNetworkStopGate(tmp_path / 'clear-stop.sqlite')
            DemoShell.sync_borrow(shell)
            await asyncio.wait_for(view._stop_observation_task, 3)
            assert not view.access_notice.text and view.fetch_button.enabled
    finally:
        release.set()
        await display
        if view is not None:
            view.close()
            if view._stop_observation_task is not None:
                await asyncio.gather(view._stop_observation_task, return_exceptions=True)
        client.delete()
        services.external_vault = None
        services.close()


@pytest.mark.parametrize('fails', [False, True])
async def test_learning_stale_manual_fetch_restores_reopened_controls(tmp_path, monkeypatch, fails):
    view, _, discovery, cleanup = await open_discovery_view(tmp_path, monkeypatch, route=f'/_findings_learning_{fails}')
    entered, release = asyncio.Event(), asyncio.Event()
    old_state, old_notice = view.state, view._notice

    async def fetch_candidates(*, is_current):
        assert is_current()
        entered.set()
        await release.wait()
        assert not is_current()
        if fails:
            raise refusal('403')
        return SimpleNamespace(artworks=('stale',), failed=True, nothing_and_failed=False)

    monkeypatch.setattr(discovery, 'fetch_candidates', fetch_candidates)
    task = asyncio.create_task(view.fetch_discovery())
    try:
        await asyncio.wait_for(entered.wait(), 3)
        view.set_active(False)
        view.set_active(True)
        assert not view.fetch_button.enabled and not view.reload_button.enabled
        release.set()
        await asyncio.wait_for(task, 3)
        assert view.fetch_button.enabled and view.reload_button.enabled
        assert view.state is old_state and view._notice == old_notice and not view._stop_notice
        assert not view._refill.last_failed
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await cleanup()


async def test_queue_arrow_boundaries_match_media_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())

    def runner(*args):
        pytest.fail('queue fixture should remain queued')

    def defer(job):
        raise JobAdmissionDeferred()

    illustr = JobService(runner, tmp_path / 'illust.sqlite', dispatch_admission=defer)
    novels = JobService(runner, tmp_path / 'novel.sqlite', dispatch_admission=defer)
    client = Client(ui.page('/_findings_queue'))
    view = None
    try:
        first = illustr.enqueue('pixiv-illust', '101')
        last = illustr.enqueue('pixiv-illust', '102')
        only = novels.enqueue('novel-export', '201')
        with client:
            view = QueueView(SimpleNamespace(jobs=MediaJobs(illustr, novels), artworks=(), queue_log=None))
            for job, directions in ((first, (False, True)), (last, (True, False)), (only, (False, False))):
                controls = view.rows[job.job_id]['order_buttons']
                assert (controls['move_up'].enabled, controls['move_down'].enabled) == directions
            await view._action_event(_order_event(view, last.job_id, 'move_up'))
            assert [job.job_id for job in reversed(illustr.snapshot())] == [last.job_id, first.job_id]
            assert [job.job_id for job in novels.snapshot()] == [only.job_id]
            assert not view.rows[last.job_id]['order_buttons']['move_up'].enabled
    finally:
        if view is not None:
            view.close()
        client.delete()
        illustr.close()
        novels.close()


@pytest.mark.parametrize('reopen', [False, True])
async def test_history_read_failure_blocks_old_export_and_clear(monkeypatch, reopen):
    saved = [dict(work_id='101', title='old snapshot', open_count=1)]
    fetched = saved
    downloads, cleared = [], []

    async def history():
        if fetched is None:
            if reopen:
                view.hide()
                await view.open()
            raise OSError('fixture read failure')
        return fetched

    async def clear(rows):
        cleared.append(rows)

    monkeypatch.setattr(ui.download, 'content', lambda data, name: downloads.append(data))
    client = Client(ui.page(f'/_findings_history_{reopen}'))
    with client:
        parent = SimpleNamespace(services=SimpleNamespace(), root=ui.column(), active=True)
        view = ViewHistoryView(parent, SimpleNamespace(view_history=history, clear_view_history=clear))
        try:
            await view.open()
            view.confirm.set_value('1')
            assert view.clear_button.enabled and view.export_button.enabled
            fetched = None
            await view.refresh()
            view.confirm.set_value('1')
            assert '最新の履歴を読めません' in view.notice.text
            assert view.rows == saved
            assert not view.clear_button.enabled and not view.export_button.enabled
            await view.clear()
            view.export()
            assert not cleared and not downloads
            fetched = [dict(work_id='202', title='current snapshot', open_count=1)]
            await view.refresh()
            assert view.confirm.value == '' and view.export_button.enabled
            view.export()
            assert b'current snapshot' in downloads[0] and b'old snapshot' not in downloads[0]
            view.confirm.set_value('1')
            await view.clear()
            assert cleared == [fetched]
        finally:
            view.close()
            client.delete()


@pytest.mark.parametrize('kind', ['403', 'unknown'])
async def test_recommend_keeps_refusal_after_refresh_and_local_save(kind, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    controller, fetch = make_controller(kind)
    services = ApplicationServices(1)
    services.recommendations = controller
    client = Client(ui.page(f'/_findings_recommend_{kind}'))
    view = None
    try:
        with client:
            view = RecommendView(services)
            view.active = True
            await view.refresh()
            await view.update()
            message = refusal_message(refusal(kind))
            assert not view.update_button.enabled and message in view.notice.text
            calls = tuple(fetch.calls)
            await view.refresh()
            assert message in view.notice.text and '保存済み結果を読み込みました' in view.notice.text
            assert not view.update_button.enabled
            assert await view._change(controller.snapshot, saved_message='専用設定に保存しました。')
            assert message in view.notice.text and '専用設定に保存しました' in view.notice.text
            assert not view.update_button.enabled and tuple(fetch.calls) == calls
    finally:
        if view is not None:
            view.close()
        client.delete()
        services.close()


@pytest.mark.parametrize('kind', ['403', '429', 'unknown', 'busy', 'ordinary'])
async def test_bookmark_manual_refresh_shows_refusal_and_keeps_cache(kind, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    reader = FakeSource()
    reader._verified_identity = '12'
    reader.fail_images = True
    services = ApplicationServices(live_client=reader)
    client = Client(ui.page(f'/_findings_bookmark_{kind}'))
    view = None
    try:
        await services.refresh_bookmark_cache()
        cache = services.bookmark_remote_snapshot()
        assert cache
        attempts = []

        def fail(*args, **kwargs):
            attempts.append(True)
            raise refusal(kind)

        monkeypatch.setattr(reader, 'get_bookmarked_works', fail)
        with client:
            view = LibraryView(services, navigation_view='bookmarks', opening_bookmarks=True)
            assert view.bookmarks.cards
            view.refresh_bookmarks()
            async with asyncio.timeout(4):
                while view._bookmark_refreshing:
                    await asyncio.sleep(.01)
            message = view.bookmarks.message.text
            assert attempts and view.bookmark_state.remote_cache == cache and view.bookmarks.cards
            if kind == 'ordinary':
                assert '再読込できます' in message
            else:
                assert refusal_message(refusal(kind)) in message
                assert '再読込できます' not in message
    finally:
        if view is not None:
            view.close()
        client.delete()
        services.close()
