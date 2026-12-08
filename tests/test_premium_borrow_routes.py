"""Synthetic wire/route acceptance; no credentials, cookies or external I/O."""
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit
import hashlib
import hmac
import json

import pytest
from pixivvault_nicegui import external_vault_transport as wire
from pixivvault_nicegui.external_vault import ExternalVaultService, VaultError
from pixivvault_nicegui.ranking_source import RankingSource, RankingQuery, RankingUnavailable
from test_external_vault import FixtureCrypto, FixtureTransport

NOW = 1000

def profile():
    return wire.OAuthProfile('fixture-app', 'ios', 'fixture', '1', 'salt', 'client', 'secret')

def transport(request):
    return wire.ShaftTransport(request, oauth_profiles=[profile()],
        clock=lambda: datetime(2026, 11, 8, tzinfo=timezone.utc))

def row(wid=12):
    return dict(id=wid, title='Synthetic work', type='illust', user=dict(id=7, name='Synthetic artist'),
        tags=[dict(name='sample')], page_count=1, x_restrict=0, illust_ai_type=1,
        image_urls=dict(medium='https://i.pximg.net/c/250x250_80_a2/img-master/img/2026/01/01/00/00/00/12_p0_square1200.jpg'),
        total_bookmarks=30, total_view=40, create_date='2026-11-01T00:00:00+09:00')

def test_signed_canonical_payout_request():
    seen=[]
    def request(method, url, **kwargs):
        seen.append((method,url,kwargs))
        return wire.VaultResponse(200, dict(uid=1, account=dict(access_token='fixture-access',
            refresh_token='fixture-refresh', user=dict(id=99,is_premium=True)), expiresAt=4600000))
    result=transport(request).fetch_account(1,'fixture-signing-key',{},NOW)
    method,url,kw=seen[0]
    assert (method,url,kw['body'])==('POST',wire.ACCOUNT,b'{"uid":1}')
    assert kw['headers']['X-Shaft-Sign']==hmac.new(b'fixture-signing-key',kw['body'],hashlib.sha256).hexdigest()
    assert result['account_uid']==99  # top-level uid is requester, not borrowed identity

def test_app_search_explicit_authorization():
    seen=[]
    def request(method,url,**kwargs):
        seen.append((method,url,kwargs));return wire.VaultResponse(200,{'illusts':[row()]})
    assert transport(request).search('fixture-access',wire.search_params('sample'))['illusts']
    headers=seen[0][2]['headers']
    assert 'X-Shaft-Explicit-Authorization' not in headers
    assert headers['Authorization']=='Bearer fixture-access'
    assert not any(k.lower()=='cookie' for k in headers)

def test_expired_stored_token_requests_payout_first():
    seen=[]
    def request(method,url,**kwargs):
        seen.append(url)
        assert url==wire.ACCOUNT
        return wire.VaultResponse(200,dict(account=dict(access_token='fresh-payout',
            refresh_token='fresh-refresh',user=dict(id=99,is_premium=True)),expiresAt=4600000))
    result=transport(request).fetch_account(1,'fixture-key',dict(refresh_token='stored',
        account_uid=99,token_expires_at_ms=0),NOW)
    assert result['access_token']=='fresh-payout'
    assert seen==[wire.ACCOUNT]


def test_expired_payout_refreshes_returned_credential_after_payout():
    seen=[]
    def request(method,url,**kwargs):
        seen.append(url)
        if url==wire.ACCOUNT:
            return wire.VaultResponse(200,dict(expired=True,account=dict(
                access_token='expired',refresh_token='payout-refresh',user=dict(id=99,is_premium=True))))
        if url==wire.OAUTH:
            form=parse_qs(kwargs['body'].decode())
            assert form['refresh_token']==['payout-refresh']
            return wire.VaultResponse(200,dict(access_token='renewed',refresh_token='rotated',expires_in=3600))
        assert url==wire.ONLINE
        return wire.VaultResponse(200,{})
    result=transport(request).fetch_account(1,'fixture-key',dict(refresh_token='stored',
        account_uid=99,token_expires_at_ms=0),NOW)
    assert result['access_token']=='renewed'
    assert seen[:2]==[wire.ACCOUNT,wire.OAUTH]


