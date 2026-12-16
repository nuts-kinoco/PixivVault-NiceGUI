"""Crash and I/O faults against generated owners and fake HTTPS sockets."""

import io
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
from time import monotonic
from urllib.request import Request
from threading import Event

import pytest

from pixivvault_nicegui import owned_https
from d6_api_tls_fixture import write_cookie
from stage5_generated_shared_owner import generated_shared_scope
from test_external_vault import profile
from test_vault_socket_fence import FakeSocket, State
from pixivvault_nicegui.external_vault_transport import (
    ACCOUNT, OAUTH, RANKING, ShaftTransport, UrlopenVaultRequest, VaultError,
)
from pixivvault_nicegui.managed_network_stop_gate import (
    ManagedNetworkGateBusy, ManagedNetworkGateStorageError, ManagedNetworkStopGate, ManagedNetworkStopped,
)
from pixivvault_nicegui.managed_network_stop_auth_recovery import recover_draft_auth_401
from pixivvault_nicegui.managed_network_stop_profile_scope import ManagedProfileNetworkStopScope
from pixivvault_nicegui.managed_network_stop_shared_scope import (
    ManagedUserNetworkStopScope, SharedGetOutcomeUncertain, _PENDING_GET_BYTES,
)
from pixivvault_nicegui.native_profile import NativeProfileStore
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected, TransportFailed
from pixivvault_nicegui.pixiv_write_client import _OwnedWriteTransport


def fake_wire(patch, reply, *, before_headers=None, before_body=None):
    state = State()

    class Reply(io.BytesIO):
        def read(self, *args):
            if before_body is not None:
                before_body()
            return super().read(*args)

        read1 = read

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
    from pixivvault_nicegui import owned_https
    # Owned read/write must neither reuse nor populate the process TLS cache.
    patch.setattr(ssl, 'create_default_context', TLS)
    # The owned route can already have a cached context from an earlier test.
    patch.setattr(owned_https, '_default_context', lambda _epoch: TLS())
    return state


def borrowed_request(scope, route=RANKING, *, account_429=False):
    transport = ShaftTransport(UrlopenVaultRequest(), oauth_profiles=[profile()])
    transport.bind_shared_pixiv_stop(scope)
    transport.bind_premium_authorization(lambda: None)
    if account_429:
        transport.borrowed_429_scope = 'account'  # Wire policy already selected by its caller.
    with transport.session_guard(lambda: True):
        method = 'GET' if route == RANKING else 'POST'
        return transport._request(method, route, {}, body=None if method == 'GET' else b'{}')


def owned_post(scope):
    writer = _OwnedWriteTransport()
    request = Request('https://www.pixiv.net/ajax/illusts/bookmarks/add', data=b'{}', method='POST')
    try:
        with scope.gate.request():
            return writer(request, 5, 4096, monotonic() + 5)
    finally:
        writer.close()


def crash_during_response(root, cookie, route, status, phase):
    scope = ManagedUserNetworkStopScope(root)
    cookie = Path(cookie)
    with pytest.MonkeyPatch.context() as patch:
        point = {phase: lambda: os._exit(71)}
        fake_wire(patch, f'HTTP/1.1 {status} Fixture\r\nContent-Length: 2\r\n\r\n{{}}'.encode('ascii'),
                  **point)
        if route == 'borrowed':
            borrowed_request(scope)
        elif route == 'account-quota':
            borrowed_request(scope, account_429=True)
        elif route == 'oauth':
            borrowed_request(scope, OAUTH)
        elif route == 'broker':
            borrowed_request(scope, ACCOUNT)
        elif route == 'write':
            owned_post(scope)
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
        def __init__(self, stream):
            self.stream = stream

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def write(self, value):
            if len(value) == 1:
                return 0
            return self.stream.write(value)

    def open_marker(path, mode='r', *args, **kwargs):
        stream = original(path, mode, *args, **kwargs)
        return ShortWrite(stream) if path == scope.gate.inflight_path and mode == 'x+b' else stream

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Path, 'open', open_marker)
        with pytest.raises(HTTPStatusRejected):
            with scope.gate.request():
                raise HTTPStatusRejected(401)
        assert ManagedNetworkStopGate.snapshot(scope.gate).status_code == 401
        assert scope.gate.inflight_path.stat().st_size == len(_PENDING_GET_BYTES)
        os._exit(73)


