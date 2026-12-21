"""Normal Native list proof-count regressions; a counted leaf, no live network."""
from __future__ import annotations

import asyncio
import socket
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
import pytest_asyncio

from pixivvault_nicegui.bootstrap import _wire_followup
from pixivvault_nicegui.cookie_expiry_refresh import CookieExpiryCoordinator
from pixivvault_nicegui.managed_network_stop_shared_transport import create_shared_profile_reader
from pixivvault_nicegui.managed_network_stop_storage_binding import (
    bind_new_native_storage, prepare_native_storage_binding,
)
from pixivvault_nicegui.native_profile import provision_storage
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped
from pixivvault_nicegui.pixiv_read_client import AuthenticationMissing, CookieSourceRejected, HTTPStatusRejected
from pixivvault_nicegui.request_policy import request_scope
from pixivvault_nicegui.services import ApplicationServices
from test_h2_401_recovery import HOME, IDENTITY, recovery


class ForbiddenWire(BaseException):
    pass


@pytest_asyncio.fixture(autouse=True)
async def no_physical_network(monkeypatch):
    sent = []

    def forbid(*args, **kwargs):
        sent.append(1)
        raise ForbiddenWire('unexpected physical I/O')

    for name in ('connect', 'connect_ex', 'sendto'):
        monkeypatch.setattr(socket.socket, name, forbid)
    for name in ('getaddrinfo', 'gethostbyname', 'create_connection'):
        monkeypatch.setattr(socket, name, forbid)
    yield
    assert not sent


@contextmanager
def owned(tmp_path, recovery):
    binding, local, shared, saved, _, _, _, native_wire = recovery
    prefs, storage = tmp_path / 'prefs', tmp_path / 'save'
    prefs.mkdir()
    storage.mkdir()
    state = binding.store.update(save_parent=storage, expected_revision=binding.store.snapshot().revision)
    local.shared_owner = shared
    prepare_native_storage_binding(local, storage)
    paths = provision_storage(state, binding.store.root)
    bind_new_native_storage(local, storage)
    requests = []
    with_operation = {'hook': None}

    def wire(request, *_):
        url = request.full_url
        assert request.get_method() == 'GET'
        if url == HOME:
            requests.append('home')
        elif url == IDENTITY:
            requests.append('identity')
        elif '/bookmarks?' in url:
            requests.append('bookmark')
        elif '/following?' in url:
            requests.append('following')
        else:
            raise ForbiddenWire('unknown fake route')
        if with_operation['hook'] is not None:
            with_operation['hook'](requests[-1])
        if url in (HOME, IDENTITY):
            return native_wire(request)
        if requests[-1] == 'bookmark':
            return b'{"error":false,"body":{"works":[],"total":0}}'
        return b'{"error":false,"body":{"users":[]}}'

    reader = create_shared_profile_reader(local, saved, shared.gate, transport=wire,
                                          shared_owner_check=shared._check_owner)
    services = ApplicationServices(0, profile_root=local.root, preferences_root=prefs, live_client=reader,
                                   pixiv_download_root=paths['pixiv_download_root'],
                                   managed_network_stop_scope=local, shared_network_stop_scope=shared)
    services.native_profile = binding
    binding.launch_snapshot = binding.store.snapshot()
    binding._auth_profile_revision = binding.launch_snapshot.revision
    binding._cookie_expiry_coordinator = CookieExpiryCoordinator(binding.store, lambda: None)
    binding._cookie_expiry_coordinator.register(reader)
    _wire_followup(binding, services)
    # These probes count fake-wire requests, not timing. Keep the native
    # STOP/ownership transports; omit only production spacing in this fixture.
    reader.set_request_admission(lambda _deadline: None)
    assert binding._ordinary_startup_owner(binding.launch_snapshot.cookie_file)[1] is reader
    assert reader._launch_identity_lock is not None
    try:
        yield services, reader, requests, with_operation, local.gate, shared.gate
    finally:
        services.close()