def test_quota_waits_for_all_exhausted_windows():
    assert wire.quota_retry_at({'quotas':[dict(remaining=0,resetsAt=2000000),
        dict(used=10,max=10,resetsAt=3000000)]},NOW)==3000

def test_payout_429_never_repeats():
    seen=[]
    def request(method,url,**kw):
        seen.append(url);return wire.VaultResponse(429,{'quotas':[dict(remaining=0,resetsAt=2000000)]})
    with pytest.raises(wire.RateLimited) as error:transport(request).fetch_account(1,'fixture',{},NOW)
    assert error.value.retry_at==2000 and seen==[wire.ACCOUNT]

def test_successful_payout_remembers_exhausted_quota_without_blocking_token():
    seen=[]
    def request(method,url,**kw):
        seen.append(url)
        return wire.VaultResponse(200,dict(uid=1,account=dict(access_token='valid',user=dict(id=99)),
            expiresAt=4600000,quotas=[dict(remaining=0,resetsAt=2000000)]))
    t=transport(request);slot={};result=t.fetch_account(1,'fixture',slot,NOW)
    assert result['access_token']=='valid' and result['payout_not_before']==2000
    with pytest.raises(wire.RateLimited):t.fetch_account(1,'fixture',slot,NOW)
    assert seen==[wire.ACCOUNT]

def test_requester_is_never_reported_as_borrowed_identity():
    seen=[]
    def request(method,url,**kw):
        seen.append(url)
        if url==wire.ACCOUNT:return wire.VaultResponse(200,dict(uid=1,expired=True,account=dict(refresh_token='dead')))
        return wire.VaultResponse(400,{'error':'invalid_grant'})
    with pytest.raises(VaultError):transport(request).fetch_account(1,'fixture',{},NOW)
    assert wire.INVALID not in seen

def test_dated_ranking_uses_shared_stop_gate_and_never_falls_back(tmp_path):
    from test_oauth_send_boundary import make_vault,OfflineWire,owned_scope
    from pixivvault_nicegui.external_vault_transport import UrlopenVaultRequest
    # Production-shaped wire emits an observed 429 at the new exact app route.
    v,request,scope=make_vault(tmp_path,[wire.VaultResponse(200,dict(uid=1,
        account=dict(access_token='valid',user=dict(id=99)),expiresAt=4600000)),
        wire.VaultResponse(429,{})])
    try:
        v.refresh(1)
        with pytest.raises(VaultError,match='pixiv-network-stopped'):v.ranking(date='20200102')
        assert scope.gate.snapshot().blocked
        count=len(request.calls)
        with pytest.raises(VaultError):v.search('sample')
        assert len(request.calls)==count
    finally:v.close()

def test_own_personal_fallback_labels_unavailable_conditions():
    from pixivvault_nicegui.premium_read import PremiumSearch
    own=OwnReader();packet=PremiumSearch(None,own).search('sample',100)
    assert packet['illusts']==[] and 'ブクマ数下限は未適用' in packet['order_label']
    assert len(own.calls)==2

@pytest.mark.asyncio
async def test_ui_setup_requires_user_key_and_clears_input(tmp_path,monkeypatch):
    from nicegui import Client,ui
    from types import SimpleNamespace
    from pixivvault_nicegui.ui.external_vault_view import ExternalVaultView
    t=FixtureTransport();v=ExternalVaultService(tmp_path/'ui-vault',transport=t,crypto=FixtureCrypto())
    monkeypatch.setattr(v,'start_keeper',lambda **kw:None)
    client=Client(ui.page('/_borrow_setup'))
    view=None
    try:
        with client:view=ExternalVaultView(SimpleNamespace(external_vault=v))
        assert view.secret.value in ('',None)
        view.password.set_value('generated-password');view.uid_text.set_value('1')
        await view.action('initialize')
        assert not v.status()['open'] and not t.calls
        assert '署名キーを入力' in view.notice.text
        view.password.set_value('generated-password');view.uid_text.set_value('1');view.secret.set_value('synthetic-user-key')
        await view.action('initialize')
        assert v.status()['open'] and v._snapshot()[1]['secret_key']=='synthetic-user-key'
        assert not t.calls and view.secret.value==''
    finally:
        if view:view.close()
        client.delete();v.close()

