import pytest
from nicegui import Client, ui
from pixivvault_nicegui.managed_network_stop_shared_scope import _INFLIGHT_BYTES
from test_h2_401_recovery import recovery  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize('state', ['clear', '401', 'local401', '403', '429', 'uncertain', '401_uncertain', '401_403'])
async def test_normal_settings_recovery_entry(recovery, state):
    binding, local, shared, saved, _, sends, _, _ = recovery
    binding.import_cookie = lambda *args, **kwargs: None
    if state in ('401', '403', '429'):
        shared.gate.trip(int(state))
    if state == 'local401':
        local.gate.trip(401)
    if state == '401_403':
        local.gate.trip(401)
        shared.gate.trip(403)
    if state == '401_uncertain':
        shared.gate.trip(401)
    if state in ('uncertain', '401_uncertain'):
        shared.gate.inflight_path.write_bytes(_INFLIGHT_BYTES)
    client = Client(ui.page('/_normal_401_entry'))
    try:
        with client:
            view = binding.create_view()
            view.build(embedded=True)
            await view.refresh_recovery_button()
            assert view.auth_button.visible is (state in ('401', 'local401'))
            if state in ('401', 'local401'):
                assert await view.check_auth()
                assert not shared.gate.snapshot().blocked
                assert not local.gate.snapshot().blocked
                before = len(sends)
                assert (await binding.check_authentication(saved, _publish=False)).ok
                assert len(sends) > before
            else:
                assert not sends
                if state in ('403', '429', 'uncertain', '401_uncertain', '401_403'):
                    assert not (await binding.check_selected_authentication(saved, _publish=False)).ok
                    assert not sends
                    if state in ('403', '429', '401_403'):
                        assert shared.gate.snapshot().status_code == (403 if state == '401_403' else int(state))
                    else:
                        assert shared.gate.inflight_path.exists()
    finally:
        client.delete()
