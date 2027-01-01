"""Fixed-source offline unit and Native binding tests. All evidence is generated."""
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from pixivvault_nicegui import auth_status as A
from pixivvault_nicegui import pixiv_read_client
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped
from pixivvault_nicegui.native_auth_result import NativeAuthResult
from pixivvault_nicegui.native_startup import NativeProfileBinding


def status(code='verified', http=None, *, principal='17', restart=False, origin=None):
    result = NativeAuthResult(code, http, origin)
    return replace(A.status_from_result(result, principal), result_code=code,
                   status_code=http, restart_needed=restart, response_origin=origin)


@pytest.mark.parametrize(('runtime','active','raw','snippet','positive'), [
    ('applying', '17', status(), '反映中', False),
    ('stored', '17', status(), '未反映', False),
    ('starting', '17', status(), '起動準備中', False),
    ('failed', '17', status(), '準備を完了できません', False),
    ('closing', '17', status(), '終了処理中', False),
    ('active', None, status(), '未確認', False),
    ('active', '18', status(), '未確認', False),
    ('active', '17', status(), 'この起動で認証を確認済み', True),
    ('active', '17', status('recovered_restart'), '再起動が必要', False),
    ('active', '17', status(restart=True), '再起動が必要', False),
    ('active', None, status('identity_unverified'), 'ログイン状態を確認できません', False),
    ('active', None, status('cookie_unreadable'), 'Cookie読込不可', False),
    ('active', None, A.CHECKING, 'チェック中', False),
    ('active', None, A.UNCHECKED, '未確認', False),
    ('active', '17', A.UNCHECKED, 'この起動で認証を確認済み', True),
])
def test_header_never_promotes_only_a_selected_file(runtime, active, raw, snippet, positive):
    view = A.present_active_status(raw, runtime=runtime, active_identity=active)
    assert snippet in view.text
    assert view.ok is positive
    assert 'ユーザーID' not in view.text
    assert ('この起動で認証を確認済み' in view.text) is positive


@pytest.mark.parametrize(('code','http','local','process','snippet'), [
    ('stopped',429,(),False,'以前のアクセス制限'),
    ('stopped',403,(),False,'アクセス拒否'),
    ('stopped',401,(),False,'認証エラー'),
    ('uncertain',None,(),False,'前回の通信結果が不明'),
    ('rate_limited',429,(),False,'今回の認証確認'),
    ('process_rate_stopped',429,(),False,'この起動でのアクセス制限'),
    ('busy',None,(429,),False,'以前のアクセス制限'),
    ('verified',None,(403,),False,'アクセス拒否'),
    ('verified',None,(401,),False,'認証エラー'),
    ('verified',None,(),True,'この起動でのアクセス制限'),
])
def test_known_stop_wins_and_provenance_is_not_invented(code, http, local, process, snippet):
    source = 'received' if code == 'rate_limited' else None
    view=A.present_active_status(status(code,http,origin=source), runtime='active', active_identity='17',
                                 observed_stops=local, process_rate_stopped=process)
    assert not view.ok
    assert snippet in view.text
    assert ('返されました' in view.text) is (code=='rate_limited')
    assert '期限切れ' not in view.text


class UnexpectedIo(Exception):
    pass


def fake_readiness_binding(monkeypatch):
    def forbidden(*args, **kwargs):
        raise UnexpectedIo('projection/fixture attempted credential I/O or a request')

    class Reader:
        _identity = None
        def _identity_snapshot(self):
            return self._identity, 3
        require_identity = forbidden

    monkeypatch.setattr(pixiv_read_client, 'LivePixivReadClient', Reader)
    snapshot = SimpleNamespace(revision=4,cookie_file=Path('generated-effective-selection'))
    store = SimpleNamespace(snapshot=lambda:snapshot)
    binding = NativeProfileBinding(store)
    binding.auth_stop_required = True
    store.snapshot = forbidden
    services = SimpleNamespace(closing=False, live_client=Reader(), process_rate_stopped=False,
                               media_startup=SimpleNamespace(ready=True,failed=False))
    binding._shared_event_services = services
    return binding, services


