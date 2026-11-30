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

@pytest.mark.asyncio
async def test_restarted_locked_vault_shows_choices_and_unlock_instructions(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from pixivvault_nicegui.external_vault import ExternalVaultService
    from pixivvault_nicegui.ui.premium_recovery_view import PremiumRecoveryPanel
    from test_external_vault import FixtureCrypto

    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services, prior, transport, _ = setup(tmp_path)
    root = prior.root
    prior.lock()
    prior.close()
    vault = services.external_vault = ExternalVaultService(
        root, crypto=FixtureCrypto(), transport=transport, clock=lambda: 1000)
    vault.premium_authorization = SimpleNamespace(
        status=lambda: {'enabled': True}, require_enabled=lambda: None)

    class Own(OwnReader):
        def close(self):
            pass

    own = services.live_client = Own()
    client = Client(ui.page('/_locked_borrow_after_restart'))
    view = initial = None
    try:
        with client:
            view = PersonalRankingView(services)
            view.set_active(True)
            view.add_tag('tag')
            initial = view._context_task
            await view.load()
            assert 'ロックされています' in view.notice.text
            assert '借用プレミアムの状態' in view.notice.text
            assert '保存済み状態を再確認（通信なし）' in view.notice.text
            assert view._borrow_controls.visible
            buttons = {item.text for item in view._borrow_controls.descendants() if isinstance(item, ui.button)}
            assert buttons == {'借用で再試行', '今回だけ自分の Cookie で開く'}
            assert not own.calls and not transport.calls

            await view.load(own_once=True)
            assert '保管庫' in view.notice.text and 'ロック' in view.notice.text
            assert not own.calls and not transport.calls

            recovery = PremiumRecoveryPanel(vault)
            recovery.password.set_value('fixture-password')
            await recovery.action('reopen_saved')
            assert vault.status()['open']
            assert not own.calls and not transport.calls
            await view.load(own_once=True)
            assert view.page.route == 'own'
            assert own.calls == ['identity', ('search', ('tag',), {'page': 1, 'order': 'date_d', 'mode': 'r18'})]
            assert not transport.calls
            own_calls = own.calls.copy()
            await view.load(borrow_only=True)
            assert view.page.route == 'borrowed'
            assert own.calls == own_calls and transport.calls
    finally:
        try:
            await drain_personal_view(view, initial)
        finally:
            client.delete()
            vault.close()
            services.close()
