from time import monotonic

import pytest

from pixivvault_nicegui import external_vault_transport as wire
from pixivvault_nicegui.external_vault import VaultError
from pixivvault_nicegui.pixiv_read_client import read_deadline_scope
from test_fix_notice_round7_20261122 import linked_owners
from test_oauth_send_boundary import make_vault
from test_premium_borrow_routes import transport


FIXTURE_ACCESS = 'fixture-access'


def test_search_ranking_and_author_share_the_original_interval_across_transports():
    sent = []

    def request(method, url, **_):
        sent.append((method, url.split('?')[0], monotonic()))
        return wire.VaultResponse(200, {'illusts': []})

    transport(request).search(FIXTURE_ACCESS, wire.search_params('sample'))
    transport(request).ranking(FIXTURE_ACCESS)
    transport(request).user_illusts(FIXTURE_ACCESS, user_id='7')
    assert [(method, route) for method, route, _ in sent] == [
        ('GET', wire.SEARCH), ('GET', wire.RANKING), ('GET', wire.USER_ILLUSTS),
    ]
    assert all(later[2] - earlier[2] >= 0.299 for earlier, later in zip(sent, sent[1:]))


def test_borrowed_wait_does_not_send_after_read_deadline():
    sent = []

    def request(method, url, **_):
        sent.append(url.split('?')[0])
        return wire.VaultResponse(200, {'illusts': []})

    shaft = transport(request)
    shaft.ranking(FIXTURE_ACCESS)
    with read_deadline_scope(monotonic() + 0.1):
        with pytest.raises(VaultError, match='read-deadline'):
            shaft.search(FIXTURE_ACCESS, wire.search_params('sample'))
    assert sent == [wire.RANKING]


def test_unsent_deadline_does_not_count_as_a_borrowed_account_failure(tmp_path, monkeypatch):
    vault, request, shared = make_vault(tmp_path, [
        wire.VaultResponse(200, {
            'account': {'access_token': FIXTURE_ACCESS, 'user': {'id': 99}},
            'expiresAt': 4600000,
        }),
        wire.VaultResponse(200, {'illusts': []}),
        wire.VaultResponse(200, {'illusts': []}),
    ])
    try:
        vault.refresh(1)
        vault.ranking()
        sent = len(request.calls)
        deadline = monotonic() + 5.0
        with read_deadline_scope(deadline):
            monkeypatch.setattr(wire._BORROWED_GET_ADMISSION, 'clock', lambda: deadline)
            with pytest.raises(VaultError, match='read-deadline'):
                vault.search('sample')
        assert len(request.calls) == sent
        assert vault.status()['slots'][0]['failures'] == 0
        assert shared.preview_uncertain_get_recovery() is None
    finally:
        vault.close()


def test_session_cancel_during_borrow_interval_closes_unsent_intent(tmp_path, monkeypatch):
    _, shared, _ = linked_owners(tmp_path)
    now = [monotonic()]
    cancelled = False
    waits = []
    sent = []

    def sleep(seconds):
        nonlocal cancelled
        waits.append(seconds)
        now[0] += seconds
        cancelled = True

    def network_fixture(self, method, url, *, observe_send, **_):
        observe_send()
        sent.append(url.split('?')[0])
        return wire.VaultResponse(200, {'illusts': []})

    admission = wire._BORROWED_GET_ADMISSION
    monkeypatch.setattr(admission, 'clock', lambda: now[0])
    monkeypatch.setattr(admission, '_next', None)
    monkeypatch.setattr(admission, 'sleep', sleep)
    monkeypatch.setattr(wire.UrlopenVaultRequest, 'fenced_request', network_fixture)
    shaft = transport(wire.UrlopenVaultRequest())
    shaft.bind_shared_pixiv_stop(shared)
    shaft.bind_premium_authorization(lambda: None)

    with shaft.session_guard(lambda: not cancelled):
        shaft.ranking(FIXTURE_ACCESS)
        with pytest.raises(VaultError, match='stale-session'):
            shaft.search(FIXTURE_ACCESS, wire.search_params('sample'))
    assert len(waits) == 1
    assert sent == [wire.RANKING]
    assert shared.preview_uncertain_get_recovery() is None

    now[0] += 0.3
    with shaft.session_guard(lambda: True):
        shaft.search(FIXTURE_ACCESS, wire.search_params('sample'))
    assert sent == [wire.RANKING, wire.SEARCH]


