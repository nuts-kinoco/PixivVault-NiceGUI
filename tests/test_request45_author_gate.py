"""F-DL-04: the next work waits for the real gate behind a guarded auth GET."""

from threading import Event, current_thread
from urllib.parse import urlsplit

import pytest

from pixivvault_nicegui import job_service
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateBusy
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected
from test_legacy_failed_retry_parity import isolated_service


@pytest.mark.parametrize('outcome', ['released-then-next-work', '403-stays-stopped', 'lock-timeout'])
def test_f_dl_04_author_batch_after_held_auth(tmp_path, monkeypatch, outcome):
    services, wire, _, gate = isolated_service(tmp_path, [])
    reader = services.live_client
    engine = services.enable_batch_runs(tmp_path / 'runs')
    inventory = tuple(dict(id=wid, user_id='91', type=0, page_count=1, title='Synthetic',
                           update_date='2026-11-27') for wid in ('206', '207'))
    monkeypatch.setattr(reader, 'get_author_artworks_complete', lambda _: inventory)
    monkeypatch.setattr(reader, 'get_artwork_update_revision', lambda wid, aid: dict(
        work_id=wid, author_id=aid, illustration_type=0, page_count=1, update_date='2026-11-27'))
    wire.missing.add('/img-original/img/2026/10/01/12/00/00/206_p0.png')
    armed, entered, release, busy, finished = (Event() for _ in range(5))
    batch_thread = None
    refusals = []
    if outcome == 'lock-timeout':
        monkeypatch.setattr(job_service, '_ADMISSION_DEFER_MAX_SECONDS', 0.7)

    def held_wire(request, *args):
        if (armed.is_set() and not entered.is_set() and current_thread() is not batch_thread
                and urlsplit(request.full_url).path == '/'):
            entered.set()
            assert release.wait(10)
            if outcome == '403-stays-stopped':
                raise HTTPStatusRejected(403)
        return wire(request, *args)

    monkeypatch.setattr(reader._transport.transport, 'transport', held_wire)
    enqueue = engine.port.enqueue
    require_allowed = engine.port.require_allowed

    def queue(candidate, operation):
        nonlocal batch_thread
        batch_thread = current_thread()
        if candidate.work_id == '207':
            armed.set()
            job = enqueue(candidate, operation)
            assert entered.wait(7)
            return job
        return enqueue(candidate, operation)

    def admission():
        try:
            require_allowed()
        except ManagedNetworkGateBusy:
            busy.set()
            raise

    def progress(event):
        if event['event'] == 'run_paused':
            refusals.append(event['reason'])
        if event['event'] in ('run_paused', 'run_end'):
            finished.set()

    monkeypatch.setattr(engine.port, 'enqueue', queue)
    monkeypatch.setattr(engine.port, 'require_allowed', admission)
    engine.on_progress = progress
    handle = services.start_batch_run(('91',), account_id='99', target_type='illust')
    try:
        assert entered.wait(8)
        assert busy.wait(8), 'batch admission did not observe the held gate'
        assert not any('/206' in path for path in wire.calls)
        if outcome == 'lock-timeout':
            assert not finished.wait(1.5)
            assert not any('/206' in path for path in wire.calls)
        release.set()
        if outcome == '403-stays-stopped':
            assert finished.wait(8)
            assert gate.snapshot().status_code == 403
            calls_at_stop = list(wire.calls)
            if refusals:
                assert not engine.join(1, handle=handle)
            assert wire.calls == calls_at_stop
            if refusals:
                assert refusals == ['network_stopped']
            else:
                assert engine.ledger.run(handle.run_id).state == 'failed'
            assert not any('/206' in path for path in wire.calls)
        else:
            assert engine.join(12, handle=handle), refusals
            assert not refusals
            assert services.managed_downloads.verified_saved_receipt('207') is not None
            assert any(path.endswith('/206_p0.png') for path in wire.calls)
            assert {row.work_key: row.state for row in engine.ledger.items(handle.run_id)} == {
                '207': 'done', '206': 'error'}
    finally:
        release.set()
        services.close()


@pytest.mark.parametrize('point', ['author-start', 'listing', 'first-admission', 'enqueue'])
def test_f_dl_04_busy_with_empty_inflight_and_enqueue(tmp_path, monkeypatch, point):
    from threading import Thread
    services, wire, _, gate = isolated_service(tmp_path, [])
    reader = services.live_client
    engine = services.enable_batch_runs(tmp_path / 'runs')
    inventory = (dict(id='206', user_id='91', type=0, page_count=1, title='Synthetic',
                      update_date='2026-11-27'),)
    monkeypatch.setattr(reader, 'get_author_artworks_complete', lambda _: inventory)
    monkeypatch.setattr(reader, 'get_artwork_update_revision', lambda wid, aid: dict(
        work_id=wid, author_id=aid, illustration_type=0, page_count=1, update_date='2026-11-27'))
    entered, release, busy = Event(), Event(), Event()
    pauses = []
    operations = []
    def holder():
        with gate.request():
            entered.set()
            assert release.wait(15)
    thread = None
    def start_holder():
        nonlocal thread
        if thread is None:
            thread = Thread(target=holder)
            thread.start()
            assert entered.wait(5)
    require = engine.port.require_allowed
    def admission():
        try:
            return require()
        except ManagedNetworkGateBusy:
            busy.set()
            raise
    monkeypatch.setattr(engine.port, 'require_allowed', admission)
    if point == 'author-start':
        start_holder()
    elif point != 'first-admission':
        name = 'list_author' if point == 'listing' else 'enqueue'
        original = getattr(engine.port, name)
        def collide(*args, **kwargs):
            if point == 'enqueue':
                operations.append(args[1])
            start_holder()
            try:
                return original(*args, **kwargs)
            except ManagedNetworkGateBusy:
                busy.set()
                raise
        monkeypatch.setattr(engine.port, name, collide)
    def progress(event):
        if event['event'] == 'author_listed' and point == 'first-admission':
            start_holder()
        if event['event'] == 'run_paused':
            pauses.append(event['reason'])
    engine.on_progress = progress
    try:
        handle = services.start_batch_run(('91',), account_id='99', target_type='illust')
        assert entered.wait(8)
        assert busy.wait(8), 'real gate contention was not observed at the chosen point'
        assert not pauses
        assert not any('/206' in path for path in wire.calls)
        release.set()
        assert engine.join(15, handle=handle)
        assert not pauses
        assert engine.ledger.run(handle.run_id).state == 'done'
        if point == 'enqueue':
            assert len(operations) >= 2 and len(set(operations)) == 1
        assert services.managed_downloads.verified_saved_receipt('206') is not None
    finally:
        release.set()
        if thread is not None:
            thread.join(5)
        services.close()
