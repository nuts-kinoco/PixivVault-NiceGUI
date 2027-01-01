"""UC-094/095/097: restore through the normal trash flow after interruption."""
import os
import subprocess
import sys

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.duplicate_inspection import ManagedDuplicateInspection
from pixivvault_nicegui.managed_downloads import ManagedDownloadError, ManagedPixivDownloads
from pixivvault_nicegui.ui.duplicate_view import DuplicateView
from test_managed_quarantine import owned, plan_for, record
from test_managed_quarantine_move import _copy, _source
from test_managed_quarantine_ui import choose, opened


@pytest.mark.parametrize('v4_history', [False, True])
@pytest.mark.asyncio
async def test_copy_can_be_restored_from_trash_after_reopening(owned, v4_history):
    writer, source, remote = owned
    if v4_history:
        previous = source.execute(plan_for(source, '223:1'), operation_id='f' * 32,
                                  mode='move', confirmed_move=True)
        source.restore_move(previous.operation_id, expected_revision=previous.state_revision)
    item = plan_for(source, '123:2').items[0]
    before = _source(item, writer).read_bytes()
    source.execute(plan_for(source, '123:2'), operation_id='a' * 32)
    reopened = ManagedPixivDownloads(writer.root, remote, resolve_record=record)
    inspection = ManagedDuplicateInspection(reopened)
    client = Client(ui.page('/_uc_copy_reopen_restore'))
    view = None
    try:
        with client:
            view = DuplicateView(inspection)
            view.set_active(True)
            await view.open_trash()
            choice = next(row for row in view._trash_moves if row[0] == 'a' * 32)
            view.confirm_restore(choice)
            await view.execute_restore()
            assert reopened.visible_source_pages('123') == (0, 1, 2)
            assert _source(item, reopened).read_bytes() == before
            assert _copy(item, reopened, 'a' * 32).read_bytes() == before
            assert inspection.quarantine_entries().excluded_pages == 0
    finally:
        if view is not None:
            view.close()
        client.delete()
        inspection.close()
        reopened.close()


def test_restored_page_missing_without_current_move_is_rejected(owned):
    writer, source, remote = owned
    plan = plan_for(source, '123:2')
    result = source.execute(plan, operation_id='3' * 32, mode='move', confirmed_move=True)
    source.restore_move(result.operation_id, expected_revision=result.state_revision)
    _source(plan.items[0], writer).unlink()
    with pytest.raises(ManagedDownloadError):
        ManagedPixivDownloads(writer.root, remote, resolve_record=record)


def test_copy_restore_rejects_changed_original_without_changing_exclusion(owned):
    writer, source, _ = owned
    plan = plan_for(source, '123:2')
    result = source.execute(plan, operation_id='4' * 32)
    path = _source(plan.items[0], writer)
    path.write_bytes(b'changed synthetic original')
    with pytest.raises(ManagedDownloadError):
        source.restore_move(result.operation_id, expected_revision=result.state_revision)
    assert path.read_bytes() == b'changed synthetic original'
    state = writer._generations.state_snapshot()
    assert state['exclusions']['123']['1'] == result.operation_id
    assert state['operations'][result.operation_id]['state'] == 'committed'