@pytest.mark.asyncio
async def test_header_toggle_unlocks_through_popup_with_earlier_vault_password(tmp_path,monkeypatch):
    import asyncio
    from nicegui import Client,ui,core
    from types import SimpleNamespace
    from pixivvault_nicegui.premium_gate import PremiumAuthorization
    from pixivvault_nicegui.ui.shell import DemoShell
    from test_external_vault_ui import setup
    from test_premium_authorization import Protection,CHECK,TEST_PASSWORD
    from pixivvault_nicegui import external_vault_autounlock
    monkeypatch.setattr(core,'loop',asyncio.get_running_loop())
    protection=Protection();monkeypatch.setattr(external_vault_autounlock,'_dpapi',protection)
    services,v,t,_=setup(tmp_path)
    v.lock();monkeypatch.setattr(v,'start_keeper',lambda **kw:None)
    gate=PremiumAuthorization(v,protect=protection,verifier=CHECK,clock=lambda:1000)
    v.premium_authorization=gate;services.premium_authorization=gate
    default=tmp_path/'default.txt';default.write_bytes(b'99999\n');services.default_uid_path=default
    client=Client(ui.page('/_borrow_popup_unlock'));shell=None
    try:
        with client:shell=DemoShell(services)
        dialog=shell.borrow_dialog
        assert dialog is not None and not gate.status()['enabled']
        task=asyncio.create_task(shell.borrow_changed(SimpleNamespace(value=True)))
        await asyncio.sleep(0)
        dialog.password.set_value(TEST_PASSWORD);dialog.password_dialog.submit(True)
        for _ in range(500):
            if dialog.legacy_box.visible or task.done():break
            await asyncio.sleep(.01)
        # activation password differs from the vault's: the popup asks for the earlier one
        assert dialog.legacy_box.visible and not v.status()['open']
        dialog.legacy.set_value('fixture-password');dialog.password_dialog.submit(True)
        await asyncio.wait_for(task,10)
        assert gate.status()['enabled'] and v.status()['open'] and t.calls==[]
        assert v._snapshot()[1]['shaft_uids']==[99999]  # the fixed UID file is the authority (original)
        assert shell.borrow_switch.value
    finally:
        if shell:shell.close()
        client.delete();gate.close();services.close()

@pytest.mark.asyncio
async def test_app_start_reflects_fixed_uid_file_into_an_opened_vault(tmp_path,monkeypatch):
    import asyncio
    from nicegui import Client,ui,core
    from pixivvault_nicegui.premium_gate import PremiumAuthorization
    from pixivvault_nicegui.ui.shell import DemoShell
    from test_external_vault_ui import setup
    from test_premium_authorization import Protection,CHECK
    monkeypatch.setattr(core,'loop',asyncio.get_running_loop())
    services,v,t,_=setup(tmp_path)
    v.lock();monkeypatch.setattr(v,'start_keeper',lambda **kw:None)
    gate=PremiumAuthorization(v,protect=Protection(),verifier=CHECK,clock=lambda:1000)
    v.premium_authorization=gate;services.premium_authorization=gate
    default=tmp_path/'default.txt';services.default_uid_path=default
    client=Client(ui.page('/_borrow_start_uids'));shell=None
    try:
        v.unlock('fixture-password');gate._enabled=True  # restored ON with an opened vault
        assert v.registered_uids()==[1]
        default.write_bytes(b'99999\n24680\n')
        with client:shell=DemoShell(services)
        assert v.registered_uids()==[99999,24680] and t.calls==[]
        # A broken file leaves the saved UIDs alone and never stops start-up.
        default.write_bytes(b'12345\nabc\n')
        with client:other=DemoShell(services)
        assert v.registered_uids()==[99999,24680]
        other.close()
    finally:
        if shell:shell.close()
        client.delete();gate.close();services.close()

