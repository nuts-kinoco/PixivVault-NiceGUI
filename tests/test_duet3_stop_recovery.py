"""Native bootstrap and actual recovery controls, using only synthetic HTTP."""
import asyncio
import inspect
import json
import socket
from types import SimpleNamespace

from nicegui import Client, app, core, ui
from nicegui.app.app import State
from nicegui.page import page as Page
import pytest
from starlette.requests import Request

from pixivvault_nicegui import bootstrap, managed_network_stop_gate as gates, native_startup, owned_https
from pixivvault_nicegui.managed_downloads import ManagedPixivDownloads
from pixivvault_nicegui.managed_network_stop_shared_scope import (
    _PENDING_GET_BYTES, open_existing_windows_user_stop,
)
from pixivvault_nicegui.managed_network_stop_startup import open_or_initialize_windows_user_stop
from pixivvault_nicegui.managed_network_stop_storage_binding import bind_new_native_storage
from pixivvault_nicegui.managed_ugoira import ManagedUgoiraJobs
from pixivvault_nicegui.native_profile import NativeProfileStore
from pixivvault_nicegui.request_notice_gates import check_request_notice_gates
from pixivvault_nicegui.retry_after import _path as retry_path
from pixivvault_nicegui.services import _APP_KEY
from pixivvault_nicegui.ui import stop_recovery_view
from test_bookmark_native_startup_20261130 import Wire
from test_stage5_r1_native_first_draft_shared import _stub_native
from test_stage5_r1_native_storage_binding import _cookie, _profile
from test_startup_owner_lifecycle_20261116 import isolated


@pytest.fixture
def native(isolated, monkeypatch):
    def offline(method):
        def local_only(sock, destination, *args):
            if destination[0] not in ('127.0.0.1', '::1'):
                pytest.fail('unexpected external connection')
            return method(sock, destination, *args)
        return local_only

    for key in ('connect', 'connect_ex'):
        monkeypatch.setattr(socket.socket, key, offline(getattr(socket.socket, key)))
    wire = Wire()
    monkeypatch.setattr(owned_https.OwnedHTTPSConnection, 'connect', lambda conn: wire.connect(conn))
    now = [1000., 50.]
    monkeypatch.setattr(gates, '_retry_clocks', lambda: tuple(now))
    save = isolated / 'save'
    save.mkdir()
    cookie = _cookie(isolated)
    local, roots = _profile(isolated, 'profile', cookie, save, prepare=True)
    bind_new_native_storage(local, save)
    register, recover = bootstrap.register_pages, native_startup.register_profile_recovery
    _stub_native(monkeypatch)
    monkeypatch.setattr(bootstrap, 'register_pages', register)
    monkeypatch.setattr(native_startup, 'register_profile_recovery', recover)
    monkeypatch.setattr(app, 'get', lambda *a, **kw: lambda fn: fn)
    monkeypatch.setattr(app, 'on_startup', lambda fn: None)
    monkeypatch.setattr(app, 'on_shutdown', lambda fn: None)

    def launch(action, *, default_tab=True):
        pages, panels, seen = {}, [], []
        monkeypatch.setattr(bootstrap, '_registered', False)
        monkeypatch.setattr(app.state, _APP_KEY, None, raising=False)
        monkeypatch.setattr(ui, 'page', lambda route: lambda fn: pages.setdefault(route, fn))

        class Capture(panel):
            def __init__(self, binding):
                super().__init__(binding)
                panels.append(self)

        monkeypatch.setattr(stop_recovery_view, 'StopRecoveryPanel', Capture)

        async def window():
            monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
            monkeypatch.setattr(app, '_state', State.STARTED)
            client = Client(Page('/'), request=Request(
                {'type': 'http', 'path': '/', 'headers': [], 'query_string': b''}))
            try:
                with client:
                    result = pages['/']()
                    if inspect.isawaitable(result):
                        await result
                    shell = client.pixivvault_shell
                    binding = shell.services.native_profile
                    if shell._starting():
                        await shell._finish_startup()  # Actual on-connect handler.
                        assert shell._startup.ready
                    if binding.startup_auth_task is not None:
                        await binding.startup_auth_task
                    await action(shell, binding, panels)
                    seen.append(True)
            finally:
                for p in panels:
                    p.close()
                client.delete()
                if panels:
                    shell.services.close()

        monkeypatch.setattr(ui, 'run', lambda **_: asyncio.run(window()))
        args = ['--native', '--profile-root', str(local.root)]
        assert bootstrap.main(args if default_tab else args + ['--tab', 'queue']) == 0
        assert seen == [True]

    panel = stop_recovery_view.StopRecoveryPanel
    return SimpleNamespace(launch=launch, wire=wire, now=now, local=local, cookie=cookie, roots=roots)


def files(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob('*') if p.is_file()}


async def settings(shell):
    shell.open_preferences()
    view = shell.profile_view
    await view.refresh_recovery_button()
    assert view.auth_button.visible and view.auth_button.enabled
    return view


