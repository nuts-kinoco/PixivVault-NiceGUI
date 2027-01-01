"""P6 item 1: refusal-only, generated owners and an in-memory wire."""
from contextlib import contextmanager

import pytest

from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped
from pixivvault_nicegui.pixiv_read_client import AuthenticationMissing
from test_uc050_single_work_403 import assert_blocked, get, session


@pytest.mark.parametrize("kind, path", [
    ("artwork", "/ajax/illust/123"),
    ("artwork_revision", "/ajax/user/99/profile/illusts"),
    ("pages", "/ajax/illust/123/pages"),
    ("novel", "/ajax/novel/123"),
    ("ugoira_meta", "/ajax/illust/123/ugoira_meta"),
    ("identity", "/ajax/user/extra"),
])
@pytest.mark.parametrize("reason", ["unknown", "account", "auth"])
def test_unscoped_403_fences_repeated_and_other_requests(tmp_path, monkeypatch, kind, path, reason):
    """Reason labels are synthetic, not a claim about the service schema."""
    body = b'{"error":true}' if reason == "unknown" else (
        b'{"error":true,"reason":"' + reason.encode("ascii") + b'"}'
    )

    def refused(_):
        return 403, "application/json", body, {}

    def request(reader, request_kind, request_path):
        if request_kind == "artwork_revision":
            return reader.get_artwork_update_revision("123", "99")
        return get(reader, request_kind, request_path)

    with session(tmp_path, monkeypatch, refused) as (reader, local, shared, paths, _):
        with pytest.raises(ManagedNetworkStopped) as stopped:
            request(reader, kind, path)
        assert stopped.value.status_code == 403
        assert_blocked(local, shared)
        assert paths == [path]
        assert reader._verified_identity is None
        # Only after confirming durable STOP, check same and distinct requests.
        for next_kind, next_path in [(kind, path), ("pages", "/ajax/illust/124/pages")]:
            if next_kind == "artwork_revision":
                # The public revision lookup rechecks identity before transport.
                with pytest.raises(AuthenticationMissing):
                    request(reader, next_kind, next_path)
            else:
                with pytest.raises(ManagedNetworkStopped) as blocked:
                    request(reader, next_kind, next_path)
                assert blocked.value.status_code == 403
            assert_blocked(local, shared)
            assert paths == [path]


@pytest.mark.parametrize("extra", [
    {"interrupt": True}, {"truncate_headers": True}, {"interrupt_headers": True},
    {"length": 64}, {"chunked": "chunked"}, {"close_delimited": True},
])
def test_unknown_403_never_needs_body_evidence(tmp_path, monkeypatch, extra):
    def partial(_):
        return 403, "application/json", b'{"error":true}', extra

    with session(tmp_path, monkeypatch, partial) as (reader, local, shared, paths, markers):
        with pytest.raises(ManagedNetworkStopped) as stopped:
            get(reader)
        assert stopped.value.status_code == 403
        assert_blocked(local, shared)
        assert not markers
        with pytest.raises(ManagedNetworkStopped):
            get(reader, path="/ajax/illust/125/pages")
        assert len(paths) == 1


@contextmanager
def failing_stop_commit(monkeypatch, shared):
    """Fail the shared write, then a single local unlock after the real unlock."""
    from pixivvault_nicegui import managed_network_stop_gate as gates

    unlock = gates._set_stop_byte_lock
    failures = []

    def fail_commit(status):
        assert status == 403
        failures.append("commit")
        raise gates.ManagedNetworkGateStorageError("synthetic write error")

    def fail_unlock(stream, *, lock):
        unlock(stream, lock=lock)
        if not lock and failures == ["commit"] and gates._RESOURCE_AUTHORITY.get() == "local":
            failures.append("unlock")
            raise OSError("synthetic unlock failure")

    with monkeypatch.context() as patch:
        patch.setattr(gates, "_set_stop_byte_lock", fail_unlock)
        patch.setattr(shared, "_trip_locked", fail_commit)
        yield patch
    assert failures == ["commit", "unlock"]