@pytest.mark.asyncio
async def test_header_toggle_and_library_search_entry_are_local_until_fetch(tmp_path,monkeypatch):
    import asyncio
    from nicegui import Client,ui,core
    from types import SimpleNamespace
    from pixivvault_nicegui.ui.shell import DemoShell,NAVIGATION,AVAILABLE_TABS
    from test_external_vault_ui import setup
    monkeypatch.setattr(core,'loop',asyncio.get_running_loop())
    services,v,t,_=setup(tmp_path)
    v.lock();monkeypatch.setattr(v,'start_keeper',lambda **kw:None)
    monkeypatch.setattr(v,'_write_auto',lambda enabled:None)
    client=Client(ui.page('/_borrow_navigation'));shell=None
    try:
        with client:shell=DemoShell(services)
        assert shell.borrow_switch is not None and not shell.borrow_switch.value
        await shell.borrow_changed(SimpleNamespace(value=True))
        # The removed Shaft tab must not exist as a navigation entry or tab at all.
        assert 'external' not in dict(NAVIGATION) and 'external' not in AVAILABLE_TABS
        assert not any('Shaft' in label or '外部連携' in label for _,label in NAVIGATION)
        assert not v.status()['open']
        v.unlock('fixture-password');shell.sync_borrow()
        assert shell.borrow_switch.value and t.calls==[]
        shell.open_premium_search('sample')
        assert shell.active_tab=='personal' and shell.personal_view.selected_tags()==('sample',) and t.calls==[]
        await shell.borrow_changed(SimpleNamespace(value=False))
        assert not v.status()['open'] and not shell.borrow_switch.value
    finally:
        if shell:shell.close()
        client.delete();services.close()
        await asyncio.sleep(0)

def test_ranking_app_route_is_exact_and_authenticated():
    seen=[]
    def request(method,url,**kw):
        seen.append((method,url,kw));return wire.VaultResponse(200,{'illusts':[row()]})
    t=transport(request)
    assert t.ranking('fixture',mode='day',date='20200102',offset=30)['illusts']
    assert urlsplit(seen[0][1]).path=='/v1/illust/ranking'
    assert parse_qs(urlsplit(seen[0][1]).query)['date']==['2020-01-02']
    assert 'X-Shaft-Explicit-Authorization' not in seen[0][2]['headers']
    with pytest.raises(VaultError):t.ranking('fixture',mode='https://other.invalid')

def test_vault_ranking_reuses_encrypted_slot(tmp_path):
    class T(FixtureTransport):
        def ranking(self,token,**kwargs):self.calls.append(('ranking',kwargs));return {'illusts':[row()]}
    t=T();v=ExternalVaultService(tmp_path/'v',crypto=FixtureCrypto(),transport=t,clock=lambda:NOW)
    try:
        v.initialize('password','1','fixture-key');v.refresh()
        assert v.ranking(mode='day',date='20200102')['illusts']
        assert len([c for c in t.calls if c[0]=='refresh'])==1
    finally:v.close()

class OwnReader:
    def __init__(self):self.calls=[]
    def require_identity(self):self.calls.append('identity')
    def get_ranking(self,**kw):self.calls.append(('ranking',kw));return []
    def search_illusts(self,*args,**kw):self.calls.append(('search',args,kw));return {'works':[]}

class Premium:
    def __init__(self,error=None):self.error=error;self.calls=[]
    def status(self):return dict(open=True,mode='nana7mi',transport_available=True)
    def search(self,*a,**kw):
        self.calls.append(('search',a,kw))
        if self.error:raise VaultError(self.error)
        return {'illusts':[row()], 'next_url':None}
    def ranking(self,**kw):
        self.calls.append(('ranking',kw))
        if self.error:raise VaultError(self.error)
        return {'illusts':[row()], 'next_url':None}

class ConfiguredPremium(Premium):
    def __init__(self,error=None,**state):
        from types import SimpleNamespace
        super().__init__(error)
        self.enabled=True
        self.state=dict(open=True,mode='nana7mi',transport_available=True)
        self.state.update(state)
        self.premium_authorization=SimpleNamespace(status=lambda: {'enabled':self.enabled})

    def status(self):
        return self.state


def test_date_ranking_uses_premium_and_keeps_own_session_separate():
    own=OwnReader();premium=Premium()
    page=RankingSource(own,premium).fetch(RankingQuery(date='20200102'))
    assert page.items[0].record.author_name=='Synthetic artist'
    assert premium.calls[0][0]=='ranking' and own.calls==[]

def test_tag_ranking_retains_next_page():
    own=OwnReader();premium=Premium()
    page=RankingSource(own,premium).fetch(RankingQuery(tag='sample'),page=2)
    assert len(page.items)==1 and premium.calls[0][2]['offset']==30

