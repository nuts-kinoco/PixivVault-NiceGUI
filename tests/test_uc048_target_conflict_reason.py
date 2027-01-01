"""UC-048: a same-name file at the export destination is shown as the latest retry reason.

The protective refusal is unchanged (never overwrite). Only the typed reason
code and its public wording are new. No network and no real data: generated
saved works, generated destination files, private text never reaches the UI.
"""
import json
import os
from hashlib import sha256
from types import SimpleNamespace

import pytest
from required_network_guard import no_network  # noqa: F401  (guards sockets)

from pixivvault_nicegui import save_exports
from pixivvault_nicegui.fs_paths import native_io_path
from pixivvault_nicegui.job_failure import (
    JobFailure, TargetExistsConflict, job_failure_code, job_failure_text)
from test_managed_downloads import record
from test_u11_zip_contract import generated_exports, settled

CODE = 'target_exists_conflict'
PHRASE = '書き出し先に同名のファイルが既にあるため上書きしませんでした'


def tree_state(root):
    """Every file under root with its bytes digest and link count."""
    state = {}
    for path in sorted(root.rglob('*')):
        if path.is_file():
            info = path.stat()
            state[path.relative_to(root).as_posix()] = (
                sha256(path.read_bytes()).hexdigest(), info.st_nlink, info.st_ino)
    return state


def learn_destination(tmp_path):
    """Run one clean projection in a scratch tree to learn a destination name and bytes."""
    with generated_exports(tmp_path / 'learn', False, None) as fixture:
        exports = fixture.exports
        exports.bind_verified_account('55')
        exports.s.bookmark_download_candidates = lambda: (record(),)
        exports.scan()
        job, = [item for item in settled(exports) if item.kind == 'bookmark-projection']
        assert job.state == 'done'
        manifest = json.loads(native_io_path(exports.root / job.result).read_bytes())
        entry = manifest['files'][0]
        data = native_io_path(exports.projection.root / entry['path']).read_bytes()
        assert sha256(data).hexdigest() == entry['sha256']
        return entry['path'], data


def test_typed_reason_and_public_wording():
    error = TargetExistsConflict('projection collision')
    assert isinstance(error, JobFailure) and isinstance(error, ValueError)
    assert job_failure_code(error) == CODE
    text = job_failure_text(CODE)
    assert PHRASE in text
    # Untyped look-alikes never gain the reason (no inference from message text).
    assert job_failure_code(ValueError('projection collision')) == 'runner_failed'


