"""Rev12 list entry points: real Native shared/profile gates, fake network leaf."""

import asyncio
from contextlib import contextmanager

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui import managed_network_stop_shared_transport as routes
from pixivvault_nicegui.extension_cookie_store import ExtensionCookieStore
from pixivvault_nicegui.following_sync import FollowingSyncError, FollowingSyncStore
from pixivvault_nicegui.pixiv_read_client import AuthenticationMissing, CookieSourceRejected, _ReadResponse
from pixivvault_nicegui.ui.following_sync_view import FollowingSyncView
from test_h2_401_recovery import IDENTITY, recovery
from test_rev5_list_identity_proof import owned, no_physical_network


@contextmanager
def native_owned(tmp_path, dependencies):
    with owned(tmp_path, dependencies) as fixture:
        fixture[0].following_sync = FollowingSyncStore(tmp_path / 'following')
        yield fixture


def disposable_wire(monkeypatch, reader):
    # Count baseline's extra genuine sealed reader against the same leaf.
    original = routes.create_shared_profile_reader
    fake_leaf = reader._transport.transport
    calls = []

    def wrapped(*args, **kwargs):
        calls.append(1)
        kwargs['transport'] = fake_leaf
        return original(*args, **kwargs)

    monkeypatch.setattr(routes, 'create_shared_profile_reader', wrapped)
    return calls


async def test_startup_header_and_due_follow_sync_use_one_pair(tmp_path, recovery, monkeypatch):
    with native_owned(tmp_path, recovery) as (services, reader, sends, _, _, _):
        constructors = disposable_wire(monkeypatch, reader)
        binding = services.native_profile
        await binding.start_startup_auth_check()
        assert sends == ['home', 'identity', 'following', 'following']
        assert services.following_sync.snapshot('55').last_synced_at
        assert not constructors and not reader._closed
        assert reader not in binding._requests.values()


async def test_startup_keeps_exact_epoch_across_wait(tmp_path, recovery, monkeypatch):
    with native_owned(tmp_path, recovery) as (services, reader, sends, _, _, _):
        constructors = disposable_wire(monkeypatch, reader)

        class Recovery:
            ready = True

            async def drain(self):
                reader._invalidate_identity(reader._auth_epoch)

        services.media_startup = Recovery()
        try:
            await services.native_profile.start_startup_auth_check()
            assert sends == ['home', 'identity']
            assert not constructors and not reader._closed
            assert not services.following_sync.snapshot('55').last_synced_at
        finally:
            services.media_startup = None


