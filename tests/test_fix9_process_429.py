from types import SimpleNamespace
import pytest
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected
from pixivvault_nicegui.request_policy import RequestRetryPolicy
from pixivvault_nicegui.ui.network_stop_message import network_stop_message


def stopped_policy():
    policy = RequestRetryPolicy(lambda: SimpleNamespace(retry_limit=1, rate_limit_wait_seconds=3))
    def reject(): raise HTTPStatusRejected(429)
    with pytest.raises(HTTPStatusRejected):
        policy.execute(reject, deadline=policy.clock() + 30)
    return policy


@pytest.mark.asyncio
async def test_ranking_process_stop_shows_reason_and_sends_nothing():
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.ranking_view import RankingView
    from test_y_ranking_r18_20261118 import make
    services, _ = make()
    policy = stopped_policy()
    sends = []
    services.ranking_source.vault = None
    services.ranking_source.reader.require_identity = lambda: policy.execute(
        lambda: sends.append(1), deadline=policy.clock() + 30)
    client = Client(ui.page('/fix9-process-429'))
    try:
        with client:
            view = RankingView(services)
            view.active = True
            await view.load()
            assert '取得停止中です（アクセス制限）' in view.notice.text
            assert sends == []
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('local_lookup', [False, True])
async def test_failed_retry_process_stop_counts_remaining(monkeypatch, local_lookup):
    from pixivvault_nicegui.ui import failed_records_view as module
    from pixivvault_nicegui.ui.failed_records_view import FailedRecordsView
    from pixivvault_nicegui import shared_events
    class Scope:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
    policy, sends = stopped_policy(), []
    async def lookup(*args, **kwargs):
        if local_lookup:
            return object()
        return policy.execute(lambda: sends.append(1), deadline=policy.clock() + 30)
    view = FailedRecordsView.__new__(FailedRecordsView)
    view.services = SimpleNamespace(closing=False, _request_retry=policy, lookup_legacy_failed_original=lookup,
        enqueue_legacy_failed_original=lambda *a, **k: sends.append(2), jobs=SimpleNamespace(snapshot=lambda: ()))
    view.closed, view.active = False, True
    view._retry_busy, view._retry_generation, view._epoch, view._read_revision = False, 0, 1, 1
    view._retry_owner, view._retry_results = 'synthetic', {}
    view.retry_notice = SimpleNamespace(set_text=lambda text: setattr(view, 'message', text))
    view._allowed = lambda: True
    view.render = lambda: None
    view._release_retry_owner = lambda: None
    monkeypatch.setattr(module, 'retry_batch_scope', lambda *a, **k: Scope())
    monkeypatch.setattr(shared_events, 'emit_shared', lambda *a, **k: None)
    assert not await view._retry_records((object(), object(), object()))
    assert '停止 3 件' in view.message
    assert '取得停止中です（アクセス制限）' in view.message
    assert sends == []


def test_recommendation_propagates_process_stop():
    from pixivvault_nicegui.recommendation_acquisition import RecommendationAcquisition
    policy, sends = stopped_policy(), []
    controller = SimpleNamespace(refresh=lambda: None, _snapshot=SimpleNamespace(sections=()))
    acquisition = RecommendationAcquisition(controller)
    state = {'trends': [{'tag': 'a'}, {'tag': 'b'}], 'sections': {}, 'boosted': (), 'hidden_authors': ()}
    acquisition.begin = lambda revision: (state, {'added': [], 'cache': {}})
    acquisition.excluded = lambda state: set()
    acquisition.store = lambda env, revision: {}
    acquisition.search = lambda *args: policy.execute(lambda: sends.append(1), deadline=policy.clock() + 30)
    with pytest.raises(HTTPStatusRejected):
        acquisition.update(1)
    assert sends == []


