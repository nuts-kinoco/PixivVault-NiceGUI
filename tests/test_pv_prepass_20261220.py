"""PV prepass reproductions on an isolated native root; no live I/O."""
import asyncio
import os
import time
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from pixivvault_nicegui import author_storage as a
from pixivvault_nicegui import bookmark_local
from pixivvault_nicegui.author_download import Difference
from pixivvault_nicegui.batch_engine import BatchRunEngine
from pixivvault_nicegui.bookmark_run import classify_native
from pixivvault_nicegui.job_failure import JobFailure
from pixivvault_nicegui.native_profile_activation import NativeProfileActivation
from test_author_storage_20261219 import open_writer, png


def record(count=1):
    return SimpleNamespace(author_id='456', remote_id='123', kind='illustration',
                           illustration_type=0, page_count_known=True,
                           page_count=count, title='local', visibility='show')


@pytest.mark.parametrize('entry', ['save', 'clear', 'move', 'apply'])
def test_profile_switch_denied_with_empty_jobs_and_active_author_run(entry):
    engine = BatchRunEngine(SimpleNamespace(closing=False), None)
    engine.state = 'running'
    attempted = []
    services = SimpleNamespace(batch_runs=engine, jobs=None, closed=False)
    activation = NativeProfileActivation(None, SimpleNamespace(_closed=False), {})
    activation.current_services = lambda: services

    def not_reached():
        attempted.append(True)
        raise ValueError('busy profile switch tried to persist')

    result = asyncio.run(activation.save(not_reached) if entry in ('save', 'clear') else
                         activation.move_storage('unused', 0) if entry == 'move' else
                         activation.apply(None))
    assert (result[0] if isinstance(result, tuple) else result) == 'jobs_busy'
    assert engine.active and not attempted


def test_reserving_idle_before_switch_refuses_new_batch_and_releases():
    engine = BatchRunEngine(SimpleNamespace(closing=False), None)
    with engine.reserve_idle_for_profile() as held:
        assert held and not engine.active
        with pytest.raises(RuntimeError, match='save destination is changing'):
            engine.start(('456',))
        with engine.reserve_idle_for_profile() as held_again:
            assert not held_again
    with engine.reserve_idle_for_profile() as held:
        assert held


@pytest.mark.parametrize('layout,nested', [('direct', False), ('direct', True), ('link', False), ('link', True)])
def test_legacy_master_artwork_is_mirrored_locally(tmp_path, layout, nested):
    writer = open_writer(tmp_path, settings={'bookmark_download_mode': layout})
    try:
        storage = writer.author_storage
        master = tmp_path / 'legacy(456)'
        if nested:
            master /= 'local(123)'
        master.mkdir(parents=True)
        source1 = master / ('123_p0.png' if nested else 'local(123)_1.png')
        source2 = master / ('123_p1.png' if nested else 'local(123)_2.png')
        source1.write_bytes(png())
        source2.write_bytes(png())
        row, = classify_local(storage, 2)
        assert not row.eligible and row.local_projection == layout
        bookmark_local.project(storage, account='11', aid='456', wid='123', count=2, layout=layout,
                               check=lambda: None)
        star = tmp_path / '☆ブックマーク(11)'
        assert {sum(1 for path in star.rglob('*.png') if path.samefile(source))
                for source in (source1, source2)} == {1}
        row, = classify_local(storage, 2)
        assert not row.eligible and row.local_projection is None and row.difference is Difference.SKIPPED
        bookmark_local.project(storage, account='11', aid='456', wid='123', count=2, layout=layout,
                               check=lambda: None)
        assert len(list(star.rglob('*.png'))) == 2 and writer.client.count == 0
        assert storage.existing('456', '123', 'local', 2) is Difference.SKIPPED
    finally:
        writer.close()


def classify_local(storage, count=1):
    storage.services.managed_downloads = storage.writer
    return classify_native([record(count)], storage.services)


@pytest.mark.parametrize('layout', ['direct', 'link'])
def test_legacy_star_requires_account_author_and_all_pages(tmp_path, layout):
    writer = open_writer(tmp_path, settings={'bookmark_download_mode': layout})
    try:
        storage = writer.author_storage
        wrong_account = tmp_path / '☆ブックマーク(12)'
        wrong_account.mkdir()
        (wrong_account / 'legacy(456)_local(123).png').write_bytes(png())
        star = tmp_path / '☆ブックマーク(11)'
        star.mkdir()
        (star / 'other(789)_local(123).png').write_bytes(png())
        row, = classify_local(storage)
        assert row.eligible  # unrelated account or author is not local evidence
        target = star / 'legacy(456)_local(123)_1.png'
        target.write_bytes(png())
        row, = classify_local(storage, 2)
        assert not row.eligible and row.difference is Difference.UNKNOWN
        (star / 'legacy(456)_local(123)_2.png').write_bytes(png())
        row, = classify_local(storage, 2)
        assert not row.eligible and row.difference is Difference.SKIPPED
        assert writer.client.count == 0 and target.read_bytes() == png()
    finally:
        writer.close()


def test_noncolliding_old_stage_cleanup_has_a_file_identity(tmp_path):
    writer = open_writer(tmp_path)
    ledger = writer.author_storage.ledger
    unowned = ledger / ('a' * 32 + '.part')
    unowned.write_bytes(b'old unattributed')
    eligible = ledger / ('b' * 32 + '.part')
    replaced = ledger / ('c' * 32 + '.part')
    for path in (eligible, replaced):
        with path.open('xb') as f:
            writer.author_storage._record_stage(path, '456', a.AuthorStorage._stage_identity(os.fstat(f.fileno())))
            f.write(b'owned stage bytes')
    replaced.rename(ledger / 'unrelated-preserved.bin')
    replaced.write_bytes(b'external replacement')
    for path in (eligible, replaced, eligible.with_suffix('.stage'), replaced.with_suffix('.stage')):
        past = time.time_ns() - a._STAGE_STALE_NS - 10_000_000
        os.utime(path, ns=(past, past))
    writer.close()

    reopened = open_writer(tmp_path)
    try:
        assert not eligible.exists() and not eligible.with_suffix('.stage').exists()
        assert unowned.read_bytes() == b'old unattributed'
        assert replaced.read_bytes() == b'external replacement'
        assert replaced.with_suffix('.stage').exists()
    finally:
        reopened.close()


def test_unsettled_one_author_preserves_zip_and_pending_unrelated_is_visible(tmp_path):
    writer = open_writer(tmp_path)
    pending = writer.author_storage.ledger / '456.pending'
    for aid in ('456', '789'):
        zip_path = tmp_path / f'master({aid}).zip'
        with ZipFile(zip_path, 'w') as z:
            z.writestr(f'作品({aid}7).png', png())
    blocked_path = tmp_path / 'master(456).zip'
    a._json(pending, dict(name=blocked_path.name, old=blocked_path.name,
                          before='a' * 64, after='b' * 64, index={}))
    before = {p: p.read_bytes() for p in (pending, blocked_path)}
    writer.close()

    reopened = open_writer(tmp_path)
    try:
        storage = reopened.author_storage
        assert storage.author_held('456') and not storage.author_held('789')
        assert storage.existing('456', '4567', '作品', 1) is Difference.UNKNOWN
        assert [row[1]['work_id'] for row in storage.discover(())] == ['7897']
        with pytest.raises(JobFailure) as held:
            storage.publish('456', 'master', {}, lambda: None)
        assert held.value.reason_code == 'author_zip_unsettled'
        assert '保留' in storage.warnings['456']
        assert all(p.read_bytes() == b for p, b in before.items())
    finally:
        reopened.close()
