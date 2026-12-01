from pathlib import Path
from types import SimpleNamespace

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.legacy_backup_history import author_storage_target
from pixivvault_nicegui.ui.theme import CSS
from pixivvault_nicegui.ui.viewer_backup_view import ViewerBackupView


@pytest.mark.asyncio
async def test_backup_history_publishes_tiles_as_one_grid_update():
    async def rows():
        return tuple(dict(author_id=str(index), author_name=f'Author {index}',
                          thumbnail='data:image/png;base64,AA==', manifest=f'fixture-{index}')
                     for index in range(60)), ()

    services = SimpleNamespace(recent_viewer_backups=rows)
    client = Client(ui.page('/_ac_backup_bulk'))
    try:
        with client:
            view = ViewerBackupView(services)
            view.active = True
            await view.refresh()
        assert len(view.rows) == 60
        assert not view.grid.default_slot.children
        assert len(view.grid.props['tiles']) == 60
        assert all('manifest' not in tile for tile in view.grid.props['tiles'])
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_legacy_tile_keeps_author_caption_and_opens_current_backup():
    row = SimpleNamespace(author_id='42', author_name='作者', thumbnail='/image', title='題', last_backup='2026')
    pin = SimpleNamespace(close=lambda: None)
    opened = []

    async def rows():
        return (row,), 0, pin

    async def open_legacy(selected, images):
        opened.append((selected, images))

    services = SimpleNamespace(legacy_backup_history_available=True, desktop=object(),
                               recent_legacy_backup_authors=rows, open_legacy_backup_author=open_legacy)
    client = Client(ui.page('/_ac_backup'))
    try:
        with client:
            view = ViewerBackupView(services)
            view.active = True
            await view.refresh()
        [tile] = view.grid.props['tiles']
        assert tile == {'author_id': '42', 'author_name': '作者', 'thumbnail': '/image',
                        'title': '作者 (42)\nクリックして開く', 'label': '保存先を開く：作者 (42)…'}
        assert view.grid.props['can_open']
        handler = next(e.handler for e in view.grid._event_listeners.values() if e.type == 'openTile')
        revision = view.grid.props['revision']
        await handler(SimpleNamespace(args={'author_id': '42', 'revision': revision}))
        await view.refresh()
        await handler(SimpleNamespace(args={'author_id': '42', 'revision': revision}))
        await handler(SimpleNamespace(args={'author_id': 'unknown', 'revision': view.grid.props['revision']}))
        assert opened == [(row, pin)]
        assert '.pv-backup-tile:hover .pv-backup-name' in CSS
        assert '.pv-backup-tile:focus-visible .pv-backup-name' in CSS
        assert 'aspect-ratio:1 / 1' in CSS
        view.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_legacy_history_failure_reports_original_message():
    async def fail():
        raise ValueError('synthetic-private-detail')
    services = SimpleNamespace(legacy_backup_history_available=True, recent_legacy_backup_authors=fail)
    client = Client(ui.page('/_ac_backup_error'))
    try:
        with client:
            view = ViewerBackupView(services)
            view.active = True
            await view.refresh()
        assert view.status.text == '直近バックアップ履歴を確認できません。'
        assert 'synthetic-private-detail' not in view.status.text
        view.close()
    finally:
        client.delete()


def test_zip_opens_author_folder_if_present_otherwise_zip(tmp_path):
    archive = tmp_path / '作者(42).zip'
    archive.write_bytes(b'zip')
    assert author_storage_target(tmp_path, '42', archive) == archive
    folder = tmp_path / '作者(42)'
    folder.mkdir()
    assert author_storage_target(tmp_path, '42', archive) == folder

@pytest.mark.asyncio
async def test_managed_backup_uses_author_tile_and_opens_manifest():
    row = {'author_id': '42', 'author_name': 'Author', 'thumbnail': '/image',
           'title': 'Title', 'saved_at': '2026', 'manifest': 'manifest'}
    opened = []
    async def rows():
        return (row,), ()
    async def open_saved(manifest):
        opened.append(manifest)
    services = SimpleNamespace(desktop=object(), recent_viewer_backups=rows, open_viewer_backup=open_saved)
    client = Client(ui.page('/_ac_managed_backup'))
    try:
        with client:
            view = ViewerBackupView(services)
            view.active = True
            await view.refresh()
            [tile] = view.grid.props['tiles']
            assert tile['title'] == 'Author (42)\nクリックして開く'
            assert tile['author_name'] == 'Author'
            handler = next(e.handler for e in view.grid._event_listeners.values() if e.type == 'openTile')
            packet = SimpleNamespace(args={'author_id': '42', 'revision': view.grid.props['revision']})
            await handler(packet)
            view.set_active(False)
            await handler(packet)
            assert opened == ['manifest']
            view.close()
    finally:
        client.delete()


