"""Generated passwords and keys only; production password is never a fixture."""
import asyncio
import hashlib
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pixivvault_nicegui.external_vault import ExternalVaultService,VaultError
from pixivvault_nicegui.premium_gate import PremiumAuthorization,PremiumGateError
import json
import secrets
from test_external_vault import FixtureCrypto,FixtureTransport

@pytest.fixture(autouse=True)
def _synthetic_local_constants(tmp_path, monkeypatch):
    """合成値を生成し、設定済みの経路を検査する。"""
    path = tmp_path / 'synthetic-local-constants.json'
    path.write_text(json.dumps({'premium_salt_hex': secrets.token_hex(16), 'premium_verifier_hex': secrets.token_hex(32),
        'vault_device_suffix_hex': secrets.token_hex(40), 'oauth_ios_client_id': secrets.token_hex(16),
        'oauth_ios_client_secret': secrets.token_hex(16), 'oauth_ios_salt': secrets.token_hex(16)}), encoding='utf-8')
    monkeypatch.setenv('PIXIVVAULT_LOCAL_CONSTANTS', str(path))

TEST_PASSWORD='generated-activation-passphrase'
SALT=b'generated-salt-for-test-only-32!!'
CHECK=(SALT,hashlib.pbkdf2_hmac('sha256',TEST_PASSWORD.encode(),SALT,600000),600000)

class Protection:
    """Authenticated, root-bound test substitute for CurrentUser DPAPI."""
    def __init__(self):self._cipher=AESGCM(os.urandom(32))
    def __call__(self,data,entropy,*,decrypt=False):
        if decrypt:return self._cipher.decrypt(data[:12],data[12:],entropy)
        nonce=os.urandom(12);return nonce+self._cipher.encrypt(nonce,data,entropy)

def create(root,protection,now):
    t=FixtureTransport();v=ExternalVaultService(root,crypto=FixtureCrypto(),transport=t,clock=lambda:now[0])
    t.response={'illusts':[{'id':1,'total_bookmarks':1500}]}
    gate=PremiumAuthorization(v,protect=protection,clock=lambda:now[0],verifier=CHECK)
    v.premium_authorization=gate
    return v,gate,t

def enable(gate,remember=False):
    gate.authenticate(TEST_PASSWORD);assert not gate.status()['enabled']
    gate.confirm(remember)

def test_default_off_even_if_token_vault_is_locally_unlocked(tmp_path):
    v,g,t=create(tmp_path/'v',Protection(),[1000])
    try:
        v.initialize('generated-local-password','1','generated-secret')
        assert not g.status()['enabled']
        for operation in (v.refresh,lambda:v.search('sample'),lambda:v.ranking(date='20200102'),v.start_keeper):
            with pytest.raises(VaultError):operation()
        assert t.calls==[]
    finally:g.close();v.close()

def test_real_transport_requires_permission_before_dns(monkeypatch):
    import socket
    from pixivvault_nicegui.external_vault_transport import default_transport
    monkeypatch.setattr(socket,'getaddrinfo',lambda *a,**kw:pytest.fail('OFF must not resolve a host'))
    with pytest.raises(VaultError,match='premium-disabled'):
        default_transport().fetch_account(1,'generated-signing-key',{},1000)

def test_application_binds_default_off_gate_and_process_borrower_stop(tmp_path):
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.external_vault_transport import ShaftTransport
    from test_external_vault import Request,profile
    request=Request([]);transport=ShaftTransport(request,oauth_profiles=[profile()])
    services=ApplicationServices(external_vault_root=tmp_path/'app-vault',external_vault_transport=transport,external_vault_crypto=FixtureCrypto())
    try:
        assert not services.premium_authorization.status()['enabled']
        assert transport._borrowed_app_rate_observer.__self__ is services._request_retry
        with pytest.raises(VaultError,match='premium-disabled'):transport.fetch_account(1,'generated',{},1000)
        assert request.calls==[]
    finally:services.close()

def test_wrong_password_delays_attempts_and_never_enables(tmp_path):
    protection=Protection();now=[1000];v,g,t=create(tmp_path/'v',protection,now)
    try:
        for failure in range(3):
            with pytest.raises(PremiumGateError,match='premium-password-rejected'):g.authenticate('generated-wrong')
            assert not g.status()['enabled'] and g.status()['retry_after']==2**failure
            with pytest.raises(PremiumGateError,match='premium-password-wait'):g.authenticate(TEST_PASSWORD)
            now[0]+=2**failure
        assert t.calls==[]
    finally:g.close();v.close()

@pytest.mark.parametrize('remember',[False,True])
def test_saved_permission_and_session_only_restart(tmp_path,remember):
    root=tmp_path/'v';protection=Protection();now=[1000]
    v,g,t=create(root,protection,now)
    try:
        enable(g,remember);assert g.status()['enabled']
        g.initialize_vault('1\n2','generated-secret');v.refresh(1)
        assert len(t.calls)==1
    finally:g.close();v.close()
    v,g,t=create(root,protection,now)
    try:
        assert g.status()['enabled'] is remember
        assert v.status()['open'] is remember
        assert t.calls==[]
        if not remember:
            with pytest.raises(VaultError):v.search('sample')
            enable(g);assert g.restore_vault()
        assert t.calls==[]
    finally:g.close();v.close()

