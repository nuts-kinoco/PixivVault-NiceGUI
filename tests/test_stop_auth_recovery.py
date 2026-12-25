"""Only the explicit settings check can recover a persisted denial."""
import asyncio
import sqlite3
from contextlib import closing
from threading import Event

import pytest

from pixivvault_nicegui import managed_network_stop_reader
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped
from pixivvault_nicegui.managed_network_stop_reader import create_exact_managed_read_client
from pixivvault_nicegui.managed_network_stop_shared_scope import _PENDING_GET_BYTES
from pixivvault_nicegui.managed_network_stop_shared_transport import create_shared_profile_reader
from pixivvault_nicegui.native_profile import NativeProfileStore
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected, ReadDeadlineExceeded
from test_h2_401_recovery import HOME, IDENTITY, recovery  # noqa: F401


@pytest.mark.parametrize('status', [403, 429])
@pytest.mark.parametrize('marker', ['none', 'legacy', 'actual'])
def test_recover_v1_stop_and_stop_again_on_first_get(recovery, status, marker):
    binding, local, shared, saved, chosen, sends, responses, transport = recovery
    if marker == 'actual':
        responses[HOME] = HTTPStatusRejected(status)
        with create_shared_profile_reader(local, saved, shared.gate, transport=transport,
                                          shared_owner_check=shared._check_owner) as reader:
            with pytest.raises(ManagedNetworkStopped) as stopped:
                reader.require_identity()
            assert stopped.value.status_code == status and stopped.value.observed_response
        assert sends == [HOME]
        sends.clear()
        del responses[HOME]
    else:
        local.gate.trip(status)
        shared.gate.trip(status)
        if marker == 'legacy':
            shared.gate.inflight_path.write_bytes(
                _PENDING_GET_BYTES + f'observed-stop={status}\n'.encode('ascii'))
    evidence = shared.gate.inflight_path.read_bytes() if marker != 'none' else None
    for gate in (local.gate, shared.gate):
        assert gate.snapshot().status_code == status
        with closing(sqlite3.connect(gate.path)) as db:
            assert db.execute('PRAGMA user_version').fetchone() == (1,)
    observer = type(shared)(shared.root)
    assert observer.gate.snapshot().revision == 1
    assert not asyncio.run(binding.check_authentication(chosen, _imported=True)).ok
    assert not asyncio.run(binding.check_authentication(chosen)).ok
    assert sends == []
    assert NativeProfileStore.peek(binding.store.root).cookie_file == saved
    assert binding.can_check_auth_recovery()
    if evidence:
        assert shared.gate.inflight_path.read_bytes() == evidence
    assert asyncio.run(binding.check_selected_authentication(chosen)).ok
    assert sends == [HOME, IDENTITY]
    assert NativeProfileStore.peek(binding.store.root).cookie_file == chosen
    assert not shared.gate.inflight_path.exists()
    if evidence:
        assert [p.read_bytes() for p in shared.root.glob('acknowledged-get-*.v1')] == [evidence]
    assert observer.gate.snapshot().revision == 2
    assert not binding.auth_retry_policy.has_gate_notices()
    for gate in (type(local)(local.root).gate, type(shared)(shared.root).gate):
        assert not gate.snapshot().blocked

    responses[HOME] = HTTPStatusRejected(403)
    with create_shared_profile_reader(local, chosen, shared.gate, transport=transport,
                                      shared_owner_check=shared._check_owner) as reader:
        with pytest.raises(ManagedNetworkStopped) as stopped:
            reader.require_identity()
        assert stopped.value.status_code == 403 and stopped.value.observed_response
        with pytest.raises(ManagedNetworkStopped):
            reader.require_identity()
    assert sends == [HOME, IDENTITY, HOME]
    for gate in (local.gate, shared.gate):
        assert gate.snapshot().status_code == 403
        assert gate.snapshot().revision == 3