def test_unknown_403_survives_shared_commit_and_local_unlock_failure(tmp_path, monkeypatch):
    """A storage exception is not a successful shared commit or permission to send."""
    from concurrent.futures import ThreadPoolExecutor
    from pixivvault_nicegui import managed_network_stop_gate as gates
    from pixivvault_nicegui import managed_network_stop_shared_transport as dual
    from pixivvault_nicegui.managed_network_stop_shared_scope import (
        SharedGetOutcomeUncertain, _PENDING_GET_BYTES,
    )
    from stage5_generated_shared_owner import generated_shared_scope

    dispatch = dual._dispatch_dual_stop
    entered = []

    def refuse(_):
        return 403, "application/json", b'{"error":true}', {}

    with session(tmp_path, monkeypatch, refuse) as (reader, local, shared, paths, _):
        def try_entry():
            with pytest.raises(SharedGetOutcomeUncertain):
                with shared.request():
                    pytest.fail("admitted despite a pending 403")
            return "blocked"

        def probe(*args, **kwargs):
            try:
                return dispatch(*args, **kwargs)
            finally:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    entered.append(pool.submit(try_entry).result(timeout=10))

        with failing_stop_commit(monkeypatch, shared) as patch:
            patch.setattr(dual, "_dispatch_dual_stop", probe)
            with pytest.raises(gates.ManagedNetworkGateStorageError) as fault:
                get(reader)

        assert entered == ["blocked"]
        assert any(e.authority == "local" and e.cleanup_unrecheckable
                   for e in fault.value.gate_cleanup_errors)
        assert gates.ManagedNetworkStopGate(local.path).snapshot().status_code == 403
        assert shared.inflight_path.read_bytes() == _PENDING_GET_BYTES + b"3"
        with pytest.raises(SharedGetOutcomeUncertain):
            generated_shared_scope(tmp_path).gate.snapshot()
        with pytest.raises(ManagedNetworkStopped) as blocked:
            get(reader, path="/ajax/illust/125/pages")
        assert blocked.value.status_code == 403
        assert len(paths) == 1
        assert_blocked(local, shared)


def test_unknown_403_has_already_stopped_on_late_cleanup(tmp_path, monkeypatch):
    from pixivvault_nicegui.managed_network_stop_gate import (
        ManagedNetworkGateStorageError, _attach_gate_cleanup,
    )
    from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected

    def refuse(_):
        return 403, "application/json", b'{"error":true}', {}

    with session(tmp_path, monkeypatch, refuse) as (reader, local, shared, paths, _):
        request = shared._plain_read_request
        injections = []

        @contextmanager
        def inject():
            try:
                with request():
                    yield
            except HTTPStatusRejected as error:
                assert not error.single_work_denied
                injections.append(error.status_code)
                _attach_gate_cleanup(error, ManagedNetworkGateStorageError("test unlock failure"))
                raise

        with monkeypatch.context() as patch:
            patch.setattr(shared, "_plain_read_request", inject)
            with pytest.raises(ManagedNetworkStopped) as stopped:
                get(reader)
        assert injections == [403]
        assert stopped.value.status_code == 403
        assert stopped.value.gate_cleanup_errors
        assert_blocked(local, shared)
        with pytest.raises(ManagedNetworkStopped):
            get(reader)
        assert len(paths) == 1


def test_shared_only_stops_at_first_unknown_403(tmp_path, monkeypatch):
    def refuse(_):
        return 403, "application/json", b'{"error":true}', {}

    with session(tmp_path, monkeypatch, refuse, shared_only=True) as (reader, _, shared, paths, _):
        for work in ('123', '124'):
            with pytest.raises(ManagedNetworkStopped) as stopped:
                get(reader, path=f"/ajax/illust/{work}/pages")
            assert stopped.value.status_code == shared.snapshot().status_code == 403
            assert reader._verified_identity is None
        assert paths == ['/ajax/illust/123/pages']
