"""Crash and I/O faults against generated owners and fake HTTPS sockets."""

import io
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
from threading import Event

import pytest

from d6_api_tls_fixture import write_cookie
from stage5_generated_shared_owner import generated_shared_scope
from test_external_vault import profile
from test_vault_socket_fence import FakeSocket, State
from pixivvault_nicegui.external_vault_transport import (
    RANKING, ShaftTransport, UrlopenVaultRequest, VaultError,
)
from pixivvault_nicegui.managed_network_stop_gate import (
    ManagedNetworkGateBusy, ManagedNetworkStopGate, ManagedNetworkStopped,
)
from pixivvault_nicegui.managed_network_stop_auth_recovery import recover_draft_auth_401
from pixivvault_nicegui.managed_network_stop_profile_scope import ManagedProfileNetworkStopScope
from pixivvault_nicegui.managed_network_stop_shared_scope import (
    ManagedUserNetworkStopScope, SharedGetOutcomeUncertain, _PENDING_GET_BYTES,
)
from pixivvault_nicegui.native_profile import NativeProfileStore
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected, TransportFailed


def fake_wire(patch, reply, *, before_headers=None):
    state = State()

    class Reply(io.BytesIO):
        def peek(self, size):
            return self.getvalue()[self.tell():self.tell() + size]

        def readline(self, size=-1):
            if self.tell() and before_headers is not None:
                before_headers()
            return super().readline(size)

    class Socket(FakeSocket):
        def makefile(self, *_args, **_kwargs):
            return Reply(reply)

        def do_handshake(self):
            pass

    class TLS:
        def wrap_socket(self, sock, **_kwargs):
            return sock

    patch.setattr(socket, 'getaddrinfo', lambda *_: [(2, 1, 6, '', ('fixture.invalid', 443))])
    patch.setattr(socket, 'socket', lambda *_: Socket(state))
    patch.setattr(ssl, 'create_default_context', TLS)
    return state


def borrowed_get(scope):
    transport = ShaftTransport(UrlopenVaultRequest(), oauth_profiles=[profile()])
    transport.bind_shared_pixiv_stop(scope)
    transport.bind_premium_authorization(lambda: None)
    with transport.session_guard(lambda: True):
        return transport._request('GET', RANKING, {})


def crash_at_headers(root, cookie, route, status):
    scope = ManagedUserNetworkStopScope(root)
    cookie = Path(cookie)
    with pytest.MonkeyPatch.context() as patch:
        fake_wire(patch, f'HTTP/1.1 {status} Fixture\r\n'.encode('ascii'),
                  before_headers=lambda: os._exit(71))
        if route == 'borrowed':
            borrowed_get(scope)
        elif route == 'authentication':
            profile_root = NativeProfileStore(root.parent / 'profile').root
            local = ManagedProfileNetworkStopScope(profile_root)
            recover_draft_auth_401(
                local, scope, cookie, None, lambda: None, Event(),
            )
        else:
            with scope.create_reader(cookie) as reader:
                reader.require_identity()


def crash_at_creation(root, size):
    scope = ManagedUserNetworkStopScope(root)
    original = Path.open

    def crash(path, mode='r', *args, **kwargs):
        stream = original(path, mode, *args, **kwargs)
        if path == scope.gate.inflight_path and 'x' in mode:
            if size:
                stream.write(_PENDING_GET_BYTES[:size])
                stream.flush()
                os.fsync(stream.fileno())
            os._exit(72)
        return stream

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Path, 'open', crash)
        with scope.gate.request():
            pytest.fail('GET admitted after an interrupted intent creation')


def crash_on_short_stop_write(root):
    scope = ManagedUserNetworkStopScope(root)
    original = Path.open

    class ShortWrite:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.stream.close()

        def __init__(self, stream):
            self.stream = stream

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def write(self, value):
            return self.stream.write(value[:-1])

    def open_marker(path, mode='r', *args, **kwargs):
        stream = original(path, mode, *args, **kwargs)
        return ShortWrite(stream) if path == scope.gate.inflight_path and mode == 'r+b' else stream

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Path, 'open', open_marker)
        with pytest.raises(HTTPStatusRejected):
            with scope.gate.request():
                raise HTTPStatusRejected(401)
        assert ManagedNetworkStopGate.snapshot(scope.gate).status_code == 401
        os._exit(73)


