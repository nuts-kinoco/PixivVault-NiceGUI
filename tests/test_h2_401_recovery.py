"""401 recovery through the existing Native settings authentication entry."""
import asyncio
import json
import subprocess
import sys
from threading import Event
from types import SimpleNamespace
import time

import pytest

from pixivvault_nicegui import managed_network_stop_reader
from pixivvault_nicegui.managed_network_stop_gate import (
    ManagedNetworkGateStorageError, ManagedNetworkStopped,
)
from pixivvault_nicegui.managed_network_stop_profile_scope import ManagedProfileNetworkStopScope
from pixivvault_nicegui.managed_network_stop_shared_transport import create_shared_profile_reader
from pixivvault_nicegui.managed_network_stop_shared_scope import _INFLIGHT_BYTES
from pixivvault_nicegui.managed_network_stop_transport import ManagedNetworkStopTransport
from pixivvault_nicegui.native_profile import NativeProfileStore
from pixivvault_nicegui.native_startup import NativeProfileBinding
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected, LivePixivReadClient
from test_stage5_r1_native_first_draft_shared import _generated_shared_owner


HOME = 'https://www.pixiv.net/'
IDENTITY = HOME + 'ajax/user/extra'
IMAGE = 'https://i.pximg.net/img-original/img/2024/01/02/03/04/05/123_p0.png'


def generated_cookie(path, account='55', generation='first'):
    path.write_text(
        '# Netscape HTTP Cookie File\n'
        f'.pixiv.net\tTRUE\t/\tTRUE\t{int(time.time()) + 86400}\tPHPSESSID\t{account}_{generation}\n',
        encoding='utf-8',
    )
    return path


@pytest.fixture
def recovery(tmp_path, monkeypatch):
    store = NativeProfileStore(tmp_path / 'profile')
    local = ManagedProfileNetworkStopScope(store.root)
    shared = _generated_shared_owner(tmp_path)
    credential = tmp_path / 'credential'
    credential.mkdir()
    saved = generated_cookie(credential / 'saved.txt')
    chosen = generated_cookie(credential / 'chosen.txt', generation='second')
    # Automatic authentication never uses the manual recovery lane.
    store.update(cookie_file=saved, expected_revision=0)
    binding = NativeProfileBinding(store)
    binding.auth_stop_required = binding.auth_shared_stop_required = True
    binding.managed_network_stop_scope = local
    binding.shared_network_stop_scope = shared
    sends = []
    responses = {}

    def transport(request, *_):
        url = request.full_url
        assert request.get_method() == 'GET'
        sends.append(url)
        result = responses.get(url)
        if isinstance(result, Exception):
            raise result
        if callable(result):
            return result()
        if url == HOME:
            return b'<meta id="meta-global-data" content="{&quot;userData&quot;:{&quot;id&quot;:&quot;55&quot;}}">'
        if url == IDENTITY:
            return b'{"error":false,"body":{"userId":"55"}}'
        return b''

    monkeypatch.setattr(managed_network_stop_reader, 'create_exact_managed_read_client',
        lambda path, gate, **kwargs: LivePixivReadClient(
            path, transport=ManagedNetworkStopTransport(gate, kwargs.get('transport') or transport)))
    try:
        yield binding, local, shared, saved, chosen, sends, responses, transport
    finally:
        binding.close()


@pytest.mark.parametrize('where', ('local', 'shared', 'both'))
def test_explicit_check_saves_and_clears_401(recovery, where):
    binding, local, shared, _, chosen, sends, _, _ = recovery
    if where != 'shared':
        local.gate.trip(401)
    if where != 'local':
        shared.gate.trip(401)

    assert not asyncio.run(binding.check_authentication(chosen, _imported=True)).ok
    assert not asyncio.run(binding.check_authentication(chosen)).ok
    assert sends == []
    result = asyncio.run(binding.check_selected_authentication(chosen))
    assert result.ok
    assert sends == [HOME, IDENTITY]
    assert binding.auth_status.status.ok
    assert NativeProfileStore.peek(binding.store.root).cookie_file == chosen
    assert not ManagedProfileNetworkStopScope(local.root).gate.snapshot().blocked
    assert not type(shared)(shared.root).gate.snapshot().blocked
    assert not shared.gate.inflight_path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize('remaining_stop', (None, 401, 403, 429))
