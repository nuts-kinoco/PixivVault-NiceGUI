"""Only the explicit settings check can recover a persisted denial."""
import asyncio
import sqlite3
from contextlib import closing
from threading import Event
from types import SimpleNamespace

import pytest

from pixivvault_nicegui import managed_network_stop_reader
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped, _account_tag, _stop_account
from pixivvault_nicegui.managed_network_stop_reader import create_exact_managed_read_client
from pixivvault_nicegui.managed_network_stop_shared_scope import _PENDING_GET_BYTES
from pixivvault_nicegui.managed_network_stop_shared_transport import create_shared_profile_reader
from pixivvault_nicegui.native_profile import NativeProfileStore
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected, ReadDeadlineExceeded
from pixivvault_nicegui.native_startup import NativeProfileBinding
from test_h2_401_recovery import HOME, IDENTITY, generated_cookie, recovery  # noqa: F401


def other_account(chosen, responses):
    generated_cookie(chosen, account='56')
    responses[HOME] = lambda: (
        b'<meta id="meta-global-data" content="{&quot;userData&quot;:{&quot;id&quot;:&quot;56&quot;}}">')
    responses[IDENTITY] = lambda: b'{"error":false,"body":{"userId":"56"}}'


@pytest.mark.parametrize('status', [403, 429])
async def test_restart_required_does_not_reapply_or_repeat_startup(recovery, status):
    from nicegui import Client, ui

    binding, local, shared, _, chosen, sends, _, _ = recovery
    local.gate.trip(status)
    shared.gate.trip(401)  # The stricter stop wins even for mixed records.
    applied = []

    async def apply(snapshot):
        applied.append(snapshot)
        return 'unchanged'

    binding.apply_profile_settings = apply
    discovery = asyncio.get_running_loop().create_future()
    binding._shared_event_services = SimpleNamespace(_startup_discovery_task=discovery, closing=False)
    queued = binding.start_startup_auth_check()
    await asyncio.sleep(0)
    client = Client(ui.page('/_denial_restart'))
    try:
        with client:
            view = binding.create_view()
            view.build()
            view.draft_cookie = chosen
            assert await view.check_auth()
            assert applied == []
            assert '次回起動' in view.status.text and view.status.text.count('。') == 1
            assert view.snapshot.cookie_file == chosen
            view.close()
        discovery.set_result(None)
        await queued
        binding.request_cookie_check()
        await asyncio.gather(*binding._background_tasks)
        assert sends == [HOME, IDENTITY]
        assert not local.gate.snapshot().blocked and not shared.gate.snapshot().blocked
        # A new launch may authenticate again.
        fresh = NativeProfileBinding(binding.store)
        try:
            fresh.auth_stop_required = fresh.auth_shared_stop_required = True
            fresh.managed_network_stop_scope, fresh.shared_network_stop_scope = local, shared
            await fresh.start_startup_auth_check()
            assert sends == [HOME, IDENTITY] * 2
        finally:
            fresh.close()
    finally:
        client.delete()


