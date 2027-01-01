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
            # All committed stops now share the explicit check, including mixed owners.
            recoverable = state in ('401', 'local401', '403', '429', '401_403')
            assert view.auth_button.visible is recoverable
            assert sends == []
            if recoverable:
                assert await view.check_auth()
                assert not view.auth_button.visible
                assert not shared.gate.snapshot().blocked
                assert not local.gate.snapshot().blocked
                from test_h2_401_recovery import HOME, IDENTITY
                assert sends == [HOME, IDENTITY]
                before = len(sends)
                assert (await binding.check_authentication(saved, _publish=False)).ok
                assert len(sends) > before
            else:
                assert not sends
                if state in ('uncertain', '401_uncertain'):
                    assert not (await binding.check_selected_authentication(saved, _publish=False)).ok
                    assert not sends
                    assert shared.gate.inflight_path.exists()
    finally:
        client.delete()

@pytest.mark.asyncio
async def test_idle_refresh_does_not_read_gate(recovery, monkeypatch):
    binding, local, shared, *_ = recovery
    binding.import_cookie = lambda *args, **kwargs: None
    client = Client(ui.page('/_idle_recovery_refresh'))
    try:
        with client:
            view = binding.create_view()
            view.build(embedded=True)
            calls = []
            def forbidden():
                calls.append(1)
                raise AssertionError('idle gate inspection')
            monkeypatch.setattr(local.gate, 'snapshot', forbidden)
            monkeypatch.setattr(shared, 'preview_uncertain_get_recovery', forbidden)
            await view.refresh_recovery_button()
            assert not calls
            assert not view.auth_button.visible
            assert not view.auth_actions.visible
    finally:
        view.close()
        client.delete()


@pytest.mark.asyncio
async def test_rejected_new_cookie_keeps_401_and_button(recovery):
    from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected
    from test_h2_401_recovery import HOME
    binding, _, shared, _, chosen, sends, responses, _ = recovery
    binding.import_cookie = lambda *args, **kwargs: None
    shared.gate.trip(401)
    responses[HOME] = HTTPStatusRejected(401)
    client = Client(ui.page('/_rejected_recovery'))
    try:
        with client:
            view = binding.create_view()
            view.build(embedded=True)
            view.draft_cookie = chosen
            await view.refresh_recovery_button()
            assert view.auth_button.visible and view.auth_actions.visible
            assert not await view.check_auth()
            assert sends == [HOME]
            assert shared.gate.snapshot().status_code == 401
            assert view.auth_button.visible and view.auth_actions.visible
    finally:
        view.close()
        client.delete()


@pytest.mark.asyncio
@pytest.mark.parametrize('status', [403, 429])
async def test_local_stop_with_shared_401_needs_explicit_confirmation(recovery, status):
    from test_h2_401_recovery import HOME, IDENTITY
    binding, local, shared, saved, _, sends, _, _ = recovery
    local.gate.trip(status)
    shared.gate.trip(401)
    assert not (await binding.check_authentication(saved, _publish=False)).ok
    assert not sends
    assert local.gate.snapshot().status_code == status
    assert shared.gate.snapshot().status_code == 401
    assert (await binding.check_selected_authentication(saved, _publish=False)).ok
    assert sends == [HOME, IDENTITY]
    assert not local.gate.snapshot().blocked and not shared.gate.snapshot().blocked


@pytest.mark.asyncio
async def test_guidance_does_not_block_event_loop(recovery):
    import asyncio
    import time
    from threading import Event
    from pixivvault_nicegui.ui.shared_get_recovery_view import SharedGetRecoveryView
    binding, _, shared, *_ = recovery
    shared.gate.trip(401)
    entered, release = Event(), Event()
    def slow_check():
        entered.set()
        release.wait(5)
        return True
    client = Client(ui.page('/_nonblocking_guidance'))
    try:
        with client:
            view = SharedGetRecoveryView(shared, binding.recovered_401, can_check_auth=slow_check)
            started = time.monotonic()
            task = asyncio.create_task(view.inspect_summary())
            assert await asyncio.to_thread(entered.wait, 2)
            assert time.monotonic() - started < 2
            release.set()
            await task
            assert '選択したCookie' in view.summary.text
            view.close()
    finally:
        release.set()
        client.delete()

@pytest.mark.asyncio
async def test_open_settings_detects_observed_401_and_hides_after_recovery(recovery):
    binding, _, shared, _, _, sends, _, _ = recovery
    binding.import_cookie = lambda *args, **kwargs: None
    client = Client(ui.page('/_live_401_recovery'))
    try:
        with client:
            view = binding.create_view()
            view.build(embedded=True)
            await view.refresh_recovery_button()
            assert not view.auth_button.visible and not view.auth_actions.visible
            shared.gate.trip(401)
            await view.refresh_recovery_button()
            assert view.auth_button.visible and view.auth_actions.visible
            assert await view.check_auth()
            from test_h2_401_recovery import HOME, IDENTITY
            assert sends == [HOME, IDENTITY]
            assert not view.auth_button.visible and not view.auth_actions.visible
    finally:
        view.close()
        client.delete()
