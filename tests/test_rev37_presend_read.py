"""Abandonment checks using isolated owners, never content or network."""

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from stage5_generated_shared_owner import generated_shared_scope
from pixivvault_nicegui import managed_network_stop_shared_scope as shared
from pixivvault_nicegui.managed_network_stop_gate import (
    ManagedNetworkGateBusy, ManagedNetworkStopped,
)


def test_verified_presend_is_archived_without_replay(tmp_path, monkeypatch):
    scope = generated_shared_scope(tmp_path)
    sends = []
    marker = scope.gate.inflight_path
    first_flush = os.fsync
    class DeathBeforeDispatch(BaseException):
        pass
    def fail_after_preparation(fd):
        first_flush(fd)
        if marker.is_file() and marker.stat().st_size == len(shared._PRE_SEND_READ_BYTES):
            raise DeathBeforeDispatch
    with monkeypatch.context() as patch:
        patch.setattr(shared.os, 'fsync', fail_after_preparation)
        with pytest.raises(DeathBeforeDispatch):
            with scope.gate._plain_read_request():
                sends.append('must never be dispatched')
    assert marker.read_bytes() == shared._PRE_SEND_READ_BYTES
    assert scope.archive_abandoned_presend_read() is True
    assert not marker.exists()
    archives = list(scope.root.glob('abandoned-presend-read-*.v1'))
    assert len(archives) == 1 and archives[0].read_bytes() == shared._PRE_SEND_READ_BYTES
    assert scope.archive_abandoned_presend_read() is False
    assert sends == []


@pytest.mark.parametrize('record', [
    shared._PENDING_GET_BYTES,
    shared._PENDING_GET_BYTES + b'1',
    shared._PENDING_GET_BYTES + b'c',
    shared._PENDING_GET_BYTES + b'q',
    shared._PENDING_CDN_BYTES,
    b'unknown write result',
])
def test_legacy_ambiguous_or_stop_record_is_not_promoted(tmp_path, record):
    scope = generated_shared_scope(tmp_path)
    marker = scope.gate.inflight_path
    marker.write_bytes(record)
    assert scope.archive_abandoned_presend_read() is False
    assert marker.read_bytes() == record
    assert not list(scope.root.glob('abandoned-presend-read-*.v1'))


@pytest.mark.parametrize('code', [401, 403, 429])
def test_observed_stop_wins_even_with_presend_marker(tmp_path, code):
    scope = generated_shared_scope(tmp_path)
    state = scope.gate.trip(code)
    marker = scope.gate.inflight_path
    marker.write_bytes(shared._PRE_SEND_READ_BYTES)
    assert scope.archive_abandoned_presend_read() is False
    assert scope.gate.snapshot() == state
    with pytest.raises(ManagedNetworkStopped):
        with scope.gate._plain_read_request():
            pytest.fail('STOP gate admitted a request')
    assert marker.exists()


def test_live_owner_wins_over_abandoned_read_recovery(tmp_path, monkeypatch):
    scope = generated_shared_scope(tmp_path)
    marker = scope.gate.inflight_path
    live, release = Event(), Event()
    flush = os.fsync
    def pause_presend(fd):
        flush(fd)
        if marker.is_file() and not live.is_set():
            live.set()
            assert release.wait(5)
    monkeypatch.setattr(shared.os, 'fsync', pause_presend)
    def reader():
        with scope.gate._plain_read_request():
            assert marker.is_file()
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(reader)
        try:
            assert live.wait(5)
            with pytest.raises(ManagedNetworkGateBusy):
                scope.archive_abandoned_presend_read()
        finally:
            release.set()
            task.result(timeout=6)
    assert not marker.exists()


def test_generic_scope_does_not_label_a_write_as_presend_read(tmp_path):
    scope = generated_shared_scope(tmp_path)
    marker = scope.gate.inflight_path
    class ExitAfterUnknownWrite(BaseException):
        pass
    with pytest.raises(ExitAfterUnknownWrite):
        with scope.gate.request():
            raise ExitAfterUnknownWrite
    assert marker.read_bytes() == shared._PENDING_GET_BYTES
    assert scope.archive_abandoned_presend_read() is False
    assert marker.is_file()