@pytest.mark.parametrize('status', [403, 429])
async def test_automatic_first_load_waits_but_manual_ranking_is_available(recovery, status):
    from nicegui import Client, ui
    from pixivvault_nicegui.cookie_expiry_refresh import CookieExpiryCoordinator
    from pixivvault_nicegui.ui.ranking_view import RankingView
    from test_cookie_auth_status_20261117 import ranking_setup, rankings, settle

    binding, local, shared, saved, chosen, sends, _, transport = recovery
    services, ranking = ranking_setup()
    services.native_profile = binding
    client = Client(ui.page('/_denial_ranking'))
    try:
        with client, create_shared_profile_reader(local, saved, shared.gate, transport=transport,
                                                  shared_owner_check=shared._check_owner) as reader:
            coordinator = CookieExpiryCoordinator(binding.store, None)
            coordinator.register(reader)
            binding._cookie_expiry_coordinator = coordinator
            local.gate.trip(status)
            assert (await binding.check_selected_authentication(chosen)).code == 'recovered'
            view = RankingView(services)
            view.set_active(True)
            await settle(view)
            assert rankings(ranking) == 0 and sends == [HOME, IDENTITY]
            await view.load()
            assert rankings(ranking) == 1 and view.page is not None
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.parametrize('status', [403, 429])
async def test_no_timer_or_automatic_follow_sync_even_after_manual_recheck(recovery, status):
    from pixivvault_nicegui.cookie_expiry_refresh import CookieExpiryCoordinator
    from pixivvault_nicegui.services import ApplicationServices
    from threading import RLock

    binding, local, shared, saved, chosen, sends, _, transport = recovery
    starts = []
    following = SimpleNamespace(last_synced_account=lambda: '55', _lock=RLock(),
                                snapshot=lambda account: starts.append('sync') or SimpleNamespace(last_synced_at=None))
    services = SimpleNamespace(native_profile=binding, following_sync=following, closing=False,
        _scheduler_waiting_for_auth=True, _managed_scheduler_lock=RLock(),
        managed_schedule_runner=SimpleNamespace(start=lambda: starts.append('timer')),
        scheduler_cookie_restart_required=binding.cookie_replaced_since_launch)
    binding._shared_event_services = services
    binding.followup.store_provider = lambda: following
    binding.followup.on_following_ready = lambda *args: ApplicationServices.start_managed_scheduler_after_auth(
        services, *args)
    with create_shared_profile_reader(local, saved, shared.gate, transport=transport,
                                      shared_owner_check=shared._check_owner) as reader:
        coordinator = CookieExpiryCoordinator(binding.store, None)
        coordinator.register(reader)
        binding._cookie_expiry_coordinator = coordinator
        shared.gate.trip(status)
        assert (await binding.check_selected_authentication(chosen)).ok
        await asyncio.gather(*binding._background_tasks)
        assert starts == [] and sends == [HOME, IDENTITY]
        assert (await binding.check_selected_authentication(chosen)).ok
        await asyncio.gather(*binding._background_tasks)
        assert not ApplicationServices.start_managed_scheduler_after_auth(services, '55', following)
        assert starts == [] and sends == [HOME, IDENTITY] * 2
        assert reader.require_identity() == '55'


@pytest.mark.parametrize('status', [403, 429])
async def test_existing_runner_blocks_due_and_backlog_but_manual_check_works(recovery, tmp_path, status):
    from pixivvault_nicegui.cookie_expiry_refresh import CookieExpiryCoordinator
    from pixivvault_nicegui.managed_scheduler import ScheduleRestartRequired
    from pixivvault_nicegui.services import ApplicationServices
    from test_scheduler_startup_r2_20261121 import LiveReader, Reader

    binding, local, shared, saved, chosen, sends, _, transport = recovery
    with create_shared_profile_reader(local, saved, shared.gate, transport=transport,
                                      shared_owner_check=shared._check_owner) as reader:
        coordinator = CookieExpiryCoordinator(binding.store, None)
        coordinator.register(reader)
        binding._cookie_expiry_coordinator = coordinator
        services = ApplicationServices(live_client=LiveReader('55'), pixiv_download_root=tmp_path / 'managed',
                                       following_sync_root=tmp_path / 'following', scheduler_wait_for_auth=True)
        try:
            services.native_profile = binding
            services.following_sync.sync(Reader('55'))
            runner = services.managed_schedule_runner
            assert runner.can_dispatch()
            shared.gate.trip(status)
            assert (await binding.check_selected_authentication(chosen)).code == 'recovered'
            assert not runner.can_dispatch()  # Both due claims and deferred work use this check.
            with pytest.raises(ScheduleRestartRequired):
                runner.dispatch('backlog-pending', Event())
            services.live_client._verified_identity = '55'
            assert services.scheduler_account_confirmation_blocker() is None
            services.confirm_scheduler_account()
            assert services.live_client.attempts == 1 and runner._thread is None
            assert sends == [HOME, IDENTITY]
        finally:
            services.close()


def tagged_trip(gate, status, uid='55'):
    """A real reader binds a durable denial to its account digest."""
    with _stop_account(_account_tag(uid)):
        gate.trip(status)


