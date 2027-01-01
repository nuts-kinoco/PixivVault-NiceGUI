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



def stage_genuine_read(scope, monkeypatch):
    publish = shared._publish_presend_record
    class ExitBeforeDispatch(BaseException):
        pass
    def exit_after_receipt(destination, data):
        publish(destination, data)
        assert destination.name.startswith('presend-read-receipt-')
        raise ExitBeforeDispatch
    with monkeypatch.context() as patch:
        patch.setattr(shared, '_publish_presend_record', exit_after_receipt)
        with pytest.raises(ExitBeforeDispatch):
            with scope.gate._plain_read_request():
                pytest.fail('must never dispatch')
    data = scope.gate.inflight_path.read_bytes()
    assert shared._presend_nonce(data)
    return data

def test_verified_presend_is_archived_without_replay(tmp_path, monkeypatch):
    scope = generated_shared_scope(tmp_path)
    data = stage_genuine_read(scope, monkeypatch)
    assert scope.archive_abandoned_presend_read() is True
    assert not scope.gate.inflight_path.exists()
    archives = list(scope.root.glob('abandoned-presend-read-*.v1'))
    assert len(archives) == 1 and archives[0].read_bytes() == data
    assert len(list(scope.root.glob('presend-read-receipt-*.v1'))) == 1
    assert scope.archive_abandoned_presend_read() is False

@pytest.mark.parametrize('record', [
    shared._PENDING_GET_BYTES,
    shared._PENDING_GET_BYTES + b'1',
    shared._PENDING_GET_BYTES + b'c',
    shared._PENDING_GET_BYTES + b'q',
    shared._PENDING_CDN_BYTES,
    b'unknown write result',
    b'pixivvault-v3-read-pre-dispatch-only\n',
])
def test_legacy_ambiguous_or_stop_record_is_not_promoted(tmp_path, record):
    scope = generated_shared_scope(tmp_path)
    marker = scope.gate.inflight_path
    marker.write_bytes(record)
    assert scope.archive_abandoned_presend_read() is False
    assert marker.read_bytes() == record
    assert not list(scope.root.glob('abandoned-presend-read-*.v1'))


@pytest.mark.parametrize('code', [401, 403, 429])
def test_observed_stop_wins_even_with_presend_marker(tmp_path, monkeypatch, code):
    scope = generated_shared_scope(tmp_path)
    stage_genuine_read(scope, monkeypatch)
    state = scope.gate.trip(code)
    marker = scope.gate.inflight_path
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



@pytest.mark.parametrize('phase', ['unproven', 'before-dispatch', 'might-have-dispatched'])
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
real_publish = shared._publish_presend_record
mode = sys.argv[2]
def terminate_at_target_flush(fd):
    real_fsync(fd)
    if marker.is_file():
        size = marker.stat().st_size
        if mode == 'unproven' and size == shared._PRE_SEND_READ_MARKER_SIZE:
            os._exit(72)
        if mode == 'might-have-dispatched' and size == len(shared._PENDING_GET_BYTES):
            os._exit(74)
def terminate_after_receipt(destination, data):
    result = real_publish(destination, data)
    if mode == 'before-dispatch':
        os._exit(73)
    return result
shared.os.fsync = terminate_at_target_flush
shared._publish_presend_record = terminate_after_receipt
with scope.gate._plain_read_request():
    os._exit(75)
