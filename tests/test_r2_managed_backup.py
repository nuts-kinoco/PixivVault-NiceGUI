"""Offline recovery of managed records, using the same writer and cold reader as the app."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
from threading import Event, Lock
from types import SimpleNamespace

import pytest

from pixivvault_nicegui import lightweight_backup as backup
from pixivvault_nicegui.duplicate_inspection import ManagedDuplicateInspection
from pixivvault_nicegui.managed_downloads import ManagedDownloadError
from pixivvault_nicegui.managed_root_writer import writer_fence
from pixivvault_nicegui.native_profile import STORAGE_FOLDER, STORAGE_IDENTITY, STORAGE_MARKER, _create_marker
from pixivvault_nicegui.services import ApplicationServices
from test_author_storage_20261219 import Context, Job, open_writer, png
from test_managed_quarantine import owned, plan_for


def services(writer):
    return SimpleNamespace(managed_downloads=writer, closing=False, closed=False, _lightweight_backup_lock=Lock())


def test_author_zip_and_quarantine_survive_manual_restore(tmp_path):
    source, out, cold = (tmp_path / name for name in ('source', 'backups', 'cold'))
    for folder in (source, out, cold):
        folder.mkdir()
    ids = ('123', '124', '125')
    operation = '1' * 32
    with closing(open_writer(source)) as writer:
        for wid in ids:
            writer.run(Job(wid), Context())
        with closing(ManagedDuplicateInspection(writer)) as inspection:
            result = inspection.execute(plan_for(inspection, '123:2'), operation_id=operation)
            assert len(result.committed) == 1
        root = writer.root
        original = writer._generations.state_snapshot()
        decoy = root / 'quarantine' / ('b' * 32)
        decoy.mkdir()
        (decoy / 'manifest.json').write_bytes(b'not a committed operation')
        ledger = root.parent / 'author-storage'
        for name in ('0.json', '001.json', 'other.json', '7.pending', '8.stage', '9.tmp', 'cookies.txt'):
            (ledger / name).write_bytes(b'not a committed ledger')
        with closing(sqlite3.connect(root / 'author-media.sqlite3')) as db:
            db.execute('CREATE TABLE neutral(n INTEGER)')
            db.execute('INSERT INTO neutral VALUES (1)')
            db.commit()
        saved = ApplicationServices.create_lightweight_backup(services(writer), out)

    assert backup.verify_backup(saved.path) == saved
    files = {e['path'] for e in json.loads(saved.manifest_path.read_bytes())['files']}
    assert {p for p in files if '/author-storage/' in p} == {'data/storage/author-storage/456.json'}
    qdir = Path('quarantine/operations') / operation
    assert f'data/storage/managed/{qdir.as_posix()}/manifest.json' in files
    assert not any('b' * 32 in p for p in files)
    assert not any(p.endswith(('.png', '.zip', '.pending', '.stage', '.tmp', '.txt')) for p in files)
    # Only separately preserved media are attached to the restored records.
    base = cold / STORAGE_FOLDER
    _create_marker(base, STORAGE_MARKER, STORAGE_IDENTITY)
    restored = base / 'artwork-originals'
    data = saved.path / 'data/storage'
    shutil.copytree(data / 'managed', restored)
    shutil.copytree(data / 'author-storage', base / 'author-storage')
    archive, = source.glob('*.zip')
    shutil.copyfile(archive, cold / archive.name)
    for photo in (root / qdir).glob('*.png'):
        shutil.copyfile(photo, restored / qdir / photo.name)
    with closing(sqlite3.connect(restored / 'author-media.sqlite3')) as db:
        assert db.execute('SELECT n FROM neutral').fetchall() == [(1,)]
    with closing(open_writer(cold)) as reader:
        state = reader._generations.state_snapshot()
        assert state['revision'] == original['revision']
        assert state['operations'] == original['operations']
        assert reader.visible_source_pages('123') == (0,)
        entry = state['entries']['123']
        with pytest.raises(ManagedDownloadError, match='quarantin|excluded'):
            reader.read_saved_page(entry['relative_receipt'], 1, entry['sha256'])
        reader.quarantine.restore(operation, expected_revision=result.state_revision)
        for wid in ids:
            relative, receipt, digest, *_ = reader.verified_saved_receipt(wid, verify_pages=True)
            assert digest == original['entries'][wid]['sha256'] and receipt['page_count'] == 2
            for page in range(2):
                assert reader.read_saved_page(relative, page, digest) == png()
        assert reader.client.count == 0
    print('ZIP 3/3, pages 6/6, operation and SQLite restored, no replacement fetch')


def test_writer_fence_covers_collection_but_not_another_root(tmp_path):
    for name in ('one', 'two', 'backups'):
        (tmp_path / name).mkdir()
    out = tmp_path / 'backups'
    entered = Event()
    def create(svc):
        entered.set()
        return ApplicationServices.create_lightweight_backup(svc, out)

    with closing(open_writer(tmp_path / 'one')) as first, closing(open_writer(tmp_path / 'two')) as other:
        first.run(Job(), Context())
        with ThreadPoolExecutor(1) as pool:
            with writer_fence(first.root):
                pending = pool.submit(create, services(first))
                assert entered.wait(5)
                independent = ApplicationServices.create_lightweight_backup(services(other), out)
                assert not pending.done()
                assert list(out.iterdir()) == [independent.path]
                first.run(Job('124'), Context())
            saved = pending.result(timeout=15)
        files = json.loads(saved.manifest_path.read_bytes())['files']
        assert sum(e['path'].endswith('/receipt.json') for e in files) == 2
        print('no publication under writer; independent backup completed, released snapshot has 2 receipts')


@pytest.mark.parametrize('damage', ['ledger', 'manifest', 'journal', 'receipt', 'copied_receipt'])
def test_inconsistent_records_are_never_published(tmp_path, damage, monkeypatch):
    from pixivvault_nicegui import shared_events

    out = tmp_path / 'backups'
    out.mkdir()
    levels = []
    monkeypatch.setattr(shared_events, 'emit_shared', lambda *a, level, **kw: levels.append(level))
    with closing(open_writer(tmp_path)) as writer:
        relative = writer.run(Job(), Context())
        root = writer.root
        if damage == 'manifest':
            writer.run(Job('124'), Context())
            with closing(ManagedDuplicateInspection(writer)) as inspection:
                inspection.execute(plan_for(inspection, '123:2'), operation_id='2' * 32)
            manifest, = (root / 'quarantine/operations').glob('*/manifest.json')
            manifest.write_bytes(b'{}')
        elif damage == 'journal':
            jid = json.loads((root / 'active-generations.json').read_bytes())['journal']['id']
            journal = root / f'active-generations-{jid}.journal'
            journal.write_bytes(journal.read_bytes().splitlines(keepends=True)[0])
        elif damage == 'receipt':
            (root / relative).write_bytes(b'{}')
        elif damage == 'ledger':
            (root.parent / 'author-storage/456.json').write_bytes(b'{"invalid":1}')
        else:
            # Wrong receipt with its own valid file hash, as in a mixed snapshot.
            copy = backup._copy_file_readonly
            def mismatch(src, dest):
                size, sha = copy(src, dest)
                if src.name == 'receipt.json':
                    dest.write_bytes(b'{}')
                    return 2, hashlib.sha256(b'{}').hexdigest()
                return size, sha
            monkeypatch.setattr(backup, '_copy_file_readonly', mismatch)
        with pytest.raises(backup.LightweightBackupError, match='整合性') as exc:
            ApplicationServices.create_lightweight_backup(services(writer), out)
        assert exc.value.code == 'verification_failed'
        assert not list(out.iterdir()) and levels == ['error']


def test_move_and_restored_records_remain_backed_up_without_payloads(owned, tmp_path):
    writer, inspection, _ = owned
    out = tmp_path / 'backup'
    out.mkdir()
    op = '3' * 32
    result = inspection.execute(plan_for(inspection, '123:2'), operation_id=op, mode='move', confirmed_move=True)
    for phase in ('moved', 'restored'):
        if phase == 'restored':
            writer.quarantine.restore(op, expected_revision=result.state_revision)
        saved = ApplicationServices.create_lightweight_backup(services(writer), out)
        managed = saved.path / 'data/storage/managed'
        record = json.loads((managed / 'active-generations.json').read_bytes())['quarantine_operations'][op]
        assert record['state'] == phase
        assert hashlib.sha256((managed / record['manifest']).read_bytes()).hexdigest() == record['manifest_sha256']
        assert not list(managed.rglob('*.png'))


def test_prepublication_damage_or_shutdown_never_supersedes_good_backup(tmp_path):
    out = tmp_path / 'backups'
    out.mkdir()
    with closing(open_writer(tmp_path)) as writer:
        writer.run(Job(), Context())
        svc = services(writer)
        saved = ApplicationServices.create_lightweight_backup(svc, out)

        def damage(stage):
            (stage / 'data/storage/author-storage/456.json').write_bytes(b'{}')

        with pytest.raises(backup.LightweightBackupError) as error:
            ApplicationServices.create_lightweight_backup(svc, out, _before_publish=damage)
        assert error.value.code == 'verification_failed'
        svc.closing = True
        with pytest.raises(backup.LightweightBackupError) as error:
            ApplicationServices.create_lightweight_backup(svc, out)
        assert error.value.code == 'io_error'
        assert list(out.iterdir()) == [saved.path]
        assert backup.verify_backup(saved.path) == saved