@pytest.mark.parametrize('status', [403, 429])
async def test_picker_uses_ordinary_import_and_only_stopped_account_clears(recovery, status):
    from nicegui import Client, ui

    binding, local, shared, saved, chosen, sends, responses, _ = recovery
    other_account(chosen, responses)
    imports = []

    async def import_cookie(path, snapshot, *, on_saved, **kwargs):
        # The ordinary import converts the file without any request.
        imports.append(path)
        on_saved(binding.store.update(cookie_file=path, expected_revision=snapshot.revision))
        return 'unchanged'

    binding.import_cookie = import_cookie
    picks = iter((chosen, saved))
    binding.pick_file = lambda: next(picks)
    tagged_trip(local.gate, status)
    tagged_trip(shared.gate, status)
    client = Client(ui.page('/_denial_account'))
    try:
        with client:
            view = binding.create_view()
            view.build(embedded=True)
            await view.choose_cookie()
            assert imports == [chosen] and sends == []
            assert not await view.check_auth()
            assert 'アカウント' in view.status.text
            assert sends == []  # A known other account is refused before GET.
            assert local.gate.snapshot().status_code == shared.gate.snapshot().status_code == status
            # The overwritten selection cannot lock out the stopped account.
            responses.clear()
            await view.choose_cookie()
            assert imports == [chosen, saved]
            assert await view.check_auth()
            view.close()
        assert sends == [HOME, IDENTITY]
        assert not local.gate.snapshot().blocked and not shared.gate.snapshot().blocked
    finally:
        client.delete()


@pytest.mark.parametrize('status', [403, 429])
@pytest.mark.parametrize('source', ['saved', 'following', 'reader', 'active'])
async def test_only_the_stop_record_account_decides(recovery, status, source):
    from pixivvault_nicegui.cookie_expiry_refresh import CookieExpiryCoordinator

    binding, local, shared, saved, chosen, sends, responses, transport = recovery
    other_account(chosen, responses)
    # Every profile source names account 55; the stop record names 56.
    with create_shared_profile_reader(local, saved, shared.gate, transport=transport,
                                      shared_owner_check=shared._check_owner) as reader:
        if source == 'reader':
            coordinator = CookieExpiryCoordinator(binding.store, None)
            coordinator.register(reader)
            binding._cookie_expiry_coordinator = coordinator
        if source == 'following':
            binding.followup.store_provider = lambda: SimpleNamespace(last_synced_account=lambda: '55')
        if source == 'active':
            binding._shared_event_services = SimpleNamespace(live_client=reader)
        tagged_trip(local.gate, status, '56')
        tagged_trip(shared.gate, status, '56')
        # Other evidence about the profile never blocks the stopped account.
        assert (await binding.check_selected_authentication(chosen)).ok
        assert sends == [HOME, IDENTITY]
        assert not local.gate.snapshot().blocked and not shared.gate.snapshot().blocked


@pytest.mark.parametrize('status', [403, 429])
async def test_other_account_cannot_clear_attributed_stop(recovery, status):
    binding, local, shared, saved, chosen, sends, responses, _ = recovery
    other_account(chosen, responses)
    tagged_trip(shared.gate, status)
    before = binding.store.snapshot()
    result = await binding.check_selected_authentication(chosen)
    assert not result.ok and 'アカウント' in result.message
    assert binding.store.snapshot() == before
    assert shared.gate.snapshot().status_code == status
    assert sends == []


