import asyncio
import pytest
from nicegui import Client, ui, core
from test_external_vault_ui import setup, drain_personal_view
from test_premium_borrow_routes import OwnReader
from pixivvault_nicegui.external_vault import VaultError
from pixivvault_nicegui.ui.external_vault_view import ExternalVaultView
from pixivvault_nicegui.ui.personal_ranking_view import PersonalRankingView

def test_busy_observer_does_not_block_event_loop():
    view=object.__new__(ExternalVaultView)
    view.closed=False;view.active=True;view.busy=True
    class BlockingVault:
        def status(self):raise AssertionError('busy observer called blocking status')
    view.vault=BlockingVault()
    view._observe_status()

@pytest.mark.asyncio
async def test_invalid_borrow_keeps_search_controls_and_can_retry_after_reunlock(tmp_path,monkeypatch):
    monkeypatch.setattr(core,'loop',asyncio.get_running_loop())
    services,vault,transport,pins=setup(tmp_path);client=Client(ui.page('/_z05_exhausted'))
    class Own(OwnReader):
        def close(self):pass
    own=services.live_client=Own()
    view=None;initial=None
    try:
        with client:
            view=PersonalRankingView(services);view.set_active(True);view.add_tag('tag')
            initial=view._context_task
            def reject(*a,**kw):raise VaultError('invalid-grant')
            normal_search=vault.search
            vault.search=reject
            await view.load()
            assert view.tags.enabled and view.fetch_button.enabled
            assert '借用アカウントの認証が無効' in view.notice.text
            assert view._borrow_controls.visible and view._borrow_choice.may_use_own
            assert view.page is None and own.calls==[]
            vault.lock();vault.unlock('fixture-password');view.availability()
            vault.search=normal_search
            await view.load()
            assert view.page.route=='borrowed' and set(view.gallery.cards)=={'123'}
            assert not view._borrow_controls.visible and own.calls==[]
    finally:
        try:await drain_personal_view(view,initial)
        finally:client.delete();vault.close();services.close()
