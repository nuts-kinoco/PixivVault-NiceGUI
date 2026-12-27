"""Recent backup must include ordinary managed downloads, without a network."""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import sqlite3
from threading import Event
from types import SimpleNamespace

from nicegui import Client, ui
import pytest

from pixivvault_nicegui import legacy_backup_history, viewer_exports
from pixivvault_nicegui.managed_download_catalog import build_managed_library
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.managed_download_view import ManagedDownloadView
from pixivvault_nicegui.ui.shell import DemoShell
from pixivvault_nicegui.ui.viewer_backup_view import ViewerBackupView
from test_managed_download_catalog import FakeWriter
from test_managed_library_refresh_20261218 import PNG, Source, managed, enqueue, completed, record
from test_w_review_bookmark_resume_20261118 import services_with_runs


async def test_download_screen_save_is_recent(managed):
    services, _, client, download, _ = managed
    with client:
        await enqueue(download, '202')
        await completed(services, 1)
    await services.refresh_library_snapshot()
    rows, errors = await services.recent_viewer_backups()
    assert not errors
    assert [row['author_id'] for row in rows] == ['91']


async def test_open_history_refreshes_pending_only_and_pins_local_thumbnail(managed, monkeypatch):
    services, source, client, download, _ = managed
    assert DemoShell._tab_available(SimpleNamespace(services=services, _starting=lambda: False), 'history')
    with client:
        await enqueue(download, '202')
        await completed(services, 1)
        view = ViewerBackupView(services)
        view.active = True
    opened = []
    monkeypatch.setattr(services, 'desktop', SimpleNamespace(open_saved=opened.append))
    reads = []
    monkeypatch.setattr(source, 'get_image_bytes', lambda url: reads.append(url) or PNG)
    with client:
        await view.refresh()
        assert [tile['author_id'] for tile in view.grid.props['tiles']] == ['91']
        row, = view.rows
        assert row['thumbnail'].startswith('/media/202/0/thumb.png?catalog=')
        assert services.images.get_versioned(row['catalog_token'], '202', 0, 'thumb').data.startswith(b'\x89PNG')
        stale = SimpleNamespace(args=dict(author_id='91', revision=view.grid.props['revision']))
        await view._open_tile(stale)
        assert len(opened) == 1 and (opened[0] / 'page-1.png').is_file()
        assert not reads
        await enqueue(download, '203')
        await completed(services, 2)
        await view.refresh()
        assert len(reads) == 1
        assert [item['work_id'] for item in view.rows] == ['203']
        await view._open_tile(stale)
        assert len(opened) == 1
        view.close()


class ScheduledSource(Source):
    def verify_identity(self):
        self._verified_identity = '12'
        return self._verified_identity

    require_identity = verify_identity

    def get_following_users_detailed(self, uid, rest):
        return () if rest == 'hide' else (dict(user_id='91', name='Synthetic', account='', profile_img=''),)

    def get_author_artworks_complete(self, aid):
        return (dict(id='202', user_id=aid, type=0, page_count=1, title='Synthetic sample 202',
                     update_date='2026-11-27'),)

    def get_author_novel_ids(self, aid):
        return ()

    def get_user_novels(self, aid, early_exit_checker=None):
        return ()

    def get_artwork_update_revision(self, wid, aid):
        return dict(work_id=wid, author_id=aid, illustration_type=0, page_count=1, update_date='2026-11-27')


async def test_periodic_check_publishes_recent_author(tmp_path):
    reader = ScheduledSource()
    services = services_with_runs(tmp_path, reader, following_sync_root=tmp_path / 'following')
    try:
        services.following_sync.sync(reader)
        services.following_sync.set_favorite('12', '91', True)
        ledger = services.enable_managed_scheduler()
        result = await asyncio.to_thread(services.dispatch_author_check, ledger, 'synthetic-slot', Event())
        assert result['accepted'] == 1, services.batch_run_ledger.runs(1)
        rows, errors = await services.recent_viewer_backups()
        assert not errors
        assert [(r['author_id'], r['work_id']) for r in rows] == [('91', '202')]
    finally:
        await asyncio.to_thread(services.close)


