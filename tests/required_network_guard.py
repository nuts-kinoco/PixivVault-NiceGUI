"""New acceptance tests use synthetic readers only; accidental connects fail."""
import os
import socket
import sys
from functools import cache
from threading import local
import pytest

@cache
def _require_loopback_audit_guard():
    # Emit the real CPython audit event without calling connect or DNS.
    sys.audit('socket.connect', None, ('localhost', 9))
    sys.audit('socket.connect', None, ('127.0.0.1', 9))
    sys.audit('socket.connect', None, ('::1', 9, 0, 0))
    for event, *args in (
        ('socket.connect', None, ('isolation.invalid', 9)),
        ('socket.sendto', None, ('isolation.invalid', 9)),
        ('socket.getaddrinfo', '192.0.2.1', 9, 0, 0, 0),
        ('socket.getaddrinfo', '2001:db8::1', 9, 0, 0, 0),
        ('socket.gethostbyname', '192.0.2.1'),
        ('socket.gethostbyaddr', 'isolation.invalid'),
        ('socket.gethostbyaddr', '2001:db8::1'),
        ('socket.getnameinfo', ('isolation.invalid', 9)),
        ('socket.getnameinfo', ('2001:db8::1', 9, 0, 0)),
        ('socket.connect', None, ('localhost', 22386)),
        ('socket.sendto', None, ('localhost', 22386)),
        ('socket.connect', None, ('192.0.2.1', 9)),
        ('socket.connect', None, ('2001:db8::1', 9, 0, 0)),
        ('socket.sendto', None, ('192.0.2.1', 9)),
        ('socket.sendto', None, ('2001:db8::1', 9, 0, 0)),
        ('socket.getaddrinfo', 'isolation.invalid', 9, 0, 0, 0),
        ('socket.gethostbyname', 'isolation.invalid'),
        ('socket.gethostbyaddr', '192.0.2.1'),
        ('socket.getnameinfo', ('192.0.2.1', 9)),
        ('socket.connect', None, ('127.0.0.1', 22386)),
        ('socket.connect', None, ('::1', 22386, 0, 0)),
        ('socket.sendto', None, ('127.0.0.1', 22386)),
        ('socket.sendto', None, ('::1', 22386, 0, 0)),
    ):
        try:
            sys.audit(event, *args)
        except PermissionError:
            continue
        raise RuntimeError(f'loopback mode requires an active network audit guard: {event} allowed {args!r}')


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    if os.environ.get('PV29_TEST_LOOPBACK') == '1':
        _require_loopback_audit_guard()
        return
    internal=local()
    original_pair,original_connect=socket.socketpair,socket.socket.connect
    def rejected(*args,**kwargs):
        raise AssertionError('network is forbidden in required-seven synthetic tests')
    def socketpair(*args,**kwargs):
        # Windows implements asyncio's internal socketpair with loopback TCP.
        previous=getattr(internal,'socketpair',False)
        internal.socketpair=True
        try:return original_pair(*args,**kwargs)
        finally:internal.socketpair=previous
    def connect(sock,address):
        if (getattr(internal,'socketpair',False) and isinstance(address,tuple)
                and address[0] in ('127.0.0.1','::1')):
            return original_connect(sock,address)
        return rejected()
    monkeypatch.setattr(socket,'socketpair',socketpair)
    monkeypatch.setattr(socket.socket,'connect',connect)
    monkeypatch.setattr(socket.socket,'connect_ex',rejected)
    monkeypatch.setattr(socket,'create_connection',rejected)
