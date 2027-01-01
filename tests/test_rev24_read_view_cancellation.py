"""A hidden/retired recommendation screen must not start or continue reads."""
import asyncio
from threading import Event
from time import monotonic
from types import SimpleNamespace

import pytest

from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopGate
from pixivvault_nicegui.managed_network_stop_transport import ManagedNetworkStopTransport
from pixivvault_nicegui.recommendation_acquisition import PixivRecommendationAdapter, RecommendationAcquisition
from pixivvault_nicegui.request_policy import _SerialGetNotSent, dispatch_serial_get
from pixivvault_nicegui.ui.recommend_view import RecommendView


@pytest.mark.parametrize('exit_reason', ['hidden', 'epoch', 'specific'])
@pytest.mark.parametrize('when', ['queued', 'after_response'])
def test_retired_recommendation_cannot_start_or_continue_shelf_reads(tmp_path, exit_reason, when):
    gate = ManagedNetworkStopGate(tmp_path / 'recommendations.sqlite3')
    holding, release, attempted, retire = Event(), Event(), Event(), Event()
    req = SimpleNamespace(data=None, get_method=lambda: 'GET')
    source_attempts, after_admission, stored, notices, finished = [], [], [], [], []
    local_controller = SimpleNamespace(refresh=lambda: None,
        _snapshot=SimpleNamespace(search_mode='all', judged=(), sections={}))
    view = SimpleNamespace(active=True, busy=False, closed=False, controller=local_controller, epoch=1,
        _set_busy=lambda *a, **kw: None, _finish_operation=lambda: finished.append(1),
        _set_notice=notices.append)
    def owner(*args):
        holding.set()
        assert release.wait(6)
        return b''
    def callback(*args):
        after_admission.append(source_attempts[-1])
        if when == 'after_response' and len(after_admission) == 1:
            assert retire.wait(5)
        return {'works': [], 'total': 0}
    primary=ManagedNetworkStopTransport(gate, owner)
    transport=ManagedNetworkStopTransport(gate, callback)
    def search(tag, **kwargs):
        source_attempts.append(tag)
        attempted.set()
        try:
            return dispatch_serial_get(lambda: transport(req, 2, 1, monotonic()+5),
                deadline=monotonic()+5, ensure_open=lambda: None)
        except _SerialGetNotSent as error:
            raise error.error from None  # managed LivePixivReadClient return contract
    source = PixivRecommendationAdapter(SimpleNamespace(search_recommendation_illusts=search))
    acquisition = RecommendationAcquisition(local_controller, source=source)
    state = dict(trends=[dict(tag='first'),dict(tag='second')], sections={},boosted=(),
                 hidden_authors=set(), hidden_works=set())
    acquisition.begin=lambda revision:(state,dict(added=[],cache={}))
    acquisition.filtered=lambda rows,state,existing=():()
    acquisition.store=lambda env,rev:stored.append(1) or {'sections': {},'errors': {}}

    async def publication(callback):
        return await asyncio.to_thread(callback), None
    view._read_publication=publication
    view._publish=lambda *args, **kwargs: True

    def expire():
        if exit_reason == 'hidden':
            view.active = False
        elif exit_reason == 'epoch':
            view.epoch += 1
        retire.set()

    async def scenario():
        owner_job = (asyncio.create_task(asyncio.to_thread(primary,req,1,1,monotonic()+6))
                     if when == 'queued' else None)
        if owner_job is not None:
            assert await asyncio.to_thread(holding.wait,3)
        task = asyncio.create_task(RecommendView._change(view, lambda: acquisition.update(1),
                    is_current=lambda: exit_reason != 'specific' or not retire.is_set()))
        try:
            assert await asyncio.to_thread(attempted.wait,3)
            if when == 'after_response':
                for _ in range(60):
                    if after_admission:
                        break
                    await asyncio.sleep(.02)
                assert after_admission == ['first']
            else:
                assert not after_admission
            expire()
            if when == 'queued':
                # A retired queued operation should stop without waiting for the
                # peer release. The baseline still starts reads on release.
                await asyncio.wait({task},timeout=.22)
                assert task.done(), 'retired request still waiting for peer'
        finally:
            release.set()
            retire.set()
            if owner_job is not None:
                await owner_job
            await task
        assert task.result() is False

    asyncio.run(scenario())
    assert source_attempts == ['first']
    assert after_admission == ([] if when=='queued' else ['first'])
    assert stored == notices == []
    assert finished == [1]
    assert not gate.snapshot().blocked