async def test_bookmark_run_publishes_recent_author_and_survives_restart(tmp_path):
    services = services_with_runs(tmp_path)
    try:
        handle = await services.start_bookmark_run(('show',), target_type='illust')
        assert await asyncio.to_thread(services.batch_runs.join, 12)
        assert services.batch_run_ledger.run(handle.run_id).state == 'done'
        rows, errors = await services.recent_viewer_backups()
        assert not errors
        assert [(r['author_id'], r['work_id']) for r in rows] == [('25', '99')]
    finally:
        await asyncio.to_thread(services.close)
    reopened = services_with_runs(tmp_path)
    try:
        rows, errors = await reopened.recent_viewer_backups()
        assert not errors and [r['author_id'] for r in rows] == ['25']
        assert not reopened.live_client.calls
    finally:
        await asyncio.to_thread(reopened.close)


def old_library(tmp_path, works, *, missing=()):
    old = tmp_path / 'old'
    old.mkdir()
    db = old / 'library.sqlite'
    images, copies = tmp_path / 'images', tmp_path / 'copies'
    copies.mkdir()
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE works (work_id TEXT, title TEXT, page_count INTEGER, tags TEXT, '
                     'user_id TEXT, is_deleted INTEGER, content_type TEXT, last_backup TEXT)')
        conn.execute('CREATE TABLE following_users (user_id TEXT, name TEXT)')
        for wid, aid, saved in works:
            conn.execute("INSERT INTO works VALUES (?, 'Old', 1, '[]', ?, 0, 'illust', ?)",
                         (wid, aid, saved))
            if wid in missing:
                continue
            folder = images / f'Old({aid})'
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f'Old({wid}).png').write_bytes(PNG)
    return dict(library_readonly_db=db, library_image_root=images, legacy_copy_root=copies)


async def test_missing_image_consumes_a_slot_before_the_final_limit(tmp_path):
    works = [(str(300 + n), str(100 + n), (datetime(2099, 1, 1) + timedelta(days=n)).isoformat())
             for n in range(60)]
    legacy = old_library(tmp_path, works, missing={'359'})
    services = services_with_runs(tmp_path, Source(), **legacy)
    client = Client(ui.page('/_missing_backup'))
    try:
        assert (await services.save_viewer_page('202', 0, 1, '91')).export_manifest
        with client:
            view = ViewerBackupView(services)
            view.active = True
            await view.refresh()
            assert [row['author_id'] for row in view.rows] == [str(i) for i in range(158, 99, -1)]
            assert '確認できない履歴 1 件' in view.status.text
            view.close()
    finally:
        client.delete()
        await asyncio.to_thread(services.close)


class MixedSource(Source):
    def get_artwork_download_record(self, wid):
        return replace(record(wid), author_id={'204': '94', '205': '95'}.get(wid, '91'))


@pytest.mark.parametrize('old_newer', [True, False])
async def test_combined_history_uses_latest_route_for_same_work_and_opens_its_target(
        tmp_path, monkeypatch, old_newer):
    stamp = '2099-01-01T00:00:00' if old_newer else '2001-01-01T00:00:00'
    older = [(str(300 + n), str(100 + n), (datetime(2000, 1, 1) + timedelta(days=n)).isoformat())
             for n in range(61)]
    legacy = old_library(tmp_path, [('202', '91', stamp), ('210', '92', '2002-01-01T00:00:00'),
                                    ('211', '93', None), *older])
    services = ApplicationServices(live_client=MixedSource(), pixiv_download_root=tmp_path / 'managed',
                                   preferences_root=tmp_path / 'prefs', **legacy)
    client = Client(ui.page('/_combined_history'))
    try:
        services.configure_save_exports(tmp_path / 'exports')
        opened = []
        monkeypatch.setattr(services, 'desktop', SimpleNamespace(open_saved=opened.append))
        with client:
            download = ManagedDownloadView(services)
            await enqueue(download, '202')
            await completed(services, 1)
            await enqueue(download, '205')
            await completed(services, 2)
            saved = await services.save_viewer_page('204', 0, 1, '94')
            assert saved.export_manifest
            view = ViewerBackupView(services)
            view.active = True
            await view.refresh()
            expected = ['91', '94', '95', '92'] if old_newer else ['94', '95', '91', '92']
            expected += [str(n) for n in range(160, 104, -1)]
            assert [tile['author_id'] for tile in view.grid.props['tiles']] == expected, view.status.text
            assert ('legacy' in view._rows_by_author['91']) is old_newer
            for aid in ('91', '94', '95', '92'):
                await view._open_tile(SimpleNamespace(args=dict(author_id=aid, revision=view.grid.props['revision'])))
            assert len(opened) == 4, view.status.text
            assert opened[0].is_relative_to(legacy['library_image_root']) is old_newer
            assert opened[1].is_relative_to(tmp_path / 'exports')
            assert opened[2].is_relative_to(tmp_path / 'managed')
            assert opened[3] == legacy['library_image_root'] / 'Old(92)'
            view.close()
    finally:
        client.delete()
        services.desktop = None
        await asyncio.to_thread(services.close)