def test_unreadable_existing_target_is_conflict(tmp_path, monkeypatch):
    relative, data = learn_destination(tmp_path)
    with generated_exports(tmp_path / 'main', False, None) as fixture:
        exports = fixture.exports
        exports.bind_verified_account('55')
        exports.s.bookmark_download_candidates = lambda: (record(),)
        target = native_io_path(exports.projection.root / relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        original = type(target).read_bytes
        def deny(path):
            if path == target:
                raise PermissionError('synthetic')
            return original(path)
        monkeypatch.setattr(type(target), 'read_bytes', deny)
        exports.scan()
        job, = [item for item in settled(exports) if item.kind == 'bookmark-projection']
        assert (job.state, job.error_code) == ('error', CODE)
        assert original(target) == data


def test_conflict_is_refused_and_latest_retry_reason_is_shown(tmp_path, monkeypatch):
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.job_views import QueueView, _failure_category

    relative, data = learn_destination(tmp_path)
    private = 'synthetic-private-author-name'
    with generated_exports(tmp_path / 'main', False, None) as fixture:
        exports, managed = fixture.exports, fixture.managed
        exports.bind_verified_account('55')
        exports.s.bookmark_download_candidates = lambda: (record(),)
        originals = managed.saved_receipts()
        # Same bytes but a separate file: the protective check must refuse it.
        target = native_io_path(exports.projection.root / relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target_stat = (target.stat().st_ino, target.stat().st_mtime_ns)
        saved_before = tree_state(managed.root) if hasattr(managed, 'root') else None

        exports.scan()
        job, = [item for item in settled(exports) if item.kind == 'bookmark-projection']
        assert (job.state, job.error_code) == ('error', CODE)
        assert job.attempt == 1
        # Protective behaviour unchanged: destination untouched, never replaced by a link.
        assert target.read_bytes() == data
        assert (target.stat().st_ino, target.stat().st_mtime_ns) == target_stat
        assert target.stat().st_nlink == 1
        assert managed.saved_receipts() == originals
        if saved_before is not None:
            assert tree_state(managed.root) == saved_before

        # Both screens show the reason, without any path or personal name.
        def screens():
            # Never borrow the implicit script client or depend on test order.
            client = Client(ui.page('/_uc048_retry_reason'))
            try:
                with client:
                    return read_screens()
            finally:
                client.delete()

        def read_screens():
            texts = []
            for failed_only in (False, True):
                with ui.column() as holder:
                    view = QueueView(SimpleNamespace(jobs=exports.jobs, artworks=()),
                                     failed_only=failed_only)
                try:
                    row = view.rows[job.job_id]
                    texts.append((row['result'].text, row['tooltip'].text))
                    if failed_only:
                        csv = view.failure_csv().decode('utf-8-sig')
                        texts.append((csv, csv))
                finally:
                    view.close()
                    holder.delete()
            return texts
        for result, tooltip in screens():
            assert PHRASE in result and PHRASE in tooltip
            assert '処理に失敗しました。' not in result.replace(PHRASE, '')
            for forbidden in (str(exports.root), str(exports.projection.root), relative,
                              target.name, private, '☆ブックマーク'):
                assert forbidden not in result and forbidden not in tooltip
        assert _failure_category(job) == 'save_dest'

        # Retry again with the conflict still there: reason stays, attempt advances,
        # the first attempt's own diagnostic record is kept.
        assert exports.jobs.control(job.job_id, 'retry')
        second, = [item for item in settled(exports) if item.job_id == job.job_id]
        assert (second.state, second.error_code, second.attempt) == ('error', CODE, 2)
        first_note = exports.root / (job.job_id + '-1.io-error.json')
        first_before = first_note.read_bytes()
        assert json.loads(first_before)['operation'] == 'projection_target_mkdir'
        assert (exports.root / (job.job_id + '-2.io-error.json')).exists()

        # Third attempt fails for a different reason: the latest reason replaces the
        # conflict wording, the older attempt record is not rewritten.
        target.unlink()
        real_link = os.link

        def deny(src, dst, *args, **kwargs):
            if str(dst).endswith(target.name):
                raise PermissionError(13, private)
            return real_link(src, dst, *args, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(save_exports.os, 'link', deny)
            assert exports.jobs.control(job.job_id, 'retry')
            third, = [item for item in settled(exports) if item.job_id == job.job_id]
        assert (third.state, third.error_code, third.attempt) == ('error', 'permission_denied', 3)
        assert PHRASE not in job_failure_text(third.error_code)
        for result, tooltip in screens():
            assert job_failure_text('permission_denied') in result
            assert job_failure_text('permission_denied') in tooltip
            assert PHRASE not in result and PHRASE not in tooltip
        assert first_note.read_bytes() == first_before
        assert json.loads(first_before)['error_type'] == 'TargetExistsConflict'
        assert managed.saved_receipts() == originals
        assert not target.exists()

        # The reverse transition also matters: a new collision must replace an
        # older permission error in both views and in the failure export.
        target.write_bytes(data)
        assert exports.jobs.control(job.job_id, 'retry')
        fourth, = [item for item in settled(exports) if item.job_id == job.job_id]
        assert (fourth.state, fourth.error_code, fourth.attempt) == ('error', CODE, 4)
        for result, tooltip in screens():
            assert PHRASE in result and PHRASE in tooltip
            assert job_failure_text('permission_denied') not in result
        assert first_note.read_bytes() == first_before
        assert target.read_bytes() == data and target.stat().st_nlink == 1
