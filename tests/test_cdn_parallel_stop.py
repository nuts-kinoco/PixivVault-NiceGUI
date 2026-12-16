from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock

import pytest

from cdn_turn_sync import observe_wait

from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped
from pixivvault_nicegui.managed_network_stop_shared_transport import create_shared_profile_reader
from pixivvault_nicegui.owned_https import _HTTP_STOP_OBSERVER
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected, TransportFailed
from test_fix_notice_round7_20261122 import linked_owners


def image(number):
    return f"https://i.pximg.net/generated/{number}.png"


@pytest.mark.parametrize('limit', (8, 10))
def test_display_cdn_limit_plus_one_waits(tmp_path, limit, monkeypatch):
    local, shared, credential = linked_owners(tmp_path)
    limit_started = Event()
    extra_started = Event()
    release = Event()
    lock = Lock()
    started = []

    def transport(request, *_):
        assert not request.has_header("Cookie")
        with lock:
            started.append(request.full_url)
            if len(started) == limit:
                limit_started.set()
            if len(started) == limit + 1:
                extra_started.set()
        assert release.wait(5)
        return b"synthetic image"

    with create_shared_profile_reader(local, credential, shared.gate,
                                      shared_owner_check=shared._check_owner, transport=transport) as reader:
        reader.set_display_image_concurrency(limit)
        queued = observe_wait(monkeypatch, reader._transport.cdn.changed, 'extra-display')
        with (ThreadPoolExecutor(max_workers=limit) as workers,
              ThreadPoolExecutor(1, thread_name_prefix='extra-display') as extra):
            try:
                pending = [workers.submit(reader.get_display_image_bytes, image(i)) for i in range(limit)]
                assert limit_started.wait(4)
                pending.append(extra.submit(reader.get_display_image_bytes, image(limit)))
                assert queued.wait(3), 'extra display request did not wait for capacity'
                assert not extra_started.is_set()
            finally:
                release.set()
            assert all(item.result(5) == b"synthetic image" for item in pending)
    assert len(started) == len(set(started)) == limit + 1
    assert shared.preview_uncertain_get_recovery() is None


def test_lower_limit_rechecks_an_admitted_image_before_sending(tmp_path, monkeypatch):
    from threading import current_thread

    from pixivvault_nicegui.managed_network_stop_cdn_batch import _Batch

    local, shared, credential = linked_owners(tmp_path)
    nine_sent, joined, validate, sent_last = (Event() for _ in range(4))
    release = [Event() for _ in range(9)]
    started = set()
    lock = Lock()
    check = _Batch.check_joined_owner

    def delay_last_join(batch, exchange, owner_check, deadline):
        check(batch, exchange, owner_check, deadline)
        if current_thread().name.startswith('last-display'):
            joined.set()
            assert validate.wait(10)

    def wire(request, *_):
        number = int(request.full_url.rsplit('/', 1)[-1].removesuffix('.png'))
        with lock:
            started.add(number)
            if len(started) == 9:
                nine_sent.set()
        if number == 9:
            sent_last.set()
        else:
            assert release[number].wait(10)
        return b'fixture'

    monkeypatch.setattr(_Batch, 'check_joined_owner', delay_last_join)
    with create_shared_profile_reader(local, credential, shared.gate,
                                      shared_owner_check=shared._check_owner, transport=wire) as reader, \
            ThreadPoolExecutor(9) as pool, ThreadPoolExecutor(1, thread_name_prefix='last-display') as last:
        reader.set_display_image_concurrency(10)
        cdn = reader._transport.cdn
        full = observe_wait(monkeypatch, cdn.changed, 'last-display',
                            when=lambda: cdn.concurrency.sending == 9)
        still_full = observe_wait(monkeypatch, cdn.changed, 'last-display',
                                  when=lambda: cdn.concurrency.sending == 8)
        try:
            first = [pool.submit(reader.get_display_image_bytes, image(i)) for i in range(9)]
            assert nine_sent.wait(5)
            extra = last.submit(reader.get_display_image_bytes, image(9))
            assert joined.wait(5)
            reader.set_display_image_concurrency(8)
            validate.set()
            assert full.wait(3)
            assert not sent_last.is_set()
            release[0].set()
            assert first[0].result(5) == b'fixture'
            assert still_full.wait(3)
            assert not sent_last.is_set()
            release[1].set()
            assert sent_last.wait(5)
            assert extra.result(5) == b'fixture'
        finally:
            validate.set()
            for event in release:
                event.set()
        assert all(future.result(5) == b'fixture' for future in first)
    assert shared.preview_uncertain_get_recovery() is None