@pytest.mark.parametrize('phase', ['before-dispatch', 'might-have-dispatched'])
def test_native_startup_after_real_child_exit_keeps_only_safe_recovery(tmp_path, monkeypatch, phase):
    import subprocess
    import sys

    from pixivvault_nicegui.managed_network_stop_startup import (
        open_or_initialize_windows_user_stop,
    )

    scope = generated_shared_scope(tmp_path)
    script = """
import os
import sys
from pathlib import Path
from pixivvault_nicegui import managed_network_stop_shared_scope as shared
scope = shared.ManagedUserNetworkStopScope(Path(sys.argv[1]))
marker = scope.gate.inflight_path
real_fsync = os.fsync
count = 0
def terminate_at_target_flush(fd):
    global count
    real_fsync(fd)
    if marker.is_file():
        count += 1
        if count == int(sys.argv[2]):
            os._exit(73 if sys.argv[2] == '1' else 74)
shared.os.fsync = terminate_at_target_flush
with scope.gate._plain_read_request():
    os._exit(75)
"""
    safe = phase == 'before-dispatch'
    run = subprocess.run(
        [sys.executable, '-B', '-c', script, str(scope.root), '1' if safe else '2'],
        check=False, capture_output=True, timeout=10,
    )
    assert run.returncode == (73 if safe else 74), run.stderr.decode(errors='replace')
    marker = scope.gate.inflight_path
    assert marker.read_bytes() == (shared._PRE_SEND_READ_BYTES if safe else shared._PENDING_GET_BYTES)
    monkeypatch.setattr(shared, 'shared_owner_root', lambda: scope.root)
    restarted = open_or_initialize_windows_user_stop(previous_scope=scope)
    archives = list(scope.root.glob('abandoned-presend-read-*.v1'))
    assert restarted is scope
    if safe:
        assert not marker.exists()
        assert len(archives) == 1 and archives[0].read_bytes() == shared._PRE_SEND_READ_BYTES
    else:
        assert marker.read_bytes() == shared._PENDING_GET_BYTES
        assert not archives


def test_archive_failure_preserves_fence(tmp_path, monkeypatch):
    scope = generated_shared_scope(tmp_path)
    marker = scope.gate.inflight_path
    marker.write_bytes(shared._PRE_SEND_READ_BYTES)
    def fail_archive(*args):
        raise OSError('generated archive permission failure')
    monkeypatch.setattr(shared, '_archive_presend_atomic', fail_archive)
    from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateStorageError
    with pytest.raises(ManagedNetworkGateStorageError):
        scope.archive_abandoned_presend_read()
    assert marker.read_bytes() == shared._PRE_SEND_READ_BYTES
    assert not list(scope.root.glob('abandoned-presend-read-*.v1'))


def test_mutated_owner_cannot_authorize_auto_archive(tmp_path):
    scope = generated_shared_scope(tmp_path)
    marker = scope.gate.inflight_path
    marker.write_bytes(shared._PRE_SEND_READ_BYTES)
    seal = scope.root / shared._OWNER_FILE
    import json
    metadata = json.loads(seal.read_text(encoding='utf8'))
    metadata['gate_identity'] = [0, 0]
    seal.write_text(json.dumps(metadata), encoding='utf8')
    from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateStorageError
    with pytest.raises(ManagedNetworkGateStorageError):
        scope.archive_abandoned_presend_read()
    assert marker.read_bytes() == shared._PRE_SEND_READ_BYTES



@pytest.mark.parametrize(('method', 'route_name', 'body', 'kind'), [
    ('GET', 'RANKING', None, 'typed read'),
    ('POST', 'RANKING', b'anything', 'rejected'),
    ('POST', 'OAUTH', b'anything', 'generic'),
    ('POST', 'ACCOUNT', b'anything', 'generic'),
])
def test_borrowed_gate_only_marks_allowlisted_bodyless_read(tmp_path, monkeypatch, method, route_name, body, kind):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from pixivvault_nicegui import external_vault_transport as vault
    scope = generated_shared_scope(tmp_path)
    trace = []
    actual_read = shared.ManagedUserNetworkStopGate._plain_read_request
    actual_generic = shared.ManagedUserNetworkStopGate.request

    @contextmanager
    def read(gate):
        trace.append('typed read')
        with actual_read(gate):
            yield

    @contextmanager
    def generic(gate):
        trace.append('generic')
        with actual_generic(gate):
            yield

    def offline_test_boundary(_self, *_args, **_kwargs):
        trace.append('offline test boundary')
        return SimpleNamespace(status=200, body={})

    monkeypatch.setattr(shared.ManagedUserNetworkStopGate, '_plain_read_request', read)
    monkeypatch.setattr(shared.ManagedUserNetworkStopGate, 'request', generic)
    monkeypatch.setattr(vault.ShaftTransport, '_request_unfenced', offline_test_boundary)
    def unexpected_network(*_args, **_kwargs):
        pytest.fail('network calls are not part of this test')

    from test_external_vault import profile
    t = vault.ShaftTransport(unexpected_network, oauth_profiles=[profile()])
    t.bind_shared_pixiv_stop(scope)
    t.bind_premium_authorization(lambda: None)
    with t.session_guard(lambda: True):
        route = getattr(vault, route_name)
        if kind == 'rejected':
            with pytest.raises(vault.VaultError, match='pixiv-method-rejected'):
                t._request(method, route, {}, body=body)
            assert trace == []
        else:
            assert t._request(method, route, {}, body=body).status == 200
            assert trace == [kind, 'offline test boundary']
    assert not scope.gate.inflight_path.exists()