def test_explicit_off_revokes_saved_permission_without_deleting_token_vault(tmp_path):
    root=tmp_path/'v';p=Protection();now=[1000];v,g,t=create(root,p,now)
    enable(g,True);g.initialize_vault('1','generated-secret');v.refresh()
    pointer=(root/'CURRENT').read_bytes();g.disable()
    assert not g.status()['enabled'] and not v.status()['open']
    assert (root/'CURRENT').read_bytes()==pointer
    assert g._read_protected('activation.dpapi')['enabled'] is False
    g.close();v.close();v,g,t=create(root,p,now)
    try:
        assert not g.status()['enabled'] and t.calls==[]
        enable(g);assert g.restore_vault()
        assert v._snapshot()[1]['slots']['1']['access_token']=='synthetic-access-1'
    finally:g.close();v.close()

def test_off_fence_survives_failed_dpapi_revocation(tmp_path,monkeypatch):
    root=tmp_path/'v';p=Protection();now=[1000];v,g,t=create(root,p,now)
    enable(g,True);g.initialize_vault('1','generated-secret')
    with monkeypatch.context() as patch:
        patch.setattr(g,'_write_protected',lambda *a:(_ for _ in ()).throw(OSError('generated write failure')))
        with pytest.raises(OSError):g.disable()
    g.close();v.close();v,g,t=create(root,p,now)
    try:assert not g.status()['enabled'] and not v.status()['open'] and t.calls==[]
    finally:g.close();v.close()

def test_late_dialog_cannot_reverse_explicit_off(tmp_path):
    v,g,t=create(tmp_path/'v',Protection(),[1000])
    try:
        epoch=g.begin_prompt();g.disable()
        with pytest.raises(PremiumGateError,match='stale-session'):g.authenticate(TEST_PASSWORD,expected_epoch=epoch)
        assert not g.status()['enabled'] and t.calls==[]
    finally:g.close();v.close()

def test_permission_files_have_no_test_password_and_are_profile_bound(tmp_path):
    p=Protection();v,g,t=create(tmp_path/'v',p,[1000])
    try:
        enable(g,True)
        other=tmp_path/'other';other.mkdir()
        from pixivvault_nicegui.external_vault_autounlock import _dpapi
        assert g._read_protected('activation.dpapi')['enabled']
        with pytest.raises(Exception):p((v.root/'premium-activation.dpapi').read_bytes(),b'other-profile',decrypt=True)
    finally:g.close();v.close()
    for file in (tmp_path/'v').rglob('*'):
        if file.is_file():assert TEST_PASSWORD.encode() not in file.read_bytes()

@pytest.mark.skipif(os.name!='nt',reason='CurrentUser DPAPI requires Windows')
def test_currentuser_dpapi_real_roundtrip_uses_generated_credentials(tmp_path):
    v=ExternalVaultService(tmp_path/'v',crypto=FixtureCrypto(),transport=FixtureTransport())
    gate=PremiumAuthorization(v,verifier=CHECK);v.premium_authorization=gate
    try:
        enable(gate,True);gate.initialize_vault('1','generated-secret')
    finally:gate.close();v.close()
    v=ExternalVaultService(tmp_path/'v',crypto=FixtureCrypto(),transport=FixtureTransport())
    gate=PremiumAuthorization(v,verifier=CHECK)
    try:assert gate.status()['enabled'] and v.status()['open']
    finally:gate.close();v.close()

@pytest.mark.asyncio
async def test_ui_session_only_save_choice_and_no_off_network(tmp_path,monkeypatch):
    from nicegui import Client,ui,core
    from pixivvault_nicegui.ui.premium_gate_view import PremiumGateDialog
    monkeypatch.setattr(core,'loop',asyncio.get_running_loop())
    v,g,t=create(tmp_path/'v',Protection(),[1000])
    v.initialize(TEST_PASSWORD,'1','generated-signing-key');v.lock()
    monkeypatch.setattr(v,'start_keeper',lambda:None)
    client=Client(ui.page('/_premium_permission'));dialog=None;task=None
    try:
        with client:dialog=PremiumGateDialog(g,default_uid_path=None)
        assert not g.status()['enabled'] and t.calls==[]
        task=asyncio.create_task(dialog.request_enable());await asyncio.sleep(0)
        assert len([x for x in dialog.password_slot.descendants() if isinstance(x,ui.input)])==1
        assert dialog.remember.value is True
        dialog.remember.set_value(False)
        dialog.password.set_value(TEST_PASSWORD);dialog.password_dialog.submit(True)
        await asyncio.wait_for(task,5)
        assert g.status()['enabled'] and not g.status()['remembered'] and dialog.password.value==''
        assert not g.has_saved_material()
        assert g._path('activation-state').read_bytes()==b'off\n'
        assert [call[0] for call in t.calls]==['refresh','search']
    finally:
        if dialog:dialog.close()
        if task and not task.done():task.cancel();await asyncio.gather(task,return_exceptions=True)
        client.delete();g.close();v.close()
