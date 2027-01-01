"""Exercise mounted timers before NiceGUI has retired the old shell."""

import asyncio
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.failed_records_view import FailedRecordsView
from pixivvault_nicegui.ui.personal_ranking_view import PersonalRankingView


@pytest.fixture
def mounted():
    services = ApplicationServices(1)
    client = Client(ui.page('/_old_save_timers'))
    try:
        yield services, client
    finally:
        client.delete()
        services.close()


def retire(services, busy):
    if busy:
        # The old owner stays open for the jobs accepted before publication.
        services._save_drain_admission = object()
        services.retire_save_admissions()
    else:
        services.close()


@pytest.mark.parametrize('busy', [False, True])
def test_failed_timer_stops_reading_old_jobs(mounted, busy):
    services, client = mounted
    with client:
        view = FailedRecordsView(services)
        label = view._retry_state_labels['work'] = ui.label()
    jobs = Mock()
    jobs.snapshot.return_value = [SimpleNamespace(job_id='job', state='running')]
    services.jobs = jobs
    view._retry_ops['work'] = ('operation', 'job')
    timer = view._retry_timer
    timer.callback()
    assert '実行中' in label.text
    retire(services, busy)
    jobs.snapshot.reset_mock()
    jobs.snapshot.return_value = []
    timer.callback()
    jobs.snapshot.assert_not_called()
    assert '実行中' in label.text and timer._is_canceled


@pytest.fixture
async def personal(mounted, monkeypatch):
    services, client = mounted
    revision = Mock(return_value=1)
    services.local_tag_view = SimpleNamespace(revision=revision)
    with client:
        view = PersonalRankingView(services)
        monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
        view.set_active(True)
    await view._context_task
    return services, view, revision


@pytest.mark.parametrize('busy', [False, True])
async def test_personal_timer_stops_reading_old_tags(personal, busy):
    services, view, revision = personal
    timer = view._local_revision_timer
    revision.reset_mock()
    timer.callback()
    revision.assert_called_once_with()
    retire(services, busy)
    revision.reset_mock()
    timer.callback()
    revision.assert_not_called()
    assert timer._is_canceled


@pytest.mark.parametrize('paired', [False, True])
async def test_personal_timer_discards_read_in_flight_at_switch(personal, monkeypatch, paired):
    services, view, revision = personal
    previous = view._context_snapshot
    entered, release = Event(), Event()

    def read(**kwargs):
        entered.set()
        assert release.wait(3)
        return {'downloaded_ids': {'old'}}

    if paired:
        monkeypatch.setattr(services, 'discovery', Mock(spec=['close']))
        monkeypatch.setattr(services, 'personal_ranking_contexts', lambda: ({}, read()))
    else:
        services.personal_ranking_context = read
    revision.return_value = 2
    view._local_revision_timer.callback()
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        retire(services, True)
        revision.reset_mock()
    finally:
        release.set()
    await asyncio.wait_for(view._context_task, 2)
    assert view._context_snapshot is previous
    revision.assert_not_called()
