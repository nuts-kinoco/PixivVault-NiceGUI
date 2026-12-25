"""Exercise both HTTPS connect loops with a virtual clock and no network."""
import io
import socket
import ssl
from types import SimpleNamespace

import pytest

from pixivvault_nicegui import external_vault_transport as vault, owned_https
from pixivvault_nicegui.vault_socket_fence import SocketFence
from test_vault_socket_fence import FakeSocket, State


V6 = '2001:db8::1'
V6B = '2001:db8::2'
V4 = '192.0.2.1'
V4B = '192.0.2.2'


@pytest.fixture(params=['vault', 'owned'])
def wire(request, monkeypatch):
    state = State()
    w = SimpleNamespace(path=request.param, now=0, attempts=[], tls=[], reads=[],
                        sends=state.sends, addresses=[V6, V6B, V4, V4B],
                        unreachable={V6, V6B}, fail_at=None)
    monkeypatch.setattr(vault, 'monotonic', lambda: w.now)
    # The vault body is read by pixiv_read_client, which checks the same deadline.
    from pixivvault_nicegui import pixiv_read_client
    monkeypatch.setattr(pixiv_read_client, 'time', SimpleNamespace(monotonic=lambda: w.now))
    monkeypatch.setattr(owned_https, 'time', SimpleNamespace(monotonic=lambda: w.now))

    def resolve(host, port, *args):
        return [(socket.AF_INET6 if ':' in ip else socket.AF_INET,
                 socket.SOCK_STREAM, socket.IPPROTO_TCP, '',
                 (ip, port, 0, 0) if ':' in ip else (ip, port)) for ip in w.addresses]

    class Candidate(FakeSocket):
        def settimeout(self, timeout):
            self.timeout = timeout

        def connect(self, address):
            assert [h['raw'] for h in w.fence._handles.values()] == [self]
            ip = address[0]
            w.attempts.append((ip, self.timeout))
            if w.fail_at == 'invalidate':
                w.fence.invalidate()
                raise OSError('closed during connect')
            if ip in w.unreachable:
                w.now += self.timeout
                raise socket.timeout()
            self.connected = True

        def dup(self):
            if w.fail_at == 'activate' and getattr(self, 'connected', False):
                raise OSError('connected duplicate failed')
            return super().dup()

        def do_handshake(self):
            w.tls.append(self.timeout)
            if w.fail_at == 'tls':
                raise ssl.SSLError('handshake failed')
            w.now += 1

        def makefile(self, mode):
            w.reads.append(self.timeout)
            reply = b'' if w.fail_at == 'response' else b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}'
            return io.BufferedReader(io.BytesIO(reply))

    def wrap(sock, *, server_hostname, do_handshake_on_connect=True):
        if do_handshake_on_connect:
            sock.do_handshake()
        return sock

    context = SimpleNamespace(wrap_socket=wrap)
    monkeypatch.setattr(socket, 'getaddrinfo', resolve)
    monkeypatch.setattr(socket, 'socket', lambda *args: Candidate(state))
    monkeypatch.setattr(ssl, 'create_default_context', lambda: context)

    def run(deadline=15):
        if w.path == 'vault':
            w.fence = SocketFence()
            token = vault._READ_DEADLINE.set(deadline)
            try:
                return vault.UrlopenVaultRequest().fenced_request(
                    'POST', vault.ACCOUNT, headers={}, body=None, timeout=10,
                    fence=w.fence, epoch=w.fence.snapshot(), validate=lambda: None).status
            finally:
                vault._READ_DEADLINE.reset(token)
        owner = owned_https.HTTPSOwner(10, deadline, 'fixture.invalid', 443)
        w.fence = owner.fence
        try:
            conn = owned_https.OwnedHTTPSConnection(owner.host, owner=owner, context=context)
            conn.request('GET', '/')
            response = conn.getresponse()
            assert response.read() == b'{}'
            return response.status
        finally:
            owner.cleanup()

    w.run = run
    return w


def test_unreachable_ipv6_allows_ipv4_within_deadline(wire):
    assert wire.run() == 200
    assert wire.attempts == [(V6, 3), (V4, 3)]
    assert wire.tls == wire.reads == [10]
    assert len(wire.sends) == 1
    assert not wire.fence._handles


@pytest.mark.parametrize('wire', ['vault'], indirect=True)
def test_account_without_deadline_restores_timeout_before_tls(wire):
    assert wire.run(deadline=None) == 200
    assert wire.attempts == [(V6, 3), (V4, 3)]
    assert wire.tls == wire.reads == [10]


@pytest.mark.parametrize('addresses, deadline, expected', [
    ([V4], 8, [(V4, 8)]),
    ([V6, V4], 11, [(V6, 3), (V4, 8)]),
    ([V6, V6B, V4], 11, [(V6, 3), (V4, 3)]),
])
def test_connect_cap_only_applies_with_more_addresses(wire, addresses, deadline, expected):
    wire.addresses = addresses
    assert wire.run(deadline=deadline) == 200
    assert wire.attempts == expected
    assert wire.tls == [8]
    assert wire.reads == [7]


def test_all_addresses_fail_in_alternating_order(wire):
    wire.addresses = [V4, V4B, V6, V6B]
    wire.unreachable = set(wire.addresses)
    if wire.path == 'vault':
        error, message = vault.VaultError, 'transport-failed'
    else:
        error, message = OSError, 'HTTPS connection unavailable'
    with pytest.raises(error, match=message):
        wire.run(deadline=30)
    assert wire.attempts == [(V4, 3), (V6, 3), (V4B, 3), (V6B, 10)]
    assert not wire.tls and not wire.sends and not wire.fence._handles


@pytest.mark.parametrize('invalidate', [False, True])
def test_deadline_or_invalidation_prevents_next_connect(wire, invalidate):
    if invalidate:
        wire.fail_at = 'invalidate'
    if wire.path == 'vault':
        error, message = vault.VaultError, 'stale-session' if invalidate else 'read-deadline'
    else:
        error, message = TimeoutError, 'HTTPS request interrupted'
    with pytest.raises(error, match=message):
        wire.run(deadline=15 if invalidate else 2)
    assert wire.attempts == [(V6, 3 if invalidate else 2)]
    assert not wire.tls and not wire.sends and not wire.fence._handles


@pytest.mark.parametrize('phase', ['activate', 'tls', 'response'])
def test_no_address_retry_after_tcp_success(wire, phase):
    wire.fail_at = phase
    with pytest.raises(vault.VaultError if wire.path == 'vault' else OSError) as caught:
        wire.run()
    if wire.path == 'vault':
        assert caught.value.code == 'transport-failed'
    assert wire.attempts == [(V6, 3), (V4, 3)]
    assert wire.tls == ([] if phase == 'activate' else [10])
    assert len(wire.sends) == (1 if phase == 'response' else 0)
    assert not wire.fence._handles
