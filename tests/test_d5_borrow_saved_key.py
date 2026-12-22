import pytest

from test_premium_authorization import Protection, TEST_PASSWORD, create, enable
from test_premium_popup_recovery import Harness


@pytest.mark.asyncio
async def test_off_then_on_uses_saved_key_and_confirms_without_a_popup(tmp_path, monkeypatch):
    harness = Harness(tmp_path, monkeypatch)
    try:
        dialog = harness.open_dialog()
        assert dialog.remember.value is True
        await harness.submit(TEST_PASSWORD, 'synthetic-signing-key',remember=True)
        assert harness.gate.status()['enabled']
        await dialog.request_disable()
        assert harness.gate._path('material.dpapi').is_file()
        assert not harness.vault.status()['open']
        harness.transport.calls.clear()
        def unexpected_popup():
            pytest.fail('the saved key should avoid the password dialog')
        monkeypatch.setattr(dialog,'_wait_password',unexpected_popup)
        await dialog.request_enable()
        assert harness.gate.status()['enabled']
        assert [call[0] for call in harness.transport.calls] == ['search']
    finally:
        harness.close()


def test_off_restart_retains_key_without_reading_it_or_taking_write_lock(tmp_path, monkeypatch):
    state = Protection()
    vault,gate,_ = create(tmp_path/'vault',state,[1000])
    enable(gate,True)
    gate.initialize_vault('1','synthetic-signing-key')
    key_path=gate._path('material.dpapi')
    gate._atomic('activation-state',b'off\n')
    gate.close()
    vault.close()

    def unexpected(*args,**kwargs):
        pytest.fail('OFF startup must leave the material and writable vault alone')
    monkeypatch.setattr(type(gate),'_read_protected',unexpected)
    monkeypatch.setattr(type(vault),'_ensure_writable',unexpected)
    reopened,restored,transport = create(tmp_path/'vault',state,[1000])
    try:
        assert not restored.status()['enabled'] and not reopened.status()['open']
        assert key_path.is_file()
        assert not transport.calls
    finally:
        restored.close()
        reopened.close()


@pytest.mark.parametrize('enabled',[False,True])
def test_clear_saved_key_revokes_next_start_but_keeps_current_permission(tmp_path,enabled):
    state=Protection()
    vault,gate,_=create(tmp_path/'vault',state,[1000])
    try:
        enable(gate,True)
        gate.initialize_vault('1','synthetic-signing-key')
        if not enabled:gate.disable()
        gate.clear_saved_material()
        assert gate.status()['enabled'] is enabled
        assert not gate.status()['remembered']
        assert not gate._path('material.dpapi').exists()
        assert gate._path('activation-state').read_bytes()==b'off\n'
        assert gate._read_protected('activation.dpapi')['enabled'] is False
    finally:
        gate.close()
        vault.close()
    reopened,restored,transport=create(tmp_path/'vault',state,[1000])
    try:
        assert not restored.status()['enabled'] and not reopened.status()['open']
        assert not transport.calls
    finally:
        restored.close()
        reopened.close()