@pytest.mark.parametrize('exit_reason', ['hidden', 'epoch'])
@pytest.mark.parametrize('when', ['queued', 'after_response', 'after_stop'])
def test_retired_follow_author_view_cannot_continue_paging(tmp_path, exit_reason, when):
    from types import MethodType
    from threading import Lock
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ui.managed_download_view import ManagedDownloadView
    from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected

    gate = ManagedNetworkStopGate(tmp_path / 'follow.sqlite3')
    holding, release, attempted, retire = Event(), Event(), Event(), Event()
    req = SimpleNamespace(data=None, get_method=lambda: 'GET')
    source_attempts, after_admission, notices, finished = [], [], [], []
    def owner(*args):
        holding.set()
        assert release.wait(6)
        return b''
    def callback(*args):
        after_admission.append(source_attempts[-1])
        if when != 'queued' and len(after_admission) == 1:
            assert retire.wait(5)
            if when == 'after_stop':
                raise HTTPStatusRejected(429)
        return ()
    primary=ManagedNetworkStopTransport(gate, owner)
    transport=ManagedNetworkStopTransport(gate, callback)
    def following(account_placeholder, visibility):
        source_attempts.append(visibility)
        attempted.set()
        try:
            return dispatch_serial_get(lambda: transport(req, 2, 1, monotonic()+5),
                deadline=monotonic()+5, ensure_open=lambda: None)
        except _SerialGetNotSent as error:
            raise error.error from None
    # No credential or authentication: a stand-in for a verified reader's
    # existing state is required to reach the list's network admission.
    reader=SimpleNamespace(_verified_identity='1',verify_identity=lambda: '1',get_following_users=following)
    service=SimpleNamespace(closing=False,managed_downloads=object(),live_client=reader,
        following_sync=None,_direct_owner=lambda value:value,_managed_target_lock=Lock(),
        _follow_account_by_owner={'fixture-view': 'prior'})
    service.followed_download_authors=MethodType(ApplicationServices.followed_download_authors,service)
    view=SimpleNamespace(active=True,closed=False,author_loading=False,busy=False,
        refreshing=False,looking_up=False,epoch=1,_owner='fixture-view',services=service,
        follow_refresh_button=SimpleNamespace(set_enabled=lambda value:None),
        _set_author_loading=lambda loading:finished.append(loading),
        author_status_label=SimpleNamespace(set_text=notices.append),
        follow_authors=(),follow_favorites_only=False,_render_follow_list=lambda:None)
    view._valid=MethodType(ManagedDownloadView._valid,view)
    async def scenario():
        peer = (asyncio.create_task(asyncio.to_thread(primary,req,1,1,monotonic()+6))
                if when == 'queued' else None)
        if peer is not None:
            assert await asyncio.to_thread(holding.wait,3)
        task=asyncio.create_task(ManagedDownloadView.refresh_follow_authors(view,1))
        try:
            assert await asyncio.to_thread(attempted.wait,3)
            if when != 'queued':
                for _ in range(60):
                    if after_admission:
                        break
                    await asyncio.sleep(.02)
                assert after_admission == ['show']
            else:
                assert not after_admission
            if exit_reason == 'hidden':
                view.active=False
            else:
                view.epoch+=1
            retire.set()
            if peer is not None:
                await asyncio.wait({task},timeout=.22)
                assert task.done(), 'retired follow request still queued'
        finally:
            release.set()
            retire.set()
            if peer is not None:
                await peer
            await task
        assert task.result() is False
    asyncio.run(scenario())
    assert source_attempts == ['show']
    assert after_admission == ([] if when=='queued' else ['show'])
    assert service._follow_account_by_owner == {'fixture-view': 'prior'}
    assert notices == [] and view.follow_authors == ()
    assert finished == [True,False]
    state=gate.snapshot()
    assert (state.blocked, state.status_code, state.revision)==(
        (True,429,1) if when=='after_stop' else (False,None,0))