@pytest.mark.parametrize('status', (None, 401, 403, 429))
@pytest.mark.parametrize('limit', (8, 9, 10))
def test_prepared_image_keeps_serial_priority_and_observed_stop(tmp_path, monkeypatch, status, limit):
    from threading import current_thread
    from time import monotonic

    from pixivvault_nicegui import managed_network_stop_gate as gates

    local, shared, credential = linked_owners(tmp_path)
    full, prepared, serial_waiting, release = (Event() for _ in range(4))
    sent, validated_batches = [], []
    lock = Lock()
    home = 'https://www.pixiv.net/'

    def wire(request, *_):
        address = request.full_url
        with lock:
            sent.append(address)
            if len(sent) == limit:
                full.set()
        if address != home and address != image(limit):
            assert release.wait(8)
        if status is not None and address == image(0):
            _HTTP_STOP_OBSERVER.get()(status, deferred=False)
            raise HTTPStatusRejected(status)
        return b'fixture'

    original_wait = gates._STOP_TURN.wait

    def wait(*args, **kwargs):
        if current_thread().name.startswith('test-cdn-serial'):
            serial_waiting.set()
        return original_wait(*args, **kwargs)

    monkeypatch.setattr(gates._STOP_TURN, 'wait', wait)
    with create_shared_profile_reader(local, credential, shared.gate,
                                      shared_owner_check=shared._check_owner, transport=wire) as reader, \
            ThreadPoolExecutor(limit + 1) as images, ThreadPoolExecutor(1, thread_name_prefix='test-cdn-serial') as reads:
        reader.set_display_image_concurrency(limit)
        cdn = reader._transport.cdn
        entries = [images.submit(reader.get_display_image_bytes, image(i)) for i in range(limit)]
        try:
            assert full.wait(4)
            first_batch = cdn.batch
            owner_check = cdn.validate_owner
            owner_context = cdn.owner_context

            def validate():
                owner_check()
                if cdn.batch is first_batch and first_batch.preparing:
                    prepared.set()

            from contextlib import contextmanager

            @contextmanager
            def tracked_owner_context(batch):
                with owner_context(batch):
                    validated_batches.append(batch)
                    yield

            monkeypatch.setattr(cdn, 'validate_owner', validate)
            monkeypatch.setattr(cdn, 'owner_context', tracked_owner_context)
            extra = images.submit(reader.get_display_image_bytes, image(limit))
            assert prepared.wait(4)
            assert not extra.done() and image(limit) not in sent
            serial = reads.submit(reader._get, 'home', home, deadline=monotonic() + 20)
            assert serial_waiting.wait(4)
        finally:
            release.set()
        if status is None:
            assert all(entry.result(6) == b'fixture' for entry in (*entries, serial, extra))
            assert sent[limit:] == [home, image(limit)]
            assert len(validated_batches) == 1 and validated_batches[0] is not first_batch
            assert shared.preview_uncertain_get_recovery() is None
        else:
            with pytest.raises(ManagedNetworkStopped):
                entries[0].result(6)
            for entry in entries[1:]:
                try:
                    entry.result(6)
                except ManagedNetworkStopped:
                    pass
            for entry in (serial, extra):
                with pytest.raises(ManagedNetworkStopped) as stopped:
                    entry.result(6)
                assert stopped.value.status_code == status
            assert len(sent) == limit
            assert shared.gate.snapshot().status_code == local.gate.snapshot().status_code == status
        assert not first_batch.preparing and not gates._serial_stop_pending()


