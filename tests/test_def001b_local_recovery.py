"""Offline DEF-001B replay: only the local sqlite ledger and in-memory saved index."""
from threading import RLock
from types import SimpleNamespace

import pytest

from pixivvault_nicegui.saved_media_guard import CORRUPT, PENDING, VERIFIED, MediaVerificationState
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.unread_ledger import saved_completion_proof


@pytest.fixture
def replay(tmp_path):
    state = MediaVerificationState()
    entries = {}
    version = [0]
    account = ['synthetic-account']
    reader = object()
    def put(wid, status):
        version[0] += 1
        pair = f'r-{wid}', f'g-{wid}-{version[0]}'
        entries[wid] = dict(zip(('relative_receipt', 'sha256'), pair))
        state.mark('image', wid, status, generation=pair)
    def catalog(**_):
        receipts = [(e['relative_receipt'], {'work_id': w}, e['sha256']) for w, e in entries.items()
                    if state.is_verified_generation('image', w, tuple(e.values()))]
        return SimpleNamespace(revision=version[0], receipts=receipts,
                               source_pages={r['work_id']: (0,) for _, r, _ in receipts})
    writer = SimpleNamespace(_media_verification=state, catalog_snapshot_tolerant=catalog,
            _generations=SimpleNamespace(state_snapshot=lambda **_: dict(revision=version[0], entries=dict(entries)),
                                         current=lambda wid, **_: entries.get(wid)))
    svc = object.__new__(ApplicationServices)
    svc.discovery_root, svc.managed_downloads, svc.closing = tmp_path, writer, False
    svc._unread_lock = RLock()
    svc._unread_executor = svc._unread_coordinator = svc._unread_ledger = None
    svc._unread_pending, svc._unread_revision = {}, 0
    svc._verified_visual_account = lambda: (reader, account[0])
    def observe(wid):
        proof = saved_completion_proof(writer, wid, entries[wid]['relative_receipt'])
        svc._schedule_unread_future('completion', wid, proof).result(timeout=5)
    def recover():
        svc._schedule_unread_future('initialize', force=True).result(timeout=5)
    try:
        yield svc, put, observe, recover, account
    finally:
        if svc._unread_executor:
            svc._unread_executor.shutdown(wait=True)
        if svc._unread_ledger:
            svc._unread_ledger.close()


@pytest.mark.parametrize('recover_first', [False, True])
def test_delayed_baseline_keeps_first_verified_new_save(replay, recover_first):
    svc, put, observe, recover, _ = replay
    put('existing', VERIFIED)
    put('existing-pending', PENDING)
    svc._prepare_unread_baseline()
    assert svc.new_unread_snapshot() is None
    put('fresh', VERIFIED)
    if recover_first:
        put('existing-pending', VERIFIED)
        recover()
    observe('fresh')
    if not recover_first:
        assert svc.new_unread_snapshot() is None
        put('existing-pending', VERIFIED)
        recover()
    observe('existing')
    observe('existing-pending')
    observe('fresh')
    assert svc.new_unread_snapshot() == ('fresh',)


def test_without_verified_notification_no_unread_and_other_account_is_separate(replay):
    svc, put, observe, recover, account = replay
    put('old', PENDING)
    svc._prepare_unread_baseline()
    put('never-notified', VERIFIED)
    put('unverified-at-save', PENDING)
    observe('unverified-at-save')
    put('old', CORRUPT)
    put('unverified-at-save', VERIFIED)
    recover()
    assert svc.new_unread_snapshot() == ()
    account[0] = 'different-synthetic-account'
    recover()
    observe('never-notified')
    assert svc.new_unread_snapshot() == ()


def test_transient_local_ledger_open_error_preserves_pre_save_membership(replay, monkeypatch):
    from pixivvault_nicegui import unread_ledger
    svc, put, observe, recover, _ = replay
    put('existing', VERIFIED)
    with monkeypatch.context() as m:
        def locked(*_):
            raise OSError('temporary local read failure')
        m.setattr(unread_ledger, 'UnreadLedger', locked)
        svc._prepare_unread_baseline()
        assert svc.new_unread_snapshot() is None
    put('new', VERIFIED)
    recover()
    observe('new')
    observe('existing')
    assert svc.new_unread_snapshot() == ('new',)


def test_unread_fails_closed_without_readable_pre_save_index(replay, monkeypatch):
    svc, put, observe, recover, _ = replay
    put('old', PENDING)
    with monkeypatch.context() as m:
        def unavailable(**_):
            raise OSError('temporary local index failure')
        m.setattr(svc.managed_downloads._generations, 'state_snapshot', unavailable)
        svc._prepare_unread_baseline()
    put('old', VERIFIED)
    put('unknown-at-boundary', VERIFIED)
    observe('unknown-at-boundary')
    recover()
    assert svc.new_unread_snapshot() == ()


def test_pending_notification_never_uses_another_owner_boundary(replay):
    svc, put, observe, recover, account = replay
    put('old', PENDING)
    svc._prepare_unread_baseline()
    put('fresh', VERIFIED)
    observe('fresh')
    account[0] = 'different-synthetic-account'
    put('old', VERIFIED)
    recover()
    observe('fresh')
    assert svc.new_unread_snapshot() == ()
