import asyncio
import sqlite3

import pytest

from pixivvault_nicegui.fixtures import generate_demo_artworks
from pixivvault_nicegui.learning import Judgment
from pixivvault_nicegui.learning_service import LearningService


async def test_reset_stops_if_backup_destination_is_unusable(tmp_path):
    service = LearningService(tmp_path / 'learning', generate_demo_artworks(3))
    try:
        session = await service.open_session()
        await service.record(session.session_id, Judgment('demo-0001', 'like', 'one'))
        (service.sandbox_root / 'learning-reset-backup.sqlite3').mkdir()
        with pytest.raises(Exception):
            await service._wait(service.submit_reset(expected_count=1))
        assert await service.judged_count() == 1
        assert service.reset_revision == 0
    finally:
        await asyncio.to_thread(service.close)


async def test_reset_backup_contains_pre_reset_data_and_retains_other_data(tmp_path):
    service = LearningService(tmp_path / 'learning', generate_demo_artworks(3))
    try:
        session = await service.open_session()
        await service.record(session.session_id, Judgment('demo-0001', 'like', 'one'))
        def seed():
            db = service._database()
            with db._transaction() as conn:
                conn.execute("INSERT INTO discovery_view_history (work_id, open_count) VALUES ('demo-0001', 7)")
        await service._wait(service._submit(seed))
        await service._wait(service.submit_reset(expected_count=1))
        backup = service.sandbox_root / 'learning-reset-backup.sqlite3'
        with sqlite3.connect(backup.as_uri() + '?mode=ro', uri=True) as conn:
            assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
            assert conn.execute('SELECT work_id FROM discovery_swipe_history').fetchall() == [('demo-0001',)]
            assert conn.execute('SELECT work_id, open_count FROM discovery_view_history').fetchall() == [('demo-0001', 7)]
        assert await service.judged_count() == 0
        def read_preserved():
            return tuple(service._database().conn.execute('SELECT work_id, open_count FROM discovery_view_history').fetchone())
        assert await service._wait(service._submit(read_preserved)) == ('demo-0001', 7)
    finally:
        await asyncio.to_thread(service.close)


async def test_backup_mismatch_and_publication_failure_keep_data_and_previous_backup(tmp_path, monkeypatch):
    import pixivvault_nicegui.learning_service as module

    service = LearningService(tmp_path / 'learning', generate_demo_artworks(3))
    try:
        session = await service.open_session()
        await service.record(session.session_id, Judgment('demo-0001', 'like', 'one'))
        await service._wait(service.submit_reset(expected_count=1))
        backup = service.sandbox_root / module.RESET_BACKUP_NAME
        first = backup.read_bytes()
        await service.record(session.session_id, Judgment('demo-0002', 'hate', 'two'))
        connect = module.sqlite3.connect

        class CorruptingReader:
            def __init__(self, connection):
                self.connection = connection
            def backup(self, target):
                self.connection.backup(target)
                target.execute('DELETE FROM discovery_swipe_history')
                target.commit()
            def __getattr__(self, name):
                return getattr(self.connection, name)

        def corrupted_connect(path, *args, **kwargs):
            connection = connect(path, *args, **kwargs)
            return CorruptingReader(connection) if str(path).endswith('/learning.sqlite3?mode=ro') else connection

        with monkeypatch.context() as patch:
            patch.setattr(module.sqlite3, 'connect', corrupted_connect)
            with pytest.raises(module.LearningResetBackupError, match='backup failed') as failure:
                await service._wait(service.submit_reset(expected_count=1))
            assert failure.value.phase == 'verify'
        assert await service.judged_count() == 1
        assert backup.read_bytes() == first
        with monkeypatch.context() as patch:
            patch.setattr(module.os, 'replace', lambda *args: (_ for _ in ()).throw(OSError('write failed')))
            with pytest.raises(module.LearningResetBackupError) as failure:
                await service._wait(service.submit_reset(expected_count=1))
            assert failure.value.phase == 'save'
        assert await service.judged_count() == 1
        assert backup.read_bytes() == first
        await service._wait(service.submit_reset(expected_count=1))
        with sqlite3.connect(backup.as_uri() + '?mode=ro', uri=True) as conn:
            assert conn.execute('SELECT work_id FROM discovery_swipe_history').fetchall() == [('demo-0002',)]
        assert not (service.sandbox_root / module.RESET_PENDING_NAME).exists()
        assert len(list(service.sandbox_root.glob('learning-reset-backup*'))) == 1
        await asyncio.to_thread(service.close)
        service = LearningService(tmp_path / 'learning', generate_demo_artworks(3))
        assert await service.judged_count() == 0
    finally:
        await asyncio.to_thread(service.close)