async def test_manual_bookmark_refresh_keeps_one_fresh_pair_per_click(tmp_path, recovery):
    with owned(tmp_path, recovery) as (services, reader, sends, _, _, _):
        for _ in range(2):
            previous = services.bookmark_snapshot_token()
            assert (await services.refresh_bookmark_cache())[0] == ()
            assert sends == ['home', 'identity'] + ['bookmark'] * 4
            assert services.bookmark_snapshot_token() is not previous
            sends.clear()
        # Direct reader and checkpoint-owning path are not covered by a
        # prior manual operation's now-retired proof context.
        assert await asyncio.to_thread(lambda: tuple(reader.get_bookmarked_works('55'))) == ()
        assert sends == ['home', 'identity', 'bookmark']
        sends.clear()
        assert (await services.refresh_bookmark_cache(_checkpoint=lambda: None))[0] == ()
        assert sends == ['home', 'identity'] + ['home', 'identity', 'bookmark'] * 4


async def test_explicit_followed_authors_keeps_one_fresh_pair(tmp_path, recovery):
    with owned(tmp_path, recovery) as (services, _, sends, _, _, _):
        for _ in range(2):
            assert await services.followed_download_authors(owner='0'*32) == ()
            assert sends == ['home', 'identity', 'following', 'following']
            sends.clear()


async def test_discovery_reuses_proven_generation_for_unsynced_following(tmp_path, recovery, monkeypatch):
    with owned(tmp_path, recovery) as (services, reader, sends, _, _, _):
        assert await asyncio.to_thread(reader.verify_identity) == '55'
        sends.clear()
        monkeypatch.setattr(services, 'sync_visual_preference', lambda: None)
        services.discovery = object()
        try:
            await services.refresh_discovery_context()
            assert sends == ['following', 'following']
            assert services._following_snapshot == (reader, '55', ())
        finally:
            services.discovery = None


async def test_nonprimary_transport_keeps_strict_per_route_checks(tmp_path, recovery):
    with owned(tmp_path, recovery) as (services, reader, sends, _, _, _):
        reader._launch_identity_lock = None
        assert (await services.refresh_bookmark_cache())[0] == ()
        assert sends == ['home', 'identity'] + ['home', 'identity', 'bookmark'] * 4


@pytest.mark.parametrize('change', ['binding', 'epoch', 'generation'])
async def test_changed_scope_cannot_request_next_route_or_publish(tmp_path, recovery, change):
    with owned(tmp_path, recovery) as (services, reader, sends, operation, _, _):
        assert (await services.refresh_bookmark_cache())[0] == ()
        old = services.bookmark_snapshot_token()
        sends.clear()
        binding = services.native_profile
        coordinator = binding._cookie_expiry_coordinator

        def change_after_first_route(kind):
            if kind != 'bookmark':
                return
            if change == 'binding':
                binding._shared_event_services = SimpleNamespace(live_client=reader)
            elif change == 'epoch':
                reader._auth_epoch += 1
            else:
                coordinator._proof = object()  # invalidate local generation only

        operation['hook'] = change_after_first_route
        with pytest.raises((AuthenticationMissing, CookieSourceRejected)):
            await services.refresh_bookmark_cache()
        assert sends == ['home', 'identity', 'bookmark']
        assert services.bookmark_snapshot_token() is old
        assert services.bookmark_remote_snapshot() == ()


@pytest.mark.parametrize('status', [401, 403, 429])
async def test_listing_stops_preserve_old_state_and_no_followup(tmp_path, recovery, status):
    with owned(tmp_path, recovery) as (services, reader, sends, operation, local, shared):
        assert (await services.refresh_bookmark_cache())[0] == ()
        old = services.bookmark_snapshot_token()
        sends.clear()

        def deny_list(kind):
            if kind == 'bookmark':
                raise HTTPStatusRejected(status)

        operation['hook'] = deny_list
        with pytest.raises((ManagedNetworkStopped, HTTPStatusRejected)), request_scope(allow_retry=False):
            await services.refresh_bookmark_cache()
        assert sends == ['home', 'identity', 'bookmark']
        assert services.bookmark_snapshot_token() is old
        if status in (401, 403):
            assert local.snapshot().status_code == shared.snapshot().status_code == status
            assert reader._verified_identity is None
        else:
            assert services.process_rate_stopped