"""
    safe = phase == 'before-dispatch'
    run = subprocess.run(
        [sys.executable, '-B', '-c', script, str(scope.root), phase],
        check=False, capture_output=True, timeout=10,
    )
    assert run.returncode == {'unproven':72,'before-dispatch':73,'might-have-dispatched':74}[phase], run.stderr.decode(errors='replace')
    marker = scope.gate.inflight_path
    data = marker.read_bytes()
    if phase == "might-have-dispatched":
        assert data == shared._PENDING_GET_BYTES
    else:
        assert shared._presend_nonce(data)
    monkeypatch.setattr(shared, 'shared_owner_root', lambda: scope.root)
    restarted = open_or_initialize_windows_user_stop(previous_scope=scope)
    archives = list(scope.root.glob('abandoned-presend-read-*.v1'))
    assert restarted is scope
    if safe:
        assert not marker.exists()
        assert len(archives) == 1 and archives[0].read_bytes() == data
    else:
        assert marker.read_bytes() == data
        assert not archives


def test_archive_failure_preserves_fence(tmp_path, monkeypatch):
    scope = generated_shared_scope(tmp_path)
    marker = scope.gate.inflight_path
    staged = stage_genuine_read(scope, monkeypatch)
    def fail_archive(*args):
        raise OSError('generated archive permission failure')
    monkeypatch.setattr(shared, '_archive_presend_atomic', fail_archive)
    from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateStorageError
    with pytest.raises(ManagedNetworkGateStorageError):
        scope.archive_abandoned_presend_read()
    assert marker.read_bytes() == staged
    assert not list(scope.root.glob('abandoned-presend-read-*.v1'))


def test_mutated_owner_cannot_authorize_auto_archive(tmp_path, monkeypatch):
    scope = generated_shared_scope(tmp_path)
    marker = scope.gate.inflight_path
    staged = stage_genuine_read(scope, monkeypatch)
    seal = scope.root / shared._OWNER_FILE
    import json
    metadata = json.loads(seal.read_text(encoding='utf8'))
    metadata['gate_identity'] = [0, 0]
    seal.write_text(json.dumps(metadata), encoding='utf8')
    from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateStorageError
    with pytest.raises(ManagedNetworkGateStorageError):
        scope.archive_abandoned_presend_read()
    assert marker.read_bytes() == staged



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



@pytest.mark.parametrize('reason', ['lookalike', 'forged-receipt', 'stale-marker', 'truncated'])
def test_marker_producer_must_match_authority_and_inode(tmp_path, monkeypatch, reason):
    scope = generated_shared_scope(tmp_path)
    marker = scope.gate.inflight_path
    if reason == 'lookalike':
        marker.write_bytes(shared._PRE_SEND_READ_PREFIX + b'a'*32 + b'\n')
    else:
        staged = stage_genuine_read(scope, monkeypatch)
        proof = next(scope.root.glob('presend-read-receipt-*.v1'))
        if reason == 'forged-receipt':
            old = proof.read_bytes()
            new = old.replace(b'"revision":0', b'"revision":9')
            assert new != old
            proof.write_bytes(new)
        elif reason == 'stale-marker':
            sibling = scope.root / 'recreated-inflight'
            sibling.write_bytes(staged)
            os.replace(sibling, marker)
        else:
            marker.write_bytes(staged[:-2])
    before = marker.read_bytes()
    assert scope.archive_abandoned_presend_read() is False
    assert marker.read_bytes() == before
    assert not list(scope.root.glob('abandoned-presend-read-*.v1'))


def test_post_publish_readback_failure_keeps_fence_through_restart(tmp_path, monkeypatch):
    from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateStorageError
    scope = generated_shared_scope(tmp_path)
    marker = scope.gate.inflight_path
    staged = stage_genuine_read(scope, monkeypatch)
    validate = shared._validate_presend_archive

    def fail_after_publication(destination, expected):
        if destination.name.startswith('abandoned-presend-read-'):
            assert destination.is_file()
            raise OSError('generated verification failure after archive rename')
        return validate(destination, expected)

    with monkeypatch.context() as patch:
        patch.setattr(shared, '_validate_presend_archive', fail_after_publication)
        with pytest.raises(ManagedNetworkGateStorageError):
            scope.archive_abandoned_presend_read()
        assert marker.read_bytes() == staged
        reopened = shared.ManagedUserNetworkStopScope(scope.root)
        with pytest.raises(ManagedNetworkGateStorageError):
            with reopened.gate.request():
                pytest.fail('unverified archive must not remove live fence')
    assert reopened.archive_abandoned_presend_read() is True
    assert not marker.exists()
    assert len(list(scope.root.glob('abandoned-presend-read-*.v1'))) == 1