@pytest.mark.parametrize('error',['rate-limited','backoff','payout-failed','locked','busy'])
@pytest.mark.parametrize('query',[RankingQuery(tag='sample'),RankingQuery(date='20200102')])
def test_borrow_unavailable_never_sends_own_api_without_choice(error,query):
    from pixivvault_nicegui.premium_read import BorrowedReadUnavailable
    own=OwnReader()
    with pytest.raises(BorrowedReadUnavailable) as failure:
        RankingSource(own,Premium(error)).fetch(query)
    assert failure.value.may_use_own
    assert own.calls==[]


@pytest.mark.parametrize('opened',[False,True])
def test_personal_borrow_on_does_not_send_own_api_without_choice(opened):
    from pixivvault_nicegui.premium_read import BorrowedReadUnavailable, PremiumSearch
    own=OwnReader()
    vault=ConfiguredPremium('payout-failed',open=opened)
    with pytest.raises(BorrowedReadUnavailable,match='payout-failed' if opened else 'locked'):
        PremiumSearch(vault,own).search('sample')
    assert own.calls==[]


def test_own_choice_applies_to_one_ranking_and_keeps_its_continuation():
    from pixivvault_nicegui.premium_read import BorrowedReadUnavailable
    from pixivvault_nicegui.ranking_source import merge_pages

    class Own(OwnReader):
        def get_ranking(self,**kw):
            super().get_ranking(**kw)
            return [dict(illust_id=101+kw['page'],user_id=99,url='https://i.pximg.net/fixture.png')]

    query=RankingQuery(date='20200102')
    own=Own()
    vault=ConfiguredPremium('busy')
    source=RankingSource(own,vault)
    with pytest.raises(BorrowedReadUnavailable):
        source.fetch(query)
    first=source.fetch(query,own_once=True)
    vault.error=None
    second=source.fetch(query,2,previous=first)
    assert merge_pages(first,second).route=='own-once'
    assert '本人の経路' in second.order_label
    assert [call[1]['page'] for call in own.calls if isinstance(call,tuple)]==[1,2]
    assert source.fetch(query).route=='borrowed'
    assert len(own.calls)==4


def test_ranking_borrowed_retry_cannot_send_own_api_even_after_off():
    from pixivvault_nicegui.ranking_source import RankingReadFailed

    own=OwnReader()
    vault=ConfiguredPremium()
    vault.enabled=False
    source=RankingSource(own,vault)
    query=RankingQuery(tag='sample')
    with pytest.raises(RankingReadFailed) as error:
        source.fetch(query,borrow_only=True)
    assert error.value.code=='premium-disabled'
    assert not own.calls
    assert source.fetch(query).route=='own'
    assert own.calls and not vault.calls


def test_personal_choice_shows_unsupported_conditions_before_sending():
    from pixivvault_nicegui.personal_ranking import PersonalRankingSource
    from pixivvault_nicegui.premium_read import BorrowedReadUnavailable, PremiumSearch

    own=OwnReader()
    vault=ConfiguredPremium('borrow-accounts-cooling-down')
    vault.premium_pool_status=lambda: ({'wait':102}, {'wait':42.5})
    source=PersonalRankingSource(PremiumSearch(vault,own))
    with pytest.raises(BorrowedReadUnavailable) as failure:
        source.fetch(['sample'],{'sort':'date_asc','bookmark_min':100})
    assert failure.value.may_use_own and failure.value.retry_seconds==43
    assert all(label in failure.value.own_note for label in ('投稿が古い順','ブクマ数下限','先頭ページ'))
    assert own.calls==[]
    page=source.fetch(['sample'],{'sort':'date_asc','bookmark_min':100},own_once=True)
    assert page.exhausted and page.route=='own' and len(own.calls)==2
    with pytest.raises(BorrowedReadUnavailable) as failure:
        source.fetch(['sample'],{},start_date='2026-10-01')
    assert not failure.value.may_use_own and '期間を指定できません' in failure.value.own_note
    with pytest.raises(VaultError,match='fallback-date-range-unavailable'):
        source.fetch(['sample'],{},start_date='2026-10-01',own_once=True)
    assert len(own.calls)==2