@pytest.mark.parametrize('status', [403, 429])
@pytest.mark.parametrize('failure', [401, 403, 429, 'unknown', 'save'])
def test_failed_confirmation_never_opens_or_retries(recovery, monkeypatch, status, failure):
    binding, local, shared, saved, chosen, sends, responses, _ = recovery
    shared.gate.trip(status)
    if failure == 'save':
        from pixivvault_nicegui.native_profile import NativeProfileConflict

        def reject(**kwargs):
            assert local.gate._observed_stop_status == shared.gate._observed_stop_status == status
            raise NativeProfileConflict('synthetic conflict')

        monkeypatch.setattr(binding.store, 'update', reject)
    elif failure == 'unknown':
        responses[IDENTITY] = ReadDeadlineExceeded()
        responses[IDENTITY].stop_status_unverified = True
    else:
        responses[IDENTITY] = HTTPStatusRejected(failure)
    assert not asyncio.run(binding.check_selected_authentication(chosen)).ok
    assert sends == [HOME, IDENTITY]
    assert NativeProfileStore.peek(binding.store.root).cookie_file == saved
    assert local.gate.snapshot().blocked and shared.gate.snapshot().blocked
    expected = failure if failure in (403, 429) else status
    assert local.gate.snapshot().status_code == shared.gate.snapshot().status_code == expected
    if failure == 'unknown':
        assert shared.gate.inflight_path.exists()
        assert not binding.can_check_auth_recovery()
        assert not asyncio.run(binding.check_selected_authentication(chosen)).ok
        assert sends == [HOME, IDENTITY]


@pytest.mark.parametrize('status', [403, 429])
def test_captcha_during_confirmation_requires_a_new_user_action(recovery, monkeypatch, status):
    from test_captcha_stop import wire

    binding, local, shared, saved, chosen, sends, _, _ = recovery
    shared.gate.trip(status)
    with monkeypatch.context() as patch:
        # Exercise the real response classifier on a synthetic HTTPS socket.
        state = wire(patch, 200)
        patch.setattr(managed_network_stop_reader, 'create_exact_managed_read_client',
                      create_exact_managed_read_client)
        # The socket fixture also replaces the Windows event loop's socket.
        # Run the same synchronous worker the settings action dispatches.
        result, identity = binding._verify_auth_result(chosen, Event(), committing=Event())
        assert not result.ok and identity is None
        assert len(state.sends) == 1 and state.sends[0].startswith(b'GET / ')
    assert local.gate.snapshot().status_code == shared.gate.snapshot().status_code == 403
    assert NativeProfileStore.peek(binding.store.root).cookie_file == saved
    assert not asyncio.run(binding.check_authentication(chosen)).ok
    assert not sends
    assert asyncio.run(binding.check_selected_authentication(chosen)).ok
    assert sends == [HOME, IDENTITY]


@pytest.mark.parametrize('marker', [b'', b'c', b'q', b'9', b'3extra'])
def test_unresolved_or_mismatched_response_cannot_be_archived_by_auth(recovery, marker):
    binding, local, shared, saved, chosen, sends, _, _ = recovery
    shared.gate.trip(403)
    data = _PENDING_GET_BYTES + marker
    shared.gate.inflight_path.write_bytes(data)
    assert not binding.can_check_auth_recovery()
    assert not asyncio.run(binding.check_selected_authentication(chosen)).ok
    assert sends == [] and NativeProfileStore.peek(binding.store.root).cookie_file == saved
    assert shared.gate.inflight_path.read_bytes() == data
    assert not list(shared.root.glob('acknowledged-get-*.v1'))
    assert shared.gate.snapshot().status_code == 403 and not local.gate.snapshot().blocked


@pytest.mark.parametrize('status', [403, 429])
def test_late_stop_transfer_cannot_reinstate_a_recovered_revision(recovery, status):
    from pixivvault_nicegui.managed_network_stop_shared_transport import _transfer_known_stop

    binding, local, shared, _, chosen, sends, _, _ = recovery
    shared.gate.trip(status)
    with pytest.raises(ManagedNetworkStopped) as old:
        shared.require_allowed()
    assert old.value.authority == 'shared'
    assert asyncio.run(binding.check_selected_authentication(chosen)).ok
    _transfer_known_stop(local.gate, shared.gate, old.value)
    local.require_allowed()
    shared.require_allowed()
    assert sends == [HOME, IDENTITY]
