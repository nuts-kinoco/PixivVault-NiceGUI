from time import monotonic

import pytest

from pixivvault_nicegui import external_vault_transport as wire
from pixivvault_nicegui.external_vault import VaultError
from pixivvault_nicegui.pixiv_read_client import read_deadline_scope
from test_fix_notice_round7_20261122 import linked_owners
from test_oauth_send_boundary import make_vault
from test_premium_borrow_routes import transport


FIXTURE_ACCESS = 'fixture-access'


def test_search_and_ranking_share_the_original_interval_across_transports():
    sent = []

    def request(method, url, **_):
        sent.append((method, url.split('?')[0], monotonic()))
        return wire.VaultResponse(200, {'illusts': []})

    transport(request).search(FIXTURE_ACCESS, wire.search_params('sample'))
    transport(request).ranking(FIXTURE_ACCESS)
    assert [(method, route) for method, route, _ in sent] == [
        ('GET', wire.SEARCH), ('GET', wire.RANKING),
    ]
    assert sent[1][2] - sent[0][2] >= 0.299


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
    monkeypatch.setattr(admission, '_issued', None)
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