async def test_backup_and_delete_serialize_with_another_writer(tmp_path):
    from threading import Event

    service = LearningService(tmp_path / 'learning', generate_demo_artworks(3))
    entered, release, writer_started, writer_done = Event(), Event(), Event(), Event()
    try:
        session = await service.open_session()
        await service.record(session.session_id, Judgment('demo-0001', 'like', 'one'))
        original = service._backup_before_reset
        def blocked(db):
            entered.set()
            assert release.wait(5)
            original(db)
        service._backup_before_reset = blocked
        pending = service.submit_reset(expected_count=1)
        assert await asyncio.to_thread(entered.wait, 5)
        def write():
            with sqlite3.connect(service.sandbox_root / 'learning.sqlite3', timeout=5) as conn:
                writer_started.set()
                conn.execute("INSERT INTO discovery_swipe_history(work_id, verdict) VALUES ('demo-0002', 'hate')")
            writer_done.set()
        writer = asyncio.create_task(asyncio.to_thread(write))
        assert await asyncio.to_thread(writer_started.wait, 5)
        assert not await asyncio.to_thread(writer_done.wait, .15)
        release.set()
        await service._wait(pending)
        await writer
        with sqlite3.connect((service.sandbox_root / 'learning-reset-backup.sqlite3').as_uri() + '?mode=ro', uri=True) as conn:
            assert conn.execute('SELECT work_id FROM discovery_swipe_history').fetchall() == [('demo-0001',)]
        assert [row['work_id'] for row in await service.judgment_export_rows()] == ['demo-0002']
    finally:
        release.set()
        await asyncio.to_thread(service.close)


async def test_unfinished_backup_journal_does_not_prevent_reopen_or_allow_reset(tmp_path):
    from pixivvault_nicegui.learning_service import LearningResetBackupError

    root = tmp_path / 'learning'
    service = LearningService(root, generate_demo_artworks(3))
    try:
        session = await service.open_session()
        await service.record(session.session_id, Judgment('demo-0001', 'like', 'one'))
    finally:
        await asyncio.to_thread(service.close)
    (root / 'learning-reset-backup.pending.sqlite3-wal').write_bytes(b'unfinished')
    service = LearningService(root, generate_demo_artworks(3))
    try:
        assert await service.judged_count() == 1
        with pytest.raises(LearningResetBackupError):
            await service._wait(service.submit_reset(expected_count=1))
        assert await service.judged_count() == 1
    finally:
        await asyncio.to_thread(service.close)


async def test_backup_failure_ui_explains_preservation_and_recovery(tmp_path, monkeypatch):
    from test_e_learning_reset import _view
    from pixivvault_nicegui.ui.learning_reset import LearningResetView

    services, client, LearningView = await _view(tmp_path, monkeypatch, 'uc144-backup-failure')
    try:
        session = await services.learning.open_session()
        await services.learning.record(session.session_id, Judgment('demo-0001', 'like', 'one'))
        (services.learning.sandbox_root / 'learning-reset-backup.sqlite3').mkdir()
        with client:
            view = LearningView(services)
            async with asyncio.timeout(5):
                while view._storage_busy or not view._storage_ready:
                    await asyncio.sleep(.01)
            reset = LearningResetView(view, view.storage, is_open=lambda: True)
            await reset.open()
            reset.confirm.set_value('1')
            await reset.execute()
            assert 'バックアップ' in reset.notice.text
            assert '消していません' in reset.notice.text
            assert '空き容量' in reset.notice.text and '再試行' in reset.notice.text
            assert await services.learning.judged_count() == 1
            reset.close()
            view.close()
    finally:
        services.close()
        client.delete()
