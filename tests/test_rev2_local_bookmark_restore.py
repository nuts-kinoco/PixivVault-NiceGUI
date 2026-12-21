"""Offline restart/cache probes. Uses bookmark metadata records, not media bytes."""
import asyncio
import json
import socket
import sqlite3
from threading import Event

import pytest
import pytest_asyncio

from pixivvault_nicegui.services import ApplicationServices
from test_managed_download_services import FakeSource

STAMP = '2020-01-01T00:00:00'


@pytest_asyncio.fixture(autouse=True)
async def offline(monkeypatch):
    forbidden = []

    def deny(*args, **kwargs):
        forbidden.append(True)
        raise AssertionError('unexpected physical socket/DNS')

    monkeypatch.setattr(socket, 'getaddrinfo', deny)
    monkeypatch.setattr(socket.socket, 'connect', deny)
    yield
    assert not forbidden


@pytest_asyncio.fixture
async def disk_cache(tmp_path):
    root = tmp_path / 'preferences'
    service = ApplicationServices(live_client=FakeSource(), preferences_root=root)
    try:
        await service.refresh_bookmark_cache()
        store = service._bookmark_cache_store
        assert store.write('12', STAMP, service._remote_records, expected_revision=store.revision())
    finally:
        service.close()
    return root


@pytest.mark.parametrize('bad_identity', [None, '0', '12?', '012'])
async def test_early_unverified_does_not_read_or_consume_later_restore(disk_cache, monkeypatch, bad_identity):
    reader = FakeSource()
    reader._verified_identity = bad_identity
    service = ApplicationServices(live_client=reader, preferences_root=disk_cache)
    store = service._bookmark_cache_store
    original_read = store.read
    original_has_snapshot = store.has_snapshot
    local = []

    def observed_read(account):
        local.append('read')
        return original_read(account)

    def observed_has_snapshot():
        local.append('has_snapshot')
        return original_has_snapshot()

    monkeypatch.setattr(store, 'read', observed_read)
    monkeypatch.setattr(store, 'has_snapshot', observed_has_snapshot)
    try:
        assert not await service.restore_bookmark_cache(verified_only=True)
        assert not service._bookmark_restore_attempted
        assert reader.calls == local == []
        assert service.bookmark_remote_snapshot() is None

        # The same instance can use its unchanged ready-path restore later.
        assert await service.restore_bookmark_cache()
        assert reader.calls == ['identity']
        assert local == ['has_snapshot', 'read']
        assert service.bookmark_cache_fetched_at == STAMP
    finally:
        service.close()


async def test_verified_startup_restores_once_and_keeps_db_bytes(disk_cache, monkeypatch):
    db_path = disk_cache / 'bookmark-cache.sqlite3'
    before = db_path.read_bytes()
    reader = FakeSource()
    reader._verified_identity = '12'
    service = ApplicationServices(live_client=reader, preferences_root=disk_cache)
    store = service._bookmark_cache_store
    local = []
    original = store.read

    def observed(account):
        local.append('read')
        return original(account)

    monkeypatch.setattr(store, 'read', observed)
    try:
        assert await asyncio.gather(*(service.restore_bookmark_cache(verified_only=True) for _ in range(2))) == [True, True]
        token = service.bookmark_snapshot_token()
        assert token and service.bookmark_persistence_confirmed(token)
        assert service._bookmark_restored_scope.verify_current(service) == '12'
        assert service._bookmark_restored_token is token
        assert len(service.bookmark_remote_snapshot()) == 2
        assert service.bookmark_cache_fetched_at == STAMP
        assert reader.calls == []
        assert local == ['read']
    finally:
        service.close()
    assert db_path.read_bytes() == before


@pytest.mark.parametrize('situation', ['other_account', 'missing_owner_binding', 'closed_reader', 'setting_off'])
async def test_verified_startup_rejects_ineligible_cache_without_outbound(disk_cache, situation):
    db_path = disk_cache / 'bookmark-cache.sqlite3'
    if situation == 'missing_owner_binding':
        with sqlite3.connect(db_path) as db:
            payload, = db.execute('SELECT payload FROM snapshot').fetchone()
            db.execute('UPDATE snapshot SET payload=?', (json.dumps(json.loads(payload)['records']),))
    before = db_path.read_bytes()
    reader = FakeSource()
    reader._verified_identity = '13' if situation == 'other_account' else '12'
    if situation == 'closed_reader':
        reader._closed = True
    service = ApplicationServices(live_client=reader, preferences_root=disk_cache)
    try:
        if situation == 'setting_off':
            service.preferences.set_setting('bookmark_auto_refresh', '0')
        assert not await service.restore_bookmark_cache(verified_only=True)
        assert service.bookmark_remote_snapshot() is None
        assert service.bookmark_snapshot_token() is None
        assert reader.calls == []
    finally:
        service.close()
    assert db_path.read_bytes() == before


