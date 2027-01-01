"""Offline extension receipt adoption without cookies, real profile, UI or sockets."""
import asyncio
from contextlib import contextmanager
from dataclasses import dataclass, replace
from hashlib import sha256
import socket
from threading import RLock
from types import SimpleNamespace

import pytest

from pixivvault_nicegui import managed_network_stop_profile_scope as native_scope
from pixivvault_nicegui.extension_cookie_adoption import ExtensionCookieAdoption
from pixivvault_nicegui.extension_cookie_store import CookieCommit
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopGate, ManagedNetworkStopped
from pixivvault_nicegui.native_auth_result import NativeAuthResult
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected
from pixivvault_nicegui.services import ApplicationServices
from stage5_generated_shared_owner import generated_shared_scope


class UnexpectedSocket(BaseException):
    pass


def forbid_network(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise UnexpectedSocket()
    for name in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, name, forbidden)
    for name in ("create_connection", "getaddrinfo"):
        monkeypatch.setattr(socket, name, forbidden)


@dataclass(frozen=True)
class Selection:
    revision: int
    cookie_file: object
    root_choice: str = "unchanged-test-choice"


class MemoryProfileStore:
    def __init__(self, selection, receipt):
        self.selection = selection
        self.ledger = ((str(receipt.cookie_file), receipt.sha256, receipt.metadata_sha256,
                        receipt.profile_revision, receipt.profile_revision),)

    def snapshot(self):
        return self.selection

    @contextmanager
    def pinned_snapshot(self, *, include_adoptions=False):
        yield (self.selection, self.ledger, None) if include_adoptions else self.selection


class ProbePolicy:
    drain = False

    def require_rate_open(self):
        if self.drain:
            raise HTTPStatusRejected(429)


class ExistingReader:
    def __init__(self, local, shared):
        self._closed = False
        self._identity_lock = RLock()
        self._transport = SimpleNamespace(gate=local.gate, shared_gate=shared.gate)
        self.owner = "17"  # opaque test alias used only for equality
        self.epoch = 10

    def _identity_snapshot(self):
        return self.owner, self.epoch


class Coordinator:
    def __init__(self, store, old, reader):
        self._closed = False
        self._snapshot = old
        self._profile = store
        self._readers = [reader]
        self._identity = reader.owner
        self.lock = RLock()
        self.installed = []
        self.idle = True

    @contextmanager
    def prepare_verified_recovery(self, selected, identity, local_revision, shared_revision):
        assert identity == self._identity
        assert local_revision >= 0 and shared_revision >= 0
        if not self.idle:
            yield None
            return

        def publish():
            self._snapshot = selected
            self._readers[0].epoch += 1
            self.installed.append(selected.revision)
        yield publish


class Profile:
    def __init__(self, store, old, coordinator, local, shared):
        self.store = store
        self.launch_snapshot = old
        self._auth_profile_revision = old.revision
        self._cookie_expiry_coordinator = coordinator
        self._closed = self._applying_profile = self._recovery_restart_required = False
        self.auth_stop_required = self.auth_shared_stop_required = True
        self.managed_network_stop_scope = local
        self.shared_network_stop_scope = shared
        self.auth_retry_policy = ProbePolicy()
        self._loop = asyncio.get_running_loop()
        self.probes = self.header_checks = 0
        self.published = []
        self.on_probe = None
        self.probe_outcome = NativeAuthResult("verified")
        self.proof = ("17", 20)

    def _spawn(self, coroutine):
        return asyncio.create_task(coroutine)

    def request_cookie_check(self, *, imported):
        assert imported
        self.header_checks += 1

    async def _check_authentication_with_identity(self, path, *, publish):
        from pixivvault_nicegui.request_policy import request_checkpoint
        assert not publish
        request_checkpoint()
        self.probes += 1
        if self.on_probe is not None:
            self.on_probe()
        request_checkpoint()
        return self.probe_outcome, self.proof

    def _publish_auth(self, result, imported, *, identity):
        assert result.code == "verified" and imported and identity[0] == "17"
        self.published.append(self._auth_profile_revision)


def create_receipt(tmp_path, revision):
    folder = tmp_path / f"opaque-artifact-{revision}"
    folder.mkdir()
    path = folder / "opaque.bin"
    # These are arbitrary mock bytes, never valid cookie material, not parsed.
    material = b"local-only opaque control"
    metadata = b"no-auth-material control"
    path.write_bytes(material)
    (folder / "generation.json").write_bytes(metadata)
    return CookieCommit(True, revision, 0, len(material), path, sha256(material).hexdigest(),
                        f"opaque-{revision}", sha256(metadata).hexdigest())


