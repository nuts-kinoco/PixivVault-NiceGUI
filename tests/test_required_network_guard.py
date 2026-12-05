"""The loopback fixture must prove isolation without opening a socket."""

import sys

import pytest

import required_network_guard


LOOPBACK_CONNECT = ('socket.connect', None, ('127.0.0.1', 9))
DENIALS = {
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
    assert set(calls) == {LOOPBACK_CONNECT, *DENIALS.values()}


def test_rejects_missing_loopback_audit_guard(check_loopback_guard):
    with pytest.raises(RuntimeError, match='audit guard'):
        check_loopback_guard(())


@pytest.mark.parametrize('missing', DENIALS)
def test_rejects_partially_installed_loopback_audit_guard(check_loopback_guard, missing):
    denied = [event for key, event in DENIALS.items() if key != missing]
    with pytest.raises(RuntimeError, match='audit guard'):
        check_loopback_guard(denied)