@pytest.mark.parametrize(('state','code'),[
    ('stopped','pixiv-network-stopped'),('unavailable','borrow-stop-unverified'),
    ('oauth','pixiv-outcome-uncertain'),('vault','vault-state-unavailable'),
])
def test_stale_own_choice_rechecks_stop_outcome_and_storage(state,code):
    from types import SimpleNamespace
    from pixivvault_nicegui.premium_read import BorrowedReadUnavailable, PremiumSearch

    own=OwnReader()
    vault=ConfiguredPremium('busy')
    adapter=PremiumSearch(vault,own)
    with pytest.raises(BorrowedReadUnavailable):
        adapter.search('sample')
    if state in ('stopped','unavailable'):
        vault.transport=SimpleNamespace(inspect_network_stop=lambda: {'state':state})
    elif state=='oauth':
        vault.state['oauth_review_required']=True
    else:
        vault.state['inspection_error']='invalid-generation'
    with pytest.raises(VaultError,match=code):
        adapter.search('sample',own_once=True)
    with pytest.raises(VaultError,match=code):
        adapter.search('sample')
    assert not own.calls


def test_confirmed_vault_lock_and_uncertain_vault_lock_differ(tmp_path):
    from types import SimpleNamespace
    from pixivvault_nicegui.premium_read import BorrowedReadUnavailable, PremiumSearch

    vault=ExternalVaultService(tmp_path/'v',crypto=FixtureCrypto(),transport=FixtureTransport())
    vault.premium_authorization=SimpleNamespace(status=lambda: {'enabled':True})
    own=OwnReader()
    adapter=PremiumSearch(vault,own)
    try:
        vault.initialize('synthetic-password','1','synthetic-signing')
        vault.lock()
        with pytest.raises(BorrowedReadUnavailable,match='locked') as failure:
            adapter.search('sample')
        assert failure.value.may_use_own and not own.calls
        adapter.search('sample',own_once=True)
        assert len(own.calls)==2
        vault.unlock('synthetic-password')
        vault._data['slots']['1']['oauth_send_pending']=True
        vault.lock()
        with pytest.raises(VaultError,match='vault-unlock-required'):
            adapter.search('sample',own_once=True)
        assert len(own.calls)==2
    finally:
        vault.close()


