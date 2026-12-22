"""Offline DEF-001B replay: only the local sqlite ledger and in-memory saved index."""
from threading import RLock
from types import SimpleNamespace

import inspect

import pytest

from pixivvault_nicegui.saved_media_guard import CORRUPT, PENDING, VERIFIED, MediaVerificationState
from pixivvault_nicegui.services import ApplicationServices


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
    def make_service():
        svc = object.__new__(ApplicationServices)
        svc.discovery_root, svc.managed_downloads, svc.closing = tmp_path, writer, False
        svc._unread_lock = RLock()
        svc._unread_executor = svc._unread_coordinator = svc._unread_ledger = None
        svc._unread_pending, svc._unread_revision = {}, 0
        svc._managed_save_revision = 0
        svc.sync_saved_tag_backfill = lambda: None
        svc._verified_visual_account = lambda: (reader, account[0])
        return svc
    svc = make_service()
    def close():
        if svc._unread_executor:
            svc._unread_executor.shutdown(wait=True)
        if svc._unread_ledger:
            svc._unread_ledger.close()
    def reopen():
        nonlocal svc
        close()
        svc = make_service()
        return svc
    def before(wid, token=None, fresh=True):
        # Same scenario runs against the old no-argument callback, for a semantic RED.
        if inspect.signature(svc._prepare_unread_baseline).parameters:
            svc._prepare_unread_baseline(wid, token or wid, 1, fresh)
        else:
            svc._prepare_unread_baseline()
    def observe(wid, token=None, outcome='done'):
        svc._managed_job_finished(SimpleNamespace(kind='pixiv-illust', job_id=token or wid, attempt=1,
            target_id=wid, result=entries[wid]['relative_receipt'] if outcome == 'done' else None,
            state=outcome))
        if svc._unread_executor:
            svc._unread_executor.submit(lambda: None).result(timeout=5)
    def recover():
        svc._schedule_unread_future('initialize', force=True).result(timeout=5)
    def settle(wid):
        pair = tuple(entries[wid].values())
        assert state.pending_generation('image', wid) == pair
        state.finish_pending('image', wid, pair, VERIFIED)
        assert state.is_verified_generation('image', wid, pair)
    try:
        yield SimpleNamespace(svc=svc, put=put, observe=observe, recover=recover, account=account,
                              settle=settle, before=before, reopen=reopen)
    finally:
        close()


@pytest.mark.parametrize('recover_first', [False, True])
def test_delayed_baseline_keeps_first_verified_new_save(replay, recover_first):
    svc, put, observe, recover = replay.svc, replay.put, replay.observe, replay.recover
    put('existing', VERIFIED)
    put('existing-pending', PENDING)
    replay.before('fresh')
    assert svc.new_unread_snapshot() is None
    put('fresh', VERIFIED)
    if recover_first:
        replay.settle('existing-pending')
        recover()
    observe('fresh')
    if not recover_first:
        assert svc.new_unread_snapshot() is None
        replay.settle('existing-pending')
        recover()
    observe('existing')
    observe('existing-pending')
    observe('fresh')
    assert svc.new_unread_snapshot() == ('fresh',)


def test_without_verified_notification_no_unread_and_other_account_is_separate(replay):
    svc, put, observe, recover, account = replay.svc, replay.put, replay.observe, replay.recover, replay.account
    put('old', PENDING)
    replay.before('unverified-at-save')
    put('never-notified', VERIFIED)
    put('unverified-at-save', PENDING)
    observe('unverified-at-save')
    put('old', CORRUPT)
    replay.settle('unverified-at-save')
    recover()
    observe('never-notified')
    observe('unverified-at-save')
    assert svc.new_unread_snapshot() == ()
    account[0] = 'different-synthetic-account'
    recover()
    observe('never-notified')
    assert svc.new_unread_snapshot() == ()


def test_transient_local_ledger_open_error_preserves_pre_save_membership(replay, monkeypatch):
    from pixivvault_nicegui import unread_ledger
    svc, put, observe, recover = replay.svc, replay.put, replay.observe, replay.recover
    put('existing', VERIFIED)
    with monkeypatch.context() as m:
        def locked(*_):
            raise OSError('temporary local read failure')
        m.setattr(unread_ledger, 'UnreadLedger', locked)
        replay.before('new')
        assert svc.new_unread_snapshot() is None
    put('new', VERIFIED)
    recover()
    observe('new')
    observe('existing')
    assert svc.new_unread_snapshot() == ('new',)


def test_unread_fails_closed_without_readable_pre_save_index(replay, monkeypatch):
    svc, put, observe, recover = replay.svc, replay.put, replay.observe, replay.recover
    put('old', PENDING)
    with monkeypatch.context() as m:
        def unavailable(**_):
            raise OSError('temporary local index failure')
        m.setattr(svc.managed_downloads._generations, 'state_snapshot', unavailable)
        m.setattr(svc.managed_downloads._generations, 'current', lambda *a, **k: unavailable())
        replay.before('unknown-at-boundary')
    put('old', VERIFIED)
    put('unknown-at-boundary', VERIFIED)
    observe('unknown-at-boundary')
    recover()
    assert svc.new_unread_snapshot() == ()


def test_pending_notification_never_uses_another_owner_boundary(replay):
    svc, put, observe, recover, account = replay.svc, replay.put, replay.observe, replay.recover, replay.account
    put('old', PENDING)
    replay.before('fresh')
    put('fresh', VERIFIED)
    observe('fresh')
    account[0] = 'different-synthetic-account'
    put('old', VERIFIED)
    recover()
    observe('fresh')
    assert svc.new_unread_snapshot() == ()


