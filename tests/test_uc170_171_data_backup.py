"""UC-170/171 acceptance tests: lightweight data backup, manifest verification, failure recovery."""
from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.lightweight_backup import (
    LightweightBackupError,
    create_lightweight_backup,
    list_valid_backups,
    verify_backup,
)
from pixivvault_nicegui.preferences import PreferencesStore
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.preferences_view import PreferencesView
from pixivvault_nicegui.ui.shell import DemoShell


def _create_sqlite_db(path: Path, sql: str, *, wal: bool = False) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    if wal:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA wal_autocheckpoint=0')
    conn.executescript(sql)
    conn.commit()
    return conn


def _populate_managed_storage_fixture(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / '.pixivvault-managed-pixiv-downloads.json').write_text(
        json.dumps({'application': 'pixivvault-nicegui', 'purpose': 'managed-pixiv-originals', 'version': 1}),
        encoding='utf-8',
    )
    gen_dir = root / 'generations' / 'work-1001-0123456789abcdef0123456789abcdef'
    gen_dir.mkdir(parents=True)
    receipt_bytes = json.dumps(
        {
            'version': 1,
            'work_id': '1001',
            'author_id': '42',
            'title': 'Sample Work',
            'files': [{'name': 'page-1.png', 'bytes': 16, 'sha256': '0' * 64}],
        },
        ensure_ascii=False,
    ).encode('utf-8')
    (gen_dir / 'receipt.json').write_bytes(receipt_bytes)
    # Image body that MUST NEVER be included in the lightweight backup.
    (gen_dir / 'page-1.png').write_bytes(b'\x89PNG\r\n\x1a\nFAKEIMAGEBODY')
    (root / 'active-generations.json').write_text(
        json.dumps(
            {
                'version': 5,
                'entries': {
                    '1001': {
                        'work_id': '1001',
                        'relative_receipt': 'generations/work-1001-0123456789abcdef0123456789abcdef/receipt.json',
                        'sha256': hashlib.sha256(receipt_bytes).hexdigest(),
                        'update_date': '2026-12-10T00:00:00+09:00',
                    }
                },
                'journal': {'id': 'a' * 32},
            }
        ),
        encoding='utf-8',
    )
    (root / 'active-generations.head').write_text('{"seq":1}\n', encoding='utf-8')
    (root / f'active-generations-{"a" * 32}.journal').write_text('{"kind":"pixivvault-generation-journal"}\n', encoding='utf-8')
    (root / f'active-generations-{"a" * 32}.mark').write_text('{"records":0}\n', encoding='utf-8')
    # Co-located metadata ledger SQLite
    meta_conn = _create_sqlite_db(
        root / '.pixivvault-managed-metadata.sqlite3',
        'CREATE TABLE works_meta(work_id TEXT PRIMARY KEY, bookmark_count INTEGER);'
        "INSERT INTO works_meta VALUES ('1001', 123);",
    )
    meta_conn.close()
    # Co-located jobs ledger SQLite
    jobs_conn = _create_sqlite_db(
        root / 'jobs.sqlite3',
        'CREATE TABLE jobs(job_id TEXT PRIMARY KEY, state TEXT);'
        "INSERT INTO jobs VALUES ('job-1', 'done');",
    )
    jobs_conn.close()
    # Quarantine manifest JSON + quarantined image body (only manifest should be backed up)
    q_dir = root / 'quarantine' / ('b' * 32)
    q_dir.mkdir(parents=True)
    (root / 'quarantine' / '.pixivvault-managed-quarantine.json').write_text('{"version":1}\n', encoding='utf-8')
    (q_dir / 'manifest.json').write_text('{"operation":"quarantine","items":[]}\n', encoding='utf-8')
    (q_dir / 'page-1.png').write_bytes(b'\x89PNG\r\n\x1a\nQUARANTINEDIMAGE')