def child_crash(function, root, exit_code, *args):
    script = f'from pathlib import Path\nfrom test_shared_get_faults import {function}\n{function}(Path({str(root)!r}), *{args!r})'
    completed = subprocess.run([sys.executable, '-B', '-c', script], timeout=20,
                               capture_output=True,
                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    assert completed.returncode == exit_code, completed.stderr.decode(errors='replace')


@pytest.mark.parametrize(('route', 'status', 'phase'), [
    (route, status, 'before_headers')
    for route in ('owned', 'borrowed', 'authentication', 'write', 'oauth')
    for status in ((401, 429) if route == 'oauth' else (401, 403, 429))
] + [
    (route, status, 'before_body')
    for route in ('borrowed', 'write', 'oauth')
    for status in ((401, 429) if route == 'oauth' else (401, 403, 429))
])
def test_stop_survives_exit_before_response_headers_or_body(tmp_path, route, status, phase):
    scope = generated_shared_scope(tmp_path)
    cookie = write_cookie(tmp_path)
    if route == 'authentication':
        scope.gate.trip(401)
    child_crash('crash_during_response', scope.root, 71, str(cookie), route, status, phase)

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


@pytest.mark.parametrize('reply', [b'', b'HTTP/1.1 4', b'HTTP/1.1 40', b'HTTP/1.1 403'],
                         ids=['empty', 'partial-one-digit', 'partial-two-digits', 'no-eol'])
@pytest.mark.parametrize('route', ['owned-get', 'borrowed-get', 'write', 'oauth'])
def test_routes_distinguish_partial_status_from_empty_reply(tmp_path, monkeypatch, route, reply):
    scope = generated_shared_scope(tmp_path)
    cookie = write_cookie(tmp_path)
    with monkeypatch.context() as patch:
        state = fake_wire(patch, reply)
        with pytest.raises(Exception):
            if route == 'owned-get':
                with scope.create_reader(cookie) as reader:
                    reader.require_identity()
            elif route == 'borrowed-get':
                borrowed_request(scope)
            elif route == 'write':
                owned_post(scope)
            else:
                borrowed_request(scope, OAUTH)
    assert sum(part.startswith((b'GET ', b'POST ')) for part in state.sends) == 1
    assert scope.gate.inflight_path.exists() is bool(reply)
    if reply == b'HTTP/1.1 403' and route != 'oauth':
        with pytest.raises(ManagedNetworkStopped) as stopped:
            scope.require_allowed()
        assert stopped.value.status_code == 403
    elif reply:
        with pytest.raises(SharedGetOutcomeUncertain):
            scope.require_allowed()
    else:
        scope.require_allowed()

@pytest.mark.parametrize(('route', 'status', 'pending'), [
    ('account-quota', 429, b'q'), ('oauth', 403, b'c'), ('broker', 429, b''),
])
def test_body_dependent_result_survives_as_unclassified_until_owner_exits(tmp_path, route, status, pending):
    scope = generated_shared_scope(tmp_path)
    child_crash('crash_during_response', scope.root, 71, '', route, status, 'before_body')
    assert scope.gate.inflight_path.read_bytes() == _PENDING_GET_BYTES + pending
    plan = scope.preview_uncertain_get_recovery()
    assert plan.stop_status is None
    assert plan.deferred_status == (status if pending else None)
    scope.recover_uncertain_get(plan, confirmed=True)
    assert next(scope.root.glob('acknowledged-get-*.v1')).read_bytes() == _PENDING_GET_BYTES + pending
    scope.require_allowed()


@pytest.mark.parametrize(('route', 'status', 'pending'), [
    (RANKING, 429, b'q'), (OAUTH, 403, b'c'),
])
@pytest.mark.parametrize('challenge', [False, True])
def test_classifies_vault_body_before_teardown(tmp_path, monkeypatch, route, status, pending, challenge):
    from pixivvault_nicegui.vault_socket_fence import SocketFence
    scope = generated_shared_scope(tmp_path)
    observed = []
    failed_preview = []
    payload = b'{"message":"captcha"}' if challenge else b'{}'
    wire = f'HTTP/1.1 {status} Fixture\r\nContent-Length: {len(payload)}\r\n\r\n'.encode() + payload
    original = SocketFence.cleanup

    def marker_suffix():
        with scope.gate.inflight_path.open('rb') as stream:
            stream.seek(len(_PENDING_GET_BYTES))
            return stream.read()

    def inspect_pending():
        assert marker_suffix() == pending
        with pytest.raises(ManagedNetworkGateBusy):
            scope.preview_uncertain_get_recovery()
        failed_preview.append(True)

    def inspect_cleanup(fence):
        if scope.gate.inflight_path.exists() and not observed:
            observed.append(marker_suffix())
        return original(fence)

    state = fake_wire(monkeypatch, wire, before_body=inspect_pending)
    monkeypatch.setattr(SocketFence, 'cleanup', inspect_cleanup)
    if challenge:
        with pytest.raises(VaultError, match='pixiv-network-stopped'):
            borrowed_request(scope, route, account_429=True)
        with pytest.raises(ManagedNetworkStopped) as stopped:
            scope.require_allowed()
        assert stopped.value.status_code == status
    else:
        assert borrowed_request(scope, route, account_429=True).status == status
        scope.require_allowed()
    assert failed_preview and sum(part.startswith((b'GET ', b'POST ')) for part in state.sends) == 1
    assert observed == [({403: b'3', 429: b'9'}[status] if challenge else pending)]


def hold_unverified_cleanup(root, ready, fail_late_open):
    scope = ManagedUserNetworkStopScope(root)
    original = Path.open

    def refuse(path, mode='r', *args, **kwargs):
        if fail_late_open and path == scope.gate.inflight_path and mode == 'rb':
            raise OSError('fixture cleanup lease open failure')
        return original(path, mode, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Path, 'open', refuse)
        error = TransportFailed()
        error.cleanup_failed = True
        with pytest.raises(TransportFailed):
            with scope.gate.request():
                raise error
    Path(ready).write_text('ready')
    sys.stdin.read(1)


@pytest.mark.parametrize('fail_late_open', [False, True])
def test_unverified_owner_fences_every_process_until_exit(tmp_path, fail_late_open):
    scope = generated_shared_scope(tmp_path)
    ready = tmp_path / 'ready.txt'
    script = ('from pathlib import Path\nfrom test_shared_get_faults import hold_unverified_cleanup\n'
              f'hold_unverified_cleanup(Path({str(scope.root)!r}), {str(ready)!r}, {fail_late_open!r})')
    with subprocess.Popen([sys.executable, '-B', '-c', script], stdin=subprocess.PIPE,
                          stderr=subprocess.PIPE,
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as child:
        try:
            deadline = monotonic() + 20
            while not ready.exists():
                assert child.poll() is None and monotonic() < deadline
                Event().wait(0.02)
            assert child.poll() is None
            with pytest.raises(ManagedNetworkGateBusy):
                scope.preview_uncertain_get_recovery()
        finally:
            _, stderr = child.communicate(b'x', timeout=20)
            assert child.returncode == 0, stderr.decode(errors='replace')
    scope.recover_uncertain_get(scope.preview_uncertain_get_recovery(), confirmed=True)
    scope.require_allowed()


def test_intent_lock_failure_prevents_dispatch(tmp_path, monkeypatch):
    from pixivvault_nicegui import managed_network_stop_shared_scope as shared
    scope = generated_shared_scope(tmp_path)

    def refuse_lock(_stream, *, lock):
        assert lock
        raise OSError('fixture pre-send record lock failure')

    monkeypatch.setattr(shared, '_set_stop_byte_lock', refuse_lock)
    with pytest.raises(ManagedNetworkGateStorageError):
        with scope.gate.request():
            pytest.fail('admitted after record lock failure')
    scope.require_allowed()


def test_owned_post_ordinary_disconnect_does_not_block_either_route(tmp_path, monkeypatch):
    scope = generated_shared_scope(tmp_path)
    state = fake_wire(monkeypatch, b'')
    for attempt in (1, 2):
        with pytest.raises(TimeoutError):
            owned_post(scope)
        assert sum(part.startswith(b'POST ') for part in state.sends) == attempt
        scope.require_allowed()
        assert not scope.gate.inflight_path.exists()