def test_adoption_projection_checks_only_current_reader_and_not_file(monkeypatch):
    binding, services = fake_readiness_binding(monkeypatch)
    binding._publish_auth(NativeAuthResult('verified'),False,identity=('17',28))
    raw = binding.auth_status.status
    assert raw.ok and not binding.presented_auth_status(services,raw).ok
    services.live_client._identity = '17'
    assert binding.presented_auth_status(services,raw).ok
    binding._header_cookie_saved_not_applied = True
    assert '未反映' in binding.presented_auth_status(services,raw).text
    binding._header_cookie_saved_not_applied = False
    binding._shared_event_services = object()
    assert not binding.presented_auth_status(services,raw).ok
    binding._shared_event_services = services
    services.live_client = type(services.live_client)()
    assert not binding.presented_auth_status(services,raw).ok


@pytest.mark.asyncio
async def test_unsaved_candidate_cannot_publish_success_but_stop_is_relayed(monkeypatch):
    binding, services = fake_readiness_binding(monkeypatch)
    current = Path('generated-effective-selection')
    candidate = Path('test-draft-selection')
    binding._configured_cookie = lambda: current
    binding.cookie_replaced_since_launch = lambda: False
    seen=[]
    binding.auth_status.subscribe(lambda *_args: seen.append(_args))

    async def fake_check(cookie, *, manual, publish):
        assert not publish
        return NativeAuthResult('verified'), ('17',28)
    monkeypatch.setattr(binding, '_check_authentication_with_identity', fake_check)
    result = await binding.check_selected_authentication(candidate)
    assert result.ok and not seen and binding.auth_status.status is A.CHECKING
    await binding.check_selected_authentication(current)
    assert len(seen) == 1 and seen[0][0].ok

    async def stop_check(cookie, *, manual, publish):
        assert not publish
        return NativeAuthResult('stopped',403), None
    monkeypatch.setattr(binding, '_check_authentication_with_identity', stop_check)
    await binding.check_selected_authentication(candidate)
    assert len(seen)==2 and seen[-1][0].status_code==403


@pytest.mark.parametrize('kind,outcome', [
    ('stored', 'stopped'),('observed','rate_limited'),('process','process_rate_stopped'),
])
def test_429_source_is_not_conflated_before_presentation(monkeypatch,tmp_path,kind,outcome):
    from threading import Event
    binding, _services = fake_readiness_binding(monkeypatch)

    def stop_before_network():
        if kind == 'process':
            error=pixiv_read_client.HTTPStatusRejected(429)
            error.process_rate_stopped=True
        else:
            error=ManagedNetworkStopped(429)
            if kind == 'observed':
                error.observed_response=True
        raise error

    monkeypatch.setattr(binding.auth_retry_policy,'require_rate_open',stop_before_network)
    result, identity = binding._verify_auth_result(tmp_path/'not-a-real-file',Event())
    assert (result.code,result.status_code,identity)==(outcome,429,None)


@pytest.mark.asyncio
async def test_saved_extension_selection_does_not_make_old_same_account_reader_ready(monkeypatch):
    binding, services = fake_readiness_binding(monkeypatch)
    services.live_client._identity = '17'
    binding._configured_cookie = lambda: Path('new-generated-selection')
    binding.cookie_replaced_since_launch = lambda: True

    async def fake_existing_auth_check(cookie, *, imported, ordinary_startup, startup_followup):
        assert imported
        assert not ordinary_startup and startup_followup == []
        binding._publish_auth(NativeAuthResult('verified'),True,identity=('17',29))
        return NativeAuthResult('verified'), None
    monkeypatch.setattr(binding,'_check_authentication_with_identity',fake_existing_auth_check)
    await binding.refresh_auth_status(imported=True)
    assert binding.auth_status.status.ok
    projected=binding.presented_auth_status(services,binding.auth_status.status)
    assert not projected.ok and '未反映' in projected.text


