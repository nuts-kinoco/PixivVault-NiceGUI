from nicegui import Client, app, ui
from nicegui.page import page as Page
import pytest

from pixivvault_nicegui.native_profile import NativeProfileStore
from pixivvault_nicegui.native_startup import NativeProfileBinding, register_profile_recovery
from pixivvault_nicegui.native_auth_result import NativeAuthResult


@pytest.mark.parametrize('flags', [
    {}, {'cookie_rejected': True}, {'stop_migration_required': True},
    {'stop_gate_busy': True}, {'stop_get_uncertain': True},
    {'legacy_v5_uncertain': True}, {'legacy_copy_error': True},
])
def test_recovery_opens_top_without_network(tmp_path, monkeypatch, flags):
    import socket
    monkeypatch.setattr(socket.socket, 'connect', lambda *a, **k: pytest.fail('network attempted'))
    pages = {}
    monkeypatch.setattr(ui, 'page', lambda route: lambda fn: pages.setdefault(route, fn))
    monkeypatch.setattr(app, 'get', lambda *a, **kw: lambda fn: fn)
    monkeypatch.setattr(app, 'on_shutdown', lambda fn: None)
    binding = NativeProfileBinding(NativeProfileStore(tmp_path / 'profile'))
    binding.auth_stop_required = binding.auth_shared_stop_required = True
    binding.auth_startup_result = NativeAuthResult('local_unavailable')
    register_profile_recovery(binding, **flags)
    client = Client(Page('/_direct_top'))
    try:
        with client:
            pages['/']()
        values = list(client.elements.values())
        assert any('pv-shell' in str(e._classes) for e in values)
        assert not any('起動設定の確認' in str(getattr(e, 'text', '')) for e in values)
        assert any('preferences-open' in str(e._props) for e in values)
        assert any('native-profile-recovery' in str(e._props) for e in values)
        assert binding.startup_auth_task is None
        with client:
            shell = client.pixivvault_shell
            shell.open_preferences()
            assert shell.profile_view.verify_auth is None
            assert shell.profile_view.dialog.value
    finally:
        client.delete()
        binding.close()