@pytest.mark.parametrize('reason', ['same_id_new_epoch', 'different_id', 'reader_closed'])
async def test_auth_change_during_disk_read_cannot_publish(disk_cache, monkeypatch, reason):
    reader = FakeSource()
    reader._verified_identity = '12'
    reader._auth_epoch = 4
    service = ApplicationServices(live_client=reader, preferences_root=disk_cache)
    store = service._bookmark_cache_store
    original_read = store.read
    entered, release = Event(), Event()

    def hold_read(account):
        entered.set()
        assert release.wait(4)
        return original_read(account)

    monkeypatch.setattr(store, 'read', hold_read)
    task = asyncio.create_task(service.restore_bookmark_cache(verified_only=True))
    try:
        assert await asyncio.to_thread(entered.wait, 4)
        if reason == 'same_id_new_epoch':
            reader._auth_epoch += 1
        elif reason == 'different_id':
            reader._verified_identity = '13'
        else:
            reader._closed = True
        release.set()
        assert not await task
        assert service.bookmark_remote_snapshot() is None
        assert service.bookmark_snapshot_token() is None
        assert not service._bookmark_restore_attempted
        assert reader.calls == []
        reader._verified_identity = '12'
        reader._closed = False
        assert await service.restore_bookmark_cache(verified_only=True)
        assert service._bookmark_restored_scope.epoch == reader._auth_epoch
        assert reader.calls == []
    finally:
        release.set()
        await task
        service.close()


async def test_startup_must_read_new_token_after_auth_epoch(disk_cache, monkeypatch):
    reader = FakeSource()
    reader._verified_identity = '12'
    reader._auth_epoch = 4
    service = ApplicationServices(live_client=reader, preferences_root=disk_cache)
    try:
        assert await service.restore_bookmark_cache(verified_only=True)
        token = service.bookmark_snapshot_token()
        store = service._bookmark_cache_store
        reads = []
        original_read = store.read

        def observed(account):
            reads.append('read')
            return original_read(account)

        monkeypatch.setattr(store, 'read', observed)
        reader._auth_epoch += 1
        assert await service.restore_bookmark_cache(verified_only=True)
        assert service._bookmark_restored_token is not token
        assert service._bookmark_restored_scope.epoch == 5
        assert reads == ['read'] and reader.calls == []
    finally:
        service.close()


async def test_wrong_principal_startup_miss_is_deduped_without_blocking_new_owner(disk_cache, monkeypatch):
    reader = FakeSource()
    reader._verified_identity = '13'
    service = ApplicationServices(live_client=reader, preferences_root=disk_cache)
    store = service._bookmark_cache_store
    reads = []
    original = store.read

    def observed(account):
        reads.append('read')
        return original(account)

    monkeypatch.setattr(store, 'read', observed)
    try:
        assert not await service.restore_bookmark_cache(verified_only=True)
        assert not await service.restore_bookmark_cache(verified_only=True)
        assert reads == ['read']
        assert not service._bookmark_restore_attempted
        reader._verified_identity = '12'
        reader._auth_epoch = 1
        assert await service.restore_bookmark_cache(verified_only=True)
        assert reads == ['read', 'read']
        assert service._bookmark_restored_scope.verify_current(service) == '12'
        assert reader.calls == []
    finally:
        service.close()


async def test_early_restore_preserves_newer_explicit_publication(disk_cache, monkeypatch):
    reader = FakeSource()
    service = ApplicationServices(live_client=reader, preferences_root=disk_cache)
    try:
        await service.refresh_bookmark_cache()
        token = service.bookmark_snapshot_token()
        old_calls = reader.calls.copy()

        def deny_read(account):
            pytest.fail('durable restore would overwrite the manual snapshot')

        monkeypatch.setattr(service._bookmark_cache_store, 'read', deny_read)
        assert not await service.restore_bookmark_cache(verified_only=True)
        assert service.bookmark_snapshot_token() is token
        assert reader.calls == old_calls
    finally:
        service.close()


async def test_unstable_cache_revision_cannot_publish_early(disk_cache, monkeypatch):
    reader = FakeSource()
    reader._verified_identity = '12'
    service = ApplicationServices(live_client=reader, preferences_root=disk_cache)
    store = service._bookmark_cache_store
    original_revision = store.revision
    try:
        shifts = iter((0, 1))
        monkeypatch.setattr(store, 'revision', lambda: original_revision() + next(shifts))
        assert not await service.restore_bookmark_cache(verified_only=True)
        assert not service._bookmark_restore_attempted
        assert service.bookmark_remote_snapshot() is None
        assert reader.calls == []

        monkeypatch.setattr(store, 'revision', original_revision)
        assert await service.restore_bookmark_cache(verified_only=True)
        assert service.bookmark_persistence_confirmed(service.bookmark_snapshot_token())
        assert reader.calls == []
    finally:
        service.close()



async def test_startup_cache_decode_error_does_not_retire_regular_store(disk_cache, monkeypatch):
    reader = FakeSource()
    reader._verified_identity = '12'
    service = ApplicationServices(live_client=reader, preferences_root=disk_cache)
    store = service._bookmark_cache_store
    original = store.read

    def bad_read(account):
        raise ValueError('injected decode failure')

    try:
        monkeypatch.setattr(store, 'read', bad_read)
        assert not await service.restore_bookmark_cache(verified_only=True)
        assert service._bookmark_cache_store is store
        assert not service._bookmark_restore_attempted
        assert not service.bookmark_cache_persist_failed
        assert service.bookmark_snapshot_token() is None
        assert reader.calls == []

        monkeypatch.setattr(store, 'read', original)
        assert await service.restore_bookmark_cache()
        assert service.bookmark_snapshot_token() is not None
        assert reader.calls == []
    finally:
        service.close()
