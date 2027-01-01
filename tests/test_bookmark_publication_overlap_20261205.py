
import asyncio
from threading import Event
from types import SimpleNamespace

import pytest

from pixivvault_nicegui import bookmark_remote_adapter
from pixivvault_nicegui.bookmark_run import VISIBILITY_ROWS
from test_batch_reverification_20261205 import batch
from test_w_dl_bookmarks_20261118 import remote


@pytest.mark.asyncio
@pytest.mark.parametrize('entry', ('refresh', 'start', 'resume'))
async def test_bookmark_entry_completes_after_overlapping_library_refresh(batch, monkeypatch, entry):
    services, reader, engine = batch
    entered, release = Event(), Event()
    reads = []

    def fetch(bound_reader, account, **routes):
        if entry != 'refresh':
            assert routes['visibilities'] == ('show',)
            assert routes['kinds'] == (('illustration',) if entry == 'resume' else ('illustration', 'novel'))
        else:
            assert not routes
        assert bound_reader is reader and account == reader._verified_identity
        reads.append(account)
        entered.set()
        assert release.wait(8)
        return SimpleNamespace(ok=True, records=())

    monkeypatch.setattr(bookmark_remote_adapter, 'fetch_all_bookmarks', fetch)
    account = reader._verified_identity
    if entry == 'resume':
        old = engine.ledger.begin_run('bookmarks', 'manual', 'illust', (VISIBILITY_ROWS['show'],),
                                     account_id=account, verified_bookmark_account=True)
        engine.ledger.set_run_state(old, 'stopped')
        action = services.resume_batch_run(old)
    elif entry == 'start':
        action = services.start_bookmark_run(('show',), expected_account=account)
    else:
        action = services.refresh_bookmark_cache()

    pending = asyncio.create_task(action)
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        prior = services.library
        assert await asyncio.wait_for(services.refresh_library_snapshot(), 5) is not prior
    finally:
        release.set()
    result = await asyncio.wait_for(pending, 8)
    if entry == 'refresh':
        assert result[0] == ()
    else:
        assert await asyncio.wait_for(asyncio.to_thread(engine.join, 6, handle=result), 7)
        run = engine.ledger.run(result.run_id)
        assert run.state == 'done', run.error_code
    assert len(reads) == 1


@pytest.mark.asyncio
async def test_late_older_bookmark_refresh_uses_newer_published_result(batch, monkeypatch):
    services, _, _ = batch
    entered, release = Event(), Event()
    older_record, newer_record = (remote(wid, author='91') for wid in ('206', '207'))

    def fetch(*_):
        if entered.is_set():
            return SimpleNamespace(ok=True, records=(newer_record,))
        entered.set()
        assert release.wait(8)
        return SimpleNamespace(ok=True, records=(older_record,))

    monkeypatch.setattr(bookmark_remote_adapter, 'fetch_all_bookmarks', fetch)
    pending = asyncio.create_task(services.refresh_bookmark_cache(return_batch_input=True))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        latest = await asyncio.wait_for(services.refresh_bookmark_cache(return_batch_input=True), 5)
        assert latest.records == (newer_record,)
    finally:
        release.set()
    completed = await asyncio.wait_for(pending, 8)
    assert completed.records == (newer_record,)
    assert services._remote_records == (newer_record,)