@pytest.mark.asyncio
@pytest.mark.parametrize(('stage', 'source', 'word', 'checks'), [
    ('local-policy-before', 'process', 'この起動でのアクセス制限', 0),
    ('local-policy-after', 'process', 'この起動でのアクセス制限', 1),
    ('durable-gate', 'persisted', '以前のアクセス制限', 1),
])
async def test_busy_reconcile_429_never_claims_a_new_response(tmp_path,monkeypatch,stage,source,word,checks):
    from contextlib import closing
    from test_fix_notice_round7_20261122 import linked_owners
    from test_fix_notice_round14_20261122 import native_binding
    import socket

    local, shared, _credential = linked_owners(tmp_path)
    calls={'recheck':0, 'wire':0}

    def no_wire(*_args,**_kwargs):
        calls['wire'] += 1
        raise UnexpectedIo('source-path local check attempted wire')
    monkeypatch.setattr(socket.socket,'connect',no_wire)
    monkeypatch.setattr(socket.socket,'connect_ex',no_wire)
    monkeypatch.setattr(socket,'getaddrinfo',no_wire)

    with closing(native_binding(local,shared)) as binding:
        policy=binding.auth_retry_policy
        monkeypatch.setattr(binding,'_verify_auth_result',no_wire)
        original=policy.recheck_gate_notices
        def observe():
            calls['recheck'] += 1
            result=original()
            if stage=='local-policy-after':
                policy._latch_rate_stop(by_cleanup=False)
            return result
        monkeypatch.setattr(policy,'recheck_gate_notices',observe)
        if stage=='local-policy-before':
            policy._latch_rate_stop(by_cleanup=False)
        if stage=='durable-gate':
            shared.gate.trip(429)
        binding.auth_status.publish(A.status_from_result(NativeAuthResult('busy')))
        await binding.reconcile_busy_auth_status()
        raw=binding.auth_status.status
        assert raw.result_code=='rate_limited' and raw.response_origin==source
        visible=A.present_active_status(raw,runtime='active',active_identity='17')
        assert word in visible.text and '返されました' not in visible.text
        assert calls == {'recheck':checks, 'wire':0}
        if stage=='durable-gate':
            assert shared.gate.snapshot().status_code==429


def test_actual_response_path_uses_fresh_429_wording_only_after_mocked_send(tmp_path,monkeypatch):
    from threading import Event
    s=SimpleNamespace(revision=1,cookie_file=tmp_path/'unused')
    binding=NativeProfileBinding(SimpleNamespace(snapshot=lambda:s))
    fake_requests=[]

    class ExistingProbeTransport:
        def __init__(self,path):
            assert path == s.cookie_file
        def set_retry_policy(self, _policy):
            pass
        def require_identity(self):
            fake_requests.append('mock GET')
            raise pixiv_read_client.HTTPStatusRejected(429)
        def close(self):
            pass

    monkeypatch.setattr(pixiv_read_client,'LivePixivReadClient',ExistingProbeTransport)
    result,identity=binding._verify_auth_result(s.cookie_file,Event())
    assert identity is None and result.response_origin=='received' and fake_requests==['mock GET']
    binding._publish_auth(result,False,identity=None)
    view=A.present_active_status(binding.auth_status.status,runtime='active',active_identity='17')
    assert '今回の認証確認' in view.text and '返されました' in view.text
    assert fake_requests==['mock GET']


def test_unproven_rate_label_does_not_invent_wire():
    raw=status('rate_limited',429)
    view=A.present_active_status(raw,runtime='active',active_identity='17')
    assert '今回の応答は未確認' in view.text and '返されました' not in view.text


def test_needed_restart_cannot_be_overwritten_by_a_later_verified_status(monkeypatch):
    binding, services = fake_readiness_binding(monkeypatch)
    services.live_client._identity = '17'
    binding._header_cookie_saved_not_applied = True
    binding._recovery_restart_required = True
    binding._publish_auth(NativeAuthResult('verified'),False,identity=('17',28))
    rendered = binding.presented_auth_status(services,binding.auth_status.status)
    assert not rendered.ok and '再起動が必要' in rendered.text
    binding.managed_network_stop_scope = SimpleNamespace(
        gate=SimpleNamespace(_observed_stop_status=429))
    rendered = binding.presented_auth_status(services,binding.auth_status.status)
    assert not rendered.ok and '以前のアクセス制限' in rendered.text


def test_only_current_coordinator_installation_clears_pending_header(monkeypatch):
    binding, services = fake_readiness_binding(monkeypatch)
    services.live_client._identity = '17'
    binding._mark_extension_cookie_saved_pending()
    assert binding._header_cookie_saved_not_applied
    old, current = object(),object()

    def recognizes(snapshot, launch):
        assert launch == Path('generated-effective-selection')
        return snapshot is current
    binding._cookie_expiry_coordinator = SimpleNamespace(recognizes_renewal=recognizes)
    assert not binding._mark_verified_active_cookie_snapshot(old)
    assert binding._header_cookie_saved_not_applied
    assert binding._mark_verified_active_cookie_snapshot(current)
    assert not binding._header_cookie_saved_not_applied
    binding._header_cookie_saved_not_applied = True
    def coordinator_race(snapshot, launch):
        binding._cookie_expiry_coordinator = None
        return True
    binding._cookie_expiry_coordinator = SimpleNamespace(recognizes_renewal=coordinator_race)
    assert not binding._mark_verified_active_cookie_snapshot(current)
    assert binding._header_cookie_saved_not_applied
