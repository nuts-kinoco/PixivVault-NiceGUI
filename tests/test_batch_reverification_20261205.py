
"""Same-reader reverification is neither an account switch nor a failed proof."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event

import pytest

from pixivvault_nicegui.account_scope import AccountMismatch, AccountScope, BoundSchedulerLedger, OwnedListing
from pixivvault_nicegui.batch_engine import BookmarkRunInput
from pixivvault_nicegui.following_sync import FollowingSyncStore
from pixivvault_nicegui.managed_scheduler import submit_author_batch, submit_author_media_batch
from pixivvault_nicegui.pixiv_read_client import AuthenticationMissing
from test_legacy_failed_retry_parity import isolated_service
from test_w_dl_bookmarks_20261118 import remote


@pytest.fixture
def batch(tmp_path, monkeypatch):
    services, _, _, _ = isolated_service(tmp_path, [])
    reader = services.live_client
    engine = services.enable_batch_runs(tmp_path / 'runs')
    inventory = tuple(dict(id=wid, user_id='91', type=0, page_count=1, title='Synthetic',
                           update_date='2026-11-27') for wid in ('206', '207'))
    monkeypatch.setattr(reader, 'get_author_artworks_complete', lambda _: inventory)
    monkeypatch.setattr(reader, 'get_author_artworks_with_unavailable',
                        lambda _, *, early_exit_checker=None: inventory)
    monkeypatch.setattr(reader, 'get_author_novel_ids', lambda _: ())
    monkeypatch.setattr(reader, 'get_artwork_update_revision', lambda wid, aid: {
        'work_id': wid, 'author_id': aid, 'illustration_type': 0,
        'page_count': 1, 'update_date': '2026-11-27',
    })
    try:
        yield services, reader, engine
    finally:
        services.close()


class PausedProof:
    def __init__(self, reader, monkeypatch, outcome='same-account'):
        self.entered = Event()
        self.release = Event()
        get = reader._get

        def pause(kind, url, **kwargs):
            if kind == 'home':
                self.entered.set()
                assert self.release.wait(10)
                if outcome == 'failed':
                    raise AuthenticationMissing()
                if outcome == 'different-account':
                    return b"""<meta id="meta-global-data" content='{"userData":{"id":"98"}}'>"""
            response = get(kind, url, **kwargs)
            if url.endswith('/ajax/user/extra') and outcome == 'different-account':
                return replace(response, body=b'{"error":false,"body":{"userId":"98"}}')
            return response

        monkeypatch.setattr(reader, '_get', pause)


@pytest.mark.parametrize('kind,max_in_flight', [
    ('authors', 2), ('authors', 1), ('bookmarks', 2), ('bookmarks', 1),
], ids=['authors-next-item', 'authors-status', 'bookmarks-next-item', 'bookmarks-status'])
def test_batch_keeps_first_real_job_during_worker_proof(batch, monkeypatch, kind, max_in_flight):
    services, reader, engine = batch
    account = reader._verified_identity
    engine.max_in_flight = max_in_flight
    checking = Event()
    first_work = Event()
    ended = Event()
    items = tuple(remote(wid, author='91') for wid in ('206', '207'))
    services._remote_records = items
    proof = None
    check = engine.port.verify_author_scope

    def verify(scope):
        if first_work.is_set():
            checking.set()
        return check(scope)

    def work_info(event):
        if event['event'] == 'run_end':
            ended.set()
        if event['event'] == 'work_info' and not first_work.is_set():
            if proof.entered.wait(5):
                first_work.set()

    # Arm the barrier before enqueue; the real job worker drives verify_identity.
    enqueue = engine.port.enqueue

    def enqueue_first(candidate, operation):
        nonlocal proof
        if proof is None:
            proof = PausedProof(reader, monkeypatch)
        return enqueue(candidate, operation)

    monkeypatch.setattr(engine.port, 'enqueue', enqueue_first)
    monkeypatch.setattr(engine.port, 'verify_author_scope', verify)
    engine.on_progress = work_info
    if kind == 'authors':
        handle = services.start_batch_run(('91',), account_id=account, target_type='illust')
    else:
        handle = engine.start(('show',), kind=kind, account_id=account,
                              verified_bookmark_account=True,
                              bookmarks=BookmarkRunInput(AccountScope(account, reader), items))

    try:
        assert first_work.wait(5)
        assert checking.wait(5)
        ended.wait(0.2)
    finally:
        if proof is not None:
            proof.release.set()
        assert engine.join(15, handle=handle)
    run = engine.ledger.run(handle.run_id)
    assert run.state == 'done', run.error_code
    assert all(item.state == 'done' for item in engine.ledger.items(handle.run_id))
    for wid in ('206', '207'):
        assert services.managed_downloads.verified_saved_receipt(wid) is not None


@pytest.mark.parametrize('outcome', ['same-account', 'failed', 'different-account', 'replaced-reader'])
@pytest.mark.parametrize('path', ['scope', 'run-account', 'settle'])
def test_batch_boundaries_keep_committed_account_then_reject_revocation(batch, monkeypatch, path, outcome):
    services, reader, engine = batch
    scope = AccountScope(reader._verified_identity, reader)
    call = {
        'scope': lambda: engine.port.verify_author_scope(scope),
        'run-account': lambda: engine.port.verify_run_account(scope.account_id),
        'settle': lambda: engine.port.settle('91', scope=scope),
    }[path]
    proof = PausedProof(reader, monkeypatch, outcome)
    with ThreadPoolExecutor(max_workers=2) as workers:
        verifying = workers.submit(reader.verify_identity)
        try:
            assert proof.entered.wait(5)
            workers.submit(call).result(timeout=1)
            if outcome == 'replaced-reader':
                with monkeypatch.context() as change:
                    change.setattr(services, 'live_client', None)
                    with pytest.raises(AccountMismatch):
                        workers.submit(call).result(timeout=1)
        finally:
            proof.release.set()
        if outcome in ('failed', 'different-account'):
            with pytest.raises(AuthenticationMissing):
                verifying.result(timeout=5)
        else:
            assert verifying.result(timeout=5) == scope.account_id
        if outcome in ('failed', 'different-account'):
            with pytest.raises(AccountMismatch):
                workers.submit(call).result(timeout=1)
        else:
            workers.submit(call).result(timeout=1)


@pytest.mark.parametrize('method,target', [
    ('get_author_artworks_with_unavailable', 'illust'), ('get_author_novel_ids', 'novel'),
])
def test_preview_keeps_inventory_during_worker_proof(batch, monkeypatch, method, target):
    services, reader, _ = batch
    reached = Event()
    source = getattr(reader, method)
    proof = None

    with ThreadPoolExecutor(max_workers=2) as workers:
        def listing(author_id):
            nonlocal proof
            rows = source(author_id)
            proof = PausedProof(reader, monkeypatch)
            workers.submit(reader.verify_identity)
            assert proof.entered.wait(5)
            reached.set()
            return rows

        monkeypatch.setattr(reader, method, listing)
        pending = workers.submit(services.author_media_preview_owned, '91', target)
        try:
            assert reached.wait(5)
            assert pending.result(timeout=1).author_id == '91'
        finally:
            if proof is not None:
                proof.release.set()


def test_scheduler_keeps_dispatch_after_first_real_job(batch, monkeypatch):
    services, reader, _ = batch
    proof = None
    reached = Event()
    enqueue = services.enqueue_author_media

    def enqueue_first(*args, **kwargs):
        nonlocal proof
        first = proof is None
        if first:
            proof = PausedProof(reader, monkeypatch)
        result = enqueue(*args, **kwargs)
        if first:
            assert proof.entered.wait(5)
            reached.set()
        return result

    monkeypatch.setattr(services, 'enqueue_author_media', enqueue_first)
    with ThreadPoolExecutor(max_workers=1) as workers:
        dispatch = workers.submit(submit_author_media_batch, services, ('91',), cancellation=Event())
        try:
            assert reached.wait(5)
            assert dispatch.result(timeout=3) == dict(accepted=2, deferred=0, authors=1)
        finally:
            if proof is not None:
                proof.release.set()
        assert dispatch.result(timeout=10) == dict(accepted=2, deferred=0, authors=1)


def test_illustration_scheduler_fallback_keeps_complete_inventory(batch, monkeypatch):
    services, reader, _ = batch
    original = reader.get_author_artworks_complete
    reached = Event()
    proof = None
    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as workers:
        def inventory(author_id):
            nonlocal proof
            rows = original(author_id)
            proof = PausedProof(reader, patch)
            workers.submit(reader.verify_identity)
            assert proof.entered.wait(5)
            reached.set()
            return rows

        patch.setattr(reader, 'get_author_artworks_complete', inventory)
        patch.setattr(services, 'author_media', None)
        dispatch = workers.submit(submit_author_batch, services, ('91',), cancellation=Event())
        try:
            assert reached.wait(5)
            assert dispatch.result(timeout=3) == dict(accepted=2, deferred=0, authors=1)
        finally:
            if proof is not None:
                proof.release.set()
        assert dispatch.result(timeout=10) == dict(accepted=2, deferred=0, authors=1)


@pytest.mark.parametrize('method', ['defer_work', 'resolve_deferred'])
def test_deferred_scheduler_write_uses_committed_proof(batch, monkeypatch, method):
    services, reader, _ = batch
    scope = AccountScope(reader._verified_identity, reader)
    writes = []

    class Ledger:
        def defer_work(self, **kw):
            writes.append(kw['account_id'])

        def resolve_deferred(self, author_id, work_id, *, account_id):
            writes.append(account_id)

    ledger = BoundSchedulerLedger(Ledger(), scope, services)
    proof = PausedProof(reader, monkeypatch)
    with ThreadPoolExecutor(max_workers=2) as workers:
        verification = workers.submit(reader.verify_identity)
        try:
            assert proof.entered.wait(5)
            assert not writes
            if method == 'defer_work':
                pending = workers.submit(ledger.defer_work, author_id='91', work={}, now=None)
            else:
                pending = workers.submit(ledger.resolve_deferred, '91', '206')
            pending.result(timeout=1)
        finally:
            proof.release.set()
        assert verification.result(timeout=5) == scope.account_id
        pending.result(timeout=5)
    assert writes == [scope.account_id]


@pytest.mark.parametrize('path', ['complete', 'follow-stamp', 'author-start', 'pause', 'resume', 'stop'])
def test_batch_commit_and_control_paths_use_committed_proof(tmp_path, batch, monkeypatch, path):
    services, reader, engine = batch
    scope = AccountScope(reader._verified_identity, reader)
    listing = OwnedListing(scope, '91', 'illust', ())
    with engine._cond:
        handle, _ = engine._begin(('91',), 'authors', 'manual', 'illust', account_id=scope.account_id)
    following = FollowingSyncStore(tmp_path / 'following')
    try:
        if path == 'resume':
            assert engine.pause(handle)
        call = {
            'complete': lambda: engine.ledger.complete_author(handle.run_id, '91', listing=listing),
            'follow-stamp': lambda: following.record_downloaded(scope.account_id, '91', scope=scope),
            'author-start': lambda: _attempt_other_start(services, scope.account_id),
            'pause': lambda: engine.pause(handle),
            'resume': lambda: engine.resume(handle),
            'stop': lambda: engine.stop(handle),
        }[path]
        proof = PausedProof(reader, monkeypatch)
        with ThreadPoolExecutor(max_workers=2) as workers:
            verification = workers.submit(reader.verify_identity)
            try:
                assert proof.entered.wait(5)
                pending = workers.submit(call)
                pending.result(timeout=1)
            finally:
                proof.release.set()
            assert verification.result(timeout=5) == scope.account_id
            pending.result(timeout=5)
    finally:
        following.close()


def _attempt_other_start(services, account):
    with pytest.raises(RuntimeError, match='a batch run is already active') as error:
        services.start_batch_run(('91',), account_id=account)
    assert type(error.value) is RuntimeError


@pytest.mark.asyncio
async def test_bookmark_start_keeps_same_account_after_cache_refresh(batch, monkeypatch):
    services, reader, engine = batch
    scope = AccountScope(reader._verified_identity, reader)
    proof = PausedProof(reader, monkeypatch)

    async def refresh(**kwargs):
        assert kwargs['return_batch_input']
        assert await asyncio.to_thread(proof.entered.wait, 5)
        return BookmarkRunInput(scope, ())

    monkeypatch.setattr(services, 'refresh_bookmark_cache', refresh)
    verification = asyncio.create_task(asyncio.to_thread(reader.verify_identity))
    pending = asyncio.create_task(services.start_bookmark_run(('show',), expected_account=scope.account_id))
    try:
        assert await asyncio.to_thread(proof.entered.wait, 5)
        await asyncio.wait_for(asyncio.shield(pending), timeout=1)
    finally:
        proof.release.set()
        await verification
    handle = await pending
    assert await asyncio.to_thread(engine.join, 5, handle=handle)
    assert engine.ledger.run(handle.run_id).state == 'done'