def test_backup_name_bar_matches_original_transparency_and_line_limit():
    assert 'background:rgba(0,0,0,.6)' in CSS
    assert '-webkit-line-clamp:2' in CSS[CSS.index('.pv-backup-name'):CSS.index('.pv-backup-tile:hover')]


def test_reparse_adjacent_folder_does_not_hide_zip(tmp_path, monkeypatch):
    archive = tmp_path / 'author(42).zip'
    archive.write_bytes(b'zip')
    folder = tmp_path / 'author(42)'
    folder.mkdir()
    original_lstat = Path.lstat
    def lstat(path):
        stat = original_lstat(path)
        if path == folder:
            return SimpleNamespace(st_mode=stat.st_mode, st_file_attributes=0x400)
        return stat
    monkeypatch.setattr(Path, 'lstat', lstat)
    assert author_storage_target(tmp_path, '42', archive) == archive


@pytest.mark.asyncio
async def test_backup_history_does_not_scan_media_outside_the_latest_sixty(tmp_path, monkeypatch):
    import os
    from PIL import Image
    from pixivvault_nicegui.legacy.database import Database
    from pixivvault_nicegui.services import ApplicationServices

    legacy = tmp_path / 'legacy'
    legacy.mkdir()
    db_path = legacy / 'fixture.sqlite'
    database = Database(db_path, sandbox_root=legacy)
    image_root = legacy / 'images'
    image_root.mkdir()
    with database.conn as db:
        db.executemany('INSERT INTO works(work_id, title, user_id, page_count, content_type, last_backup) '
                       'VALUES (?, ?, ?, ?, ?, ?)', [
                           (str(10000 + index), 'Fixture', str(index), 2, 'illust', '2026-11-20')
                           for index in range(100, 161)])
    database.conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    database.conn.execute('PRAGMA journal_mode=DELETE')
    database.conn.close()
    for author_id in (100, 160):
        folder = image_root / f'Author({author_id})'
        folder.mkdir()
        for page in (1, 2):
            path = folder / f'Fixture({10000 + author_id})_{page}.png'
            Image.new('RGB', (4, 4)).save(path)
            os.utime(path, (1000 + page, 1000 + page))
    copies = tmp_path / 'legacy-snapshots'
    copies.mkdir()
    services = ApplicationServices(0, library_readonly_db=db_path,
                                   library_image_root=image_root, legacy_copy_root=copies,
                                   pixiv_download_root=tmp_path / 'managed',
                                   live_client=SimpleNamespace(close=lambda: None))
    scandir = os.scandir
    scanned = []

    def record(path):
        scanned.append(Path(path))
        return scandir(path)

    monkeypatch.setattr(os, 'scandir', record)
    backup_stats = []
    original_stat = Path.lstat

    def record_stat(path):
        backup_stats.append(path)
        return original_stat(path)

    monkeypatch.setattr(Path, 'lstat', record_stat)
    try:
        rows, missing, images = await services.recent_legacy_backup_authors()
        try:
            assert [(row.author_id, row.work_id, row.page_no) for row in rows] == [('160', '10160', 1)]
            assert missing == 59
            assert image_root / 'Author(160)' in scanned
            assert image_root / 'Author(100)' not in scanned
            assert image_root / 'Author(160)' / 'Fixture(10160)_1.png' not in backup_stats
            assert image_root / 'Author(160)' / 'Fixture(10160)_2.png' in backup_stats
        finally:
            images.close()

        def reread(*_args, **_kwargs):
            pytest.fail('the unchanged frozen source already has a validated library snapshot')

        monkeypatch.setattr(services.library_repository, 'library_snapshot', reread)
        cached_rows, cached_missing, cached_pin = await services.recent_legacy_backup_authors()
        try:
            assert [row.target for row in cached_rows] == [row.target for row in rows]
            assert cached_missing == missing
        finally:
            cached_pin.close()
        frozen = services.library_readonly_db
        with frozen.open('ab') as changed:
            changed.write(b'\0')
        with pytest.raises(ValueError, match='frozen legacy source changed'):
            await services.recent_legacy_backup_authors()
    finally:
        services.close()