@pytest.mark.parametrize('status', [403, 429])
@pytest.mark.parametrize('observer', ['opaque', 'other', 'same'])
async def test_shared_stop_copied_to_another_profile_never_strands_it(recovery, status, tmp_path, observer):
    binding, local, shared, saved, chosen, sends, responses, transport = recovery
    responses[HOME] = HTTPStatusRejected(status)
    with create_shared_profile_reader(local, saved, shared.gate, transport=transport,
                                      shared_owner_check=shared._check_owner) as reader:
        with pytest.raises(ManagedNetworkStopped):
            reader.require_identity()
    del responses[HOME]
    record = shared.gate.snapshot()
    assert record.account_tag == _account_tag('55')
    original_sends = sends.copy()
    if observer == 'opaque':
        chosen.write_text(chosen.read_text().replace('55_second', 'opaque'))
    elif observer == 'other':
        other_account(chosen, responses)
    store = NativeProfileStore(tmp_path / 'second-profile')
    second_local = type(local)(store.root)
    store.update(cookie_file=chosen, expected_revision=0)
    other = NativeProfileBinding(store)
    try:
        other.auth_stop_required = other.auth_shared_stop_required = True
        other.managed_network_stop_scope = second_local
        other.shared_network_stop_scope = type(shared)(shared.root)
        with create_shared_profile_reader(second_local, chosen, shared.gate, transport=transport,
                                          shared_owner_check=shared._check_owner) as reader:
            with pytest.raises(ManagedNetworkStopped):
                reader.require_identity()
        assert shared.gate.snapshot() == record
        assert sends == original_sends
        if observer == 'same':
            # The same account owns the copy and clears both stops here.
            assert second_local.gate.snapshot().account_tag == record.account_tag
            assert (await other.check_selected_authentication(chosen)).ok
            assert not shared.gate.snapshot().blocked and not second_local.gate.snapshot().blocked
            return
        # An unknown or other observer never takes over the stop.
        assert not second_local.gate.snapshot().blocked
        if observer == 'other':
            assert not (await other.check_selected_authentication(chosen)).ok
            assert shared.gate.snapshot() == record and sends == original_sends
    finally:
        other.close()
    responses.clear()
    assert (await binding.check_selected_authentication(saved)).ok
    assert not shared.gate.snapshot().blocked
    second_local.require_allowed()


@pytest.mark.parametrize('status', [403, 429])
async def test_opaque_session_checked_against_stop_account_after_get(recovery, status):
    binding, local, shared, saved, chosen, sends, responses, _ = recovery
    other_account(chosen, responses)
    chosen.write_text(chosen.read_text().replace('56_first', 'opaque'))
    tagged_trip(shared.gate, status)
    before = binding.store.snapshot()
    assert not (await binding.check_selected_authentication(chosen)).ok
    assert sends == [HOME, IDENTITY]
    assert binding.store.snapshot() == before
    assert local.gate.snapshot().status_code == shared.gate.snapshot().status_code == status
    responses.clear()
    assert (await binding.check_selected_authentication(chosen)).ok
    assert sends == [HOME, IDENTITY] * 2


@pytest.mark.parametrize('status', [403, 429])
async def test_unattributed_legacy_stop_clears_on_one_successful_check(recovery, status):
    binding, local, shared, saved, chosen, sends, responses, _ = recovery
    binding.store.update(cookie_file=None, expected_revision=binding.store.snapshot().revision)
    binding.followup.store_provider = lambda: SimpleNamespace(last_synced_account=lambda: '55')
    other_account(chosen, responses)
    shared.gate.trip(status)
    assert (await binding.check_selected_authentication(chosen)).ok
    assert sends == [HOME, IDENTITY]
    assert binding.store.snapshot().cookie_file == chosen
    assert not local.gate.snapshot().blocked and not shared.gate.snapshot().blocked


@pytest.mark.parametrize('status', [403, 429])
async def test_recovered_session_keeps_learning_and_extension_adoption_quiet(recovery, status, tmp_path, monkeypatch):
    from pixivvault_nicegui.ui.learning_view import LearningView
    from test_rev40_extension_existing_adoption import make, submit, forbid_network

    binding, local, shared, saved, chosen, sends, _, _ = recovery
    shared.gate.trip(status)
    assert (await binding.check_selected_authentication(chosen)).ok
    assert binding.automatic_requests_deferred
    # Learning tab first display.
    view = SimpleNamespace(discovery=object(), _initial_done=False, active=True, _discovery_open_requested=True,
                           state=SimpleNamespace(closed=False), _storage_busy=False, _storage_ready=True,
                           services=SimpleNamespace(closing=False, native_profile=binding),
                           _initial_task=None)
    view._current_discovery_open = lambda: pytest.fail('learning initial load started')
    LearningView._start_initial_load(view)
    assert view._initial_task is None
    # Extension Cookie adoption.
    adoption = tmp_path / 'adoption'
    adoption.mkdir()
    forbid_network(monkeypatch)
    services, profile, adopter, receipt, _ = make(adoption, monkeypatch)
    profile.automatic_requests_deferred = True
    await submit(services, adopter, receipt)
    assert profile.probes == 0 and profile.header_checks == 0
    assert sends == [HOME, IDENTITY]