@pytest.mark.parametrize('status', [403, 429])
@pytest.mark.parametrize('record', ['observed', 'pending', 'deferred'])
def test_a1_acknowledge_then_check_selected_auth(native, status, record):
    shared = open_or_initialize_windows_user_stop()
    gate = shared.gate
    if record != 'observed':
        gate.trip(status)
    marker = _PENDING_GET_BYTES + {
        'pending': b'', 'deferred': b'c' if status == 403 else b'q',
        'observed': b'3' if status == 403 else b'9',
    }[record]
    gate.inflight_path.write_bytes(marker)
    with gate._exclusive():
        gate._record_retry_locked(30, tuple(native.now))
    before = files(shared.root)

    async def exercise(shell, binding, panels):
        assert not panels
        assert not (await binding.check_authentication(native.cookie)).ok
        assert not (await binding.check_selected_authentication(native.cookie)).ok
        assert files(shared.root) == before and not native.wire.requests
        recovery = shell.get_recovery_view
        assert recovery.entry.enabled
        await recovery.open()
        assert recovery.confirm_button.visible and not recovery.confirm_button.enabled
        expected = f'HTTP {status}' if record == 'observed' else '結果は不明'
        assert expected in recovery.instructions.text
        await recovery.recover()
        assert files(shared.root) == before
        recovery.acknowledge.set_value(True)
        assert recovery.confirm_button.enabled
        await recovery.recover()
        archive, = shared.root.glob('acknowledged-get-*.v1')
        assert archive.read_bytes() == marker and not gate.inflight_path.exists()
        assert gate.snapshot().status_code == status and not native.wire.requests
        view = await settings(shell)
        assert not await view.check_auth()
        assert not native.wire.requests and gate.snapshot().blocked
        native.now[:] = [1031., 81.]
        native.wire.failure = 'expired'
        assert not await view.check_auth()
        assert gate.snapshot().blocked and len(native.wire.requests) == 1
        native.wire.failure = None
        assert await view.check_auth(), view.status.text
        assert len(native.wire.requests) == 3 and not gate.snapshot().blocked
        assert archive.read_bytes() == marker

    native.launch(exercise, default_tab=status == 403)


@pytest.mark.parametrize('existing', [True, False, 'stopped'])
def test_a2_enroll_then_resolve_only_exact_legacy_stop(native, existing, monkeypatch):
    source = native.roots['pixiv_download_root']
    ManagedPixivDownloads(source, None, resolve_record=lambda _: None).close()
    other = native.roots['ugoira_root']
    ManagedUgoiraJobs(other).close()  # Existing media without any old gate.
    legacy = gates.ManagedNetworkStopGate(source / '.pixivvault-network-stop.sqlite3')
    legacy.trip(429)
    with legacy._exclusive():
        legacy._record_retry_locked(30, tuple(native.now))
    original = files(source)
    wait = retry_path(legacy.path, False)
    if existing:
        owner = open_or_initialize_windows_user_stop()
        if existing == 'stopped':
            owner.gate.trip(403)
        before = files(owner.root)

    async def migrate(shell, binding, panels):
        assert not native.wire.requests
        if existing:
            assert files(owner.root) == before
        panel, = panels
        assert panel.entry.enabled
        panel.open()
        panel.open_migration()
        migration = panel.migration_view
        await migration.preview()
        assert migration.plan is None and not migration.run_button.enabled
        assert not (await binding.check_selected_authentication(native.cookie)).ok
        assert not native.wire.requests and files(source) == original
        shell.open_preferences()
        view = shell.profile_view
        previous = view.snapshot.save_parent
        await view.clear_folder()
        assert NativeProfileStore.peek(native.local.root).save_parent == previous
        assert not view.folder_button.enabled
        view.draft_parent = previous.parent
        assert not view.save()
        assert NativeProfileStore.peek(native.local.root).save_parent == previous
        assert not native.wire.requests

    async def enroll(shell, binding, panels):
        panel, = panels
        panel.open()
        panel.open_migration()
        migration = panel.migration_view
        await migration.preview()
        assert migration.plan is not None, migration.status.text
        assert not migration.run_button.enabled
        # A new wait invalidates permission to publish even after a valid preview.
        with legacy._exclusive():
            legacy._record_retry_locked(20, tuple(native.now))
        migration.confirm.set_value(True)
        await migration.execute()
        assert '待機' in migration.status.text
        assert not list(open_existing_windows_user_stop().root.glob('legacy-enrolled-*.v1'))
        native.now[:] = [1052., 102.]
        original[wait.relative_to(source)] = wait.read_bytes()
        await migration.preview()
        migration.confirm.set_value(True)
        await migration.execute()
        assert '完了' in migration.status.text and '停止' in migration.status.text
        assert open_existing_windows_user_stop().gate.snapshot().status_code == (403 if existing == 'stopped' else 429)
        if existing == 'stopped':
            assert all((owner.root / name).read_bytes() == value for name, value in before.items())
        receipt, = open_existing_windows_user_stop().root.glob('legacy-enrolled-*.v1')
        assert json.loads(receipt.read_bytes())['status'] == 429
        assert files(source) == original and not native.wire.requests

    async def confirm(shell, binding, panels):
        assert not panels and not native.wire.requests
        assert not (await binding.check_authentication(native.cookie)).ok
        view = await settings(shell)
        shared = binding.shared_network_stop_scope
        with legacy._exclusive():
            legacy._record_retry_locked(20, tuple(native.now))
        assert not await view.check_auth()
        assert not native.wire.requests
        original[wait.relative_to(source)] = wait.read_bytes()
        native.now[:] = [1073., 123.]
        native.wire.failure = 'expired'
        assert not await view.check_auth()
        assert shared.gate.snapshot().blocked
        assert not list(shared.root.glob('legacy-resolved-*.v1'))
        native.wire.failure = None
        if existing:
            with monkeypatch.context() as failure:
                from pixivvault_nicegui import managed_stop_legacy
                def full_disk(*_):
                    raise OSError('simulated disk full')
                failure.setattr(managed_stop_legacy, '_write_new', full_disk)
                assert not await view.check_auth()
                assert shared.gate.snapshot().blocked
                assert not list(shared.root.glob('legacy-resolved-*.v1'))
        assert await view.check_auth(), view.status.text
        state = shared.gate.snapshot()
        assert not state.blocked
        receipt, = shared.root.glob('legacy-resolved-*.v1')
        assert json.loads(receipt.read_bytes())['cleared_revision'] == state.revision
        assert len(native.wire.requests) == (5 if existing else 3)

    async def reopened(shell, binding, panels):
        assert not panels
        assert not binding.shared_network_stop_scope.gate.snapshot().blocked
        assert all(s.state == 'open' for s in check_request_notice_gates(binding.managed_network_stop_scope).states)
        assert (await binding.check_authentication(native.cookie)).ok
        assert native.wire.requests

    native.launch(migrate)
    native.now[:] = [1031., 81.]
    native.launch(enroll)
    native.launch(confirm, default_tab=existing)
    native.wire.requests.clear()
    native.launch(reopened)
    assert all((source / name).read_bytes() == value for name, value in original.items())
    native.wire.requests.clear()
    with legacy.path.open('r+b') as stream:
        stream.seek(72)  # SQLite reserved header byte, same identity and STOP row.
        stream.write(b'\x01')

    async def changed(shell, binding, panels):
        assert panels or binding.shared_network_stop_scope.gate.snapshot().blocked
        assert not native.wire.requests

    native.launch(changed)


