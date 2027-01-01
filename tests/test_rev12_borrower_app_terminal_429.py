"""Owned borrower transport STOP checks, with only in-memory/offline wire."""

from threading import Event
from types import SimpleNamespace

import pytest

from pixivvault_nicegui import external_vault_transport as vault, request_policy
from pixivvault_nicegui.external_vault import VaultError
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped
from pixivvault_nicegui.managed_network_stop_shared_scope import ManagedUserNetworkStopGate
from pixivvault_nicegui.pixiv_read_client import _PeerRateStopped
from stage5_generated_shared_owner import generated_shared_scope
from test_shared_get_faults import fake_wire


@pytest.fixture
def offline_policy(monkeypatch):
    monkeypatch.setattr(request_policy, '_METADATA_AUTO_RATE_OBSERVED', Event())
    monkeypatch.setattr(vault, '_BORROWED_GET_ADMISSION', vault._BorrowedGetPacer())
    settings = lambda: SimpleNamespace(retry_limit=3, rate_limit_wait_seconds=5.0)
    return request_policy.RequestRetryPolicy(settings)


def transport(scope, policy):
    wire = vault.ShaftTransport(vault.UrlopenVaultRequest(), local_constants=object())
    wire.bind_shared_pixiv_stop(scope)
    wire.bind_premium_authorization(lambda: None)
    wire.bind_request_budget(lambda *_args: None)
    wire.bind_process_send_admission(policy.require_new_send_open)
    observe = getattr(wire, 'bind_borrowed_app_rate_stop', None)
    if observe is not None:
        observe(policy.observe_borrowed_app_rate_stop)
    else:
        # Exact legacy application configuration, only for the immutable-red
        # comparison while the socket layer is permanently local fakes.
        wire.set_borrowed_429_scope('account')
    return wire


def sends(state):
    return sum(part.startswith((b'GET ', b'POST ')) for part in state.sends)


def response(status, payload):
    return (f'HTTP/1.1 {status} Fixture\r\nContent-Length: {len(payload)}\r\n\r\n'.encode('ascii')
            + payload)


@pytest.mark.parametrize('route', vault.APP_READ_ROUTES)
def test_app_429_commits_stop_and_does_not_admit_other_borrower_route(tmp_path, monkeypatch, offline_policy, route):
    scope = generated_shared_scope(tmp_path)
    owner = transport(scope, offline_policy)
    peer = transport(scope, offline_policy)
    observed = []
    original = ManagedUserNetworkStopGate._record_observed_stop
    wire = fake_wire(monkeypatch, response(429, b'{}'))

    def check_before_evidence(gate, identity, error):
        if error.status_code == 429:
            observed.append((offline_policy._rate_stopped, request_policy.metadata_auto_rate_stopped(), sends(wire)))
        return original(gate, identity, error)

    monkeypatch.setattr(ManagedUserNetworkStopGate, '_record_observed_stop', check_before_evidence)

    # An ordinary caller's bounded-GET retry context is not project-wide
    # authority for this borrower route. No header contains a credential.
    parent_context = request_policy._BOUNDED_GET_RETRY.set(True)
    try:
        with owner.session_guard(lambda: True), owner.borrowed_account('local-role-a'):
            with pytest.raises(VaultError, match='pixiv-network-stopped'):
                owner._request('GET', route, {})
        assert request_policy._BOUNDED_GET_RETRY.get() is True
    finally:
        request_policy._BOUNDED_GET_RETRY.reset(parent_context)
    assert observed and all(observation == (True, True, 1) for observation in observed)
    assert sends(wire) == 1  # The attempt returning 429 started before its observation.
    with pytest.raises(ManagedNetworkStopped) as stopped:
        scope.require_allowed()
    assert stopped.value.status_code == 429
    with pytest.raises(_PeerRateStopped):
        offline_policy.require_new_send_open()
    with peer.session_guard(lambda: True), peer.borrowed_account('local-role-b'):
        with pytest.raises(VaultError, match='pixiv-network-stopped'):
            peer._request('GET', vault.SEARCH, {})
        with pytest.raises(VaultError, match='pixiv-network-stopped'):
            peer._request('POST', vault.ONLINE, {}, body=b'{}')
    assert sends(wire) == 1  # New peer/keeper sends after 429: zero.
    assert request_policy.metadata_auto_rate_stopped()
    print('already_started=1 post_429_new=0 durable=429 metadata_stop=True physical=0')


@pytest.mark.parametrize('payload', [b'{"error":"challenge"}', b'not-json'])
def test_status_already_stops_when_body_is_unavailable_or_not_an_app_result(
        tmp_path, monkeypatch, offline_policy, payload):
    scope = generated_shared_scope(tmp_path)
    owner = transport(scope, offline_policy)
    gate_before_body = []
    wire = fake_wire(monkeypatch, response(429, payload),
                     before_body=lambda: gate_before_body.append(offline_policy._rate_stopped))
    with owner.session_guard(lambda: True):
        with pytest.raises(VaultError, match='pixiv-network-stopped'):
            owner._request('GET', vault.SEARCH, {})
    assert gate_before_body and all(gate_before_body) and sends(wire) == 1
    assert request_policy.metadata_auto_rate_stopped()
    with pytest.raises(ManagedNetworkStopped) as stopped:
        scope.require_allowed()
    assert stopped.value.status_code == 429


@pytest.mark.parametrize('route,status', [(vault.SEARCH, 200), (vault.ACCOUNT, 429), (vault.ONLINE, 200)])
def test_allowed_success_and_non_pixiv_provider_result_keep_existing_behavior(tmp_path, monkeypatch, offline_policy, route, status):
    scope = generated_shared_scope(tmp_path)
    owner = transport(scope, offline_policy)
    wire = fake_wire(monkeypatch, response(status, b'{}'))
    with owner.session_guard(lambda: True):
        post = route in (vault.ACCOUNT, vault.ONLINE)
        assert owner._request('POST' if post else 'GET', route, {}, body=b'{}' if post else None).status == status
    scope.require_allowed()
    offline_policy.require_new_send_open()
    assert not request_policy.metadata_auto_rate_stopped() and sends(wire) == 1
