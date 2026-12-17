"""Headless regressions for bounded stop observation and displayed revisions."""
import asyncio
from time import monotonic
from types import SimpleNamespace

from nicegui import Client, ui
import pytest

from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateBusy
from pixivvault_nicegui.managed_novel_jobs import PinnedNovelSource
from pixivvault_nicegui.ranking_source import RankingPage, RankingSource
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.network_stop_message import stop_message
from pixivvault_nicegui.ui.novel_save_view import NovelDownloadView
from pixivvault_nicegui.ui.ranking_view import RankingView
from pixivvault_nicegui.ui.ugoira_view import UgoiraDownloadView
from test_managed_library_refresh_20261218 import managed, record, tick
from test_review_u_gate import BookmarkReader, URL, observe_busy, shared_reader
from test_save_gate_contention import hold_gate


def finished(services):
    # Publish the real completion signal without creating an image fixture.
    services._managed_job_finished(SimpleNamespace(state='done'))


async def test_library_image_failure_does_not_acknowledge_revision(managed, monkeypatch):
    services, _, client, _, view = managed
    acquire = services.acquire_library_images

    def fail():
        raise OSError('image provider unavailable')

    with client:
        finished(services)
        monkeypatch.setattr(services, 'acquire_library_images', fail)
        await tick(view)
        assert services.managed_library_revision == 1
        assert view.refresh_error
        assert view._managed_save_seen == 0
        assert view._managed_save_failed == 1
        monkeypatch.setattr(services, 'acquire_library_images', acquire)
        view.set_active(False)
        view.set_active(True)
        await tick(view)
        assert view._managed_save_seen == 1
        assert not view.refresh_error


@pytest.mark.parametrize('mode', ['manual', 'explicit', 'reopen'])
async def test_library_successful_refresh_acks_revision(managed, monkeypatch, mode):
    services, _, client, _, view = managed
    finished(services)
    with client:
        if mode == 'manual':
            await view.refresh_from_disk()
        else:
            if mode == 'reopen':
                view.set_active(False)
            await services.refresh_library_snapshot()
            if mode == 'reopen':
                view.set_active(True)
            else:
                view.explicit_save_refreshed()
        assert view._managed_save_seen == 1

        async def redundant_read(**_):
            pytest.fail('timer repeated a successfully displayed revision')

        monkeypatch.setattr(services, 'refresh_library_snapshot', redundant_read)
        await tick(view)


async def test_library_deferred_refresh_acks_only_after_viewer_close(managed):
    services, _, client, _, view = managed
    finished(services)
    with client:
        view._viewer_state.selected_id = '202'
        view._viewer_state.resolve_selected_artwork(record('202').as_artwork())
        await tick(view)
        assert services.managed_library_revision == 1
        assert view._managed_save_seen == 0
        assert view._reload_after_viewer or view._bookmark_projection_pending
        view.close_viewer(restore_focus=False)
        assert view._managed_save_seen == 1


async def test_ranking_busy_observation_ends_and_reopen_rechecks(monkeypatch):
    services = ApplicationServices(1)
    services.ranking_source = RankingSource(SimpleNamespace())
    client = Client(ui.page('/_review_u_ranking'))
    observed = 0
    busy = True
    real_sleep = asyncio.sleep

    def snapshot():
        nonlocal observed
        observed += 1
        if busy:
            raise ManagedNetworkGateBusy('fixture contention', lock_contended=True)
        return SimpleNamespace(blocked=False, status_code=None)

    async def skip_observation_delay(seconds, *args, **kwargs):
        await real_sleep(0 if seconds == 0.25 else seconds, *args, **kwargs)

    services.managed_network_stop = SimpleNamespace(gate=SimpleNamespace(snapshot=snapshot))
    view = None
    try:
        with client:
            view = RankingView(services)
            monkeypatch.setattr(view, '_schedule_hidden_refresh', lambda: None)
            monkeypatch.setattr(asyncio, 'sleep', skip_observation_delay)
            view.page = RankingPage(view.query(), 1, (), False, 'fixture page')
            prior = stop_message('network_stopped', 429)
            view._remember_ranking_stop(prior)
            view._sync_ranking_stop()
            view.set_active(False)
            view.set_active(True)
            await asyncio.wait_for(view._stop_observation_task, 1)
            assert 1 < observed <= 20
            assert view._ranking_stop_notice == prior
            assert not view.fetch_button.enabled
            busy = False
            before = observed
            view.set_active(False)
            view.set_active(True)
            await asyncio.wait_for(view._stop_observation_task, 1)
            assert observed == before + 1
            assert view.fetch_button.enabled
    finally:
        if view is not None:
            view.close()
        client.delete()
        services.close()


@pytest.mark.parametrize('kind', ['novel', 'ugoira'])
async def test_save_form_preview_waits_for_gate(tmp_path, monkeypatch, kind):
    sent = []
    wire, profile, _ = shared_reader(tmp_path, lambda request, *_: sent.append(request.full_url) or b'headless')
    source = BookmarkReader()
    source.require_identity = source.verify_identity

    def novel_payload(wid, aid):
        wire._get('home', URL, deadline=monotonic() + 30)
        return dict(id=wid, userId=aid, userName='Headless', title='Novel', content='Text')

    def ugoira_preview(*_):
        wire._get('home', URL, deadline=monotonic() + 30)
        return SimpleNamespace(saved=None, spec=dict(title='Animation', author='Headless', frames=[{'delay': 100}]))

    services = ApplicationServices(live_client=source, pixiv_download_root=tmp_path / 'managed',
                                   novel_fixture_root=tmp_path / 'novels',
                                   novel_fixture_source=PinnedNovelSource(source, {}))
    source.get_novel_payload = novel_payload
    refused = observe_busy(monkeypatch)
    if kind == 'ugoira':
        services.ugoira = SimpleNamespace(preview=ugoira_preview)
    client = Client(ui.page('/_review_u_save_form'))
    task = None
    try:
        with client:
            if kind == 'novel':
                view = NovelDownloadView(services, navigate=lambda _: None)
                view.author_input.set_value('23')
                view.change_work_id('123')
            else:
                view = UgoiraDownloadView(services, navigate=lambda _: None)
                view.work.set_value('123')
                view.author.set_value('23')
            with hold_gate(profile):
                task = asyncio.create_task(view.lookup())
                assert await asyncio.to_thread(refused.wait, 3)
                await asyncio.sleep(0.1)
                assert not task.done()
                assert not sent
            await asyncio.wait_for(task, 4)
            assert view.selection is not None
            assert sent == [URL]
            view.close()
    finally:
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        client.delete()
        if kind == 'ugoira':
            services.ugoira = None
        await asyncio.to_thread(services.close)
        wire.close()
