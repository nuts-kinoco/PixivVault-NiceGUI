"""The loopback fixture must prove isolation without opening a socket."""

import sys

import pytest

import required_network_guard


LOOPBACK_CONNECTS = {
    ('socket.connect', None, ('localhost', 9)),
    ('socket.connect', None, ('127.0.0.1', 9)),
    ('socket.connect', None, ('::1', 9, 0, 0)),
}
DENIALS = {
    'tcp-name': ('socket.connect', None, ('isolation.invalid', 9)),
    'udp-name': ('socket.sendto', None, ('isolation.invalid', 9)),
    'address-lookup-ipv4': ('socket.getaddrinfo', '192.0.2.1', 9, 0, 0, 0),
    'address-lookup-ipv6': ('socket.getaddrinfo', '2001:db8::1', 9, 0, 0, 0),
    'host-lookup-ipv4': ('socket.gethostbyname', '192.0.2.1'),
    'reverse-lookup-name': ('socket.gethostbyaddr', 'isolation.invalid'),
    'reverse-lookup-ipv6': ('socket.gethostbyaddr', '2001:db8::1'),
    'name-info-name': ('socket.getnameinfo', ('isolation.invalid', 9)),
    'name-info-ipv6': ('socket.getnameinfo', ('2001:db8::1', 9, 0, 0)),
    'native-tcp-localhost': ('socket.connect', None, ('localhost', 22386)),
    'native-udp-localhost': ('socket.sendto', None, ('localhost', 22386)),
    'tcp-ipv4': ('socket.connect', None, ('192.0.2.1', 9)),
    'tcp-ipv6': ('socket.connect', None, ('2001:db8::1', 9, 0, 0)),
    'udp-ipv4': ('socket.sendto', None, ('192.0.2.1', 9)),
    'udp-ipv6': ('socket.sendto', None, ('2001:db8::1', 9, 0, 0)),
    'address-lookup': ('socket.getaddrinfo', 'isolation.invalid', 9, 0, 0, 0),
    'host-lookup': ('socket.gethostbyname', 'isolation.invalid'),
    'reverse-lookup': ('socket.gethostbyaddr', '192.0.2.1'),
    'name-info': ('socket.getnameinfo', ('192.0.2.1', 9)),
    'native-tcp-ipv4': ('socket.connect', None, ('127.0.0.1', 22386)),
    'native-tcp-ipv6': ('socket.connect', None, ('::1', 22386, 0, 0)),
    'native-udp-ipv4': ('socket.sendto', None, ('127.0.0.1', 22386)),
    'native-udp-ipv6': ('socket.sendto', None, ('::1', 22386, 0, 0)),
}


@pytest.fixture
def check_loopback_guard(monkeypatch):
    monkeypatch.setenv('PV29_TEST_LOOPBACK', '1')
    check = required_network_guard._require_loopback_audit_guard
    monkeypatch.setattr(required_network_guard, '_require_loopback_audit_guard', check.__wrapped__)

    def check_policy(denied):
        calls = []

        def audit(*event):
            calls.append(event)
            if event in denied:
                raise PermissionError('synthetic network isolation')

        monkeypatch.setattr(sys, 'audit', audit)
        required_network_guard.no_network.__wrapped__(monkeypatch)
        return calls

    return check_policy


def test_accepts_complete_loopback_audit_guard(check_loopback_guard):
    calls = check_loopback_guard(DENIALS.values())
    assert set(calls) == {*LOOPBACK_CONNECTS, *DENIALS.values()}


def test_rejects_missing_loopback_audit_guard(check_loopback_guard):
    with pytest.raises(RuntimeError, match='audit guard'):
        check_loopback_guard(())


@pytest.mark.parametrize('missing', DENIALS)
def test_rejects_partially_installed_loopback_audit_guard(check_loopback_guard, missing):
    denied = [event for key, event in DENIALS.items() if key != missing]
    with pytest.raises(RuntimeError, match='audit guard'):
        check_loopback_guard(denied)