@pytest.mark.parametrize("status", (401, 403, 429))
def test_observed_stop_precedes_any_new_image_or_api(tmp_path, status):
    local, shared, credential = linked_owners(tmp_path)
    two_started = Event()
    observed = Event()
    release = Event()
    lock = Lock()
    started = []

    def transport(request, *_):
        with lock:
            started.append(request.full_url)
            if len(started) == 2:
                two_started.set()
        if request.full_url == image(0):
            assert two_started.wait(3)
            _HTTP_STOP_OBSERVER.get()(status, deferred=False)
            observed.set()
            assert release.wait(5)
            raise HTTPStatusRejected(status)
        if request.full_url == image(1):
            assert release.wait(5)
            raise TransportFailed()
        pytest.fail("new network send after observation")

    with create_shared_profile_reader(local, credential, shared.gate,
                                      shared_owner_check=shared._check_owner, transport=transport) as reader:
        with ThreadPoolExecutor(max_workers=4) as workers:
            try:
                first = workers.submit(reader.get_display_image_bytes, image(0))
                peer = workers.submit(reader.get_display_image_bytes, image(1))
                assert observed.wait(4)
                late_image = workers.submit(reader.get_display_image_bytes, image(2))
                api = workers.submit(reader._get, "home", "https://www.pixiv.net/", deadline=10**12)
            finally:
                release.set()
            with pytest.raises(ManagedNetworkStopped) as error:
                first.result(5)
            assert error.value.status_code == status
            with pytest.raises((TransportFailed, ManagedNetworkStopped)):
                peer.result(5)
            for item in (late_image, api):
                with pytest.raises(ManagedNetworkStopped) as error:
                    item.result(5)
                assert error.value.status_code == status
    assert sorted(started) == [image(0), image(1)]
    assert shared.gate.snapshot().status_code == status
    assert local.gate.snapshot().status_code == status


def test_cdn_disconnect_leaves_no_recovery(tmp_path):
    local, shared, credential = linked_owners(tmp_path)

    def transport(request, *_):
        if request.full_url == image(0):
            raise TransportFailed()
        return b"synthetic image"

    with create_shared_profile_reader(local, credential, shared.gate,
                                      shared_owner_check=shared._check_owner, transport=transport) as reader:
        with pytest.raises(TransportFailed):
            reader.get_display_image_bytes(image(0))
        assert reader.get_display_image_bytes(image(1)) == b"synthetic image"
    assert shared.preview_uncertain_get_recovery() is None


def test_cdn_checks_each_native_marker_once_per_owner_check(tmp_path, monkeypatch):
    from pixivvault_nicegui import managed_network_stop_profile_scope as profile_scope
    from pixivvault_nicegui import native_profile

    local, shared, credential = linked_owners(tmp_path)
    checked = []
    verify = native_profile._owned_marker

    def record(root, marker, identity):
        if root == local.root:
            checked.append(marker)
        return verify(root, marker, identity)

    monkeypatch.setattr(profile_scope, '_owned_marker', record)
    monkeypatch.setattr(native_profile, '_owned_marker', record)
    with create_shared_profile_reader(local, credential, shared.gate,
                                      shared_owner_check=shared._check_owner,
                                      transport=lambda *_: b'image') as reader:
        checked.clear()
        assert reader.get_display_image_bytes(image(0)) == b'image'
        assert checked.count(native_profile.PROFILE_MARKER) == 1
        assert checked.count(profile_scope._SCOPE_MARKER) == 1


