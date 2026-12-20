"""Exercise actual gate/owner teardown with an instrumented no-wire exchange."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from threading import Condition, Event
from time import monotonic
from types import SimpleNamespace
from urllib.request import Request

import pytest

from pixivvault_nicegui import pixiv_read_client
from pixivvault_nicegui.external_vault import ExternalVaultService
from pixivvault_nicegui.external_vault_transport import ShaftTransport, UrlopenVaultRequest, VaultError
from pixivvault_nicegui.job_service import JobCancelled
from pixivvault_nicegui.managed_network_stop_cdn_batch import ParallelCdnRequests
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopGate, ManagedNetworkStopped
from pixivvault_nicegui.managed_network_stop_shared_scope import (
    ManagedUserNetworkStopGate, SharedGetOutcomeUncertain,
)
from pixivvault_nicegui.managed_network_stop_shared_transport import _dispatch_dual_stop
from pixivvault_nicegui.request_policy import _SerialGetNotSent, request_scope, serial_get_wait


@pytest.mark.parametrize(('case', 'route'), [
    (case, route)
    for case in ('before-close', 'before-job-cancel', 'after-close',
                 'known-response-close', 'stop-close', 'ordinary-timeout')
    for route in ('native-serial', 'native-cdn', 'borrowed-serial')
    if case != 'before-job-cancel' or route != 'borrowed-serial'
])
def test_normal_shutdown_preserves_only_unanswered_sent_outcomes(tmp_path, monkeypatch, route, case):
    local=ManagedNetworkStopGate(tmp_path/'local'/'gate.sqlite3')
    shared=ManagedUserNetworkStopGate(tmp_path/'shared'/'gate.sqlite3')
    at_boundary, released, closed = Event(), Event(), Event()
    sent=[]
    is_native=route.startswith('native')
    use_cdn=route.endswith('cdn')
    window_closes=case not in ('before-job-cancel','ordinary-timeout')
    url= ('https://i.pximg.net/no-offwire-content' if use_cdn else
          'https://www.pixiv.net/ajax/illust/1')
    req=Request(url)
    def finish_native(opener, request, remaining, limit, deadline, *, owner, observe_status):
        if not case.startswith('before'):
            owner._before_send()
            owner.send_started = True
            sent.append(1)
        if case == 'known-response-close':
            observe_status(200, complete=True)
        if case == 'stop-close':
            observe_status(429, complete=True)
        at_boundary.set()
        assert released.wait(5)
        if case.startswith('before'):
            owner._before_send()
            raise AssertionError('old pre-send checkpoint was not honored')
        if case=='ordinary-timeout':
            raise TimeoutError('offline ordinary timeout')
        owner.check()
        raise AssertionError('owner remained alive after normal close')

    def finish_borrowed(method, url, *, observe_status, observe_send, validate, **kwargs):
        if not case.startswith('before'):
            observe_send()
            sent.append(1)
        if case == 'known-response-close':
            observe_status(200, complete=True)
        if case == 'stop-close':
            observe_status(429, complete=True)
        at_boundary.set()
        assert released.wait(5)
        if case.startswith('before'):
            observe_send()
            raise AssertionError('old borrowed checkpoint was not honored')
        if case=='ordinary-timeout':
            raise VaultError('read-deadline')
        validate()
        raise AssertionError('borrowed socket owner remained alive after close')

    if is_native:
        pool=pixiv_read_client._OwnedReadTransport()
        monkeypatch.setattr(pixiv_read_client, '_read_response', finish_native)
        if use_cdn:
            adapter=SimpleNamespace(_admission_owner_checks=lambda: nullcontext(),
                _require_generation=lambda *args: None)
            dispatch=ParallelCdnRequests(adapter,pool,shared,local=local)
        else:
            def dispatch(request,timeout,limit,deadline):
                return _dispatch_dual_stop(local,shared,pool,request,timeout,limit,deadline)
        def close(): pool.close()
        def perform():
            def life():
                if closed.is_set():
                    if case == 'before-job-cancel':
                        raise JobCancelled()
                    if use_cdn:
                        raise pixiv_read_client.ClientClosed()
            with request_scope(checkpoint=life), serial_get_wait(monotonic()+6, life):
                return dispatch(req,3,64,monotonic()+6)
    else:
        monkeypatch.setattr(UrlopenVaultRequest, 'fenced_request',
            lambda self,*args,**kwargs: finish_borrowed(*args,**kwargs))
        shaft=ShaftTransport(UrlopenVaultRequest(), local_constants={})
        shaft.bind_premium_authorization(lambda:None)
        shaft._pixiv_stop_bound=True
        shaft._pixiv_shared_stop=SimpleNamespace(gate=shared,_check_owner=lambda:None)
        lifecycle=SimpleNamespace(transport=shaft,_shutdown_condition=Condition(),
             _shutdown_deadline=None,_keeper_stop=Event(),_oauth_inflight=False)
        def close():
            ExternalVaultService.begin_shutdown(lifecycle)
            shaft.clear_pending()
        def perform():
            with shaft.session_guard(lambda: not closed.is_set()):
                return shaft._request('GET',url,{})

    with ThreadPoolExecutor(max_workers=1) as threads:
        pending=threads.submit(perform)
        try:
            assert at_boundary.wait(5), pending.exception() if pending.done() else 'did not obtain isolated gate'
            assert shared.inflight_path.is_file()
            assert len(sent)==(0 if case.startswith('before') else 1)
            closed.set()
            if window_closes:
                close()
        finally:
            released.set()
        with pytest.raises((pixiv_read_client.PixivReadError, JobCancelled, _SerialGetNotSent, VaultError)):
            pending.result(timeout=5)

    gate_status=ManagedNetworkStopGate.snapshot(shared)
    if case=='stop-close':
        assert gate_status.status_code==429 and gate_status.revision==1
        if is_native:
            assert local.snapshot().status_code==429
        assert shared.inflight_path.is_file()  # observed STOP history, never clear
    elif case=='after-close':
        assert not gate_status.blocked and gate_status.revision==0
        assert shared.inflight_path.is_file()  # dispatched, outcome not known
        with pytest.raises(SharedGetOutcomeUncertain):
            shared.require_allowed()
    else:
        assert not gate_status.blocked and gate_status.revision==0
        assert not shared.inflight_path.exists()

    if is_native and window_closes:
        assert pool.closed and not pool.revocation_unverified and pool.active_count==0
