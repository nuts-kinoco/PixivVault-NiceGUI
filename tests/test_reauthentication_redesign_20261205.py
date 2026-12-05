"""Bounded, synthetic reproductions of the round-two batch review."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from inspect import isawaitable
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from pixivvault_nicegui.account_scope import AccountMismatch, AccountScope, observed_account
from pixivvault_nicegui.bookmark_run import VISIBILITY_ROWS
from pixivvault_nicegui.job_service import JobCancelled, JobRequestPaused
from pixivvault_nicegui.pixiv_read_client import AuthenticationMissing
from pixivvault_nicegui.request_policy import request_checkpoint, request_scope
from test_batch_reverification_20261205 import PausedProof, batch
from test_w_dl_screen_20261118 import finish, make


async def invoke(action):
    result = action()
    return await result if isawaitable(result) else result


@pytest.mark.parametrize('action', ['resume', 'stop', 'shutdown'])
def test_paused_identity_probe_leaves_controls_and_reader_free(batch, monkeypatch, action):
    services, reader, engine = batch
    account = reader._verified_identity
    with engine._cond:
        handle, _ = engine._begin(('91',), 'authors', 'manual', 'illust', account_id=account)
    assert engine.pause(handle)
    paused, parked, release = Event(), Event(), Event()
    get = reader._get

    def at_home(kind, url, **kw):
        if kind == 'home' and not release.is_set():
            paused.set()
            request_checkpoint()
        return get(kind, url, **kw)

    def park():
        if paused.is_set():
            parked.set()
            assert release.wait(4)

    def interrupt():
        if paused.is_set():
            raise JobRequestPaused()

    def reauthenticate():
        with request_scope(checkpoint=park, wait_checkpoint=interrupt):
            return reader.verify_identity()

    monkeypatch.setattr(reader, '_get', at_home)
    control = {'resume': lambda: engine.resume(handle), 'stop': lambda: engine.stop(handle),
               'shutdown': lambda: engine._shutdown(0.5)}[action]
    with ThreadPoolExecutor(max_workers=2) as workers:
        auth = workers.submit(reauthenticate)
        try:
            assert parked.wait(2)
            acquired = reader._identity_lock.acquire(blocking=False)
            if acquired:
                reader._identity_lock.release()
            assert acquired, 'parked authentication owns the reader lock'
            assert workers.submit(control).result(timeout=1)
        finally:
            paused.clear()
            release.set()
        assert auth.result(timeout=2) == account


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['bookmark', 'id'])
async def test_tick_preserves_existing_run_while_reader_proves_same_account(tmp_path, batch, monkeypatch, mode):
    _, reader, _ = batch
    (tmp_path / 'ui').mkdir()
    ui_services, client, view = make(tmp_path / 'ui', hold=True)
    account = reader._verified_identity
    ui_services.live_client = reader
    ui_services.port.verify_run_account = lambda _account: None
    kind = 'bookmarks' if mode == 'bookmark' else 'authors'
    row = VISIBILITY_ROWS['show'] if mode == 'bookmark' else '91'
    view.mode = 'bookmark' if mode == 'bookmark' else 'followed'
    engine = ui_services.engine
    with engine._cond:
        handle, _ = engine._begin((row,), kind, 'manual', 'illust', account_id=account,
                                 verified_bookmark_account=kind == 'bookmarks')
    view._adopt_active_run(handle)
    view.sync_engine()
    progress = view.progress
    proof = PausedProof(reader, monkeypatch)
    verifying = asyncio.create_task(asyncio.to_thread(reader.verify_identity))
    try:
        assert await asyncio.to_thread(proof.entered.wait, 2)
        view.tick()
        assert view._displayed_handle == handle and view.progress is progress and view.running
    finally:
        proof.release.set()
        await asyncio.wait_for(verifying, 3)
        finish(ui_services, client)


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['start', 'discard'])
async def test_start_and_discard_leave_ui_loop_free(tmp_path, monkeypatch, action):
    services, client, view = make(tmp_path)
    fired, started, release = Event(), Event(), Event()
    loop = asyncio.get_running_loop()

    def slow(*args, **kwargs):
        started.set()
        loop.call_soon_threadsafe(fired.set)
        assert release.wait(1.0)
        return None

    try:
        if action == 'start':
            view.set_query('91')
            assert view.pick_from_id()
            monkeypatch.setattr(services, 'start_batch_run', slow)
            call = view.run
        else:
            view.resumable = SimpleNamespace(account_id=services.live_client._verified_identity, handle=object())
            monkeypatch.setattr(services, 'discard_batch_run', slow)
            call = view.discard_interrupted

        def release_when_loop_runs():
            if fired.wait(0.6):
                release.set()

        controller = Thread(target=release_when_loop_runs, daemon=True)
        controller.start()
        assert await asyncio.wait_for(invoke(call), 2)
        assert started.is_set() and release.is_set()
    finally:
        release.set()
        finish(services, client)


@pytest.mark.asyncio
@pytest.mark.parametrize('continuation', [False, True])
async def test_bookmark_refresh_can_publish_same_reader_while_reverification_runs(batch, monkeypatch, continuation):
    services, reader, _ = batch
    from pixivvault_nicegui import bookmark_remote_adapter
    account = reader._verified_identity
    verify = reader.verify_identity
    completed_listing = Event()
    proof = PausedProof(reader, monkeypatch)
    proof.release.set()
    thread = None

    def fetch(bound_reader, identity):
        nonlocal thread
        assert bound_reader is reader and identity == account
        proof.entered.clear()
        proof.release.clear()
        thread = Thread(target=verify, daemon=True)
        thread.start()
        assert proof.entered.wait(2)
        completed_listing.set()
        return SimpleNamespace(ok=True, records=())

    monkeypatch.setattr(bookmark_remote_adapter, 'fetch_all_bookmarks', fetch)
    try:
        result = await asyncio.wait_for(services.refresh_bookmark_cache(
            expected_account=account, return_batch_input=True,
            _verified_scope=AccountScope(account, reader) if continuation else None), 3)
        assert completed_listing.is_set() and result.scope.account_id == account
    finally:
        proof.release.set()
        if thread is not None:
            thread.join(2)
            assert not thread.is_alive()


@pytest.mark.asyncio
@pytest.mark.parametrize('when', ['before', 'after'])
async def test_resume_hands_off_bookmark_run_during_same_reader_reverification(tmp_path, batch, monkeypatch, when):
    _, reader, _ = batch
    (tmp_path / 'ui').mkdir()
    ui_services, client, view = make(tmp_path / 'ui', hold=True)
    ui_services.live_client = reader
    ui_services.port.verify_run_account = lambda _account: None
    account = reader._verified_identity
    view.mode = 'bookmark'
    engine = ui_services.engine
    row = VISIBILITY_ROWS['show']
    handle = engine.ledger.begin_run('bookmarks', 'manual', 'illust', (row,), account_id=account,
                                     verified_bookmark_account=True)
    engine.ledger.set_run_state(handle, 'stopped')
    view.refresh_resumable()
    assert view.resumable is not None
    proof = PausedProof(reader, monkeypatch)
    verifying = None

    async def enter_probe():
        nonlocal verifying
        verifying = asyncio.create_task(asyncio.to_thread(reader.verify_identity))
        assert await asyncio.to_thread(proof.entered.wait, 2)

    async def resume(_handle):
        with engine._cond:
            resumed, _ = engine._begin((row,), 'bookmarks', 'manual', 'illust', account_id=account,
                                      verified_bookmark_account=True, resume_from=_handle)
        if when == 'after':
            await enter_probe()
        return resumed

    monkeypatch.setattr(ui_services, 'resume_batch_run', resume)
    try:
        if when == 'before':
            await enter_probe()
        assert await asyncio.wait_for(view.resume_interrupted(), 3)
        assert view._displayed_handle == engine._handle and view.running
    finally:
        proof.release.set()
        if verifying is not None:
            await asyncio.wait_for(verifying, 3)
        finish(ui_services, client)

def test_known_account_change_revokes_before_extra_request(batch, monkeypatch):
    services, reader, _ = batch
    scope = AccountScope(reader._verified_identity, reader)
    entered = Event()
    get = reader._get

    def changed_account(kind, url, **kwargs):
        if kind == 'home':
            return b"""<meta id="meta-global-data" content='{"userData":{"id":"98"}}'>"""
        entered.set()
        return get(kind, url, **kwargs)

    monkeypatch.setattr(reader, '_get', changed_account)
    with ThreadPoolExecutor(max_workers=1) as workers:
        proof = workers.submit(reader.verify_identity)
        with pytest.raises(AuthenticationMissing):
            proof.result(timeout=2)
        assert not entered.is_set()
        assert observed_account(reader) is None
        with pytest.raises(AccountMismatch):
            scope.verify_current(services)


def test_stopping_engine_cancels_its_own_in_flight_identity_proof(batch, monkeypatch):
    services, reader, engine = batch
    account = reader._verified_identity
    entered, release = Event(), Event()
    get = reader._get

    def pending_home(kind, url, **kwargs):
        if kind == 'home':
            entered.set()
            while not release.wait(0.01):
                request_checkpoint()
        return get(kind, url, **kwargs)

    monkeypatch.setattr(reader, '_get', pending_home)
    handle = services.start_batch_run(('91',), account_id=account, target_type='illust')
    try:
        assert entered.wait(2)
        assert engine.stop(handle)
        assert engine.join(2, handle=handle)
        assert engine.ledger.run(handle.run_id).state == 'stopped'
    finally:
        release.set()
        assert engine.join(3, handle=handle)


def test_late_success_cannot_restore_an_invalidated_epoch(batch, monkeypatch):
    services, reader, _ = batch
    scope = AccountScope(reader._verified_identity, reader)
    entered, release = Event(), Event()
    get = reader._get

    def competing(kind, url, **kwargs):
        if kind == 'home':
            if entered.is_set():
                raise AuthenticationMissing()
            entered.set()
            assert release.wait(4)
        return get(kind, url, **kwargs)

    monkeypatch.setattr(reader, '_get', competing)
    with ThreadPoolExecutor(max_workers=2) as workers:
        old = workers.submit(reader.verify_identity)
        try:
            assert entered.wait(2)
            with pytest.raises(AuthenticationMissing):
                workers.submit(reader.verify_identity).result(timeout=2)
            assert observed_account(reader) is None
        finally:
            release.set()
        with pytest.raises(AuthenticationMissing):
            old.result(timeout=2)
        assert observed_account(reader) is None
    monkeypatch.setattr(reader, '_get', get)
    assert reader.verify_identity() == scope.account_id
    with pytest.raises(AccountMismatch):
        scope.verify_current(services)


@pytest.mark.parametrize('route', ['ugoira', 'novel', 'extension'])
def test_media_network_pause_owns_no_identity_lock(batch, monkeypatch, route):
    services, reader, _ = batch
    from pixivvault_nicegui.extension_application import ExtensionApplication
    paused, release = Event(), Event()
    get = reader._get
    pause_kind = 'novel' if route == 'novel' else 'artwork'

    def hold(kind, url, **kwargs):
        if kind == pause_kind:
            paused.set()
            request_checkpoint()
        return get(kind, url, **kwargs)

    def park():
        if paused.is_set():
            assert release.wait(3)

    monkeypatch.setattr(reader, '_get', hold)
    app = SimpleNamespace(services=services, _work_media=lambda *args: None)
    switch = dict(ugoira=lambda: reader.get_artwork_metadata_raw('123', '91'),
                  novel=lambda: reader.resolve_novel_author('301'),
                  extension=lambda: ExtensionApplication._auto_is_novel(
                      app, SimpleNamespace(job_id='synthetic'), SimpleNamespace(target_id='206'),
                      SimpleNamespace(checkpoint=lambda: None)))

    def read():
        with request_scope(checkpoint=park):
            return switch[route]()

    with ThreadPoolExecutor(max_workers=2) as workers:
        future = workers.submit(read)
        try:
            assert paused.wait(2)
            assert reader._identity_lock.acquire(blocking=False)
            reader._identity_lock.release()
            assert workers.submit(reader.require_identity).result(timeout=1) == reader._verified_identity
        finally:
            release.set()
        assert future.result(timeout=3) is not None


def test_stopping_during_enqueue_does_not_mark_pending_as_failed(batch, monkeypatch):
    services, reader, engine = batch
    enqueue = engine.port.enqueue
    started, release = Event(), Event()
    refs = []
    stop_jobs = engine.port.stop_jobs

    def stop(refs_to_stop):
        refs.extend(refs_to_stop)
        return stop_jobs(refs_to_stop)

    def interrupted(item, operation):
        if started.is_set():
            while not release.wait(0.01):
                request_checkpoint()
        else:
            accepted = enqueue(item, operation)
            started.set()
            return accepted
        raise AssertionError('stopping did not reach the second admission')

    monkeypatch.setattr(engine.port, 'enqueue', interrupted)
    monkeypatch.setattr(engine.port, 'stop_jobs', stop)
    handle = services.start_batch_run(('91',), account_id=reader._verified_identity, target_type='illust')
    try:
        assert started.wait(3)
        assert engine.stop(handle)
        assert engine.join(3, handle=handle)
        assert engine.ledger.run(handle.run_id).state == 'stopped'
        assert len(refs) == 1
        assert all(item.state != 'error' for item in engine.ledger.items(handle.run_id))
    finally:
        release.set()
        assert engine.join(3, handle=handle)


@pytest.mark.asyncio
async def test_bookmark_resume_preflight_cancels_on_shutdown(batch, monkeypatch):
    services, reader, engine = batch
    entered, cancelled = asyncio.Event(), asyncio.Event()
    row = VISIBILITY_ROWS['show']
    old = engine.ledger.begin_run('bookmarks', 'manual', 'illust', (row,), account_id=reader._verified_identity,
                                  verified_bookmark_account=True)
    engine.ledger.set_run_state(old, 'stopped')

    async def pending(**kwargs):
        kwargs['_checkpoint']()
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(services, 'refresh_bookmark_cache', pending)
    new = await asyncio.wait_for(services.resume_batch_run(old), 4)
    await asyncio.wait_for(entered.wait(), 2)
    assert await asyncio.wait_for(asyncio.to_thread(engine._shutdown, 3), 4)
    await asyncio.wait_for(cancelled.wait(), 2)
    assert engine.ledger.run(new.run_id).state == 'stopped'
    assert not engine.ledger.items(new.run_id)


def test_parallel_cookie_renewal_ignores_old_response_without_closing(tmp_path):
    from email.utils import formatdate
    from test_ag_z04_20261119 import setup, reader, fetch
    from pixivvault_nicegui.pixiv_read_client import _ReadResponse

    expiry, cookie, profile, store, coordinator = setup(tmp_path)
    client, _ = reader(cookie, coordinator, [])
    arrived = [Event(), Event()]
    release = Event()
    header = 'PHPSESSID=777_old; Domain=.pixiv.net; Path=/; Secure; Expires=' + formatdate(expiry + 3600, usegmt=True)

    def parallel(*args):
        next(event for event in arrived if not event.is_set()).set()
        assert release.wait(3)
        return _ReadResponse(b'{"error":false,"body":{}}', (header,))

    client._transport = parallel
    try:
        before = profile.snapshot().revision
        with ThreadPoolExecutor(max_workers=2) as workers:
            jobs = [workers.submit(fetch, client) for _ in range(2)]
            try:
                assert all(event.wait(2) for event in arrived)
                assert coordinator.lock.acquire(blocking=False)
                coordinator.lock.release()
            finally:
                release.set()
            for job in jobs:
                job.result(timeout=5)
        assert profile.snapshot().revision > before
        assert not coordinator._closed
        client._transport = lambda *args: _ReadResponse(b'{"error":false,"body":{}}', ())
        fetch(client)
    finally:
        client.close()
        coordinator.close()
        store.close()
        profile.close()



def test_scheduler_serializes_dispatch_without_holding_the_mutex():
    from threading import Lock
    from pixivvault_nicegui.managed_scheduler import ScheduleError, reserve_scheduler_dispatch

    services = SimpleNamespace(closing=False, _scheduler_dispatch_lock=Lock())
    entered, release, drained = Event(), Event(), Event()

    def first():
        with reserve_scheduler_dispatch(services):
            entered.set()
            assert release.wait(3)

    def shutdown():
        with reserve_scheduler_dispatch(services, shutdown=True):
            drained.set()

    with ThreadPoolExecutor(max_workers=2) as workers:
        running = workers.submit(first)
        assert entered.wait(2)
        try:
            assert services._scheduler_dispatch_lock.acquire(blocking=False)
            services._scheduler_dispatch_lock.release()
            services.closing = True
            with pytest.raises(ScheduleError):
                with reserve_scheduler_dispatch(services):
                    pytest.fail('late dispatch entered during closing')
            waiting = workers.submit(shutdown)
            assert not drained.wait(0.05)
        finally:
            release.set()
        running.result(2)
        waiting.result(2)
    assert drained.is_set()