@pytest.mark.parametrize('mode,targets', [('followed', set()), ('followed', {'123'}), ('bookmark', set())])
def test_manual_entry_reports_process_stop_even_with_no_authors(mode, targets):
    from pixivvault_nicegui.ui.unified_download_view import UnifiedDownloadView
    view = UnifiedDownloadView.__new__(UnifiedDownloadView)
    view.services = SimpleNamespace(_request_retry=stopped_policy(), batch_runs=object(),
                                    start_bookmark_run=lambda *args: None)
    view.run_state, view.starting = 'idle', False
    view.mode, view.targets = mode, targets
    view.bm_show, view.bm_hide = True, False
    assert '取得停止中です（アクセス制限）' in view.run_block_reason()
    assert '再起動' in view.run_block_reason()


@pytest.mark.asyncio
async def test_recommendation_view_displays_process_stop():
    from pixivvault_nicegui.ui.recommend_view import RecommendView
    policy, sends = stopped_policy(), []
    view = RecommendView.__new__(RecommendView)
    view.active, view.closed, view.busy, view.epoch = True, False, False, 1
    view.controller = SimpleNamespace(snapshot=lambda: {})
    view.notice = SimpleNamespace(set_text=lambda text: setattr(view, 'message', text))
    view._set_busy = lambda *a, **k: None
    view._finish_operation = lambda: None
    view._publish = lambda *a, **k: True
    async def read(callback): return callback(), None
    view._read_publication = read
    assert not await view._change(lambda: policy.execute(lambda: sends.append(1), deadline=policy.clock() + 30))
    assert '取得停止中です（アクセス制限）' in view.message
    assert sends == []


def test_automatic_dispatch_reports_process_stop_without_sending():
    from pixivvault_nicegui.managed_scheduler import ManagedScheduleRunner
    policy, sends = stopped_policy(), []
    runner = ManagedScheduleRunner(None, lambda *_: policy.execute(
        lambda: sends.append(1), deadline=policy.clock() + 30))
    assert not runner._dispatch_slot('synthetic', claimed=False)
    assert runner.display_phase == 'blocked'
    assert sends == []


def test_automatic_summary_observes_shared_policy_stop():
    from pixivvault_nicegui.ui.automation_dialog import summaries
    auth = stopped_policy()
    policy = RequestRetryPolicy(lambda: SimpleNamespace(retry_limit=1, rate_limit_wait_seconds=3),
                                share_rate_stop_with=auth)
    state = SimpleNamespace(interval_hours=1, startup_check=False, last_due_utc=None, next_due_utc=None)
    runner = SimpleNamespace(display_state=(state, None), display_phase='blocked', display_failure=None)
    services = SimpleNamespace(_request_retry=policy, managed_schedule_runner=runner,
                               managed_scheduler=object(), managed_downloads=None)
    assert 'アクセス制限' in summaries(services)['scheduler'].state
    assert '再起動' in summaries(services)['scheduler'].state


def test_open_manual_page_refreshes_when_rate_stop_changes():
    from queue import Queue
    from pixivvault_nicegui.ui.unified_download_view import UnifiedDownloadView
    view = UnifiedDownloadView.__new__(UnifiedDownloadView)
    view.services = SimpleNamespace(_request_retry=stopped_policy())
    view.closed, view.active, view.band_open = False, True, False
    view._loaded = False
    view._last_rate_stopped = False
    view._events = Queue()
    view.estimate = SimpleNamespace(update=lambda: None)
    view.sync_engine = lambda: False
    calls = []
    view.render_list = lambda: calls.append('list')
    view.render_controls = lambda: calls.append('controls')
    view.tick()
    assert calls == ['list', 'controls']


def test_latched_429_is_distinguished_and_never_sends_again():
    policy = RequestRetryPolicy(lambda: SimpleNamespace(retry_limit=1, rate_limit_wait_seconds=3))
    sends = []
    def reject():
        sends.append(1)
        raise HTTPStatusRejected(429)
    with pytest.raises(HTTPStatusRejected):
        policy.execute(reject, deadline=policy.clock() + 30)
    sends.clear()
    with pytest.raises(HTTPStatusRejected) as caught:
        policy.execute(reject, deadline=policy.clock() + 30)
    assert sends == []
    assert network_stop_message(caught.value).startswith('取得停止中です（アクセス制限）')
    assert '再起動' in network_stop_message(caught.value)
    assert '再起動' in network_stop_message(caught.value)
    assert getattr(caught.value, 'process_rate_stopped', False)