def test_cdn_owner_check_covers_only_already_joined_requests(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from pixivvault_nicegui.managed_network_stop_cdn_batch import ParallelCdnRequests
    from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateStorageError

    local, shared, credential = linked_owners(tmp_path)
    joined = Event()
    primary_ready = Event()
    peers_ready = Event()
    finish = Event()
    checks = []
    sent = []
    owner_valid = True
    original_join = ParallelCdnRequests._join
    original_context = ParallelCdnRequests.owner_context

    def join(self, deadline):
        exchange = original_join(self, deadline)
        with self.changed:
            if len(exchange.batch.exchanges) == 4:
                joined.set()
        return exchange

    @contextmanager
    def hold(self, batch):
        assert joined.wait(3)
        with original_context(self, batch):
            yield

    def validate():
        checks.append(owner_valid)
        if not owner_valid:
            raise ManagedNetworkGateStorageError('owner changed', authority='shared')
        assert primary_ready.wait(3)

    def transport(request, *_):
        sent.append(request.full_url)
        primary_ready.set()
        if len(sent) == 4:
            peers_ready.set()
        assert finish.wait(4)
        return b'image'

    monkeypatch.setattr(ParallelCdnRequests, '_join', join)
    monkeypatch.setattr(ParallelCdnRequests, 'owner_context', hold)
    with create_shared_profile_reader(local, credential, shared.gate,
                                      shared_owner_check=shared._check_owner, transport=transport) as reader:
        reader._transport.cdn.validate_owner = validate
        with ThreadPoolExecutor(max_workers=5) as workers:
            pending = [workers.submit(reader.get_display_image_bytes, image(i)) for i in range(4)]
            try:
                assert peers_ready.wait(3)
                owner_valid = False
                late = workers.submit(reader.get_display_image_bytes, image(4))
                with pytest.raises(ManagedNetworkGateStorageError):
                    late.result(3)
                assert checks == [True, False]
            finally:
                finish.set()
            assert all(item.result(4) == b'image' for item in pending)
    assert sorted(sent) == [image(i) for i in range(4)]


def test_cdn_does_not_overlap_owner_checks_or_reuse_one_for_a_later_join(tmp_path, monkeypatch):
    from pixivvault_nicegui.managed_network_stop_cdn_batch import _OwnerCheck
    from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateStorageError

    local, shared, credential = linked_owners(tmp_path)
    first_sent, first_check, release, finish = (Event() for _ in range(4))
    checks, sent, waits = [], [], []
    trace_lock = Lock()
    init_check = _OwnerCheck.__init__

    def observe_first_check(check):
        init_check(check)
        if not waits:
            waits.append(observe_wait(monkeypatch, check.done, 'late-owner-check'))

    monkeypatch.setattr(_OwnerCheck, '__init__', observe_first_check)

    def validate():
        with trace_lock:
            number = 1 + sum(phase == 'start' for phase, _ in checks)
            checks.append(('start', number))
        try:
            if number == 1:
                first_check.set()
                assert release.wait(5)
            else:
                raise ManagedNetworkGateStorageError('owner changed', authority='shared')
        finally:
            with trace_lock:
                checks.append(('end', number))

    def wire(request, *_):
        sent.append(request.full_url)
        first_sent.set()
        assert finish.wait(5)
        return b'image'

    with create_shared_profile_reader(local, credential, shared.gate,
                                      shared_owner_check=shared._check_owner, transport=wire) as reader:
        cdn = reader._transport.cdn
        cdn.validate_owner = validate
        with (ThreadPoolExecutor(2) as workers,
              ThreadPoolExecutor(1, thread_name_prefix='late-owner-check') as late_worker):
            primary = workers.submit(reader.get_display_image_bytes, image(0))
            try:
                assert first_sent.wait(3)
                next_image = workers.submit(reader.get_display_image_bytes, image(1))
                assert first_check.wait(3)
                later = late_worker.submit(reader.get_display_image_bytes, image(2))
                assert waits[0].wait(3), 'late owner check did not wait for the in-flight proof'
                release.set()
                with pytest.raises(ManagedNetworkGateStorageError):
                    later.result(3)
            finally:
                release.set()
                finish.set()
            assert primary.result(3) == next_image.result(3) == b'image'
    assert checks == [('start', 1), ('end', 1), ('start', 2), ('end', 2)]
    assert sorted(sent) == [image(0), image(1)]


@pytest.mark.parametrize("status", [None, 401, 403, 429])
@pytest.mark.asyncio
async def test_dead_display_batch_uses_existing_recovery_screen(tmp_path, status):
    import subprocess
    import sys
    from nicegui import Client, ui
    from pixivvault_nicegui.managed_network_stop_shared_scope import ManagedUserNetworkStopScope
    from pixivvault_nicegui.ui.shared_get_recovery_view import SharedGetRecoveryView

    _, shared, _ = linked_owners(tmp_path)
    script = """
import os, sys
from pathlib import Path
from pixivvault_nicegui.managed_network_stop_shared_scope import ManagedUserNetworkStopScope
from pixivvault_nicegui.managed_network_stop_public_cdn import bind_public_cdn_shared_stop
from pixivvault_nicegui.owned_https import _HTTP_STOP_OBSERVER
from pixivvault_nicegui.pixiv_read_client import PublicImageReadClient, _OwnedReadTransport

def fake_dispatch(*args):
    print('sent', flush=True)
    if sys.argv[2] != 'None':
        _HTTP_STOP_OBSERVER.get()(int(sys.argv[2]), deferred=False)
        print('observed', flush=True)
    sys.stdin.read(1)
    raise AssertionError('expected forced process exit')

_OwnedReadTransport.__call__ = fake_dispatch
scope = ManagedUserNetworkStopScope(Path(sys.argv[1]))
with_client = PublicImageReadClient()
bind_public_cdn_shared_stop(with_client, scope)
with_client.get_display_image_bytes('https://i.pximg.net/generated/1.png')
"""
    with subprocess.Popen([sys.executable, '-B', '-c', script, str(shared.root), str(status)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as child:
        try:
            with ThreadPoolExecutor(max_workers=1) as worker:
                received = worker.submit(child.stdout.readline)
                try:
                    assert received.result(timeout=8).strip() == b'sent'
                    if status is not None:
                        assert worker.submit(child.stdout.readline).result(timeout=8).strip() == b'observed'
                    from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateBusy
                    with pytest.raises(ManagedNetworkGateBusy):
                        shared.preview_uncertain_get_recovery()
                finally:
                    child.kill()
                    child.wait(timeout=8)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=8)

    reopened = ManagedUserNetworkStopScope(shared.root)
    marker = reopened.gate.inflight_path.read_bytes()
    assert marker.startswith(b'pixivvault-user-pixiv-cdn-batch-v3\n')
    client = Client(ui.page('/_cdn_batch_recovery'))
    try:
        with client:
            view = SharedGetRecoveryView(reopened)
            try:
                await view.inspect_summary()
                await view.open()
                if status in (403, 429):
                    assert view.plan is None
                    assert reopened.gate.snapshot().status_code == status
                    assert reopened.gate.inflight_path.read_bytes() == marker
                else:
                    assert view.plan.stop_status == status and not view.confirm_button.enabled
                    view.acknowledge.set_value(True)
                    await view.recover()
                    assert not reopened.gate.inflight_path.exists()
                    assert reopened.gate.snapshot().status_code == status
            finally:
                view.close()
    finally:
        client.delete()


def test_failed_cdn_stop_commit_retains_observation_and_denies_send(tmp_path, monkeypatch):
    from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateStorageError
    from pixivvault_nicegui.managed_network_stop_shared_scope import ManagedUserNetworkStopScope

    local, shared, credential = linked_owners(tmp_path)
    sent = []

    def transport(request, *_):
        sent.append(request.full_url)
        _HTTP_STOP_OBSERVER.get()(401, deferred=False)
        raise HTTPStatusRejected(401)

    with create_shared_profile_reader(local, credential, shared.gate,
                                      shared_owner_check=shared._check_owner, transport=transport) as reader:
        def fail_commit(status):
            assert status == 401
            raise ManagedNetworkGateStorageError('synthetic STOP write failure')

        monkeypatch.setattr(shared.gate, '_trip_locked', fail_commit)
        with pytest.raises(ManagedNetworkGateStorageError):
            reader.get_display_image_bytes(image(0))
        with pytest.raises((ManagedNetworkGateStorageError, ManagedNetworkStopped)):
            reader.get_display_image_bytes(image(1))
        with pytest.raises((ManagedNetworkGateStorageError, ManagedNetworkStopped)):
            reader._get('home', 'https://www.pixiv.net/', deadline=10**12)
    assert sent == [image(0)]
    assert shared.gate.inflight_path.read_bytes().endswith(b'v3\n1')
    reopened = ManagedUserNetworkStopScope(shared.root)
    plan = reopened.preview_uncertain_get_recovery()
    assert plan.stop_status == 401
    reopened.recover_uncertain_get(plan, confirmed=True)
    assert reopened.gate.snapshot().status_code == local.gate.snapshot().status_code == 401


def test_cdn_stop_cancels_real_peer_socket(tmp_path, monkeypatch):
    import socket
    from pixivvault_nicegui.owned_https import OwnedHTTPSConnection

    local, shared, credential = linked_owners(tmp_path)
    reached_wire = Event()

    def read_request(sock):
        request = b''
        while not request.endswith(b'\r\n\r\n'):
            chunk = sock.recv(8192)
            assert chunk
            request += chunk
        return request

    stop_socket, stop_server = socket.socketpair()
    peer_socket, peer_server = socket.socketpair()
    with stop_socket, stop_server, peer_socket, peer_server:
        stop_pair, peer_pair = (stop_socket, stop_server), (peer_socket, peer_server)
        for sock in (*stop_pair, *peer_pair):
            sock.settimeout(5)
        sockets = iter((peer_socket, stop_socket))

        def connect(connection):
            sock = next(sockets)
            owner = connection.owner
            registration = owner.fence.register(sock, owner.epoch)
            registration.__enter__()
            owner.registrations.append(registration)
            owner.sockets.append(sock)
            owner.fence.activate(sock, owner.epoch)
            connection.sock = sock

        monkeypatch.setattr(OwnedHTTPSConnection, 'connect', connect)
        with create_shared_profile_reader(local, credential, shared.gate,
                                          shared_owner_check=shared._check_owner) as reader:
            with ThreadPoolExecutor(max_workers=3) as worker:
                def server():
                    assert b'/generated/1.png ' in read_request(peer_server)
                    reached_wire.set()
                    assert b'/generated/0.png ' in read_request(stop_server)
                    stop_server.sendall(b'HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n')
                    assert peer_server.recv(1) == b''
                    # Simulate the peer reacting to EOF so WinSock wakes a
                    # local timed read, which can outlive the shutdown call.
                    peer_server.shutdown(socket.SHUT_RDWR)

                serving = worker.submit(server)
                peer = worker.submit(reader.get_display_image_bytes, image(1))
                assert reached_wire.wait(5)
                stopped = worker.submit(reader.get_display_image_bytes, image(0))
                serving.result(timeout=6)
                with pytest.raises(ManagedNetworkStopped) as error:
                    stopped.result(timeout=6)
                assert error.value.status_code == 403
                with pytest.raises((TransportFailed, ManagedNetworkStopped)):
                    peer.result(timeout=6)
    assert shared.gate.snapshot().status_code == 403


def test_legacy_uncertain_record_is_untouched_by_display_batch(tmp_path):
    from pixivvault_nicegui.managed_network_stop_shared_scope import (
        SharedGetOutcomeUncertain, _PENDING_GET_BYTES,
    )

    local, shared, credential = linked_owners(tmp_path)
    sent = []
    shared.gate.inflight_path.write_bytes(_PENDING_GET_BYTES)
    with create_shared_profile_reader(local, credential, shared.gate,
                                      shared_owner_check=shared._check_owner,
                                      transport=lambda *args: sent.append(args)) as reader:
        with pytest.raises(SharedGetOutcomeUncertain):
            reader.get_display_image_bytes(image(0))
        with pytest.raises(SharedGetOutcomeUncertain):
            reader._get('home', 'https://www.pixiv.net/', deadline=10**12)
    assert not sent and shared.gate.inflight_path.read_bytes() == _PENDING_GET_BYTES


def test_display_429_stops_once_with_bounded_job_policy_installed(tmp_path):
    from test_fix_notice_sweep_20261122 import retry_policy

    local, shared, credential = linked_owners(tmp_path)
    sent = []

    def reject(request, *_):
        sent.append(request.full_url)
        raise HTTPStatusRejected(429)

    with create_shared_profile_reader(local, credential, shared.gate,
                                      shared_owner_check=shared._check_owner, transport=reject) as reader:
        reader.set_retry_policy(retry_policy([0.0]))
        with pytest.raises(ManagedNetworkStopped) as error:
            reader.get_display_image_bytes(image(0))
        assert error.value.status_code == 429
        with pytest.raises(ManagedNetworkStopped):
            reader.get_image_bytes(image(1))
    assert sent == [image(0)]
    assert shared.gate.snapshot().status_code == local.gate.snapshot().status_code == 429


def test_unknown_display_outcome_fences_both_paths(tmp_path):
    from pixivvault_nicegui.managed_network_stop_shared_scope import SharedGetOutcomeUncertain

    local, shared, credential = linked_owners(tmp_path)
    sent = []

    def transport(request, *_):
        sent.append(request.full_url)
        error = TransportFailed()
        error.stop_status_unverified = True
        raise error

    with create_shared_profile_reader(local, credential, shared.gate,
                                      shared_owner_check=shared._check_owner, transport=transport) as reader:
        with pytest.raises(TransportFailed):
            reader.get_display_image_bytes(image(0))
        with pytest.raises(SharedGetOutcomeUncertain):
            reader.get_display_image_bytes(image(1))
        with pytest.raises(SharedGetOutcomeUncertain):
            reader._get('home', 'https://www.pixiv.net/', deadline=10**12)
    assert sent == [image(0)]
    assert shared.preview_uncertain_get_recovery() is not None


def test_unverified_display_socket_cleanup_blocks_live_recovery(tmp_path):
    from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateBusy
    from pixivvault_nicegui.managed_network_stop_shared_scope import (
        SharedGetOutcomeUncertain, _LIVE_GET_LEASES,
    )

    local, shared, credential = linked_owners(tmp_path)
    sent = []

    def transport(request, *_):
        sent.append(request.full_url)
        error = TransportFailed()
        error.cleanup_failed = True
        raise error

    with create_shared_profile_reader(local, credential, shared.gate,
                                      shared_owner_check=shared._check_owner, transport=transport) as reader:
        try:
            with pytest.raises(TransportFailed):
                reader.get_display_image_bytes(image(0))
            with pytest.raises(ManagedNetworkGateBusy):
                shared.preview_uncertain_get_recovery()
            with pytest.raises(SharedGetOutcomeUncertain):
                reader.get_display_image_bytes(image(1))
            with pytest.raises(SharedGetOutcomeUncertain):
                reader._get('home', 'https://www.pixiv.net/', deadline=10**12)
            assert sent == [image(0)]
        finally:
            for path, identity in tuple(_LIVE_GET_LEASES):
                if path == shared.gate.inflight_path:
                    shared.gate._release_lease(identity)