def test_uc170_backup_creates_verified_manifest_excludes_images_and_preserves_live_wal_db(tmp_path):
    prefs_root = tmp_path / 'preferences'
    learning_root = tmp_path / 'learning'
    managed_root = tmp_path / 'managed'
    dest = tmp_path / 'backup-dest'
    dest.mkdir()

    services = ApplicationServices(
        1,
        preferences_root=prefs_root,
        learning_sandbox=learning_root,
    )
    wal_conn = None
    try:
        services.preferences.set_setting('novel_save_format', 'both')
        # Heavy export folder under preferences_root must NOT be backed up.
        exports_dir = prefs_root / 'exports'
        exports_dir.mkdir()
        (exports_dir / 'huge.zip').write_bytes(b'PK\x03\x04NOT_INCLUDED')

        # Open a live WAL-mode learning DB with uncheckpointed rows (learning + view history).
        learning_db_path = learning_root / 'learning.sqlite3'
        wal_conn = _create_sqlite_db(
            learning_db_path,
            'CREATE TABLE discovery_swipe_history(work_id TEXT PRIMARY KEY, verdict TEXT);'
            'CREATE TABLE discovery_view_history(work_id TEXT PRIMARY KEY, open_count INTEGER);'
            "INSERT INTO discovery_swipe_history VALUES ('w1', 'like');"
            "INSERT INTO discovery_view_history VALUES ('w1', 5);",
            wal=True,
        )
        # Insert additional row kept in WAL without checkpointing while backup runs.
        wal_conn.execute("INSERT INTO discovery_swipe_history VALUES ('w2-wal', 'superLike')")
        wal_conn.execute("INSERT INTO discovery_view_history VALUES ('w2-wal', 9)")
        wal_conn.commit()
        assert Path(str(learning_db_path) + '-wal').exists()

        # Populate managed storage ledgers, generation index, receipts, jobs, and image bodies.
        _populate_managed_storage_fixture(managed_root)
        services.pixiv_download_root = managed_root

        result = services.create_lightweight_backup(dest)

        # Formal name & no temporary remnants
        assert result.path.parent == dest
        assert result.path.name.startswith('PixivVault_Backup_')
        assert not list(dest.glob('.pv-backup-tmp-*'))

        # Manifest verification passes
        verified = verify_backup(result.path)
        assert verified.file_count == result.file_count
        assert verified.total_bytes == result.total_bytes
        assert verified.entries_sha256 == result.entries_sha256

        manifest = json.loads((result.path / 'manifest.json').read_text(encoding='utf-8'))
        assert manifest['format'] == 'pixivvault-lightweight-backup-v1'
        assert manifest['includes_images'] is False
        category_ids = {item['id'] for item in manifest['categories']}
        assert category_ids == {'storage', 'learning', 'preferences', 'jobs'}

        # No image bodies or heavy export ZIPs were copied
        backed_paths = [entry['path'] for entry in manifest['files']]
        assert not any(p.endswith(('.png', '.jpg', '.jpeg', '.webp', '.zip')) for p in backed_paths)
        assert any('active-generations.json' in p for p in backed_paths)
        assert any('receipt.json' in p for p in backed_paths)
        assert any('preferences.sqlite3' in p for p in backed_paths)
        assert any('learning.sqlite3' in p for p in backed_paths)
        assert any('jobs.sqlite3' in p for p in backed_paths)

        # Verify backed-up WAL DB is standalone, passes integrity_check, and contains WAL rows.
        learning_entry = next(e for e in manifest['files'] if e['path'].endswith('learning.sqlite3'))
        backed_learning = result.path / learning_entry['path']
        assert not Path(str(backed_learning) + '-wal').exists()
        assert not Path(str(backed_learning) + '-shm').exists()
        check = sqlite3.connect(str(backed_learning))
        try:
            assert check.execute('PRAGMA integrity_check').fetchone() == ('ok',)
            swipes = dict(check.execute('SELECT work_id, verdict FROM discovery_swipe_history').fetchall())
            views = dict(check.execute('SELECT work_id, open_count FROM discovery_view_history').fetchall())
            assert swipes == {'w1': 'like', 'w2-wal': 'superLike'}
            assert views == {'w1': 5, 'w2-wal': 9}
        finally:
            check.close()

        # Live DB continues operating cleanly after backup (not corrupted or locked)
        wal_conn.execute("INSERT INTO discovery_swipe_history VALUES ('w3-after', 'skip')")
        wal_conn.commit()
        assert services.preferences.get_setting('novel_save_format') == 'both'

        # Tampering with a backed-up file fails manifest verification
        tamper_target = result.path / manifest['files'][0]['path']
        tamper_target.write_bytes(tamper_target.read_bytes() + b'tamper')
        with pytest.raises(LightweightBackupError) as exc_info:
            verify_backup(result.path)
        assert exc_info.value.code == 'verification_failed'
    finally:
        if wal_conn is not None:
            wal_conn.close()
        services.close()


