"""Regression tests for manual periodic check stop request, status/history updates, and schedule safety."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from threading import Event, Lock, RLock
from types import SimpleNamespace as NS

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.account_scope import AccountScope, OwnedListing
from pixivvault_nicegui.author_download import Difference
from pixivvault_nicegui.author_media import AuthorMediaCandidate
from pixivvault_nicegui.batch_engine import BatchRunEngine, ServicesPort
from pixivvault_nicegui.batch_runs import BatchRunLedger
from pixivvault_nicegui.favourites import FavouriteBook
from pixivvault_nicegui.following_sync import FollowingSyncStore
from pixivvault_nicegui.managed_scheduler import ManagedScheduler, ManagedScheduleRunner
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.automation_dialog import summaries
from pixivvault_nicegui.ui.scheduler_view import SchedulerView


class _FakeReader:
    def __init__(self, account: str = '55'):
        self._verified_identity = account
        self._auth_epoch = 1
        self._closed = False

    def verify_identity(self):
        return self._verified_identity

    require_identity = verify_identity

    def get_following_users_detailed(self, account, visibility):
        assert account == self._verified_identity
        if visibility == 'hide':
            return ()
        return (
            dict(user_id='1001', name='Author 1', account='', profile_img=''),
            dict(user_id='1002', name='Author 2', account='', profile_img=''),
        )


def _build_scheduler_harness(tmp_path, *, preview_fn, enqueue_fn=None, star_ids=('1001',)):
    root = tmp_path / 'managed'
    root.mkdir()
    following = FollowingSyncStore(tmp_path / 'following')
    reader = _FakeReader('55')
    following.sync(reader)
    for uid in star_ids:
        following.set_favorite('55', uid, True)

    ledger = ManagedScheduler(root)
    batch_ledger = BatchRunLedger(tmp_path / 'batch')
    queue = []

    def default_enqueue(candidate, operation, *, origin='follow', max_items=50):
        job = NS(job_id='a' * 32, kind='pixiv-illust', state='done', target_id=candidate.work_id, error_code='')
        queue.append(job)
        return job, True, 'f' * 64

    svc = NS(
        closing=False,
        following_sync=following,
        live_client=reader,
        managed_network_stop=None,
        managed_downloads=NS(root=root),
        managed_scheduler=ledger,
        managed_schedule_runner=None,
        jobs=NS(snapshot=lambda: tuple(queue)),
        author_media=object(),
        library_readonly_db=None,
        preferences=None,
        native_profile=None,
        _favourite_book=None,
        _scheduler_dispatch_lock=RLock(),
        _scheduler_cancel_event=Event(),
        _scheduler_waiting_for_auth=False,
        _automation_scheduler_owner=None,
        _automation_initial_schedule=None,
        _request_retry=None,
        _metadata_auto_seen=False,
        _metadata_run_lock=Lock(),
        _metadata_cancel_event=Event(),
        _metadata_auto=None,
        _automation_metadata_result=None,
        batch_runs=None,
        reconcile_managed_scheduler=lambda: True,
        enqueue_author_media=enqueue_fn or default_enqueue,
    )
    svc.jobs.control = lambda *a, **k: None
    svc.author_media = NS(
        author_target=lambda author_id: NS(target_type='both'),
        owner_jobs=lambda kind: svc.jobs,
        preview_owned=lambda author_id, target_type='both', *, expected_account=None, **kw: OwnedListing(
            AccountScope(expected_account or '55', reader), author_id, target_type, preview_fn(author_id)
        ),
        reconcile=lambda *a, **k: ({}, {}, {}),
    )
    svc._require_save_admission = ApplicationServices._require_save_admission.__get__(svc)
    svc.scheduler_favourite_authors = lambda **kw: ApplicationServices.scheduler_favourite_authors(svc, **kw)
    svc.favourite_book = lambda **kw: ApplicationServices.favourite_book(svc, **kw)
    svc.dispatch_author_check = ApplicationServices.dispatch_author_check.__get__(svc)
    svc.start_batch_run = ApplicationServices.start_batch_run.__get__(svc)
    svc.author_media_preview_owned = svc.author_media.preview_owned
    ledger.attach_favourites(FavouriteBook(following, scheduler=ledger))

    engine = BatchRunEngine(ServicesPort(svc), batch_ledger, following=following, between_authors=(0, 0))
    svc.batch_runs = engine

    runner = ManagedScheduleRunner(ledger, lambda slot, cancel: None)
    owner = ledger.capture_owner(svc, account_id='55')
    initial_state = ledger.snapshot()
    runner.display_state = (initial_state, False)
    svc._automation_initial_schedule = (initial_state, owner)
    svc.managed_schedule_runner = runner
    return svc, ledger, runner, engine, batch_ledger, following


@pytest.mark.asyncio
async def test_manual_periodic_check_allows_stop_request_and_distinguishes_stopped(tmp_path):
    entered = Event()
    release = Event()
    seen_authors = []

    def preview(author_id):
        seen_authors.append(author_id)
        if author_id == '1001':
            entered.set()
            assert release.wait(5), 'preview timed out'
        return ()

    svc, ledger, runner, engine, batch_ledger, following = _build_scheduler_harness(
        tmp_path, preview_fn=preview, star_ids=('1001', '1002')
    )
    original_next_due = ledger.snapshot().next_due_utc
    client = Client(ui.page('/_manual_sched_stop'))
    view = None
    try:
        with client:
            view = SchedulerView(svc, hosted=True)
            view.set_detail_active(True)
            view._load(ledger)

        await view.run_once()
        assert await asyncio.to_thread(entered.wait, 5)

        running_summary = summaries(svc)['scheduler']
        assert running_summary.running is True
        assert running_summary.state == '実行中'
        view.update_automation_controls(running_summary.state, running_summary.running, next_display=running_summary.next)
        assert view.stop_button.enabled is True

        # Automatic claim and duplicate manual run must be blocked while active.
        assert runner._claim_reserved(datetime.now(timezone.utc) + timedelta(days=2)) is None
        before_runs = len(batch_ledger.runs())
        await view.run_once()
        assert len(batch_ledger.runs()) == before_runs

        # Pressing 「取得の停止を要求」 on the same screen stops the manual check.
        view.request_dispatch_stop()
        stopping_summary = summaries(svc)['scheduler']
        assert stopping_summary.state == '停止要求中（通信完了待ち）'
        assert view.stop_button.enabled is False

        release.set()
        assert await asyncio.to_thread(engine.join, 5)

        run = batch_ledger.run(engine.run_id)
        assert run.state == 'stopped'
        assert seen_authors == ['1001']

        stopped_summary = summaries(svc)['scheduler']
        assert stopped_summary.running is False
        assert stopped_summary.state == '停止しました'
        assert stopped_summary.last is not None
        assert ledger.snapshot().next_due_utc == original_next_due

        await view.refresh(ensure_after_current=True)
        while view._background_refresh_tasks:
            await asyncio.gather(*tuple(view._background_refresh_tasks))
        assert '未実行' not in view.status.text
        assert '停止' in view.status.text
        assert '最終実行: 中断' in view.history_label.text
    finally:
        release.set()
        if view is not None:
            view.close()
        client.delete()
        engine._shutdown(0)
        engine.join(5)
        batch_ledger.close()
        ledger.close()
        following.close()


@pytest.mark.asyncio
async def test_manual_periodic_check_updates_status_and_last_run_without_altering_next_due(tmp_path):
    def preview(author_id):
        return (
            AuthorMediaCandidate('illustration', '9001', author_id, '2026-12-27T00:00:00+00:00', 1, 'Work', Difference.NEW),
        )

    svc, ledger, runner, engine, batch_ledger, following = _build_scheduler_harness(
        tmp_path, preview_fn=preview, star_ids=('1001',)
    )
    original_next_due = ledger.snapshot().next_due_utc
    client = Client(ui.page('/_manual_sched_complete'))
    view = None
    try:
        with client:
            view = SchedulerView(svc, hosted=True)
            view.set_detail_active(True)
            view._load(ledger)
            assert view.status.text.startswith('定期状態: 未実行')
            assert summaries(svc)['scheduler'].last is None

        await view.run_once()
        assert await asyncio.to_thread(engine.join, 5)

        state = ledger.snapshot()
        assert state.last_due_utc is not None
        assert state.last_status == 'queued'
        assert state.next_due_utc == original_next_due

        done_summary = summaries(svc)['scheduler']
        assert done_summary.running is False
        assert done_summary.state == '予定待ち'
        assert done_summary.last is not None
        assert '最終実行 —' not in done_summary.line('scheduler')

        await view.refresh(ensure_after_current=True)
        while view._background_refresh_tasks:
            await asyncio.gather(*tuple(view._background_refresh_tasks))
        assert '定期状態: 受付済み' in view.status.text
        assert '最終実行: 受付済み' in view.history_label.text
        assert '受付 1件' in view.history_label.text

        # Automatic due claim still works normally after manual completion.
        due_slot = runner._claim_reserved(datetime.fromisoformat(original_next_due) + timedelta(seconds=1))
        assert due_slot is not None
    finally:
        if view is not None:
            view.close()
        client.delete()
        engine._shutdown(0)
        engine.join(5)
        batch_ledger.close()
        ledger.close()
        following.close()


@pytest.mark.asyncio
async def test_manual_periodic_check_preserves_interrupted_crash_barrier(tmp_path):
    svc, ledger, runner, engine, batch_ledger, following = _build_scheduler_harness(
        tmp_path, preview_fn=lambda _aid: (), star_ids=('1001',)
    )
    due_at = datetime.fromisoformat(ledger.snapshot().next_due_utc) + timedelta(seconds=1)
    crashed_slot = ledger._claim_due(due_at)
    assert crashed_slot is not None
    assert ledger.snapshot().last_status == 'interrupted'
    original_next_due = ledger.snapshot().next_due_utc
    client = Client(ui.page('/_manual_sched_barrier'))
    view = None
    try:
        with client:
            view = SchedulerView(svc, hosted=True)
            view.set_detail_active(True)
            view._load(ledger)

        await view.run_once()
        assert await asyncio.to_thread(engine.join, 5)

        state = ledger.snapshot()
        assert state.last_status == 'interrupted'
        assert state.last_due_utc == crashed_slot
        assert state.next_due_utc == original_next_due
    finally:
        if view is not None:
            view.close()
        client.delete()
        engine._shutdown(0)
        engine.join(5)
        batch_ledger.close()
        ledger.close()
        following.close()


@pytest.mark.parametrize(
    'failure_point',
    ('persist_outcome', 'require_same_account', 'record_manual_schedule', 'record_manual_schedule_cancelled'),
)
def test_manual_check_finished_exceptions_release_reservation_and_fail_once(tmp_path, monkeypatch, failure_point):
    from pixivvault_nicegui.account_scope import AccountMismatch
    from pixivvault_nicegui.batch_runs import RunHandle
    from pixivvault_nicegui.managed_scheduler import run_author_check

    svc, ledger, runner, engine, batch_ledger, following = _build_scheduler_harness(
        tmp_path, preview_fn=lambda _aid: (), star_ids=('1001',)
    )
    due_after = datetime.fromisoformat(ledger.snapshot().next_due_utc) + timedelta(seconds=1)
    cancellation = runner.begin_manual_dispatch()
    assert cancellation is not None
    assert runner._manual_active is True

    complete_calls = []
    callback_errors = []

    def on_manual_complete(*, outcome='waiting', keep_failure=False):
        complete_calls.append((outcome, keep_failure))
        runner.finish_manual_dispatch(cancellation, outcome=outcome, slot='manual-err', keep_failure=keep_failure)

    orig_start = svc.start_batch_run

    def wrapped_start(ids, *, account_id, origin='manual', target_type=None, on_finish=None, dispatch=None):
        def instrumented_finish(own_result):
            if failure_point == 'require_same_account':
                wrong_handle = RunHandle(own_result.handle.run_id, '9999')
                own_result = NS(
                    handle=wrong_handle,
                    state=own_result.state,
                    error_code=own_result.error_code,
                    totals=own_result.totals,
                )
            try:
                on_finish(own_result)
            except BaseException as exc:
                callback_errors.append(exc)
                raise

        return orig_start(
            ids,
            account_id=account_id,
            origin=origin,
            target_type=target_type,
            on_finish=instrumented_finish,
            dispatch=dispatch,
        )

    svc.start_batch_run = wrapped_start

    if failure_point == 'persist_outcome':
        def boom_finish(*args, **kwargs):
            raise RuntimeError('persist boom')

        monkeypatch.setattr(ledger, 'finish_dispatch', boom_finish)
    elif failure_point in ('record_manual_schedule', 'record_manual_schedule_cancelled'):
        if failure_point == 'record_manual_schedule_cancelled':
            cancellation.set()

        def boom_record(*args, **kwargs):
            raise RuntimeError('record boom')

        monkeypatch.setattr(ledger, '_record_manual_outcome', boom_record)

    captured_thread_exc = []
    orig_excepthook = __import__('threading').excepthook
    monkeypatch.setattr('threading.excepthook', lambda args: captured_thread_exc.append(args.exc_value))
    try:
        owner = ledger.capture_owner(svc, account_id='55')
        ledger.bind_account('55', scope=owner)
        result = run_author_check(
            svc,
            ('1001',),
            cancellation=cancellation,
            ledger=ledger,
            slot='manual-err',
            wait=False,
            account_id='55',
            displayed_owner=owner,
            on_manual_complete=on_manual_complete,
        )
        assert result['started'] is True
        assert engine.join(5)

        # Exception must not be swallowed.
        assert len(callback_errors) == 1
        if failure_point == 'require_same_account':
            assert isinstance(callback_errors[0], AccountMismatch)
        else:
            assert isinstance(callback_errors[0], RuntimeError)

        # Reservation must be released exactly once as failed.
        assert complete_calls == [('failed', False)]
        assert runner._manual_active is False
        assert runner.is_dispatch_active() is False
        assert runner.display_phase == 'failed'
        assert runner.display_failure is not None

        # Subsequent manual and automatic checks must work without restart.
        next_manual = runner.begin_manual_dispatch()
        assert next_manual is not None
        runner.finish_manual_dispatch(next_manual, outcome='waiting', slot='manual-next')
        next_auto = runner._claim_reserved(due_after)
        assert next_auto is not None
    finally:
        monkeypatch.setattr('threading.excepthook', orig_excepthook)
        engine._shutdown(0)
        engine.join(5)
        batch_ledger.close()
        ledger.close()
        following.close()


def test_batch_engine_request_scope_error_still_invokes_on_finish_and_releases_manual_reservation(tmp_path, monkeypatch):
    from pixivvault_nicegui import batch_engine
    from pixivvault_nicegui.managed_scheduler import run_author_check

    svc, ledger, runner, engine, batch_ledger, following = _build_scheduler_harness(
        tmp_path, preview_fn=lambda _aid: (), star_ids=('1001',)
    )
    due_after = datetime.fromisoformat(ledger.snapshot().next_due_utc) + timedelta(seconds=1)
    cancellation = runner.begin_manual_dispatch()
    assert cancellation is not None

    complete_calls = []

    def on_manual_complete(*, outcome='waiting', keep_failure=False):
        complete_calls.append((outcome, keep_failure))
        runner.finish_manual_dispatch(cancellation, outcome=outcome, slot='manual-scope', keep_failure=keep_failure)

    def broken_request_scope(**kwargs):
        raise RuntimeError('request_scope entry boom')

    monkeypatch.setattr(batch_engine, 'request_scope', broken_request_scope)
    monkeypatch.setattr('threading.excepthook', lambda _args: None)
    try:
        owner = ledger.capture_owner(svc, account_id='55')
        ledger.bind_account('55', scope=owner)
        result = run_author_check(
            svc,
            ('1001',),
            cancellation=cancellation,
            ledger=ledger,
            slot='manual-scope',
            wait=False,
            account_id='55',
            displayed_owner=owner,
            on_manual_complete=on_manual_complete,
        )
        assert result['started'] is True
        assert engine.join(5)

        assert engine.active is False
        assert complete_calls == [('failed', False)]
        assert runner._manual_active is False
        assert runner.display_phase == 'failed'
        assert runner._claim_reserved(due_after) is not None
    finally:
        engine._shutdown(0)
        engine.join(5)
        batch_ledger.close()
        ledger.close()
        following.close()


def test_batch_engine_thread_start_failure_rolls_back_active_state(tmp_path, monkeypatch):
    from pixivvault_nicegui import batch_engine

    svc, ledger, runner, engine, batch_ledger, following = _build_scheduler_harness(
        tmp_path, preview_fn=lambda _aid: (), star_ids=('1001',)
    )

    class _FailingThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError('cannot start thread')

    monkeypatch.setattr(batch_engine, 'Thread', _FailingThread)
    try:
        with pytest.raises(RuntimeError, match='cannot start thread'):
            engine.start(('1001',), origin='auto', target_type='both', account_id='55', on_finish=lambda _r: None)
        assert engine.active is False
        assert engine.state == 'failed'
        assert batch_ledger.run(engine.run_id).state == 'failed'
    finally:
        engine._shutdown(0)
        engine.join(5)
        batch_ledger.close()
        ledger.close()
        following.close()


@pytest.mark.asyncio
async def test_scheduler_view_run_once_does_not_retry_dispatch_on_type_error(tmp_path):
    svc, ledger, runner, engine, batch_ledger, following = _build_scheduler_harness(
        tmp_path, preview_fn=lambda _aid: (), star_ids=('1001',)
    )
    calls = []

    def failing_dispatch(passed_ledger, slot, cancellation, *, wait=True, displayed_owner=None,
                         on_batch_started=None, on_manual_complete=None):
        calls.append((slot, wait, callable(on_batch_started), callable(on_manual_complete)))
        raise TypeError('internal dispatch type error')

    svc.dispatch_author_check = failing_dispatch
    client = Client(ui.page('/_manual_sched_type_error'))
    view = None
    try:
        with client:
            view = SchedulerView(svc, hosted=True)
            view.set_detail_active(True)
            view._load(ledger)

        await view.run_once()
        assert len(calls) == 1
        assert calls[0][1] is False
        assert calls[0][2] is True and calls[0][3] is True
        assert runner._manual_active is False
        assert runner.display_phase == 'failed'
        assert view.action_notice.text
    finally:
        if view is not None:
            view.close()
        client.delete()
        engine._shutdown(0)
        engine.join(5)
        batch_ledger.close()
        ledger.close()
        following.close()

@pytest.mark.asyncio
async def test_manual_check_stopped_during_admission_records_interrupted(tmp_path):
    from pixivvault_nicegui.request_policy import request_checkpoint

    entered = Event()
    release = Event()
    previews = []
    svc, ledger, runner, engine, batch_ledger, following = _build_scheduler_harness(
        tmp_path, preview_fn=lambda author: previews.append(author) or (),
    )

    def transport_admission():
        entered.set()
        assert release.wait(5), 'admission timed out'
        request_checkpoint()

    # Keep the real UI, runner, scheduler, dispatch ledger and batch engine.
    # Only the external admission boundary is faked; no request is made.
    svc.managed_network_stop = NS(require_allowed=transport_admission)
    client = Client(ui.page('/_manual_sched_stop_during_admission'))
    view = None
    task = None
    try:
        with client:
            view = SchedulerView(svc, hosted=True)
            view.set_detail_active(True)
            view._load(ledger)
        task = asyncio.create_task(view.run_once())
        assert await asyncio.to_thread(entered.wait, 5)
        view.request_dispatch_stop()
        release.set()
        await task
        assert not previews and not batch_ledger.runs()
        assert ledger.snapshot().last_status == 'stopped'
        assert summaries(svc)['scheduler'].state == '停止しました'
        dispatch = ledger.history()[0]
        assert dispatch['status'] == 'interrupted', dispatch
        assert dispatch['accepted'] == dispatch['deferred'] == 0
        await view.refresh(ensure_after_current=True)
        while view._background_refresh_tasks:
            await asyncio.gather(*tuple(view._background_refresh_tasks))
        assert '最終実行: 中断' in view.history_label.text
    finally:
        release.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        if view is not None:
            view.close()
        client.delete()
        engine._shutdown(0)
        engine.join(5)
        batch_ledger.close()
        ledger.close()
        following.close()