def make(tmp_path, monkeypatch):
    shared = generated_shared_scope(tmp_path)
    local = SimpleNamespace(root=tmp_path, profile_identity=(1, 2),
                            gate=ManagedNetworkStopGate(tmp_path / "test-local.sqlite"))
    monkeypatch.setattr(native_scope, "_require_native_stop_owner", lambda path, owner:
                        None if (path == local.root and owner == local.profile_identity)
                        else pytest.fail("wrong local owner"))
    old = Selection(1, tmp_path / "opaque-original")
    receipt = create_receipt(tmp_path, 2)
    accepted = replace(old, revision=2, cookie_file=receipt.cookie_file)
    store = MemoryProfileStore(accepted, receipt)
    reader = ExistingReader(local, shared)
    coordinator = Coordinator(store, old, reader)
    reader._expiry_coordinator = coordinator
    profile = Profile(store, old, coordinator, local, shared)
    services = SimpleNamespace(closing=False, native_profile=profile, live_client=reader,
                               _request_retry=ProbePolicy())
    adopter = ExtensionCookieAdoption(services, profile)
    services._extension_cookie_adoption = adopter
    return services, profile, adopter, receipt, shared


async def submit(services, adopter, receipt):
    ApplicationServices._extension_cookie_received(
        services, SimpleNamespace(state="pending", saved=True, commit=receipt))
    await asyncio.sleep(0)
    if adopter._task is not None:
        await adopter._task


@pytest.mark.asyncio
async def test_same_account_active_reader_adopts_once_without_relaunch(tmp_path, monkeypatch, record_property):
    forbid_network(monkeypatch)
    services, profile, adopter, receipt, shared = make(tmp_path, monkeypatch)
    original = services.live_client
    before = (profile.managed_network_stop_scope.gate.snapshot(), shared.gate.snapshot())
    await submit(services, adopter, receipt)
    await submit(services, adopter, receipt)
    ApplicationServices._extension_cookie_received(
        services, SimpleNamespace(state="unchanged", saved=True))
    await asyncio.sleep(0)
    assert profile.probes == 1 and profile.header_checks == 0
    assert profile.published == [2] and profile._cookie_expiry_coordinator.installed == [2]
    assert services.live_client is original and original.epoch == 11
    assert profile.launch_snapshot.revision == 1
    assert profile._cookie_expiry_coordinator._snapshot == profile.store.snapshot()
    assert (profile.managed_network_stop_scope.gate.snapshot(), shared.gate.snapshot()) == before
    assert not shared.gate.inflight_path.exists()
    record_property("draft_checks", profile.probes)
    record_property("live_reader_replaced", False)
    record_property("active_revision", profile._cookie_expiry_coordinator._snapshot.revision)
    record_property("actual_network_calls", 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario,expected_probes", [
    ("wrong-account", 1), ("missing-active-proof", 0), ("ledger-missing", 0),
    ("new-generation", 1), ("unrelated-setting", 0), ("new-epoch", 1),
    ("pending-on-entry", 0), ("new-inflight", 1), ("new-403", 1),
    ("blocked-rate", 0), ("busy-reader", 1), ("auth-identity-unverified", 1),
    ("changed-receipt-hash", 0),
])
async def test_fail_closed_controls(tmp_path, monkeypatch, scenario, expected_probes):
    forbid_network(monkeypatch)
    services, profile, adopter, receipt, shared = make(tmp_path, monkeypatch)
    co = profile._cookie_expiry_coordinator
    if scenario == "wrong-account":
        profile.proof = ("18", 20)
    elif scenario == "missing-active-proof":
        services.live_client.owner = None
    elif scenario == "ledger-missing":
        profile.store.ledger = ()
    elif scenario == "new-generation":
        profile.on_probe = lambda: setattr(profile.store, "selection",
            replace(profile.store.selection, revision=3, cookie_file=tmp_path / "superseded"))
    elif scenario == "unrelated-setting":
        profile.store.selection = replace(profile.store.selection, root_choice="different")
    elif scenario == "new-epoch":
        profile.on_probe = lambda: setattr(services.live_client, "epoch", 11)
    elif scenario == "pending-on-entry":
        shared.gate.inflight_path.write_bytes(b"opaque stop intent test only")
    elif scenario == "new-inflight":
        profile.on_probe = lambda: shared.gate.inflight_path.write_bytes(b"opaque stop intent test only")
    elif scenario == "new-403":
        profile.on_probe = lambda: shared.gate.trip(403)
    elif scenario == "blocked-rate":
        services._request_retry.drain = True
    elif scenario == "busy-reader":
        co.idle = False
    elif scenario == "auth-identity-unverified":
        profile.probe_outcome = NativeAuthResult("identity_unverified")
        profile.proof = None
    elif scenario == "changed-receipt-hash":
        receipt.cookie_file.write_bytes(b"different opaque bytes")
    await submit(services, adopter, receipt)
    assert profile.probes == expected_probes and profile.header_checks == 0
    assert co.installed == profile.published == []
    assert co._snapshot == profile.launch_snapshot and profile._auth_profile_revision == 1
    if scenario in {"pending-on-entry", "new-inflight"}:
        assert shared.gate.inflight_path.read_bytes() == b"opaque stop intent test only"
    if scenario == "new-403":
        assert shared.gate.snapshot().status_code == 403
        with pytest.raises(ManagedNetworkStopped):
            shared.require_allowed()