def test_uc170_mid_failure_cleans_up_and_remnants_are_never_valid(tmp_path):
    prefs_root = tmp_path / 'preferences'
    dest = tmp_path / 'backup-dest'
    dest.mkdir()
    services = ApplicationServices(1, preferences_root=prefs_root)
    try:
        observed_stage = []

        def crash_before_publish(stage_dir: Path) -> None:
            observed_stage.append(stage_dir)
            assert stage_dir.name.startswith('.pv-backup-tmp-')
            assert (stage_dir / 'manifest.json').is_file()
            raise OSError(errno.ENOSPC, 'simulated disk full before publish')

        with pytest.raises(LightweightBackupError) as exc_info:
            services.create_lightweight_backup(dest, _before_publish=crash_before_publish)
        assert exc_info.value.code == 'disk_space'
        assert observed_stage
        # Temporary staging directory was cleaned up completely
        assert not observed_stage[0].exists()
        assert list(dest.iterdir()) == []
        assert list_valid_backups(dest) == ()

        # Even if a hard crash left a .pv-backup-tmp-* remnant behind with manifest,
        # it is NEVER treated as a valid backup.
        orphan = dest / '.pv-backup-tmp-deadbeef'
        orphan.mkdir()
        (orphan / 'manifest.json').write_text('{"format":"pixivvault-lightweight-backup-v1"}', encoding='utf-8')
        with pytest.raises(LightweightBackupError):
            verify_backup(orphan)
        assert list_valid_backups(dest) == ()
    finally:
        services.close()