def test_local_legacy_clock_and_explicit_offsets_are_compared_as_instants():
    local = datetime(2026, 12, 1, 1, 30)
    utc = local.astimezone(timezone.utc)
    older = (utc - timedelta(minutes=1)).astimezone(timezone(timedelta(hours=13)))
    newer = (utc + timedelta(minutes=1)).astimezone(timezone(timedelta(hours=-10)))
    rows = legacy_backup_history.recent_rows(
        [dict(author_id='91', saved_at=local.isoformat())],
        [dict(author_id='92', saved_at=older.isoformat()), dict(author_id='93', saved_at=newer.isoformat())])
    assert [row['author_id'] for row in rows] == ['93', '91', '92']


@pytest.mark.parametrize('size', [100, 10000])
async def test_reopening_history_does_not_read_all_receipts_or_pages(size, monkeypatch):
    writer = FakeWriter()
    writer.rows.clear()
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for number in range(1, size + 1):
        wid = str(number)
        writer.pages[wid] = writer.pages['1']
        entry = writer.make_row(wid)
        entry[1].update(author_id=str(number % 70 + 1),
                        saved_at=(start + timedelta(seconds=number)).isoformat())
        writer.rows.append(entry)
    services = ApplicationServices(0)
    try:
        services._publish_managed_library(*build_managed_library(writer),
                                          legacy_snapshot=None, legacy_local=(), records=())
        checks = []
        writer.assert_page_visible = lambda wid, page: checks.append((wid, page))
        writer.saved_receipts = lambda: pytest.fail('reread all receipts')
        writer.read_saved_page = lambda *args: pytest.fail('eager image load')
        rows, errors = await services.recent_viewer_backups()
        assert not errors and len({row['author_id'] for row in rows}) == 60
        assert [row['work_id'] for row in rows] == [str(n) for n in range(size, size - 60, -1)]
        monkeypatch.setattr(legacy_backup_history, 'recent_managed_works',
                            lambda *args: pytest.fail('repeated full snapshot pass'))
        checks.clear()
        assert await services.recent_viewer_backups() == (rows, ())
        assert len(checks) == 60
        print(f'managed works={size} reopen: scans=0 image loads=0 visibility checks={len(checks)}')
    finally:
        await asyncio.to_thread(services.close)


async def test_individual_publication_date_and_cached_proof_recheck(tmp_path, monkeypatch):
    services = services_with_runs(tmp_path, MixedSource())
    client = Client(ui.page('/_individual_history'))
    try:
        with client:
            download = ManagedDownloadView(services)
            await enqueue(download, '202')
            await completed(services, 1)
        await services.refresh_library_snapshot()
        full = services.library_snapshot().work_for_id('202')
        for wid in ('210', '211', '212'):
            assert (await services.save_viewer_page(wid, 0, 1, '91')).export_manifest
        saved = await services.save_viewer_page('202', 0, 1, '91')
        assert saved.reused
        rows, errors = await services.recent_viewer_backups()
        row, = rows
        assert not errors and row['manifest'] == saved.export_manifest
        assert row['saved_at'] > full.last_backup
        reads = []
        read = viewer_exports._read_entry

        def tracked(ex, name):
            reads.append(name)
            return read(ex, name)

        monkeypatch.setattr(viewer_exports, '_read_entry', tracked)
        assert await services.recent_viewer_backups() == (rows, ())
        assert reads == [saved.export_manifest]
        print(f'individual publications=4 reopen: proofs={len(reads)}')
        extra = await services.save_viewer_page('204', 0, 1, '94')
        rows, errors = await services.recent_viewer_backups()
        assert not errors and [r['author_id'] for r in rows] == ['94', '91']
        (services.save_exports.root / extra.export_manifest).write_bytes(b'{}')
        rows, errors = await services.recent_viewer_backups()
        assert errors == (extra.export_manifest,)
        assert [r['author_id'] for r in rows] == ['91']
    finally:
        client.delete()
        await asyncio.to_thread(services.close)