async def test_interrupted_get_recovery_reconciles_shell_notices(recovery, remaining_stop):
    from nicegui import Client, ui
    from pixivvault_nicegui.ranking_source import RankingSource
    from pixivvault_nicegui.ui.shell import DemoShell
    from test_ranking_ui import setup
    from test_shared_get_recovery import rows

    binding, local, shared, saved, _, sends, _, _ = recovery
    ranking_sends = []

    def ranking_wire(request, *_):
        assert '/ranking.php?' in request.full_url
        ranking_sends.append(1)
        return json.dumps({'contents': rows()}).encode()

    reader = create_shared_profile_reader(local, saved, shared.gate, transport=ranking_wire,
                                          shared_owner_check=shared._check_owner)
    reader._verified_identity = '55'
    shared.gate.inflight_path.write_bytes(_INFLIGHT_BYTES)
    client = Client(ui.page('/_interrupted_get_shell'))
    services, _, _ = setup()
    services.native_profile = binding
    services.managed_network_stop = shared
    services.ranking_source = RankingSource(reader)
    services._configure_request_preferences(auth_retry_policy=binding.auth_retry_policy)
    reader.set_retry_policy(services._request_retry)
    try:
        with client:
            shell = DemoShell(services)
            await binding.startup_auth_task
            assert '通信停止中' in shell.auth_label.text
            shell.show('ranking')
            ranking = shell.gallery
            await ranking.load()
            assert ranking_sends == sends == []
            assert not ranking.fetch_button.enabled
            assert '前の取得の結果が不確か' in ranking.notice.text
            stop = shell.get_recovery_view
            await stop.inspect_summary()
            assert stop.summary_reason.visible
            if remaining_stop is not None:
                local.gate.trip(remaining_stop)

            await stop.open()
            await stop.recover()  # acknowledgement is still unchecked
            assert shared.gate.inflight_path.exists() and '通信停止中' in shell.auth_label.text
            assert not ranking.fetch_button.enabled
            stop.acknowledge.set_value(True)
            await stop.recover()
            assert not shared.gate.inflight_path.exists()
            assert ranking_sends == sends == []
            assert ranking.fetch_button.enabled is (remaining_stop is None)
            assert '前の取得の結果が不確か' not in ranking.notice.text
            assert '前の取得の結果が不確か' not in ranking.gallery.empty.text
            if remaining_stop is not None:
                assert '取得停止中' in ranking.notice.text

            await ranking.load()
            shell.request_status_view.refresh()
            if remaining_stop is None:
                assert ranking.page.items and ranking_sends == [1]
                assert not stop.summary_reason.visible
                assert ('通信停止中' in shell.auth_label.text,
                        shell.request_status_view.root.visible,
                        binding.auth_retry_policy.has_gate_notices()) == (False, False, False)
                assert not binding.auth_status.status.ok and sends == []
            else:
                assert ranking_sends == sends == []
                assert local.gate.snapshot().status_code == remaining_stop
                assert '通信停止中' in shell.auth_label.text
                assert shell.request_status_view.root.visible
            shell.close()
    finally:
        client.delete()
        reader.close()
        services.close()


@pytest.mark.parametrize('status', (401, 403, 429, 503))
def test_recovery_checks_each_get_once_and_keeps_stop_on_failure(recovery, status):
    binding, local, shared, saved, chosen, sends, responses, _ = recovery
    shared.gate.trip(401)
    responses[IDENTITY] = HTTPStatusRejected(status)
    assert not asyncio.run(binding.check_selected_authentication(chosen)).ok
    assert sends == [HOME, IDENTITY]
    assert NativeProfileStore.peek(binding.store.root).cookie_file == saved
    assert local.gate.snapshot().blocked
    assert shared.gate.snapshot().status_code == (status if status in (403, 429) else 401)


@pytest.mark.parametrize('blocker', ('403', '429', 'unknown-with-local-401', 'unknown-with-shared-401', 'unknown-only'))
def test_unknown_intent_blocks_even_recoverable_stops(recovery, blocker):
    binding, local, shared, saved, chosen, sends, _, _ = recovery
    if blocker == 'unknown-with-local-401':
        local.gate.trip(401)
    if blocker == 'unknown-with-shared-401':
        shared.gate.trip(401)
    if not blocker.startswith('unknown'):
        shared.gate.trip(int(blocker))
    shared.gate.inflight_path.write_bytes(_INFLIGHT_BYTES)
    assert not binding.can_check_auth_recovery()
    assert not asyncio.run(binding.check_selected_authentication(chosen)).ok
    assert sends == []
    assert NativeProfileStore.peek(binding.store.root).cookie_file == saved
    assert shared.gate.inflight_path.read_bytes() == _INFLIGHT_BYTES
    if not blocker.startswith('unknown'):
        assert shared.gate.snapshot().status_code == int(blocker)


def test_completed_401_has_no_unknown_intent_and_can_recover(recovery):
    binding, local, shared, saved, chosen, sends, responses, _ = recovery
    responses[HOME] = HTTPStatusRejected(401)
    assert not asyncio.run(binding.check_authentication(saved)).ok
    assert shared.gate.snapshot().status_code == 401
    assert not shared.gate.inflight_path.exists()
    del responses[HOME]
    assert asyncio.run(binding.check_selected_authentication(chosen)).ok
    assert sends == [HOME, HOME, IDENTITY]


def test_old_reader_with_same_path_cannot_send_after_recovery(recovery):
    binding, local, shared, saved, _, sends, _, transport = recovery
    with create_shared_profile_reader(local, saved, shared.gate, transport=transport,
                                      shared_owner_check=shared._check_owner) as old:
        generated_cookie(saved, generation='replacement')
        shared.gate.trip(401)
        assert asyncio.run(binding.check_selected_authentication(saved)).ok
        with pytest.raises(ManagedNetworkGateStorageError):
            old.require_identity()
    assert sends == [HOME, IDENTITY]
    assert not shared.gate.inflight_path.exists()