@pytest.mark.asyncio
async def test_uc171_unwritable_destination_shows_error_then_reselect_succeeds(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    prefs_root = tmp_path / 'preferences'
    bad_dest = tmp_path / 'unwritable-dest'
    bad_dest.mkdir()
    good_dest = tmp_path / 'good-dest'
    good_dest.mkdir()

    services = ApplicationServices(1, preferences_root=prefs_root)
    services.preferences.set_setting('ugoira_save_format', 'mp4')

    original_create = create_lightweight_backup

    def guarded_create(targets, destination, **kwargs):
        if Path(destination) == bad_dest:
            raise LightweightBackupError(
                'permission',
                '保存先フォルダへ書き込めません（アクセス権限または読み取り専用を確認してください）。別の保存先を選び直してください。',
            )
        return original_create(targets, destination, **kwargs)

    monkeypatch.setattr('pixivvault_nicegui.lightweight_backup.create_lightweight_backup', guarded_create)

    picked = [bad_dest, good_dest]

    async def pick_folder():
        return picked.pop(0) if picked else None

    client = Client(ui.page('/_uc171_backup_reselect'))
    try:
        with client:
            view = PreferencesView(
                services.preferences,
                create_backup=services.create_lightweight_backup,
                pick_backup_folder=pick_folder,
            )
            view.open()

            # Wording clearly distinguishes from existing「直近のバックアップ」
            texts = [getattr(node, 'text', '') for node in view.dialog.descendants()]
            assert any('データバックアップ' in text for text in texts)
            assert any('直近のバックアップ' in text and '別' in text for text in texts)
            assert view.backup_button.text == 'バックアップを作成'
            assert not view.backup_retry_folder_button.visible

            # Step 1: Select unwritable folder & run backup -> fails clearly with reason
            await view.choose_backup_folder()
            assert view.backup_destination_input.value == str(bad_dest)
            await view.run_data_backup()

            assert view.backup_status.text.startswith('[失敗]')
            assert '書き込めません' in view.backup_status.text or '権限' in view.backup_status.text
            assert view.backup_retry_folder_button.visible
            assert list_valid_backups(bad_dest) == ()

            # Step 2: Re-select writable folder & run backup -> succeeds with full summary
            await view.reselect_backup_folder()
            assert view.backup_destination_input.value == str(good_dest)
            await view.run_data_backup()

            assert view.backup_status.text.startswith('[完了]')
            assert str(good_dest) in view.backup_status.text
            assert '設定' in view.backup_status.text
            assert '件' in view.backup_status.text
            assert not view.backup_retry_folder_button.visible

            valid = list_valid_backups(good_dest)
            assert len(valid) == 1
            assert verify_backup(valid[0].path).file_count == valid[0].file_count
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_uc171_real_os_permission_and_disk_space_and_overlap_errors(tmp_path, monkeypatch):
    prefs_root = tmp_path / 'preferences'
    dest_file = tmp_path / 'not-a-dir.txt'
    dest_file.write_text('file', encoding='utf-8')
    missing_dest = tmp_path / 'does-not-exist'
    perm_dest = tmp_path / 'perm-denied'
    perm_dest.mkdir()
    full_dest = tmp_path / 'disk-full'
    full_dest.mkdir()
    good_dest = tmp_path / 'good-dest'
    good_dest.mkdir()

    services = ApplicationServices(1, preferences_root=prefs_root)
    try:
        # 1. File instead of directory
        with pytest.raises(LightweightBackupError) as exc:
            services.create_lightweight_backup(dest_file)
        assert exc.value.code == 'invalid_destination'

        # 2. Missing directory
        with pytest.raises(LightweightBackupError) as exc:
            services.create_lightweight_backup(missing_dest)
        assert exc.value.code == 'invalid_destination'

        # 3. Destination inside app's own data root is rejected
        inside_prefs = prefs_root / 'nested'
        inside_prefs.mkdir()
        with pytest.raises(LightweightBackupError) as exc:
            services.create_lightweight_backup(inside_prefs)
        assert exc.value.code == 'invalid_destination'

        # 4. Real PermissionError during staging dir creation -> classified as 'permission'
        real_mkdir = Path.mkdir

        def deny_mkdir(self, *args, **kwargs):
            if perm_dest.name in str(self):
                raise PermissionError(errno.EACCES, 'Access is denied', str(self))
            return real_mkdir(self, *args, **kwargs)

        monkeypatch.setattr(Path, 'mkdir', deny_mkdir)
        with pytest.raises(LightweightBackupError) as exc:
            services.create_lightweight_backup(perm_dest)
        assert exc.value.code == 'permission'
        assert list(perm_dest.iterdir()) == []
        monkeypatch.setattr(Path, 'mkdir', real_mkdir)

        # 5. Insufficient free disk space -> classified as 'disk_space'
        import shutil
        real_disk_usage = shutil.disk_usage

        def tiny_disk(path):
            if full_dest.name in str(path):
                return shutil._ntuple_diskusage(1024, 1000, 24)
            return real_disk_usage(path)

        monkeypatch.setattr('pixivvault_nicegui.lightweight_backup.shutil.disk_usage', tiny_disk)
        with pytest.raises(LightweightBackupError) as exc:
            services.create_lightweight_backup(full_dest)
        assert exc.value.code == 'disk_space'
        assert '容量' in str(exc.value)
        assert list(full_dest.iterdir()) == []

        # 6. Choosing a valid writable folder succeeds afterwards
        result = services.create_lightweight_backup(good_dest)
        assert verify_backup(result.path).file_count == result.file_count
    finally:
        services.close()


@pytest.mark.asyncio
async def test_uc170_shell_wires_backup_controls_in_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    prefs_root = tmp_path / 'preferences'
    dest = tmp_path / 'shell-backup-dest'
    dest.mkdir()
    services = ApplicationServices(1, preferences_root=prefs_root)
    client = Client(ui.page('/_uc170_shell_wiring'))
    try:
        with client:
            shell = DemoShell(services, track_client=False)
            shell.open_preferences()
            view = shell.preferences_view
            assert view is not None
            assert view.create_backup is not None
            view.backup_destination_input.set_value(str(dest))
            await view.run_data_backup()
            assert view.backup_status.text.startswith('[完了]')
            assert len(list_valid_backups(dest)) == 1
            shell.close()
    finally:
        client.delete()
        services.close()