def test_shutdown_during_borrow_interval_never_enters_the_shared_gate(tmp_path, monkeypatch):
    vault, request, shared = make_vault(tmp_path, [
        wire.VaultResponse(200, {
            'account': {'access_token': FIXTURE_ACCESS, 'user': {'id': 99}},
            'expiresAt': 4600000,
        }),
        wire.VaultResponse(200, {'illusts': []}),
    ])
    admission = wire._BORROWED_GET_ADMISSION
    now = [monotonic()]
    waits = []
    original_request = type(shared.gate).request
    gate_entries = []

    def shutdown_during_wait(seconds):
        assert not shared.gate.inflight_path.exists()
        waits.append(seconds)
        vault.begin_shutdown()
        now[0] += seconds + 0.3

    def track_gate(gate, *args, **kwargs):
        gate_entries.append(gate)
        return original_request(gate, *args, **kwargs)

    try:
        monkeypatch.setattr(admission, '_next', None)
        monkeypatch.setattr(admission, 'clock', lambda: now[0])
        monkeypatch.setattr(admission, 'sleep', shutdown_during_wait)
        vault.refresh(1)
        vault.ranking()
        current = vault.root / 'CURRENT'
        before = current.read_bytes()
        monkeypatch.setattr(type(shared.gate), 'request', track_gate)
        with pytest.raises(VaultError, match='vault-closing'):
            vault.search('sample')
        assert len(waits) == 1
        assert not gate_entries
        assert current.read_bytes() == before
        assert [url.split('?')[0] for url in request.calls] == [wire.ACCOUNT, wire.RANKING]
        assert not vault.status()['oauth_review_required']
        assert shared.preview_uncertain_get_recovery() is None
    finally:
        vault.close()


