"""Known structured non-premium reason; synthetic transport only."""
import asyncio
from datetime import datetime, timezone
import pytest
from pixivvault_nicegui.external_vault import VaultError
from pixivvault_nicegui.external_vault_transport import ShaftTransport, VaultResponse, ACCOUNT
from pixivvault_nicegui.premium_read import unavailable_message
from pixivvault_nicegui.ui.personal_ranking_view import PersonalRankingView
from test_external_vault import profile

def test_structured_false_is_only_known_nonpremium_no_retry():
    calls=[]
    def request(method,url,**kwargs):
        calls.append(url)
        return VaultResponse(200,{'account':{'access_token':'synthetic','user':{'id':9,'is_premium':False}},'expiresAt':9000000})
    t=ShaftTransport(request,oauth_profiles=[profile()],clock=lambda:datetime.fromtimestamp(1000,timezone.utc))
    with pytest.raises(VaultError,match='not-premium') as error:t.fetch_account(1,'synthetic',{},1000)
    assert error.value.code=='not-premium' and calls==[ACCOUNT]

def test_display_reason_is_bounded_and_not_inferred_from_unknown():
    assert '非プレミアム' in unavailable_message('not-premium')
    assert '非プレミアム' in unavailable_message('borrow-accounts-unavailable',reason='not-premium')
    assert '非プレミアム' not in unavailable_message('borrow-accounts-unavailable',reason='unknown')
    assert unavailable_message('pixiv-network-stopped',reason='not-premium')==unavailable_message('pixiv-network-stopped')
    assert unavailable_message('unknown',reason='not-premium') is None

def run_view(error, monkeypatch):
    from nicegui import Client, core, ui
    from pixivvault_nicegui.services import ApplicationServices
    from test_external_vault_ui import drain_personal_view
    calls=[]
    class Vault:
        def status(self): return {'open':True,'mode':'nana7mi','transport_available':True}
        def ranking_preferences(self): return {}
        def search(self,*args,**kwargs): calls.append('borrow'); raise error
        def close(self): pass
    class Reader:
        def require_identity(self): calls.append('identity')
        def search_illusts(self,*args,**kwargs): calls.append('own-get'); return {'works':[]}
        def close(self): pass
    async def scenario():
        monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
        services=ApplicationServices(1)
        services.external_vault=Vault(); services.live_client=Reader()
        client=Client(ui.page('/_known_nonpremium_reason'))
        view=initial=None
        try:
            with client:
                view=PersonalRankingView(services)
                view.set_active(True)
                view.add_tag('synthetic')
                initial=view._context_task
                await view.load()
                return view.notice.text,calls
        finally:
            try: await drain_personal_view(view, initial)
            finally: client.delete(); services.close()
    return asyncio.run(scenario())

def test_actual_personal_view_displays_known_reason_without_new_get(monkeypatch):
    error=VaultError('borrow-accounts-unavailable');error.reason='not-premium'
    text,calls=run_view(error, monkeypatch)
    assert '非プレミアム' in text and calls==['borrow']

def test_stop_does_not_become_nonpremium_or_trigger_own_get(monkeypatch):
    text,calls=run_view(VaultError('pixiv-network-stopped'), monkeypatch)
    assert '非プレミアム' not in text and '停止' in text and calls==['borrow']
