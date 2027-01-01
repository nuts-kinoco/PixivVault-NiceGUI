"""Windows Native restart with an old ugoira STOP, using synthetic HTTP only."""
import os
from pathlib import Path
import shutil

import pytest

from pixivvault_nicegui.fs_paths import native_io_path
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopGate
from pixivvault_nicegui.managed_network_stop_shared_scope import open_existing_windows_user_stop
from pixivvault_nicegui.managed_network_stop_startup import (
    attach_selected_histories, open_or_initialize_windows_user_stop,
)
from pixivvault_nicegui.managed_stop_legacy import LegacyStopEnrollment, evidence, reviewed
from pixivvault_nicegui.managed_stop_migration import StopMigrationService
from pixivvault_nicegui.managed_ugoira import ManagedUgoiraJobs
from pixivvault_nicegui.native_profile import NativeProfileStore
from pixivvault_nicegui.native_startup import NativeProfileBinding, _offline_folder_locked
from test_duet3_stop_recovery import isolated, native, settings


pytestmark = pytest.mark.skipif(os.name != 'nt', reason='Windows extended paths')


def old_gate(native):
    root = native.roots['ugoira_root']
    ManagedUgoiraJobs(root).close()
    return ManagedNetworkStopGate(root / '.pixivvault-network-stop.sqlite3')


def formal(native):
    store = NativeProfileStore(native.local.root)
    try:
        service = StopMigrationService(store)
        result = service.execute(service.preview(), confirmed=True)
        assert result.status == 'completed' and result.stopped
    finally:
        store.close()
    owner = open_existing_windows_user_stop()
    assert not list(owner.root.glob('legacy-enrolled-*.v1'))
    return owner


@pytest.mark.parametrize('route', ['formal', 'enroll', 'enroll-case', 'enroll-long-case'])
def test_stopped_ugoira_native_restart_and_confirmation(native, monkeypatch, route):
    gate = old_gate(native)
    gate.trip(403)
    original = gate.path.read_bytes()

    async def enroll(shell, binding, panels):
        assert len(panels) == 1 and not native.wire.requests
        service = binding.create_migration_service()
        assert isinstance(service, LegacyStopEnrollment)
        if route.endswith('case'):
            configured = service.configured_sources()
            alias = Path(str(gate.path.parent).swapcase())
            if route == 'enroll-long-case':
                alias = native_io_path(alias)
            assert alias.samefile(gate.path.parent)
            monkeypatch.setattr(service, 'configured_sources', lambda: [
                (kind, alias if kind == 'ugoira' else root) for kind, root in configured])
        result = service.execute(service.preview(), confirmed=True)
        assert result.status == 'completed' and result.stopped
        assert len(list(service.owner.root.glob('legacy-enrolled-*.v1'))) == 1

    if route == 'formal':
        formal(native)
    else:
        open_or_initialize_windows_user_stop()
        native.launch(enroll)

    async def confirm(shell, binding, panels):
        assert not panels and not native.wire.requests
        assert str(shell.services.ugoira.root) == str(native_io_path(gate.path.parent.resolve()))
        shared = binding.shared_network_stop_scope
        assert shared.gate.snapshot().status_code == 403
        if route == 'formal':
            (_, history), = shared._startup_histories
            alias = native_io_path(Path(str(gate.path.parent).swapcase()))
            record = evidence(shared, alias, history, 403)
            assert reviewed(shared, binding.managed_network_stop_scope, alias, record)
        view = await settings(shell)
        assert await view.check_auth(), view.status.text
        assert not shared.gate.snapshot().blocked and len(native.wire.requests) == 2
        assert len(list(shared.root.glob('legacy-resolved-*.v1'))) == 1

    async def reopened(shell, binding, panels):
        assert not panels and not binding.shared_network_stop_scope.gate.snapshot().blocked

    native.launch(confirm)
    native.launch(reopened)
    assert gate.path.read_bytes() == original and gate.snapshot().blocked


@pytest.mark.parametrize('damage', ['other-directory', 'corrupt', 'missing'])
def test_other_or_unproven_stop_is_not_accepted_on_restart(native, damage):
    gate = old_gate(native)
    gate.trip(403)
    owner = formal(native)
    proof = owner.root / 'migration-record.json'
    if damage == 'other-directory':
        root = gate.path.parent
        moved = root.rename(root.with_name('previous-ugoira'))
        shutil.copytree(moved, root)
        assert not moved.samefile(root)
    elif damage == 'corrupt':
        proof.write_bytes(b'{}')
    else:
        proof.rename(proof.with_suffix('.missing'))

    async def refused(shell, binding, panels):
        assert panels and not native.wire.requests
        assert not (await binding.check_selected_authentication(native.cookie)).ok
        assert not native.wire.requests and not list(owner.root.glob('legacy-resolved-*.v1'))

    native.launch(refused)
    assert owner.gate.snapshot().blocked


def test_selected_history_reuses_one_lock_across_spellings(native, monkeypatch):
    gate = old_gate(native)
    owner = open_or_initialize_windows_user_stop()
    root = gate.path.parent
    alias = Path(str(root).swapcase())
    binding = NativeProfileBinding(NativeProfileStore(native.local.root))
    binding.shared_network_stop_scope = owner
    try:
        attach_selected_histories(owner, [('ugoira', alias)])
        assert not _offline_folder_locked(binding)
        attach_selected_histories(owner, [('ugoira', native_io_path(root)), ('ugoira', root)])
        assert len(owner._startup_histories) == 1
        service = binding.create_migration_service()
        configured = service.configured_sources()
        monkeypatch.setattr(service, 'configured_sources', lambda: [
            (kind, native_io_path(path) if kind == 'ugoira' else path) for kind, path in configured])
        monkeypatch.setattr(binding, 'create_migration_service', lambda: service)
        assert not _offline_folder_locked(binding)
        gate.trip(403)
        assert _offline_folder_locked(binding)
    finally:
        binding.close()
