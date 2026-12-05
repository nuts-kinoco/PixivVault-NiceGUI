"""The loopback fixture must prove isolation without opening a socket."""

import sys
from types import SimpleNamespace

import pytest

import required_network_guard


@pytest.mark.parametrize('installed', [False, True])
def test_loopback_mode_checks_the_active_socket_audit_guard(monkeypatch, installed):
    monkeypatch.setenv('PV29_TEST_LOOPBACK', '1')
    monkeypatch.setitem(sys.modules, 'sitecustomize', SimpleNamespace(LOG='synthetic log'))
    audit_events = []
    check = required_network_guard._require_loopback_audit_guard
    monkeypatch.setattr(required_network_guard, '_require_loopback_audit_guard', check.__wrapped__)

    def audit(event, _socket, address):
        audit_events.append((event, address))
        if installed and address[0] != '127.0.0.1':
            raise PermissionError('synthetic network isolation')

    monkeypatch.setattr(sys, 'audit', audit)
    if installed:
        required_network_guard.no_network.__wrapped__(monkeypatch)
        assert audit_events == [('socket.connect', ('127.0.0.1', 9)),
                                ('socket.connect', ('192.0.2.1', 9))]
    else:
        with pytest.raises(RuntimeError, match='audit guard'):
            required_network_guard.no_network.__wrapped__(monkeypatch)