@pytest.mark.asyncio
async def test_same_work_partial_move_reopens_and_restores(owned, monkeypatch):
    writer, source, remote = owned
    # Existing v3 copy plus a v4 move exercises mixed historical operations.
    source.execute(plan_for(source, '223:1'), operation_id='b' * 32)
    plan = plan_for(source, '123:2', '123:3')
    originals = {item.key: _source(item, writer).read_bytes() for item in plan.items}
    untouched = _source(plan.items[0], writer).parent / 'page-1.png'
    untouched_bytes = untouched.read_bytes()
    relocate = writer.quarantine._relocate_verified_page

    def fail_second(item, operation_id):
        if item.key == '123:3':
            raise PermissionError('synthetic sharing violation')
        return relocate(item, operation_id)

    monkeypatch.setattr(writer.quarantine, '_relocate_verified_page', fail_second)
    result = source.execute(plan, operation_id='c' * 32, mode='move', confirmed_move=True)
    assert result.recovery_required
    assert not _source(plan.items[0], writer).exists()
    assert _source(plan.items[1], writer).read_bytes() == originals['123:3']
    reopened = ManagedPixivDownloads(writer.root, remote, resolve_record=record)
    inspection = ManagedDuplicateInspection(reopened)
    client = Client(ui.page('/_uc_partial_reopen_restore'))
    view = None
    try:
        with client:
            view = DuplicateView(inspection)
            view.set_active(True)
            await view.open_trash()
            choice = next(row for row in view._trash_moves if row[0] == 'c' * 32)
            view.confirm_restore(choice)
            await view.execute_restore()
            assert reopened.visible_source_pages('123') == (0, 1, 2)
            for item in plan.items:
                assert _source(item, reopened).read_bytes() == originals[item.key]
                assert _copy(item, reopened, 'c' * 32).read_bytes() == originals[item.key]
            assert untouched.read_bytes() == untouched_bytes
            assert reopened.visible_source_pages('223') == ()
    finally:
        if view is not None:
            view.close()
        client.delete()
        inspection.close()
        reopened.close()


def test_requarantine_after_prior_move_restore_survives_interruption(owned, monkeypatch):
    writer, source, remote = owned
    first = source.execute(plan_for(source, '123:2'), operation_id='d' * 32,
                           mode='move', confirmed_move=True)
    source.restore_move(first.operation_id, expected_revision=first.state_revision)
    plan = plan_for(source, '123:2', '123:3')
    relocate = writer.quarantine._relocate_verified_page

    def crash_after_first(item, operation_id):
        if item.key == '123:3':
            raise SystemExit('simulated abrupt exit')
        relocate(item, operation_id)

    monkeypatch.setattr(writer.quarantine, '_relocate_verified_page', crash_after_first)
    with pytest.raises(SystemExit):
        source.execute(plan, operation_id='e' * 32, mode='move', confirmed_move=True)
    reopened = ManagedPixivDownloads(writer.root, remote, resolve_record=record)
    try:
        state = reopened._generations.state_snapshot()
        assert state['operations']['e' * 32]['state'] == 'relocating'
        reopened.quarantine.restore('e' * 32, expected_revision=state['revision'])
        assert reopened.visible_source_pages('123') == (0, 1, 2)
    finally:
        reopened.close()


def test_real_process_exit_after_first_move_reopens_same_store(owned):
    writer, source, remote = owned
    first = source.execute(plan_for(source, '123:2'), operation_id='1' * 32,
                           mode='move', confirmed_move=True)
    source.restore_move(first.operation_id, expected_revision=first.state_revision)
    plan = plan_for(source, '123:2', '123:3')
    originals = {item.key: _source(item, writer).read_bytes() for item in plan.items}
    untouched = _source(plan.items[0], writer).parent / 'page-1.png'
    before = untouched.read_bytes()
    script = '''
import os, sys
from pixivvault_nicegui.managed_downloads import ManagedPixivDownloads
from pixivvault_nicegui.duplicate_inspection import ManagedDuplicateInspection
from test_managed_quarantine import Client, plan_for, record
writer = ManagedPixivDownloads(sys.argv[1], Client(), resolve_record=record)
source = ManagedDuplicateInspection(writer)
plan = plan_for(source, '123:2', '123:3')
real = writer.quarantine._relocate_verified_page
def exit_after_first(item, operation_id):
    if item.key == '123:3':
        os._exit(23)
    real(item, operation_id)
writer.quarantine._relocate_verified_page = exit_after_first
source.execute(plan, operation_id='2' * 32, mode='move', confirmed_move=True)
os._exit(24)
'''
    child = subprocess.run([sys.executable, '-B', '-c', script, str(writer.root)],
                           capture_output=True, timeout=60, env=os.environ.copy())
    assert child.returncode == 23, child.stderr.decode(errors='replace')
    reopened = ManagedPixivDownloads(writer.root, remote, resolve_record=record)
    inspection = ManagedDuplicateInspection(reopened)
    try:
        assert not _source(plan.items[0], reopened).exists()
        assert _source(plan.items[1], reopened).read_bytes() == originals['123:3']
        choice = next(row for row in inspection.recoverable_moves() if row[0] == '2' * 32)
        inspection.restore_move(choice[0], expected_revision=choice[3])
        assert reopened.visible_source_pages('123') == (0, 1, 2)
        for item in plan.items:
            assert _source(item, reopened).read_bytes() == originals[item.key]
            assert _copy(item, reopened, '2' * 32).read_bytes() == originals[item.key]
        assert untouched.read_bytes() == before
    finally:
        inspection.close()
        reopened.close()


