"""Fake-only app send fences: no credentials, genuine accounts, socket or server."""
from contextlib import nullcontext
import socket
from types import SimpleNamespace
from urllib.request import Request

import pytest

from pixivvault_nicegui import pixiv_write_client as write
from pixivvault_nicegui.external_vault import VaultError
from pixivvault_nicegui.external_vault_transport import (
    ONLINE, SEARCH, ShaftTransport, VaultResponse,
)
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected, LivePixivReadClient
from pixivvault_nicegui.request_policy import RequestRetryPolicy
from stage5_generated_shared_owner import generated_shared_scope


@pytest.fixture(autouse=True)
def deny_physical_calls(monkeypatch):
    def refuse(*args, **kwargs):
        pytest.fail('physical request attempted in offline guard test')
    monkeypatch.setattr(socket, 'getaddrinfo', refuse)
    monkeypatch.setattr(socket.socket, 'connect', refuse)
    monkeypatch.setattr(socket.socket, 'connect_ex', refuse)


def policy():
    return RequestRetryPolicy(lambda: SimpleNamespace(retry_limit=1, rate_limit_wait_seconds=3.0),
                              clock=lambda: 0.0, sleep=lambda delay: None)


def stop_at_fake_get_gate(current):
    """Exercise creation of the local 429 latch with no transport."""
    def refusal():
        raise HTTPStatusRejected(429)
    with pytest.raises(HTTPStatusRejected):
        current.execute(refusal, deadline=10)
    assert current._rate_stopped


@pytest.mark.parametrize('route,stage', [(ONLINE,'already-latched'),(SEARCH,'during-admission')])
def test_keeper_and_borrowed_attempt_rejected_without_durable_stop_or_physical_send(tmp_path, route, stage):
    scoped = generated_shared_scope(tmp_path)
    original = scoped.gate.snapshot()
    retry = policy()
    sent = []
    transport = ShaftTransport(lambda *_a, **_k: sent.append('admitted') or VaultResponse(200,{},{}),
                               local_constants=object())
    transport.bind_shared_pixiv_stop(scoped)
    configure = getattr(transport, 'bind_process_send_admission', None)
    if configure is not None:
        configure(retry.require_new_send_open)
    if stage=='already-latched':
        stop_at_fake_get_gate(retry)
    callback = (lambda: stop_at_fake_get_gate(retry)) if stage=='during-admission' else None
    # No headers, body secrets or returned data; this is the shared local
    # dispatch seam, not an OAuth, keeper-login or search API reproduction.
    try:
        transport._request('GET', route, {}, reserve=callback)
    except VaultError as error:
        assert error.code=='pixiv-network-stopped'
    assert sent==[]
    assert scoped.gate.snapshot()==original
    assert not scoped.gate.inflight_path.exists()


class SterileReader(LivePixivReadClient):
    def __init__(self, retry):
        self._retry_policy = retry
        self._cookie_user_id = None
        self.identity_checks = 0

    def require_identity(self):
        self.identity_checks += 1
        return '11'  # opaque test identity, never used to authenticate

    def _ensure_open(self, **kwargs):
        pass


@pytest.mark.parametrize('action,stage', [('bookmark_add','already-latched'),
                                          ('follow','during-admission'),
                                          ('bookmark_add','after-mark')])
def test_writer_blocks_new_fake_send_without_claiming_a_response(monkeypatch, action, stage):
    retry=policy()
    reader=SterileReader(retry)
    sent=[]
    writer=write.PixivWriteClient(reader, transport=lambda *_: sent.append('admitted'))
    scoped=SimpleNamespace(entered=0, exited=0)

    from contextlib import contextmanager
    @contextmanager
    def approved_fake_admission():
        scoped.entered += 1
        try:
            if stage=='during-admission':
                stop_at_fake_get_gate(retry)
            yield
        finally:
            scoped.exited += 1

    writer._post_admission=approved_fake_admission
    monkeypatch.setattr(writer,'_csrf_token',lambda *_: None)
    monkeypatch.setattr(writer,'_request',lambda *_: object())
    mark=(lambda: stop_at_fake_get_gate(retry)) if stage=='after-mark' else None
    if stage=='already-latched':
        stop_at_fake_get_gate(retry)
    intent=write.WriteIntent('offline-operation','11','22',action,author_id='33' if action=='bookmark_add' else None)
    try:
        result=writer.execute(intent,mark_dispatch=mark)
        assert sent==[]
        assert (result.status,result.reason,result.http_status)==('rejected','rate_limited',None)
        assert scoped.entered==scoped.exited==(0 if stage=='already-latched' else 1)
        assert reader.identity_checks==(0 if stage=='already-latched' else 1)
    finally:
        writer.close()


def test_owned_write_rechecks_at_the_http_send_after_host_preparation(monkeypatch):
    retry=policy()
    reader=SterileReader(retry)
    sent=[]
    owner=SimpleNamespace(_before_send=None,send_started=False,
                          remaining=lambda:5.0)
    writer=write.PixivWriteClient(reader)
    monkeypatch.setattr(writer,'_csrf_token',lambda *_:None)
    # No credentials or headers. Route constant stays internal to the owned
    # writer so its normal validation executes; the opener is always fake.
    monkeypatch.setattr(writer,'_request',lambda *_:Request(
        write.API_ORIGIN+'/bookmark_add.php',method='POST'))
    monkeypatch.setattr(writer._owned_transport,'session',lambda **_:nullcontext(owner))

    entered=[]
    def fake_open(*args,**kwargs):
        entered.append(True)
        stop_at_fake_get_gate(retry)
        if owner._before_send is not None:owner._before_send()
        owner.send_started=True
        sent.append('HTTP leaf seen')
        raise ValueError('offline fake ended')
    monkeypatch.setattr(write,'_OwnedHTTPSHandler',lambda owner: object())
    monkeypatch.setattr(write,'build_opener',lambda *_:SimpleNamespace(open=fake_open))
    try:
        result=writer.execute(write.WriteIntent('offline-owned','11','22','follow'))
        assert entered==[True] and sent==[]
        assert (result.status,result.reason,result.http_status)==('rejected','rate_limited',None)
    finally:
        writer.close()


@pytest.mark.parametrize('result', (200,429))
def test_open_process_preserves_attempt_and_real_server_stop_in_the_fake_gateway(tmp_path, result):
    scoped=generated_shared_scope(tmp_path)
    retry=policy()
    sent=[]
    transport=ShaftTransport(lambda *_a, **_k: sent.append(True) or VaultResponse(result,{},{}),
                             local_constants=object())
    transport.bind_shared_pixiv_stop(scoped)
    configure=getattr(transport,'bind_process_send_admission',None)
    if configure is not None:configure(retry.require_new_send_open)
    if result==429:
        with pytest.raises(VaultError,match='pixiv-network-stopped'):
            transport._request('GET',SEARCH,{})
    else:
        assert transport._request('GET',SEARCH,{}).status==200
    assert sent==[True]
    assert scoped.gate.snapshot().blocked is (result==429)


def test_open_process_keeps_normal_writer_successful(monkeypatch):
    reader=SterileReader(policy())
    sent=[]
    writer=write.PixivWriteClient(reader,transport=lambda *_: sent.append(True) or
                                 write.WriteHTTPResponse(200,b'{"error":false,"body":{}}'))
    monkeypatch.setattr(writer,'_csrf_token',lambda *_:None)
    monkeypatch.setattr(writer,'_request',lambda *_:object())
    try:
        result=writer.execute(write.WriteIntent('offline-open','11','22','follow'))
        assert sent==[True] and result.status=='confirmed'
    finally:
        writer.close()