# DEF001C: each scenario drives the real service terminal observer and SQLite.
def test_def001c_baseline_keeps_unnotified_existing_adoption_and_changes(replay):
    f = replay
    f.put('old', PENDING)
    f.before('first')
    for w in ('first', 'unnotified', 'adopted'):
        f.put(w, VERIFIED)
    f.observe('first')
    f.observe('adopted', 'adopting-job')  # adoption does not enter the publication callback
    f.before('changed')
    f.put('changed', VERIFIED)
    f.observe('changed')
    f.put('changed', VERIFIED)  # newer checksum before full baseline
    f.settle('old')
    f.recover()
    for w in ('old', 'changed', 'unnotified', 'adopted', 'first'):
        f.observe(w, 'reuse-'+w)
    assert f.svc.new_unread_snapshot() == ('first',)
    assert set(f.svc._unread_ledger._conn.execute(
        'SELECT work_id FROM seen WHERE available_at IS NULL')) == {
            ('old',), ('changed',), ('unnotified',), ('adopted',)}


@pytest.mark.parametrize('outcome', ['error', 'stopped'])
def test_def001c_failed_or_cancelled_attempt_cannot_credit_reused_target(replay, outcome):
    f = replay
    f.put('old', PENDING)
    f.before('same-id', 'cancelled-job')
    f.observe('same-id', 'cancelled-job', outcome)
    f.put('same-id', VERIFIED)  # another writer; no completion here
    f.settle('old')
    f.recover()
    f.observe('same-id', 'later-reuse')
    assert f.svc.new_unread_snapshot() == ()


def test_def001c_verified_journal_survives_closed_executor_and_ledger(replay):
    f = replay
    f.put('old', PENDING)
    for w in ('first-a', 'first-b'):
        f.before(w)
        f.put(w, VERIFIED)
        f.observe(w)
    f.put('other', VERIFIED)
    f.settle('old')
    new_service = f.reopen()
    f.recover()
    assert set(new_service.new_unread_snapshot()) == {'first-a','first-b'}
    f.observe('other')
    assert set(new_service.new_unread_snapshot()) == {'first-a','first-b'}


def test_def001c_interruption_does_not_commit_half_baseline_and_reopens(replay):
    import sqlite3
    f = replay
    f.put('old', PENDING)
    f.before('first')
    f.put('first', VERIFIED)
    f.observe('first')
    root = f.svc.discovery_root / 'd2-new-unread' / 'd2-new-unread-v1.sqlite3'
    inspector = sqlite3.connect(root)
    try:
        inspector.execute("CREATE TRIGGER cut BEFORE INSERT ON seen WHEN NEW.work_id='first' "
                          "AND NEW.available_at IS NOT NULL BEGIN SELECT RAISE(ABORT,'cut'); END")
        f.settle('old')
        f.recover()
        assert inspector.execute('SELECT count(*) FROM baselines').fetchone() == (0,)
        assert inspector.execute('SELECT count(*) FROM seen').fetchone() == (0,)
        reopened = f.reopen()
        inspector.execute('DROP TRIGGER cut')
        f.recover()
        assert reopened.new_unread_snapshot() == ('first',)
        assert inspector.execute('SELECT count(*) FROM baselines').fetchone() == (1,)
        assert inspector.execute('SELECT count(*) FROM seen').fetchone() == (2,)
    finally:
        inspector.close()


def test_def001c_same_generation_pending_recheck_is_not_a_later_first_save(replay):
    f = replay
    f.put('old', PENDING)
    f.before('before-check')
    f.put('before-check', PENDING)
    f.observe('before-check')
    f.settle('before-check')  # same receipt AND checksum; only verification changes
    f.put('never-notified', VERIFIED)
    f.settle('old')
    f.recover()
    for w in ('before-check','never-notified'):
        f.observe(w, 're-save')
    assert f.svc.new_unread_snapshot() == ()


def test_def001c_preterminal_restart_is_conservative(replay):
    f = replay
    f.put('old', PENDING)
    f.before('unfinished')
    f.put('unfinished', PENDING)
    new_service = f.reopen()  # neither verification nor terminal notification was delivered
    f.settle('unfinished')
    f.settle('old')
    f.recover()
    f.observe('unfinished','reuse')
    assert new_service.new_unread_snapshot() == ()


def test_def001c_replaced_generation_not_credited_to_later_reuse(replay):
    f = replay
    f.put('old', PENDING)
    f.before('changed')
    f.put('changed', VERIFIED)
    f.observe('changed')
    f.put('changed', VERIFIED)
    f.settle('old')
    f.recover()
    f.observe('changed', 'reuse')
    assert f.svc.new_unread_snapshot() == ()


def test_def001c_pending_at_save_same_generation_never_new_even_on_reuse(replay):
    f = replay
    f.put('old', PENDING)
    f.before('pending')
    f.put('pending', PENDING)
    f.observe('pending')
    f.settle('pending')
    f.settle('old')
    f.recover()
    f.observe('pending', 'reuse')
    assert f.svc.new_unread_snapshot() == ()


def test_def001c_retry_after_cancel_can_make_actual_first_save(replay):
    f = replay
    f.put('old', PENDING)
    f.before('same', 'a')
    f.observe('same', 'a', 'stopped')
    f.before('same', 'b')
    f.put('same', VERIFIED)
    f.observe('same', 'b')
    f.settle('old')
    f.recover()
    assert f.svc.new_unread_snapshot() == ('same',)