@pytest.mark.parametrize('locked_index', [0, 1])
@pytest.mark.skipif(os.name != 'nt', reason='Windows file sharing required')
@pytest.mark.asyncio
async def test_windows_locked_page_reports_result_and_restores_after_reopen(owned, locked_index):
    import ctypes
    from ctypes import wintypes

    writer, source, remote = owned
    client, view = await opened(source, f'/_uc_windows_share_lock_{locked_index}')
    try:
        with client:
            choose(view, '123:2', '123:3')
            await view.plan()
            await view.confirm()
            plan = view._confirmation[0]
            original = {item.key: _source(item, writer).read_bytes() for item in plan.items}
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            create = kernel.CreateFileW
            create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                               wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
            create.restype = wintypes.HANDLE
            close = kernel.CloseHandle
            close.argtypes = (wintypes.HANDLE,)
            handle = create(str(_source(plan.items[locked_index], writer)), 0x80000000, 0x3, None, 3, 0x80, None)
            assert handle != wintypes.HANDLE(-1).value
            try:
                view.relocation_choice.set_value(True)
                await view.execute_confirmation()
                assert '途中で停止' in view.notice.text
                assert 'ファイルは移動していません' not in view.summary.text
                expected = ([('123:2', '元ファイルあり・移動未完了'), ('123:3', '未処理')]
                            if locked_index == 0 else
                            [('123:2', '移動済み'), ('123:3', '元ファイルあり・移動未完了')])
                assert [(item.key, status) for item, status in view._last_result.relocation_results] == expected
                assert _source(plan.items[0], writer).exists() == (locked_index == 0)
                assert _source(plan.items[1], writer).read_bytes() == original['123:3']
            finally:
                close(handle)
            operation_id = view._last_result.operation_id
            reopened = ManagedPixivDownloads(writer.root, remote, resolve_record=record)
            inspection = ManagedDuplicateInspection(reopened)
            try:
                choice = next(row for row in inspection.recoverable_moves() if row[0] == operation_id)
                inspection.restore_move(choice[0], expected_revision=choice[3])
                assert reopened.visible_source_pages('123') == (0, 1, 2)
                for item in plan.items:
                    assert _source(item, reopened).read_bytes() == original[item.key]
            finally:
                inspection.close()
                reopened.close()
    finally:
        view.close()
        client.delete()


def test_copy_restore_when_backup_is_damaged_but_original_is_intact(owned):
    writer, source, _ = owned
    plan = plan_for(source, '123:2')
    item = plan.items[0]
    result = source.execute(plan, operation_id='9' * 32)
    original = _source(item, writer).read_bytes()
    _copy(item, writer, result.operation_id).write_bytes(b'damaged backup')
    writer.quarantine.restore(result.operation_id, expected_revision=result.state_revision)
    assert _source(item, writer).read_bytes() == original
    assert writer.visible_source_pages('123') == (0, 1, 2)