@pytest.mark.parametrize('status', [401, 403, 429])
def test_settings_button_applies_saved_cookie_to_same_account_readers(recovery, status):
    from nicegui import Client
    from nicegui.page import page as Page
    from pixivvault_nicegui.cookie_expiry_refresh import CookieExpiryCoordinator

    binding, local, shared, saved, chosen, sends, _, transport = recovery
    app = Client(Page('/generated-401-settings'))
    ready = []
    store = SimpleNamespace(last_synced_account=lambda: '55')
    binding.followup.store_provider = lambda: store
    binding.followup.on_following_ready = lambda uid, selected: ready.append((uid, selected)) or True

    async def confirm():
        with app:
            view = binding.create_view()
            view.build()
            view.draft_cookie = chosen
            assert await view.check_auth()
            await asyncio.gather(*binding._background_tasks)
            assert view.snapshot.cookie_file == chosen
            if status == 401:
                assert '取得を再開できます' in view.status.text
            else:
                assert '次回起動' in view.status.text and view.status.text.count('。') == 1
            view.close()

    try:
        with create_shared_profile_reader(local, saved, shared.gate, transport=transport,
                                          shared_owner_check=shared._check_owner) as reader:
            coordinator = CookieExpiryCoordinator(binding.store, None)
            coordinator.register(reader)
            binding._cookie_expiry_coordinator = coordinator
            shared.gate.trip(status)
            asyncio.run(confirm())
            assert sends == [HOME, IDENTITY]
            # Only 401 may release the timer. A manual GET must still work below.
            assert ready == ([('55', store)] if status == 401 else [])
            assert reader.require_identity() == '55'
            assert reader._transport.cookie_path == chosen
            reader._get('identity', IDENTITY, deadline=time.monotonic() + 2)
            assert sends == [HOME, IDENTITY, IDENTITY]
    finally:
        app.delete()


def test_other_account_keeps_existing_explicit_switch_confirmation(recovery):
    binding, local, shared, saved, chosen, sends, responses, _ = recovery
    generated_cookie(chosen, account='56')
    responses[HOME] = lambda: (
        b'<meta id="meta-global-data" content="{&quot;userData&quot;:{&quot;id&quot;:&quot;56&quot;}}">')
    responses[IDENTITY] = lambda: b'{"error":false,"body":{"userId":"56"}}'
    binding.followup.store_provider = lambda: SimpleNamespace(last_synced_account=lambda: '55')
    local.gate.trip(401)
    async def check_and_wait():
        assert (await binding.check_selected_authentication(chosen)).ok
        await asyncio.gather(*binding._background_tasks)

    asyncio.run(check_and_wait())
    assert binding.followup.pending.new_account == '56'
    assert binding.followup.pending.old_account == '55'
    assert binding.store.snapshot().cookie_file == chosen
    assert sends == [HOME, IDENTITY]