@pytest.mark.parametrize('status', [403, 429])
@pytest.mark.parametrize('marker', ['none', 'legacy', 'actual'])
def test_recover_v1_stop_and_stop_again_on_first_get(recovery, status, marker):
    binding, local, shared, saved, chosen, sends, responses, transport = recovery
    if marker == 'actual':
        responses[HOME] = HTTPStatusRejected(status)
        with create_shared_profile_reader(local, saved, shared.gate, transport=transport,
                                          shared_owner_check=shared._check_owner) as reader:
            with pytest.raises(ManagedNetworkStopped) as stopped:
                reader.require_identity()
            assert stopped.value.status_code == status and stopped.value.observed_response
        assert sends == [HOME]
        sends.clear()
        del responses[HOME]
    else:
        local.gate.trip(status)
        shared.gate.trip(status)
        if marker == 'legacy':
            shared.gate.inflight_path.write_bytes(
                _PENDING_GET_BYTES + f'observed-stop={status}\n'.encode('ascii'))
    evidence = shared.gate.inflight_path.read_bytes() if marker != 'none' else None
    for gate in (local.gate, shared.gate):
        assert gate.snapshot().status_code == status
        with closing(sqlite3.connect(gate.path)) as db:
            # Only a real reader can attribute the stop. Untagged v1 fixtures
            # still exercise both legacy marker formats without migration.
            assert db.execute('PRAGMA user_version').fetchone() == (3 if marker == 'actual' else 1,)
    observer = type(shared)(shared.root)
    assert observer.gate.snapshot().revision == 1
    assert not asyncio.run(binding.check_authentication(chosen, _imported=True)).ok
    assert not asyncio.run(binding.check_authentication(chosen)).ok
    assert sends == []
    assert NativeProfileStore.peek(binding.store.root).cookie_file == saved
    assert binding.can_check_auth_recovery()
    if evidence:
        assert shared.gate.inflight_path.read_bytes() == evidence
    assert asyncio.run(binding.check_selected_authentication(chosen)).ok
    assert sends == [HOME, IDENTITY]
    assert NativeProfileStore.peek(binding.store.root).cookie_file == chosen
    assert not shared.gate.inflight_path.exists()
    if evidence:
        assert [p.read_bytes() for p in shared.root.glob('acknowledged-get-*.v1')] == [evidence]
    assert observer.gate.snapshot().revision == 2
    assert not binding.auth_retry_policy.has_gate_notices()
    for gate in (type(local)(local.root).gate, type(shared)(shared.root).gate):
        assert not gate.snapshot().blocked

    responses[HOME] = HTTPStatusRejected(403)
    with create_shared_profile_reader(local, chosen, shared.gate, transport=transport,
                                      shared_owner_check=shared._check_owner) as reader:
        with pytest.raises(ManagedNetworkStopped) as stopped:
            reader.require_identity()
        assert stopped.value.status_code == 403 and stopped.value.observed_response
        with pytest.raises(ManagedNetworkStopped):
            reader.require_identity()
    assert sends == [HOME, IDENTITY, HOME]
    for gate in (local.gate, shared.gate):
        assert gate.snapshot().status_code == 403
        assert gate.snapshot().revision == 3


