import asyncio
import base64
from threading import Event
from types import SimpleNamespace

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.external_vault_transport import ACCOUNT, VaultResponse
from pixivvault_nicegui.premium_read import BorrowedReadUnavailable, PremiumSearch
from pixivvault_nicegui.ui.external_vault_view import ExternalVaultView
from pixivvault_nicegui.viewer_metadata import ViewerRead
from test_oauth_send_boundary import make_vault
from test_premium_authorization import TEST_PASSWORD
from test_premium_borrow_routes import OwnReader
from test_premium_popup_recovery import Harness
from test_z01_vault_integrity import damage, prepared


@pytest.mark.parametrize('status', [400, 401, 403])
def test_shaft_rejection_keeps_explicit_own_search_available(tmp_path, status):
    vault, wire, scope = make_vault(tmp_path, [VaultResponse(status, {})])
    own = OwnReader()
    search = PremiumSearch(vault, own)
    try:
        with pytest.raises(BorrowedReadUnavailable, match='payout-auth-rejected') as exc:
            search.search('sample')
        assert exc.value.may_use_own
        assert '署名キーまたは登録 UID が使えません' in exc.value.message()
        assert wire.calls == [ACCOUNT] and not own.calls
        assert not scope.gate.snapshot().blocked
        assert search.search('sample', own_once=True)['_read_route'] == 'own'
        assert own.calls and wire.calls == [ACCOUNT]
    finally:
        vault.close()


def test_shaft_rejection_keeps_the_viewer_route_choice(tmp_path):
    vault, wire, scope = make_vault(tmp_path, [VaultResponse(403, {})])
    try:
        with pytest.raises(BorrowedReadUnavailable, match='payout-auth-rejected') as exc:
            ViewerRead(vault, object(), '101', '202', restriction=1).details()
        assert exc.value.may_use_own
        assert wire.calls == [ACCOUNT] and not scope.gate.snapshot().blocked
    finally:
        vault.close()


@pytest.mark.usefixtures('synthetic_vault_device_settings')
@pytest.mark.asyncio
@pytest.mark.parametrize('kind,code', [
    ('corrupt', 'invalid-ciphertext'),
    ('missing', 'invalid-generation'),
    ('payload', 'invalid-vault'),
    ('pointer', 'invalid-generation'),
])
async def test_reopen_from_vault_view_revokes_saved_key_on_corruption(tmp_path, monkeypatch, kind, code):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    vault, gate, transport, password = prepared(tmp_path, remember=True)
    client = Client(ui.page('/_d5_review_vault'))
    view = None
    try:
        assert gate.has_saved_material()
        if kind == 'pointer':
            (vault.root/'CURRENT').write_bytes(b'invalid-test-generation')
        else:
            vault.crypto._test_key = base64.b64decode(gate._material['key'])
            damage(vault, kind)
        with client:
            view = ExternalVaultView(SimpleNamespace(external_vault=vault, premium_authorization=gate))
        view.password.set_value(password)
        await view.action('reopen_saved')
        assert not gate.has_saved_material()
        assert gate.status()['error'] == code
        assert not gate.status()['enabled'] and not vault.status()['open']
        assert gate._path('activation-state').read_bytes() == b'off\n'
        assert gate._read_protected('activation.dpapi')['enabled'] is False
        assert not transport.calls
    finally:
        if view is not None:
            view.close()
        client.delete()
        gate.close()
        vault.close()


@pytest.mark.asyncio
async def test_saved_key_control_disables_before_worker_enters_confirmation(tmp_path, monkeypatch):
    harness = Harness(tmp_path, monkeypatch)
    entered, release = Event(), Event()
    task = None
    try:
        dialog = harness.open_dialog()
        with harness.client:
            dialog.add_clear_saved_control()
        await harness.submit(TEST_PASSWORD, 'synthetic-signing-key', remember=True)
        harness.gate.disable()
        dialog.sync_success_notice(harness.gate.status())
        verify = harness.gate.verify_activation

        def deferred_worker(*args, **kwargs):
            entered.set()
            assert release.wait(5)
            return verify(*args, **kwargs)

        monkeypatch.setattr(harness.gate, 'verify_activation', deferred_worker)
        task = asyncio.create_task(dialog.request_enable())
        assert await asyncio.to_thread(entered.wait, 5)
        assert not dialog.clear_button.enabled
    finally:
        release.set()
        if task is not None:
            await task
        harness.close()


@pytest.mark.asyncio
async def test_saved_key_status_read_failure_hides_control(tmp_path, monkeypatch):
    harness = Harness(tmp_path, monkeypatch)
    try:
        dialog = harness.open_dialog()
        with harness.client:
            dialog.add_clear_saved_control()
        monkeypatch.setattr(harness.gate, 'has_saved_material',
                            lambda: (_ for _ in ()).throw(PermissionError('synthetic read failure')))
        dialog.sync_success_notice(harness.gate.status())
        assert not dialog.clear_button.visible
    finally:
        harness.close()