def test_vault_lock_does_not_wait_for_an_active_budget_reservation(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    vault=ExternalVaultService(tmp_path/'v',crypto=FixtureCrypto(),transport=FixtureTransport())
    try:
        vault.initialize('synthetic-password','1','synthetic-signing')
        vault.enable_request_budget()
        # A reservation holds this lock while it can check the authorization
        # lock, which the real Disable action holds while locking the vault.
        with ThreadPoolExecutor(max_workers=1) as worker:
            with vault._request_budget._lock:
                worker.submit(vault.lock).result(timeout=3)
        assert not vault.status()['open']
        vault.require_own_read_safe()
    finally:
        vault.close()


def test_saved_budget_state_must_be_readable_before_an_own_choice(tmp_path):
    from types import SimpleNamespace
    from pixivvault_nicegui.premium_read import PremiumSearch

    vault=ExternalVaultService(tmp_path/'v',crypto=FixtureCrypto(),transport=FixtureTransport())
    own=OwnReader()
    try:
        vault.initialize('synthetic-password','1','synthetic-signing')
        vault.enable_request_budget()
        vault.premium_authorization=SimpleNamespace(status=lambda: {'enabled':True})
        vault._request_budget.path.write_bytes(b'corrupt synthetic budget')
        with pytest.raises(VaultError,match='premium-budget-unavailable'):
            PremiumSearch(vault,own).search('sample',own_once=True)
        assert not own.calls
    finally:
        vault.close()


def test_budget_replacement_can_publish_while_status_reads_previous_snapshot(tmp_path):
    from pixivvault_nicegui.managed_generations import _open_shared

    vault=ExternalVaultService(tmp_path/'v',crypto=FixtureCrypto(),transport=FixtureTransport())
    try:
        vault.initialize('synthetic-password','1','synthetic-signing')
        vault.enable_request_budget()
        budget=vault._request_budget
        budget.reserve('payout',1)
        with _open_shared(budget.path) as prior:
            budget.reserve('payout',1)
            previous=vault.crypto.decrypt(prior.read(),vault._key)
        assert len(previous['events']['payout:1'])==1
        assert vault.premium_pool_status()[0]['payouts']==2
    finally:
        vault.close()


@pytest.mark.parametrize('ranking',[False,True])
def test_own_choice_rechecks_storage_at_dispatch_after_identity(ranking):
    from pixivvault_nicegui.premium_read import PremiumSearch
    from pixivvault_nicegui.ranking_source import RankingReadFailed
    from pixivvault_nicegui.request_policy import request_send_checkpoint

    vault=ConfiguredPremium('busy')

    class Own(OwnReader):
        def require_identity(self):
            super().require_identity()
            vault.state['oauth_review_required']=True

        def search_illusts(self,*args,**kw):
            request_send_checkpoint()
            return super().search_illusts(*args,**kw)

        def get_ranking(self,**kw):
            request_send_checkpoint()
            return super().get_ranking(**kw)

    own=Own()
    if ranking:
        with pytest.raises(RankingReadFailed) as error:
            RankingSource(own,vault).fetch(RankingQuery(date='20200102'),own_once=True)
        assert error.value.code=='pixiv-outcome-uncertain'
    else:
        with pytest.raises(VaultError,match='pixiv-outcome-uncertain'):
            PremiumSearch(vault,own).search('sample',own_once=True)
    assert own.calls==['identity']

@pytest.mark.parametrize('error',['pixiv-network-stopped','pixiv-outcome-uncertain','socket-shutdown-unverified'])
def test_stop_and_unknown_never_start_own_fallback(error):
    own=OwnReader()
    with pytest.raises(Exception):RankingSource(own,Premium(error)).fetch(RankingQuery(tag='sample'))
    assert own.calls==[]


@pytest.mark.parametrize('mode,r18,app_mode', [
    ('daily', False, 'day'), ('weekly', True, 'week_r18'),
    ('monthly', False, 'month'), ('rookie', False, 'week_rookie'),
])
def test_undated_ranking_uses_borrowed_api(mode, r18, app_mode):
    class RankingPremium(ConfiguredPremium):
        def ranking(self, **kwargs):
            self.calls.append(kwargs)
            values = dict(row(), x_restrict=int(r18), total_view=24,
                          total_bookmarks=7, illust_ai_type=1, create_date='2020-01-01')
            return {'illusts': [values]}

    own, premium = OwnReader(), RankingPremium()
    page = RankingSource(own, premium).fetch(RankingQuery(mode=mode, r18=r18, exclude_ai=True))
    item, = page.items
    assert page.route == 'borrowed'
    assert premium.calls == [dict(mode=app_mode, date=None, offset=0)]
    assert own.calls == []
    assert item.rank == 1 and item.view_count == 24
    assert item.record.bookmark_count == 7 and item.record.created_at == '2020-01-01'
    assert item.previous_rank is item.rating_count is None


def test_borrowed_ranking_preserves_cursor_positions_and_filters_unknown_ai():
    class RankingPremium(ConfiguredPremium):
        supports_page_sessions = True
        session = object()

        def ranking(self, **kwargs):
            self.calls.append(kwargs)
            if not kwargs['offset']:
                unknown_ai = row(13)
                unknown_ai.pop('illust_ai_type')
                return {'illusts': [dict(row(), illust_ai_type=2), unknown_ai],
                        'next_url': 'https://app-api.pixiv.net/v1/illust/ranking?mode=day&filter=for_ios&offset=2',
                        '_borrow_session': self.session}
            return {'illusts': [dict(row(), illust_ai_type=1)], '_borrow_session': self.session}

    own, premium = OwnReader(), RankingPremium()
    source = RankingSource(own, premium)
    query = RankingQuery(exclude_ai=True)
    first = source.fetch(query)
    assert first.items == () and not first.exhausted
    second = source.fetch(query, 2, previous=first)
    item, = second.items
    assert item.rank == 3 and second.exhausted
    assert premium.calls[-1]['offset'] == 2
    assert premium.calls[-1]['page_session'] is premium.session
    assert own.calls == []
    premium.enabled = False
    with pytest.raises(ValueError):
        source.fetch(query, 2, previous=first)
    assert own.calls == []


@pytest.mark.parametrize('content', ['manga', 'ugoira', 'novel'])
def test_unsupported_borrowed_ranking_does_not_send_own(content):
    own, premium = OwnReader(), ConfiguredPremium()
    source = RankingSource(own, premium)
    with pytest.raises(ValueError) as failure:
        source.fetch(RankingQuery(content=content))
    assert getattr(failure.value, 'code', None) == 'borrow-unsupported'
    assert own.calls == premium.calls == []
    premium.enabled = False
    if content != 'novel':
        assert source.fetch(RankingQuery(content=content)).route == 'own'
        assert own.calls


@pytest.mark.parametrize('failure_code', ['pixiv-network-stopped', 'payout-failed'])
def test_undated_ranking_failure_never_uses_own(failure_code):
    own = OwnReader()
    with pytest.raises(ValueError) as failure:
        RankingSource(own, ConfiguredPremium(failure_code)).fetch(RankingQuery())
    assert getattr(failure.value, 'code', None) == failure_code
    assert own.calls == []


_AUTHOR_ROUTE = 'https://app-api.pixiv.net/v1/user/illusts'
_AUTHOR_ACCESS = 'fixture-author-wire-access'


def test_borrowed_author_get_is_pinned_and_uses_stop_gate(tmp_path):
    from test_oauth_send_boundary import make_vault
    v, request, scope = make_vault(tmp_path, [
        wire.VaultResponse(200, dict(uid=1,
            account=dict(access_token=_AUTHOR_ACCESS, user=dict(id=99)), expiresAt=4600000)),
        wire.VaultResponse(200, {'illusts': [row()]}),
        wire.VaultResponse(403, {}),
    ])
    try:
        v.refresh(1)
        page = v.user_illusts('7', with_page_session=True)
        session = page['_borrow_session']
        count = len(request.calls)
        with pytest.raises(VaultError, match='stale-page'):
            v.user_illusts('8', offset=3, page_session=session)
        assert len(request.calls) == count
        with pytest.raises(VaultError, match='pixiv-network-stopped'):
            v.user_illusts('7', offset=3, page_session=session)
        assert scope.gate.snapshot().blocked
        assert len(request.calls) == count + 1
        with pytest.raises(VaultError):
            v.user_illusts('7', offset=3, page_session=session)
        assert len(request.calls) == count + 1
    finally:
        v.close()


def test_borrowed_author_wire_is_get_only_and_cookie_free():
    seen = []

    def request(method, url, **kwargs):
        seen.append((method, url, kwargs['headers']))
        return wire.VaultResponse(200, {'illusts': []})

    t = transport(request)
    t.user_illusts(_AUTHOR_ACCESS, user_id='7', offset=3)
    (method, url, headers), = seen
    assert method == 'GET' and url.split('?')[0] == _AUTHOR_ROUTE
    assert parse_qs(urlsplit(url).query) == {
        'user_id': ['7'], 'type': ['illust'], 'filter': ['for_ios'], 'offset': ['3']}
    assert all(key.lower() != 'cookie' for key in headers)
    assert headers['Authorization'] == 'Bearer ' + _AUTHOR_ACCESS
    with pytest.raises(VaultError, match='pixiv-method-rejected'):
        t._request('POST', _AUTHOR_ROUTE, {}, b'')
    assert len(seen) == 1


def test_cancelled_author_get_never_counts_as_a_borrowed_account_failure(tmp_path):
    from test_oauth_send_boundary import make_vault
    from pixivvault_nicegui.request_policy import request_scope

    v, request, _ = make_vault(tmp_path, [
        wire.VaultResponse(200, dict(uid=1,
            account=dict(access_token=_AUTHOR_ACCESS, user=dict(id=99)), expiresAt=4600000)),
        wire.VaultResponse(200, {'illusts': []}),
    ])

    def cancelled():
        raise VaultError('stale-page')

    try:
        v.refresh(1)
        count = len(request.calls)
        with request_scope(before_send=cancelled):
            with pytest.raises(VaultError, match='stale-page'):
                v.user_illusts('7')
        assert len(request.calls) == count
        assert v._snapshot()[1]['slots']['1']['consecutive_failures'] == 0
    finally:
        v.close()
