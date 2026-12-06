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
            assert finished.wait(8)
            assert refusals == ['network_gate_unavailable']
            assert not any('/206' in path for path in wire.calls)
            return
        release.set()
        if outcome == '403-stays-stopped':
            assert finished.wait(8)
            assert gate.snapshot().status_code == 403
            if refusals:
                assert refusals == ['network_stopped']
            else:
                assert engine.ledger.run(handle.run_id).state == 'interrupted'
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