def test_first_receipt_retains_existing_cold_profile_path():
    observed = []
    profile = SimpleNamespace(launch_snapshot=Selection(0, None),
        request_cookie_check=lambda imported: observed.append(imported))
    services = SimpleNamespace(closing=False, native_profile=profile)
    ApplicationServices._extension_cookie_received(services, SimpleNamespace(state="pending", saved=True))
    assert observed == [True]

@pytest.mark.asyncio
async def test_existing_coordinator_installs_every_live_reader_under_real_gate(tmp_path, monkeypatch):
    from http.cookiejar import CookieJar
    from pixivvault_nicegui import cookie_expiry_refresh as expiry
    from pixivvault_nicegui.managed_network_stop_shared_transport import SharedProfileStopTransport

    forbid_network(monkeypatch)
    services, profile, adopter, receipt, shared = make(tmp_path, monkeypatch)
    old = profile.launch_snapshot
    local = profile.managed_network_stop_scope

    class GeneratedTransport(SharedProfileStopTransport):
        def __init__(self):
            self.gate = local.gate
            self.shared_gate = shared.gate
            self.cookie_path = old.cookie_file

    class GeneratedReader:
        def __init__(self):
            self._closed = False
            self._transport = GeneratedTransport()
            self._identity_lock = RLock()
            self._expiry_cancel_lock = RLock()
            self._verified_identity = self._identity_owner = "17"
            self._cookie_user_id = None
            self._cookies = CookieJar()
            self._auth_epoch = 1

        def _identity_snapshot(self):
            return self._verified_identity, self._auth_epoch

        def _invalidate_identity_locked(self):
            self._auth_epoch += 1
            self._verified_identity = None

    coordinator = object.__new__(expiry.CookieExpiryCoordinator)
    coordinator._profile = profile.store
    coordinator.lock = RLock()
    coordinator._adopted = coordinator._closed = False
    coordinator._identity = "17"
    coordinator._snapshot = old
    coordinator._initial_cookie = old.cookie_file
    readers = [GeneratedReader(), GeneratedReader()]
    for reader in readers:
        reader._expiry_coordinator = coordinator
    coordinator._readers = readers
    services.live_client = readers[0]
    profile._cookie_expiry_coordinator = coordinator

    # No cookie material: only the existing install/approval ownership
    # primitive is under test; mocked parsing returns a new empty jar per reader.
    parsed = []
    def empty_parse(path):
        assert path == receipt.cookie_file
        jar = CookieJar()
        parsed.append(jar)
        return jar, None
    monkeypatch.setattr(expiry, "_read_cookies", empty_parse)
    await submit(services, adopter, receipt)
    assert profile.probes == 1 and profile.published == [2]
    assert coordinator.recognizes_renewal(profile.store.snapshot(), old.cookie_file)
    assert len(parsed) == 2 and parsed[0] is not parsed[1]
    for reader, jar in zip(readers, parsed):
        assert reader._cookies is jar and reader._verified_identity == "17"
        assert reader._auth_epoch == 2 and reader._transport.cookie_path == receipt.cookie_file
        assert reader._transport.local_generation == local.gate.snapshot().revision // 2
        assert reader._transport.shared_generation == shared.gate.snapshot().revision // 2