@pytest.mark.parametrize('warm', [False, True])
async def test_manual_follow_sync_through_same_view_once(tmp_path, recovery, warm, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    with native_owned(tmp_path, recovery) as (services, reader, sends, _, _, _):
        if warm:
            await asyncio.to_thread(reader.require_identity)
            sends.clear()
        client = Client(ui.page('/_rev12_following'))
        with client:
            view = FollowingSyncView(services)
            try:
                view.build()
                assert await view.sync_now()
                assert sends == ['home', 'identity', 'following', 'following']
                assert services.following_sync.snapshot('55').last_synced_at
            finally:
                view.close()


async def test_following_commit_cannot_cross_replaced_epoch(tmp_path, recovery):
    with native_owned(tmp_path, recovery) as (services, reader, sends, _, _, _):
        await asyncio.to_thread(reader.require_identity)
        sends.clear()
        client = Client(ui.page('/_rev12_following_finish'))
        with client:
            view = FollowingSyncView(services)
            try:
                def progress(stage):
                    if stage == 'commit':
                        epoch = reader._auth_epoch
                        reader._invalidate_identity(epoch)
                        # Reacquiring the same numerical account does not
                        # authorize old operations from its previous epoch.
                        reader._verified_identity = '55'

                with pytest.raises((AuthenticationMissing, FollowingSyncError)):
                    await asyncio.to_thread(view._run_sync, services.following_sync,
                                            reader, '55', None, lambda: False, progress)
                assert sends == ['home', 'identity', 'following', 'following']
                assert not services.following_sync.snapshot('55').last_synced_at
            finally:
                view.close()


async def test_download_bookmark_progress_does_not_repeat_identity(tmp_path, recovery):
    with native_owned(tmp_path, recovery) as (services, _, sends, _, _, _):
        snapshots = []
        checkpoints = []

        def checkpoint():
            checkpoints.append(1)

        assert (await services.refresh_bookmark_cache_with_progress(
            checkpoint=checkpoint, progress=snapshots.append))[0] == ()
        assert sends == ['home', 'identity'] + ['bookmark'] * 4
        assert len(checkpoints) > 4 and 'identity' in snapshots and 'network' in snapshots


async def test_download_cancel_between_routes_cannot_publish(tmp_path, recovery):
    with native_owned(tmp_path, recovery) as (services, _, sends, operation, _, _):
        await services.refresh_bookmark_cache()
        previous = services.bookmark_snapshot_token()
        sends.clear()
        stopped = False

        def on_send(kind):
            nonlocal stopped
            stopped = kind == 'bookmark'

        def checkpoint():
            if stopped:
                raise AuthenticationMissing()

        operation['hook'] = on_send
        with pytest.raises(AuthenticationMissing):
            await services.refresh_bookmark_cache_with_progress(checkpoint=checkpoint, progress=lambda _: None)
        assert sends == ['home', 'identity', 'bookmark']
        assert services.bookmark_snapshot_token() is previous


@pytest.mark.parametrize('when', ['before_click', 'during_pair', 'during_routes'])
async def test_same_value_server_renewal_retains_one_pair(tmp_path, recovery, when):
    with native_owned(tmp_path, recovery) as (services, reader, sends, _, _, _):
        binding = services.native_profile
        coordinator = binding._cookie_expiry_coordinator
        store = ExtensionCookieStore(tmp_path / 'generations', profile=binding.store)
        coordinator._store_factory = lambda: store
        earlier = binding.store.snapshot()
        auth = b'{"error":false,"body":{"userId":"55"}}'
        body = b'{"error":false,"body":{"works":[],"total":0}}'
        header = ('PHPSESSID=55_first; Domain=.pixiv.net; Path=/; Secure; Max-Age=172800',)
        try:
            if when == 'before_click':
                recovery[6][IDENTITY] = lambda: _ReadResponse(auth, header)
                assert await asyncio.to_thread(reader.verify_identity) == '55'
                recovery[6].pop(IDENTITY)
                assert binding.store.snapshot() != earlier
                sends.clear()
            elif when == 'during_pair':
                recovery[6][IDENTITY] = lambda: _ReadResponse(auth, header)
            else:
                raw = reader._transport.transport
                first_route = True

                def leaf(request, *args):
                    nonlocal first_route
                    result = raw(request, *args)
                    if first_route and '/bookmarks?' in request.full_url:
                        first_route = False
                        return _ReadResponse(body, header)
                    return result

                reader._transport.transport = leaf

            assert (await services.refresh_bookmark_cache())[0] == ()
            assert binding.store.snapshot() != earlier
            assert coordinator.recognizes_renewal(binding.store.snapshot(), earlier.cookie_file)
            assert sends == ['home', 'identity'] + ['bookmark'] * 4
        finally:
            store.close()


async def test_value_rotation_during_routes_requires_fresh_operation(tmp_path, recovery):
    with native_owned(tmp_path, recovery) as (services, reader, sends, _, _, _):
        binding = services.native_profile
        store = ExtensionCookieStore(tmp_path / 'generations', profile=binding.store)
        binding._cookie_expiry_coordinator._store_factory = lambda: store
        previous = services.bookmark_snapshot_token()
        raw = reader._transport.transport
        first_route = True

        def leaf(request, *args):
            nonlocal first_route
            result = raw(request, *args)
            if first_route and '/bookmarks?' in request.full_url:
                first_route = False
                return _ReadResponse(result, (
                    'PHPSESSID=55_rotated; Domain=.pixiv.net; Path=/; Secure; Max-Age=172800',))
            return result

        reader._transport.transport = leaf
        try:
            with pytest.raises((AuthenticationMissing, CookieSourceRejected)):
                await services.refresh_bookmark_cache()
            assert sends == ['home', 'identity', 'bookmark']
            assert services.bookmark_snapshot_token() is previous
            sends.clear()
            assert (await services.refresh_bookmark_cache())[0] == ()
            assert sends == ['home', 'identity'] + ['bookmark'] * 4
        finally:
            store.close()