@pytest.mark.parametrize('status', [403, 429])
@pytest.mark.parametrize('failure', [401, 403, 429, 'unknown', 'save'])
def test_failed_confirmation_never_opens_or_retries(recovery, monkeypatch, status, failure):
    binding, local, shared, saved, chosen, sends, responses, _ = recovery
    shared.gate.trip(status)
    if failure == 'save':
        from pixivvault_nicegui.native_profile import NativeProfileConflict

        def reject(**kwargs):
            assert local.gate._observed_stop_status == shared.gate._observed_stop_status == status
            raise NativeProfileConflict('synthetic conflict')

        monkeypatch.setattr(binding.store, 'update', reject)
    elif failure == 'unknown':
        responses[IDENTITY] = ReadDeadlineExceeded()
        responses[IDENTITY].stop_status_unverified = True
    else:
        responses[IDENTITY] = HTTPStatusRejected(failure)
    assert not asyncio.run(binding.check_selected_authentication(chosen)).ok
    assert sends == [HOME, IDENTITY]
    assert NativeProfileStore.peek(binding.store.root).cookie_file == saved
    assert local.gate.snapshot().blocked and shared.gate.snapshot().blocked
    expected = failure if failure in (403, 429) else status
    assert local.gate.snapshot().status_code == shared.gate.snapshot().status_code == expected
    if failure == 'unknown':
        assert shared.gate.inflight_path.exists()
        assert not binding.can_check_auth_recovery()
        assert not asyncio.run(binding.check_selected_authentication(chosen)).ok
        assert sends == [HOME, IDENTITY]


@pytest.mark.parametrize('status', [403, 429])
def test_captcha_during_confirmation_requires_a_new_user_action(recovery, monkeypatch, status):
    from test_captcha_stop import wire

    binding, local, shared, saved, chosen, sends, _, _ = recovery
    shared.gate.trip(status)
    with monkeypatch.context() as patch:
        # Exercise the real response classifier on a synthetic HTTPS socket.
        state = wire(patch, 200)
        patch.setattr(managed_network_stop_reader, 'create_exact_managed_read_client',
                      create_exact_managed_read_client)
        # The socket fixture also replaces the Windows event loop's socket.
        # Run the same synchronous worker the settings action dispatches.
        result, identity = binding._verify_auth_result(chosen, Event(), committing=Event())
        assert not result.ok and identity is None
        assert len(state.sends) == 1 and state.sends[0].startswith(b'GET / ')
    assert local.gate.snapshot().status_code == shared.gate.snapshot().status_code == 403
    assert NativeProfileStore.peek(binding.store.root).cookie_file == saved
    assert not asyncio.run(binding.check_authentication(chosen)).ok
    assert not sends
    assert asyncio.run(binding.check_selected_authentication(chosen)).ok
    assert sends == [HOME, IDENTITY]


@pytest.mark.parametrize('marker', [b'', b'c', b'q', b'9', b'3extra'])
def test_unresolved_or_mismatched_response_cannot_be_archived_by_auth(recovery, marker):
    binding, local, shared, saved, chosen, sends, _, _ = recovery
    shared.gate.trip(403)
    data = _PENDING_GET_BYTES + marker
    shared.gate.inflight_path.write_bytes(data)
    assert not binding.can_check_auth_recovery()
    assert not asyncio.run(binding.check_selected_authentication(chosen)).ok
    assert sends == [] and NativeProfileStore.peek(binding.store.root).cookie_file == saved
    assert shared.gate.inflight_path.read_bytes() == data
    assert not list(shared.root.glob('acknowledged-get-*.v1'))
    assert shared.gate.snapshot().status_code == 403 and not local.gate.snapshot().blocked


@pytest.mark.parametrize('status', [403, 429])
def test_late_stop_transfer_cannot_reinstate_a_recovered_revision(recovery, status):
    from pixivvault_nicegui.managed_network_stop_shared_transport import _transfer_known_stop

    binding, local, shared, _, chosen, sends, _, _ = recovery
    shared.gate.trip(status)
    with pytest.raises(ManagedNetworkStopped) as old:
        shared.require_allowed()
    assert old.value.authority == 'shared'
    assert asyncio.run(binding.check_selected_authentication(chosen)).ok
    _transfer_known_stop(local.gate, shared.gate, old.value)
    local.require_allowed()
    shared.require_allowed()
    assert sends == [HOME, IDENTITY]