@pytest.mark.asyncio
async def test_two_confirmed_commits_before_dispatch_coalesce_to_latest(tmp_path, monkeypatch):
    forbid_network(monkeypatch)
    services, profile, adopter, first, _ = make(tmp_path, monkeypatch)
    latest = create_receipt(tmp_path, 3)
    profile.store.selection = replace(profile.store.selection, revision=3, cookie_file=latest.cookie_file)
    profile.store.ledger += ((str(latest.cookie_file), latest.sha256, latest.metadata_sha256, 3, 3),)
    for receipt in (first, latest):
        ApplicationServices._extension_cookie_received(
            services, SimpleNamespace(state="pending", saved=True, commit=receipt))
    await asyncio.sleep(0)
    assert adopter._task is not None
    await adopter._task
    await submit(services, adopter, first)
    assert profile.probes == 1 and profile.published == [3]
    assert profile._cookie_expiry_coordinator.installed == [3]

@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["matched", "wrong", "superseded"])
async def test_optional_presentation_hooks_have_exact_receipt_provenance(
    tmp_path, monkeypatch, outcome,
):
    forbid_network(monkeypatch)
    services, profile, adopter, receipt, _ = make(tmp_path, monkeypatch)
    log = []

    def pending():
        log.append(("pending", profile.store.snapshot().revision))

    def installed(snapshot):
        assert snapshot == profile.store.snapshot() == profile._cookie_expiry_coordinator._snapshot
        log.append(("installed", snapshot.revision))

    profile._mark_extension_cookie_saved_pending = pending
    profile._mark_verified_active_cookie_snapshot = installed
    if outcome == "wrong":
        profile.proof = ("18", 20)
    elif outcome == "superseded":
        profile.store.selection = replace(profile.store.selection, revision=3)
    await submit(services, adopter, receipt)
    assert log == {
        "matched": [("pending", 2), ("installed", 2)],
        "wrong": [("pending", 2)],
        "superseded": [],
    }[outcome]
    assert profile.probes == (0 if outcome == "superseded" else 1)
    assert profile.published == ([2] if outcome == "matched" else [])

@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["invalidated", "same-id-new-epoch", "process-stop"])
async def test_late_state_after_install_does_not_publish_saved_proof(tmp_path, monkeypatch, event):
    forbid_network(monkeypatch)
    services, profile, adopter, receipt, _ = make(tmp_path, monkeypatch)
    notices = []
    profile._mark_verified_active_cookie_snapshot = lambda snapshot: notices.append(snapshot)
    actual = adopter._pin_receipt

    @contextmanager
    def late_change(current):
        with actual(current) as recheck:
            try:
                yield recheck
            finally:
                assert profile._cookie_expiry_coordinator.installed == [2]
                if event == "process-stop":
                    services._request_retry.drain = True
                else:
                    reader = services.live_client
                    with reader._identity_lock:
                        reader.epoch += 1
                        if event == "invalidated":
                            reader.owner = None
    adopter._pin_receipt = late_change
    await submit(services, adopter, receipt)
    assert profile.probes == 1 and profile.published == notices == []
    assert profile._auth_profile_revision == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["new-selection", "late-rate", "newer-active", "newer-pending"])
async def test_pending_display_survives_failed_extension_publication(tmp_path, monkeypatch, event):
    forbid_network(monkeypatch)
    services, profile, adopter, receipt, _ = make(tmp_path, monkeypatch)
    coordinator = profile._cookie_expiry_coordinator
    profile._header_cookie_saved_not_applied = False
    pending_writes = []

    def pending():
        profile._header_cookie_saved_not_applied = True
        pending_writes.append(profile.store.selection.revision)

    def apply_then_race(selected):
        assert selected == coordinator._snapshot == profile.store.selection
        assert profile._header_cookie_saved_not_applied
        profile._header_cookie_saved_not_applied = False
        if event == "late-rate":
            services._request_retry.drain = True
        else:
            newer = replace(selected, revision=3, cookie_file=tmp_path / "new-opaque")
            profile.store.selection = newer
            if event == "newer-active":
                coordinator._snapshot = newer
                profile._auth_profile_revision = newer.revision
                services.live_client.epoch += 1
            if event == "newer-pending":
                pending()
        return True

    profile._mark_extension_cookie_saved_pending = pending
    profile._mark_verified_active_cookie_snapshot = apply_then_race
    await submit(services, adopter, receipt)

    assert profile.probes == 1 and profile.published == [] and coordinator.installed == [2]
    assert profile._auth_profile_revision == (3 if event == "newer-active" else 1)
    assert profile._header_cookie_saved_not_applied == (event != "newer-active")
    assert pending_writes == {
        "new-selection": [2, 3],
        "late-rate": [2, 2],
        "newer-active": [2],
        "newer-pending": [2, 3],
    }[event]