def test_offline_cookie_repair_keeps_the_selected_stop_and_wait(native):
    source = native.roots['pixiv_download_root']
    ManagedPixivDownloads(source, None, resolve_record=lambda _: None).close()
    legacy = gates.ManagedNetworkStopGate(source / '.pixivvault-network-stop.sqlite3')
    legacy.trip(429)
    with legacy._exclusive():
        legacy._record_retry_locked(30, tuple(native.now))
    original = files(source)
    shared = open_or_initialize_windows_user_stop()
    before = files(shared.root)
    native.cookie.rename(native.cookie.with_suffix('.offline'))

    async def repair(shell, binding, panels):
        shell.open_preferences()
        view = shell.profile_view
        previous = view.snapshot.save_parent
        view.clear_cookie()
        assert view.save()
        await view.clear_folder()
        assert NativeProfileStore.peek(native.local.root).save_parent == previous
        assert not view.folder_button.enabled
        assert not native.wire.requests

    async def restart(shell, binding, panels):
        panel, = panels
        panel.open()
        panel.open_migration()
        await panel.migration_view.preview()
        assert '待機' in panel.migration_view.status.text
        assert files(source) == original and files(shared.root) == before
        assert not native.wire.requests

    native.launch(repair)
    native.launch(restart)


def test_formally_migrated_stop_with_existing_ungated_media(native):
    from pixivvault_nicegui.managed_stop_migration import StopMigrationService

    source = native.roots['pixiv_download_root']
    ManagedPixivDownloads(source, None, resolve_record=lambda _: None).close()
    other = native.roots['ugoira_root']
    ManagedUgoiraJobs(other).close()
    gate = gates.ManagedNetworkStopGate(source / '.pixivvault-network-stop.sqlite3')
    gate.trip(403)
    store = NativeProfileStore(native.local.root)
    try:
        service = StopMigrationService(store)
        plan = service.preview()
        assert service.execute(plan, confirmed=True).status == 'completed'
    finally:
        store.close()
    shared = open_existing_windows_user_stop()
    proof = shared.root / 'migration-record.json'
    original = proof.read_bytes(), gate.path.read_bytes()

    async def recover(shell, binding, panels):
        assert not panels and not native.wire.requests
        view = await settings(shell)
        assert await view.check_auth(), view.status.text
        assert not shared.gate.snapshot().blocked

    async def normal(shell, binding, panels):
        assert not panels and not shared.gate.snapshot().blocked
        assert (await binding.check_authentication(native.cookie)).ok

    native.launch(recover)
    native.launch(normal)
    assert (proof.read_bytes(), gate.path.read_bytes()) == original
    assert not (other / gate.path.name).exists()