def test_cancel_during_confirmation_preserves_stop_and_selection(recovery):
    binding, local, shared, saved, chosen, sends, responses, _ = recovery
    reached, resume = Event(), Event()
    shared.gate.trip(401)

    def pause():
        reached.set()
        assert resume.wait(5)
        return b'{"error":false,"body":{"userId":"55"}}'

    responses[IDENTITY] = pause

    async def cancel():
        task = asyncio.create_task(binding.check_selected_authentication(chosen))
        try:
            assert await asyncio.to_thread(reached.wait, 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            resume.set()

    asyncio.run(cancel())
    assert sends == [HOME, IDENTITY]
    assert local.gate.snapshot().status_code == shared.gate.snapshot().status_code == 401
    assert binding.store.snapshot().cookie_file == saved


def test_cancel_after_shared_commit_starts_returns_real_outcome(recovery, monkeypatch):
    binding, local, shared, _, chosen, sends, _, _ = recovery
    shared.gate.trip(401)
    reached, resume = Event(), Event()
    advance = shared.gate._advance_stop_locked

    def pause(status):
        reached.set()
        assert resume.wait(5)
        return advance(status)

    monkeypatch.setattr(shared.gate, '_advance_stop_locked', pause)

    async def cancel():
        task = asyncio.create_task(binding.check_selected_authentication(chosen))
        try:
            assert await asyncio.to_thread(reached.wait, 5)
            task.cancel()
            await asyncio.sleep(0)
        finally:
            resume.set()
        assert (await task).ok

    asyncio.run(cancel())
    assert sends == [HOME, IDENTITY]
    assert not local.gate.snapshot().blocked
    assert not shared.gate.snapshot().blocked


def test_old_shared_only_writer_cannot_send_after_recovery(recovery):
    from pixivvault_nicegui.managed_network_stop_write import write_admission

    binding, _, shared, saved, chosen, sends, _, transport = recovery
    with shared.create_reader(saved, transport=transport) as old:
        shared.gate.trip(401)
        assert asyncio.run(binding.check_selected_authentication(chosen)).ok
        with pytest.raises(ManagedNetworkGateStorageError):
            with write_admission(old, None, shared):
                pytest.fail('a prepared write using the old Cookie reached dispatch')
    assert sends == [HOME, IDENTITY]
    assert not shared.gate.inflight_path.exists()


def test_shared_clear_failure_preserves_global_stop_and_allows_retry(recovery, monkeypatch):
    binding, local, shared, _, chosen, sends, _, _ = recovery
    local.gate.trip(401)

    def reject(_):
        raise ManagedNetworkGateStorageError('synthetic recovery write failure')

    with monkeypatch.context() as fault:
        fault.setattr(shared.gate, '_advance_stop_locked', reject)
        assert not asyncio.run(binding.check_selected_authentication(chosen)).ok
    assert not local.gate.snapshot().blocked
    assert shared.gate.snapshot().status_code == 401
    assert binding.store.snapshot().cookie_file == chosen
    with pytest.raises(ManagedNetworkStopped):
        type(shared)(shared.root).require_allowed()

    assert asyncio.run(binding.check_selected_authentication(chosen)).ok
    assert sends == [HOME, IDENTITY] * 2
    assert local.gate.snapshot().revision == 4
    assert shared.gate.snapshot().revision == 2


def test_other_process_cannot_enter_shared_get_during_recovery(recovery):
    binding, _, shared, _, chosen, sends, responses, _ = recovery
    # Open the other process's owner before the lock is taken. Use files only
    # for rendezvous and a fail-on-send callable at the guarded boundary.
    script = """
from pathlib import Path
import socket
import sys
from time import monotonic, sleep
from urllib.request import Request
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateBusy
from pixivvault_nicegui.managed_network_stop_shared_scope import ManagedUserNetworkStopScope

def no_send(*args):
    raise AssertionError('unexpected send')
socket.socket.connect = no_send
owner = ManagedUserNetworkStopScope(Path(sys.argv[1]))
ready, run = map(Path, sys.argv[2:4])
with owner.create_reader(Path(sys.argv[4]), transport=no_send) as reader:
    ready.touch()
    deadline = monotonic() + 8
    while not run.exists() and monotonic() < deadline:
        sleep(.01)
    assert run.exists()
    try:
        reader._transport(Request('https://www.pixiv.net/'), 1, 100, deadline)
    except ManagedNetworkGateBusy:
        sys.exit(0)
    sys.exit(2)
"""
    ready, run = (shared.root.parent / name for name in ('ready', 'run'))
    args = [sys.executable, '-B', '-c', script, str(shared.root), str(ready), str(run), str(chosen)]
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as peer:
        try:
            deadline = time.monotonic() + 8
            while not ready.exists() and peer.poll() is None and time.monotonic() < deadline:
                time.sleep(.01)
            assert ready.exists()

            def contest():
                run.touch()
                assert peer.wait(timeout=5) == 0
                return b'{"error":false,"body":{"userId":"55"}}'

            responses[IDENTITY] = contest
            binding.managed_network_stop_scope.gate.trip(401)
            assert asyncio.run(binding.check_selected_authentication(chosen)).ok
            assert sends == [HOME, IDENTITY]
        finally:
            if peer.poll() is None:
                peer.kill()
                peer.wait(timeout=5)


def test_process_exit_after_local_clear_leaves_shared_blocked(recovery):
    binding, local, shared, _, chosen, sends, _, _ = recovery
    shared.gate.trip(401)
    script = """
from pathlib import Path
import os
import socket
import sys
from threading import Event
from pixivvault_nicegui import managed_network_stop_reader
from pixivvault_nicegui.managed_network_stop_profile_scope import ManagedProfileNetworkStopScope
from pixivvault_nicegui.managed_network_stop_shared_scope import ManagedUserNetworkStopScope
from pixivvault_nicegui.managed_network_stop_transport import ManagedNetworkStopTransport
from pixivvault_nicegui.native_profile import NativeProfileStore
from pixivvault_nicegui.native_startup import NativeProfileBinding
from pixivvault_nicegui.pixiv_read_client import LivePixivReadClient

def no_send(*args):
    raise AssertionError('unexpected send')
socket.socket.connect = no_send

def fake(request, *_):
    if request.full_url == 'https://www.pixiv.net/':
        return b'<meta id="meta-global-data" content="{&quot;userData&quot;:{&quot;id&quot;:&quot;55&quot;}}">'
    assert request.full_url == 'https://www.pixiv.net/ajax/user/extra'
    return b'{"error":false,"body":{"userId":"55"}}'

profile, owner, cookie = map(Path, sys.argv[1:])
binding = NativeProfileBinding(NativeProfileStore(profile))
binding.auth_stop_required = binding.auth_shared_stop_required = True
binding.managed_network_stop_scope = ManagedProfileNetworkStopScope(profile)
binding.shared_network_stop_scope = ManagedUserNetworkStopScope(owner)
gate = binding.shared_network_stop_scope.gate
advance = gate._advance_stop_locked

def interrupt(status):
    if status is None:
        os._exit(71)
    return advance(status)

gate._advance_stop_locked = interrupt
managed_network_stop_reader.create_exact_managed_read_client = lambda path, gate: LivePixivReadClient(
    path, transport=ManagedNetworkStopTransport(gate, fake))
binding._verify_auth_result(cookie, Event(), committing=Event())
sys.exit(2)
"""
    result = subprocess.run([sys.executable, '-B', '-c', script, str(local.root), str(shared.root), str(chosen)],
                            capture_output=True, timeout=10)
    assert result.returncode == 71
    assert not local.gate.snapshot().blocked
    with pytest.raises(ManagedNetworkStopped):
        type(shared)(shared.root).require_allowed()
    assert binding.store.snapshot().cookie_file == chosen
    assert asyncio.run(binding.check_selected_authentication(chosen)).ok
    assert sends == [HOME, IDENTITY]


def test_bad_identity_does_not_clear_401(recovery):
    binding, local, shared, saved, chosen, sends, responses, _ = recovery
    local.gate.trip(401)
    responses[IDENTITY] = lambda: b'{"error":false,"body":{"userId":"56"}}'
    result = asyncio.run(binding.check_selected_authentication(chosen))
    assert result.code == 'identity_unverified'
    assert sends == [HOME, IDENTITY]
    assert binding.store.snapshot().cookie_file == saved
    assert local.gate.snapshot().status_code == shared.gate.snapshot().status_code == 401


@pytest.mark.parametrize('entry', ('request', 'startup', 'reader'))
def test_other_profile_stop_is_transferred_after_shared_recovery(recovery, tmp_path, monkeypatch, entry):
    from contextlib import closing
    from pixivvault_nicegui import managed_network_stop_startup as startup

    binding, _, shared, saved, chosen, sends, _, transport = recovery
    with closing(NativeProfileStore(tmp_path / 'other-profile')) as store:
        other = ManagedProfileNetworkStopScope(store.root)
        store.update(cookie_file=saved, expected_revision=0)
        with create_shared_profile_reader(other, saved, shared.gate, transport=transport,
                                          shared_owner_check=shared._check_owner) as stale:
            shared.gate.trip(401)
            with pytest.raises(ManagedNetworkStopped):
                stale.require_identity()
            assert other.gate.snapshot().status_code == 401
            assert asyncio.run(binding.check_selected_authentication(chosen)).ok
            if entry == 'request':
                with pytest.raises(ManagedNetworkStopped):
                    stale.require_identity()

        reopened = type(shared)(shared.root)
        active = ManagedProfileNetworkStopScope(store.root)
        if entry == 'startup':
            monkeypatch.setattr(startup.shared, 'open_existing_windows_user_stop', lambda: reopened)
            startup.open_or_initialize_windows_user_stop(profile_scope=active)
        elif entry == 'reader':
            with create_shared_profile_reader(active, saved, reopened.gate, transport=transport,
                                              shared_owner_check=reopened._check_owner):
                pass
        assert reopened.gate.snapshot().status_code == 401
        assert reopened.gate.snapshot().revision == 3
        assert sends == [HOME, IDENTITY]


@pytest.mark.parametrize(('unverified', 'interim'), [(False, False), (True, False), (True, True)])
def test_failed_confirmation_intent_outcome_and_explicit_retry(recovery, unverified, interim):
    from pixivvault_nicegui.pixiv_read_client import ReadDeadlineExceeded

    binding, local, shared, saved, chosen, sends, responses, _ = recovery
    shared.gate.trip(401)
    failure = HTTPStatusRejected(103) if interim else ReadDeadlineExceeded()
    if unverified and not interim:
        failure.stop_status_unverified = True
    responses[HOME] = failure
    result = asyncio.run(binding.check_selected_authentication(chosen))
    assert not result.ok
    assert shared.gate.inflight_path.exists() is unverified
    if unverified:
        assert result.code == 'uncertain'
        assert not asyncio.run(binding.check_selected_authentication(chosen)).ok
        from nicegui import Client
        from nicegui.page import page as Page
        from pixivvault_nicegui.ui.shared_get_recovery_view import SharedGetRecoveryView

        async def acknowledge():
            client = Client(Page('/generated-401-intent'))
            try:
                with client:
                    view = SharedGetRecoveryView(shared)
                    await view.open()
                    assert view.plan.stop_status == 401
                    view.acknowledge.set_value(True)
                    await view.recover()
                    assert '認証エラーによる停止は続いています' in view.notice.text
                    view.close()
            finally:
                client.delete()

        asyncio.run(acknowledge())
        assert len(list(shared.root.glob('acknowledged-get-*.v1'))) == 1
        assert shared.gate.snapshot().status_code == 401
        assert local.gate.snapshot().status_code == 401
        assert sends == [HOME]
    assert binding.store.snapshot().cookie_file == saved
    del responses[HOME]
    assert asyncio.run(binding.check_selected_authentication(chosen)).ok
    assert sends == [HOME, HOME, IDENTITY]


def test_second_local_401_stops_shared_only_traffic(recovery):
    binding, local, shared, saved, _, sends, _, transport = recovery
    local.gate.trip(401)
    assert asyncio.run(binding.check_selected_authentication(saved)).ok
    with create_shared_profile_reader(local, saved, shared.gate, transport=transport,
                                      shared_owner_check=shared._check_owner) as reader:
        local.gate.trip(401)
        with pytest.raises(ManagedNetworkStopped):
            reader.require_identity()
        with pytest.raises(ManagedNetworkStopped):
            shared.require_allowed()
    assert shared.gate.snapshot().revision == 3
    assert sends == [HOME, IDENTITY]


def test_new_reader_binds_disk_generation_from_existing_scope(recovery):
    binding, local, shared, _, chosen, sends, _, transport = recovery
    stale_local = ManagedProfileNetworkStopScope(local.root)
    stale_shared = type(shared)(shared.root)
    shared.gate.trip(401)
    assert asyncio.run(binding.check_selected_authentication(chosen)).ok
    with create_shared_profile_reader(stale_local, chosen, stale_shared.gate, transport=transport,
                                      shared_owner_check=stale_shared._check_owner) as reader:
        assert reader.require_identity() == '55'
    assert sends == [HOME, IDENTITY] * 2


def test_reader_keeps_shared_generation_from_before_cookie_parse(recovery, monkeypatch):
    binding, local, shared, saved, _, sends, _, transport = recovery
    create = local._create_reader_locked

    def recover_peer(*args, **kwargs):
        reader = create(*args, **kwargs)
        # A different local gate does not participate in this reader's lock.
        with shared.gate._exclusive():
            shared.gate._trip_locked(401)
            shared.gate._advance_stop_locked(None)
        return reader

    monkeypatch.setattr(local, '_create_reader_locked', recover_peer)
    with create_shared_profile_reader(local, saved, shared.gate, transport=transport,
                                      shared_owner_check=shared._check_owner) as reader:
        with pytest.raises(ManagedNetworkGateStorageError):
            reader.require_identity()
    assert sends == []


def test_cancel_during_cookie_save_finishes_commit(recovery, monkeypatch):
    binding, local, shared, _, chosen, sends, _, _ = recovery
    shared.gate.trip(401)
    reached, resume = Event(), Event()
    update = binding.store.update

    def pause(**kwargs):
        reached.set()
        assert resume.wait(5)
        return update(**kwargs)

    monkeypatch.setattr(binding.store, 'update', pause)

    async def cancel():
        task = asyncio.create_task(binding.check_selected_authentication(chosen))
        try:
            assert await asyncio.to_thread(reached.wait, 5)
            task.cancel()
            await asyncio.sleep(0)
        finally:
            resume.set()
        assert (await task).ok

    asyncio.run(cancel())
    assert sends == [HOME, IDENTITY]
    assert not local.gate.snapshot().blocked
    assert not shared.gate.snapshot().blocked


def test_shared_clear_failure_does_not_replace_readers_or_invalidate_recheck(recovery, monkeypatch):
    from pixivvault_nicegui.cookie_expiry_refresh import CookieExpiryCoordinator

    binding, local, shared, saved, chosen, _, _, transport = recovery
    binding.launch_snapshot = binding.store.snapshot()
    binding.recheck_startup_stop = lambda **_: (local, shared)
    with create_shared_profile_reader(local, saved, shared.gate, transport=transport,
                                      shared_owner_check=shared._check_owner) as reader:
        coordinator = CookieExpiryCoordinator(binding.store, None)
        coordinator.register(reader)
        binding._cookie_expiry_coordinator = coordinator
        shared.gate.trip(401)

        def reject(_):
            raise ManagedNetworkGateStorageError('synthetic shared write failure')

        with monkeypatch.context() as fault:
            fault.setattr(shared.gate, '_advance_stop_locked', reject)
            assert not asyncio.run(binding.check_selected_authentication(chosen)).ok
        assert reader._transport.cookie_path == saved
        assert reader._transport.shared_generation == 0
        assert asyncio.run(binding.check_selected_authentication(chosen)).ok
        assert reader._transport.cookie_path == chosen


def test_same_path_recovery_with_other_account_requires_restart(recovery):
    binding, local, shared, saved, _, _, responses, _ = recovery
    binding.launch_snapshot = binding.store.snapshot()
    generated_cookie(saved, account='56')
    responses[HOME] = lambda: (
        b'<meta id="meta-global-data" content="{&quot;userData&quot;:{&quot;id&quot;:&quot;56&quot;}}">')
    responses[IDENTITY] = lambda: b'{"error":false,"body":{"userId":"56"}}'
    local.gate.trip(401)
    result = asyncio.run(binding.check_selected_authentication(saved))
    assert result.code == 'recovered_restart'
    assert binding.cookie_replaced_since_launch()


@pytest.mark.parametrize(('response_started', 'response_status', 'complete', 'unverified'), [
    (False, None, True, False),
    (True, None, False, True),
    (True, 100, True, True),
    (True, 200, False, True),
    (True, 200, True, False),
])
def test_owned_transport_classifies_failed_get_without_socket(
        recovery, monkeypatch, response_started, response_status, complete, unverified):
    from contextlib import nullcontext
    from urllib.request import Request
    from pixivvault_nicegui import pixiv_read_client as client

    _, _, shared, _, _, _, _, _ = recovery
    wire = client._OwnedReadTransport()
    owner = SimpleNamespace(send_started=True, response_started=response_started,
                            connections=[], remaining=lambda: 1.0, deadline=time.monotonic() + 2)
    owner.active_deadline = lambda: owner.deadline
    monkeypatch.setattr(wire, 'session', lambda **_: nullcontext(owner))

    def fail(*_, observe_status, **__):
        if response_status is not None:
            observe_status(response_status, complete=complete)
        raise TimeoutError('synthetic read failure')

    monkeypatch.setattr(client, '_read_response', fail)
    try:
        with pytest.raises(client.ReadDeadlineExceeded) as rejected, shared.gate.request():
            wire(Request(HOME), 1.0, 100, time.monotonic() + 2)
        assert getattr(rejected.value, 'stop_status_unverified', False) is unverified
        assert shared.gate.inflight_path.exists() is unverified
    finally:
        wire.close()


@pytest.mark.parametrize('configured', [False, True])
@pytest.mark.parametrize('unverified', [True, False])
def test_ordinary_retry_uses_the_same_outcome_classification(recovery, configured, unverified):
    from pixivvault_nicegui.pixiv_read_client import _PooledConnectionLost
    from pixivvault_nicegui.request_policy import RequestRetryPolicy
    from pixivvault_nicegui.managed_network_stop_shared_scope import SharedGetOutcomeUncertain

    _, _, shared, saved, _, _, _, success = recovery
    calls = []

    def send(request, *args):
        calls.append(request.full_url)
        if len(calls) == 1:
            error = _PooledConnectionLost()
            if unverified:
                error.stop_status_unverified = True
            raise error
        return success(request, *args)

    with shared.create_reader(saved, transport=send) as reader:
        if configured:
            reader.set_retry_policy(RequestRetryPolicy(lambda: SimpleNamespace(
                retry_limit=3, rate_limit_wait_seconds=3.0)))
        if not unverified:
            assert reader.require_identity() == '55'
            assert calls == [HOME, HOME, IDENTITY]
            assert not shared.gate.inflight_path.exists()
        else:
            with pytest.raises(_PooledConnectionLost):
                reader.require_identity()
            with pytest.raises(SharedGetOutcomeUncertain):
                reader.require_identity()
            assert calls == [HOME]
            assert shared.gate.inflight_path.is_file()


@pytest.mark.parametrize('status', [403, 429])
@pytest.mark.parametrize('local_fails', [False, True])
def test_failed_terminal_commit_cannot_be_acknowledged_as_no_response(recovery, monkeypatch, status, local_fails):
    binding, local, shared, _, chosen, sends, responses, _ = recovery
    shared.gate.trip(401)
    responses[HOME] = HTTPStatusRejected(status)

    def fail(_):
        raise ManagedNetworkGateStorageError('synthetic terminal write failure')

    with monkeypatch.context() as fault:
        fault.setattr(shared.gate, '_advance_stop_locked', fail)
        if local_fails:
            fault.setattr(local.gate, '_advance_stop_locked', fail)
        assert not asyncio.run(binding.check_selected_authentication(chosen)).ok

    assert local.gate.snapshot().status_code == (401 if local_fails else status)
    assert shared.gate.inflight_path.exists()
    with pytest.raises(ManagedNetworkStopped) as stopped:
        shared.preview_uncertain_get_recovery()
    assert stopped.value.status_code == status
    del responses[HOME]
    assert not asyncio.run(binding.check_selected_authentication(chosen)).ok
    assert sends == [HOME]


def test_failed_shared_trip_leaves_pending_record_before_open_shared_owner(recovery, monkeypatch):
    binding, local, shared, saved, _, sends, responses, _ = recovery
    responses[HOME] = HTTPStatusRejected(401)

    def fail(_):
        raise ManagedNetworkGateStorageError('synthetic shared stop write failure')

    with monkeypatch.context() as fault:
        fault.setattr(shared.gate, '_trip_locked', fail)
        assert not asyncio.run(binding.check_authentication(saved)).ok
    assert local.gate.snapshot().status_code == 401
    with pytest.raises(ManagedNetworkGateStorageError):
        shared.require_allowed()
    plan = shared.preview_uncertain_get_recovery()
    assert plan.stop_status == 401
    shared.recover_uncertain_get(plan, confirmed=True)
    assert shared.gate.snapshot().status_code == 401
    assert not shared.gate.inflight_path.exists()
    with pytest.raises(ManagedNetworkStopped) as stopped:
        shared.require_allowed()
    assert stopped.value.status_code == 401
    assert sends == [HOME]


@pytest.mark.parametrize('status', [401, 403, 429])
def test_failed_shared_only_stop_commit_still_fences_new_owner(recovery, monkeypatch, status):
    _, _, shared, saved, _, sends, responses, transport = recovery
    responses[HOME] = HTTPStatusRejected(status)

    def fail(_):
        raise ManagedNetworkGateStorageError('synthetic shared STOP write failure')

    with shared.create_reader(saved, transport=transport) as reader:
        with monkeypatch.context() as fault:
            fault.setattr(shared.gate, '_trip_locked', fail)
            with pytest.raises(ManagedNetworkGateStorageError):
                reader.require_identity()
        reopened = type(shared)(shared.root)
        with pytest.raises(ManagedNetworkGateStorageError):
            reopened.require_allowed()
        assert sends == [HOME]
        if status == 401:
            plan = reopened.preview_uncertain_get_recovery()
            assert plan.stop_status == 401
            reopened.recover_uncertain_get(plan, confirmed=True)
            assert reopened.gate.snapshot().status_code == 401
            assert not reopened.gate.inflight_path.exists()
        else:
            with pytest.raises(ManagedNetworkStopped) as stopped:
                reopened.preview_uncertain_get_recovery()
            assert stopped.value.status_code == status
            assert reopened.gate.inflight_path.exists()
        assert sends == [HOME]


@pytest.mark.parametrize('failure', ['deadline', 'closed', 'destination'])
def test_owned_get_failure_preserves_only_unanswered_shutdown_intent(recovery, monkeypatch, failure):
    from contextlib import nullcontext
    from urllib.request import Request
    from pixivvault_nicegui import pixiv_read_client as reads

    _, _, shared, saved, _, sends, _, success = recovery
    wire = reads._OwnedReadTransport()
    owner = SimpleNamespace(send_started=True, connections=[], remaining=lambda: 1.0, deadline=time.monotonic() + 2)
    owner.active_deadline = lambda: owner.deadline
    monkeypatch.setattr(wire, 'session', lambda **_: nullcontext(owner))
    entered = []

    def no_response(*_, **__):
        entered.append(True)
        if failure == 'closed':
            wire.close()
        raise TimeoutError('synthetic read failure after send')

    monkeypatch.setattr(reads, '_read_response', no_response)
    error, url = {
        'deadline': (reads.ReadDeadlineExceeded, HOME),
        'closed': (reads.ClientClosed, HOME),
        'destination': (reads.DestinationRejected, 'http://www.pixiv.net/'),
    }[failure]
    try:
        with pytest.raises(error) as rejected, shared.gate.request():
            wire(Request(url), 1.0, 100, time.monotonic() + 2)
        assert entered == ([] if failure == 'destination' else [True])
        if failure == 'closed':
            from pixivvault_nicegui.managed_network_stop_shared_scope import SharedGetOutcomeUncertain
            assert rejected.value.stop_status_unverified
            assert shared.gate.inflight_path.exists()
            with pytest.raises(SharedGetOutcomeUncertain):
                shared.require_allowed()
            assert sends == []
        else:
            assert not shared.gate.inflight_path.exists()
            with shared.create_reader(saved, transport=success) as reader:
                assert reader.require_identity() == '55'
            assert sends == [HOME, IDENTITY]
    finally:
        wire.close()


def test_shared_clear_readback_failure_keeps_restart_guidance(recovery, monkeypatch):
    binding, _, shared, _, chosen, sends, _, _ = recovery
    shared.gate.trip(401)
    advance = shared.gate._advance_stop_locked

    def fail_after_commit(status):
        advance(status)
        raise ManagedNetworkGateStorageError('synthetic failure after shared commit')

    with monkeypatch.context() as fault:
        fault.setattr(shared.gate, '_advance_stop_locked', fail_after_commit)
        assert not asyncio.run(binding.check_selected_authentication(chosen)).ok
    assert not shared.gate.snapshot().blocked
    assert binding.cookie_replaced_since_launch()
    result = asyncio.run(binding.check_selected_authentication(chosen))
    assert result.code == 'recovered_restart'
    assert sends == [HOME, IDENTITY] * 2


@pytest.mark.parametrize(('line', 'complete'), [
    (b'HTTP/1.1 200', False), (b'HTTP/1.1 403 Forbidden', False),
    (b'HTTP/1.1 200 OK\r\n', True),
])
def test_http_status_requires_a_complete_line(line, complete):
    import http.client
    import io
    from pixivvault_nicegui.owned_https import _EarlyObservedHTTPResponse

    seen = []
    owner = SimpleNamespace(response_started=False,
                            _http_status_observer=lambda status, **info: seen.append((status, info['complete'])))
    fake_socket = SimpleNamespace(makefile=lambda *_: io.BufferedReader(io.BytesIO(line)))
    with _EarlyObservedHTTPResponse(fake_socket, owner=owner, method='GET') as response:
        if complete:
            assert response._read_status()[1] == 200
        else:
            with pytest.raises(http.client.BadStatusLine):
                response._read_status()
    assert seen == [(int(line[9:12]), complete)]


def test_failed_401_teardown_preserves_unknown_intent(recovery):
    from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateBusy

    binding, local, shared, saved, chosen, sends, responses, _ = recovery
    rejection = HTTPStatusRejected(401)
    rejection.gate_cleanup_errors = (ManagedNetworkGateStorageError('synthetic teardown failure'),)
    responses[HOME] = rejection
    assert not asyncio.run(binding.check_authentication(saved)).ok
    assert shared.gate.inflight_path.exists()
    with pytest.raises(ManagedNetworkGateBusy):
        shared.preview_uncertain_get_recovery()
    assert not asyncio.run(binding.check_selected_authentication(chosen)).ok
    assert sends == [HOME]
    assert local.gate.snapshot().status_code == 401


def test_stopped_selected_history_is_never_cleared(recovery, tmp_path):
    from test_fix_notice_round7_20261122 import attach_history

    binding, local, shared, _, chosen, sends, _, _ = recovery
    history = attach_history(tmp_path, shared)
    history.gate.trip(401)
    before = history.gate.path.read_bytes()
    local.gate.trip(401)
    assert not asyncio.run(binding.check_selected_authentication(chosen)).ok
    assert sends == []
    assert history.gate.path.read_bytes() == before
    assert history.gate.snapshot().status_code == 401
    assert local.gate.snapshot().status_code == 401


def test_recovery_keeps_the_legacy_gate_reader_strict(recovery):
    from pixivvault_nicegui.managed_network_stop_history_readonly import _Unverified, _read_gate_immutable
    from pixivvault_nicegui.request_notice_gates import check_request_notice_gates

    binding, local, shared, _, chosen, _, _, _ = recovery
    local.gate.trip(401)
    assert asyncio.run(binding.check_selected_authentication(chosen)).ok
    assert [state.state for state in check_request_notice_gates(local, shared).states] == ['open', 'open']
    with pytest.raises(_Unverified, match='unrecognized_gate_schema'):
        _read_gate_immutable(local.gate.path)
    with pytest.raises(_Unverified, match='unrecognized_gate_schema'):
        _read_gate_immutable(shared.gate.path)
    shared.gate.trip(401)
    assert type(shared)(shared.root).gate.snapshot().revision == 3