def test_pacing_wait_leaves_shared_gate_free_even_if_interrupted(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    _, shared, _ = linked_owners(tmp_path)
    admission = wire._BORROWED_GET_ADMISSION
    observations = []
    sent = []

    class Interrupted(BaseException):
        pass

    def acquire_own_turn():
        with shared.gate.request():
            return True

    def interrupt_wait(_):
        observations.append(shared.gate.inflight_path.exists())
        try:
            observations.append(worker.submit(acquire_own_turn).result(timeout=2))
        except Exception as error:
            observations.append(type(error).__name__)
        raise Interrupted()

    def network_fixture(self, method, url, *, observe_send, **_):
        observe_send()
        sent.append(url.split('?')[0])
        return wire.VaultResponse(200, {'illusts': []})

    now = monotonic()
    monkeypatch.setattr(admission, '_next', None)
    monkeypatch.setattr(admission, 'clock', lambda: now)
    monkeypatch.setattr(admission, 'sleep', interrupt_wait)
    monkeypatch.setattr(wire.UrlopenVaultRequest, 'fenced_request', network_fixture)
    shaft = transport(wire.UrlopenVaultRequest())
    shaft.bind_shared_pixiv_stop(shared)
    shaft.bind_premium_authorization(lambda: None)
    with ThreadPoolExecutor(max_workers=1) as worker, shaft.session_guard(lambda: True):
        shaft.ranking(FIXTURE_ACCESS)
        with pytest.raises(Interrupted):
            shaft.search(FIXTURE_ACCESS, wire.search_params('sample'))
    assert observations == [False, True]
    assert sent == [wire.RANKING]
    assert shared.preview_uncertain_get_recovery() is None


@pytest.mark.parametrize('refusal', ['stale-session', 'read-deadline', 'pixiv-network-stopped'])
def test_serial_checkpoint_rechecks_permission_at_the_http_send(tmp_path, monkeypatch, refusal):
    from pixivvault_nicegui.request_policy import request_scope, serial_get_is_waiting

    _, shared, _ = linked_owners(tmp_path)
    checkpoints = []
    sent = []
    at_send = False
    now = monotonic()

    def wait_checkpoint():
        checkpoints.append((at_send, shared.gate.inflight_path.exists()))

    def before_send():
        if at_send and refusal == 'pixiv-network-stopped':
            raise VaultError(refusal)

    def network_fixture(self, method, url, *, observe_send, **_):
        nonlocal at_send, now
        at_send = True
        assert serial_get_is_waiting()
        if refusal == 'read-deadline':
            now += 20
        observe_send()
        sent.append(url.split('?')[0])
        return wire.VaultResponse(200, {'illusts': []})

    monkeypatch.setattr(wire.UrlopenVaultRequest, 'fenced_request', network_fixture)
    monkeypatch.setattr(wire, 'monotonic', lambda: now)
    monkeypatch.setattr('pixivvault_nicegui.request_policy.time.monotonic', lambda: now)
    shaft = transport(wire.UrlopenVaultRequest())
    shaft.bind_shared_pixiv_stop(shared)
    shaft.bind_premium_authorization(lambda: None)
    with request_scope(checkpoint=lambda: None, wait_checkpoint=wait_checkpoint, before_send=before_send):
        with shaft.session_guard(lambda: not (at_send and refusal == 'stale-session')):
            with pytest.raises(VaultError, match=refusal):
                shaft.ranking(FIXTURE_ACCESS)
    assert (False, False) in checkpoints
    if refusal != 'read-deadline':
        assert (True, True) in checkpoints
    assert sent == []
    assert shared.preview_uncertain_get_recovery() is None


def test_concurrent_borrowed_gets_keep_spacing_after_a_delayed_first_send(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    _, shared, _ = linked_owners(tmp_path)
    first_ready, second_started, allow_first_send = Event(), Event(), Event()
    sent = []
    now = [monotonic()]
    admission = wire._BORROWED_GET_ADMISSION

    def advance(seconds):
        now[0] += seconds

    def network_fixture(self, method, url, *, observe_send, **_):
        route = url.split('?')[0]
        if route == wire.RANKING:
            first_ready.set()
            assert allow_first_send.wait(3)
        assert serial_waiting()
        observe_send()
        assert not serial_waiting()
        sent.append((route, now[0]))
        return wire.VaultResponse(200, {'illusts': []})

    from pixivvault_nicegui.request_policy import serial_get_is_waiting as serial_waiting

    def read(route):
        shaft = transport(wire.UrlopenVaultRequest())
        shaft.bind_shared_pixiv_stop(shared)
        shaft.bind_premium_authorization(lambda: None)
        with shaft.session_guard(lambda: True):
            if route == wire.RANKING:
                shaft.ranking(FIXTURE_ACCESS)
            else:
                second_started.set()
                shaft.search(FIXTURE_ACCESS, wire.search_params('sample'))

    monkeypatch.setattr(admission, '_next', None)
    monkeypatch.setattr(admission, 'clock', lambda: now[0])
    monkeypatch.setattr(admission, 'sleep', advance)
    monkeypatch.setattr(wire.UrlopenVaultRequest, 'fenced_request', network_fixture)
    with ThreadPoolExecutor(max_workers=2) as worker:
        first = worker.submit(read, wire.RANKING)
        try:
            assert first_ready.wait(3)
            second = worker.submit(read, wire.SEARCH)
            assert second_started.wait(3)
            advance(0.6)
        finally:
            allow_first_send.set()
        first.result(timeout=3)
        second.result(timeout=3)
    assert [route for route, _ in sent] == [wire.RANKING, wire.SEARCH]
    assert sent[1][1] >= sent[0][1] + 0.3
    assert shared.preview_uncertain_get_recovery() is None
