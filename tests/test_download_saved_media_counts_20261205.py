
"""Count verified saved works in the unified download author table."""

import asyncio
import sqlite3
from time import perf_counter

import pytest

from pixivvault_nicegui.library_repository import ReadonlyLibraryRepository
from pixivvault_nicegui.novel_save_presentation import NovelSavePresentation
from test_legacy_failed_retry_parity import isolated_service
from test_r9_novel_preferences_retry import terminal


@pytest.mark.asyncio
@pytest.mark.parametrize('legacy', [False, True], ids=['managed-only', 'mixed-legacy'])
async def test_saved_counts_include_novel_and_ugoira_per_author(tmp_path, monkeypatch, record_property, legacy):
    path = tmp_path / 'legacy.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE works(work_id TEXT PRIMARY KEY, user_id TEXT,'
                   ' is_deleted INTEGER, content_type TEXT, title TEXT, page_count INTEGER, tags TEXT)')
        db.execute('CREATE TABLE following_users(user_id TEXT, name TEXT)')
        if legacy:
            db.executemany("INSERT INTO works VALUES(?, ?, ?, ?, '', 1, '')", [
                ('301', '91', 0, 'novel'),         # same author/work as both managed exports
                ('123', '91', 0, 'ugoira'),        # same author/work as the managed animation
                ('302', '92', 0, 'novel'),         # same numeric work, a different author
                ('124', '92', 1, 'ugoira'),        # a deleted legacy row
                ('406', None, 0, 'novel'),         # no author
            ])
    before = path.read_bytes()
    services, _, _, _ = isolated_service(tmp_path, [])
    services.library_repository = ReadonlyLibraryRepository(path, immutable=True)
    initial = {'91': 2, '92': 1} if legacy else {}
    try:
        assert services.saved_author_counts() == initial
        services.novel_fixture_source.select('301', '91')
        services.novel_fixture_source.select('302', '91')
        presenter = NovelSavePresentation(services)
        for wid, fmt, op in (('301', 'TXT', 'a'), ('301', 'EPUB', 'b'), ('302', 'TXT', 'c')):
            selected = await asyncio.to_thread(presenter.preview, wid, fmt)
            job = await asyncio.to_thread(presenter.enqueue, selected, op * 32)
            assert (await terminal(services, job.job_id)).state == 'done'
        missing_receipt = None
        for wid, fmt, op in (('123', 'frames', 'd'), ('124', 'frames', 'e'), ('123', 'gif', 'f')):
            selected = await asyncio.to_thread(services.ugoira.preview, wid, '91', fmt)
            job = await asyncio.to_thread(services.enqueue_ugoira_selection, selected, op * 32)
            final = await terminal(services, job.job_id)
            assert final.state == 'done'
            if wid == '124':
                missing_receipt = services.ugoira.root / final.result
        expected = {'91': 4, '92': 1} if legacy else {'91': 4}
        def reject_payload_read(*args, **kwargs):
            pytest.fail('a count rebuilt the whole saved media payload')

        monkeypatch.setattr(services.ugoira, '_load', reject_payload_read)
        from pixivvault_nicegui import novel_bundle_storage, novel_storage, ugoira_practical

        def safe_path(path, **kwargs):
            if path.suffix in ('.jpg', '.jpeg', '.png', '.webp'):
                pytest.fail('per-frame parent traversal')
            return real_safe_path(path, **kwargs)

        real_safe_path = ugoira_practical._safe_path
        monkeypatch.setattr(ugoira_practical, '_safe_path', safe_path)
        for module in (novel_bundle_storage, novel_storage):
            read = module._read_bounded
            def receipt_only(path, limit, *, _read=read):
                if path.suffix in ('.txt', '.epub', '.png', '.jpg'):
                    reject_payload_read(path)
                return _read(path, limit)
            monkeypatch.setattr(module, '_read_bounded', receipt_only)
        timings = []
        for _ in range(3):
            start = perf_counter()
            assert await asyncio.wait_for(asyncio.to_thread(services.saved_author_counts), 3) == expected
            timings.append(round((perf_counter() - start) * 1000, 2))
        record_property('count_elapsed_ms', ','.join(map(str, timings)))
        assert missing_receipt is not None
        completion = missing_receipt.with_name('completion.json')
        completion.rename(tmp_path / 'removed-completion.json')
        expected_after_loss = dict(expected)
        expected_after_loss['91'] -= 1
        assert await asyncio.wait_for(asyncio.to_thread(services.saved_author_counts), 3) == expected_after_loss
        assert path.read_bytes() == before
    finally:
        await asyncio.to_thread(services.close)