def child_crash(function, root, exit_code, *args):
    script = f'from pathlib import Path\nfrom test_shared_get_faults import {function}\n{function}(Path({str(root)!r}), *{args!r})'
    completed = subprocess.run([sys.executable, '-B', '-c', script], timeout=20,
                               capture_output=True,
                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    assert completed.returncode == exit_code, completed.stderr.decode(errors='replace')


@pytest.mark.parametrize(('route', 'status'), [
    ('owned', 401), ('owned', 403), ('owned', 429),
    ('borrowed', 401), ('borrowed', 403), ('borrowed', 429),
    ('authentication', 403), ('authentication', 429),
])
def test_stop_survives_exit_before_response_headers(tmp_path, route, status):
    scope = generated_shared_scope(tmp_path)
    cookie = write_cookie(tmp_path)
    if route == 'authentication':
        scope.gate.trip(401)
    child_crash('crash_at_headers', scope.root, 71, str(cookie), route, status)

    reopened = ManagedUserNetworkStopScope(scope.root)
    if status == 401:
        plan = reopened.preview_uncertain_get_recovery()
        assert plan.stop_status == 401
        reopened.recover_uncertain_get(plan, confirmed=True)
        assert not reopened.gate.inflight_path.exists()
        with pytest.raises(ManagedNetworkStopped) as stopped:
            reopened.require_allowed()
    else:
        with pytest.raises(ManagedNetworkStopped) as stopped:
            reopened.preview_uncertain_get_recovery()
    assert stopped.value.status_code == status


def test_short_401_stop_write_allows_recovery_but_preserves_stop(tmp_path):
    scope = generated_shared_scope(tmp_path)
    child_crash('crash_on_short_stop_write', scope.root, 73)
    reopened = ManagedUserNetworkStopScope(scope.root)
    plan = reopened.preview_uncertain_get_recovery()
    assert plan.stop_status == 401
    reopened.recover_uncertain_get(plan, confirmed=True)
    assert not reopened.gate.inflight_path.exists()
    with pytest.raises(ManagedNetworkStopped) as stopped:
        reopened.require_allowed()
    assert stopped.value.status_code == 401


@pytest.mark.parametrize('size', [0, 12])
def test_initial_marker_write_crash_can_be_acknowledged(tmp_path, size):
    scope = generated_shared_scope(tmp_path)
    child_crash('crash_at_creation', scope.root, 72, size)
    assert scope.gate.inflight_path.read_bytes() == _PENDING_GET_BYTES[:size]
    reopened = ManagedUserNetworkStopScope(scope.root)
    with pytest.raises(SharedGetOutcomeUncertain):
        reopened.require_allowed()
    reopened.recover_uncertain_get(reopened.preview_uncertain_get_recovery(), confirmed=True)
    reopened.require_allowed()


def test_failed_cleanup_lock_cannot_be_acknowledged_by_same_process(tmp_path, monkeypatch):
    scope = generated_shared_scope(tmp_path)
    original = Path.open

    def refuse_lease_open(path, mode='r', *args, **kwargs):
        if path == scope.gate.inflight_path and mode == 'rb':
            raise OSError('fixture cleanup lease open failure')
        return original(path, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, 'open', refuse_lease_open)
        error = TransportFailed()
        error.cleanup_failed = True
        with pytest.raises(TransportFailed):
            with scope.gate.request():
                raise error

    reopened = ManagedUserNetworkStopScope(scope.root)
    with pytest.raises(ManagedNetworkGateBusy):
        reopened.preview_uncertain_get_recovery()
    with pytest.raises(SharedGetOutcomeUncertain):
        reopened.require_allowed()


@pytest.mark.parametrize('reply', [b'HTTP/1.1 4', b''], ids=['partial', 'no-response'])
def test_borrowed_get_distinguishes_partial_status_from_empty_reply(tmp_path, monkeypatch, reply):
    scope = generated_shared_scope(tmp_path)
    with monkeypatch.context() as patch:
        state = fake_wire(patch, reply)
        with pytest.raises(VaultError, match='pixiv-outcome-uncertain'):
            borrowed_get(scope)
    assert len(state.sends) == 1
    assert scope.gate.inflight_path.exists() is bool(reply)
    if reply:
        with pytest.raises(SharedGetOutcomeUncertain):
            scope.require_allowed()
    else:
        scope.require_allowed()
