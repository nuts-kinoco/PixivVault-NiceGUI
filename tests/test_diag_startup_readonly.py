"""Exercise the diagnostic in a fresh process against disposable metadata."""
import hashlib
from contextlib import closing
import json
from pathlib import Path
import subprocess
import sys

import pytest

from pixivvault_nicegui.native_profile import NativeProfileStore, PROFILE_DB, ROOT_NAMES, STORAGE_FOLDER
from test_native_saved_artworks_rev18 import scope_for


SCRIPT = Path(__file__).resolve().parents[1] / 'verify' / 'diag_startup_readonly.py'


def _tree(folder):
    return {path.relative_to(folder): (
        None if path.is_dir() else (path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest())
    ) for path in folder.rglob('*')}


@pytest.mark.parametrize('sidecar', [False, True])
def test_diagnostic_uses_product_readers_without_changing_profile(tmp_path, sidecar):
    from pixivvault_nicegui.job_service import JobService
    from pixivvault_nicegui.author_storage import AuthorStorage
    from pixivvault_nicegui.managed_downloads import ManagedPixivDownloads
    from pixivvault_nicegui.managed_ugoira import MARKER, _IDENTITY

    profile, current, previous = (tmp_path / part for part in ('private-profile', 'private-current', 'private-previous'))
    current.mkdir()
    scope_for(profile, current)
    with closing(NativeProfileStore(profile)) as store:
        store.update(save_parent=current, previous_save_parents=(previous,), expected_revision=store.snapshot().revision)
    writer = ManagedPixivDownloads(current / STORAGE_FOLDER / ROOT_NAMES['pixiv_download_root'],
                                   None, resolve_record=lambda _: None)
    writer.author_storage = AuthorStorage(None, writer)
    writer.close()
    ugoira = current / STORAGE_FOLDER / ROOT_NAMES['ugoira_root']
    ugoira.mkdir()
    (ugoira / MARKER).write_bytes(_IDENTITY)
    queue = JobService(lambda *_: 'fixture-receipt', ugoira / 'jobs.sqlite3')
    try:
        job = queue.enqueue('ugoira-frames', 'b' * 64, 'metadata', operation_id='missing-receipt')
        with queue._condition:
            assert queue._condition.wait_for(lambda: queue.retained_job(job.job_id).state == 'done', timeout=4)
    finally:
        queue.close()
    if sidecar:
        (profile / (PROFILE_DB + '-wal')).write_bytes(b'metadata-only-pending')
    before = _tree(tmp_path)
    run = subprocess.run([sys.executable, '-B', str(SCRIPT), str(profile)],
                         capture_output=True, text=True, timeout=25)
    assert _tree(tmp_path) == before
    assert not run.stderr and 'private-' not in run.stdout
    payload = json.loads(run.stdout)
    if sidecar:
        assert run.returncode == 1 and payload == {'profile_or_binding_unconfirmed': 1, 'settings_editable': False}
    else:
        assert run.returncode == 0, payload
        assert payload == {
            'profile_checked': 1,
            'settings_editable': True,
            'active': {'roots': 1, 'image_verified': 0, 'image_damaged': 0,
                       'novel_absent': 1, 'ugoira_verified': 0, 'ugoira_damaged': 1},
            'previous': {'roots': 1, 'root_unavailable': 1},
        }


def test_diagnostic_guard_denies_file_sqlite_and_network_side_effects(tmp_path):
    snippet = """
import importlib.util
import os
import socket
import sqlite3
import sys

spec = importlib.util.spec_from_file_location('diag', sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
sys.addaudithook(module._deny_mutation)
for action in (lambda: open(sys.argv[2], 'wb'),
               lambda: sqlite3.connect(sys.argv[2]),
               lambda: socket.getaddrinfo('localhost', 80)):
    try:
        action()
    except PermissionError:
        continue
    raise AssertionError('diagnostic side effect was not refused')
"""
    target = tmp_path / 'must-not-create'
    run = subprocess.run([sys.executable, '-B', '-c', snippet, str(SCRIPT), str(target)],
                         capture_output=True, text=True, timeout=15)
    assert run.returncode == 0 and not run.stderr and not target.exists()


@pytest.mark.parametrize(('active_case', 'previous_case', 'expected'), [
    ('empty_initialized', 'ledger_missing', True),
    ('ledger_mismatch', 'legacy_layout', True),
    ('body_missing', 'absent', True),
    ('legacy_layout', 'ledger_missing', False),
])
def test_diagnostic_separates_novel_causes_and_predicts_settings(tmp_path, active_case, previous_case, expected):
    from test_native_novel_startup_isolation import seed

    profile, current, previous = (tmp_path / part for part in ('private-profile', 'private-current', 'private-previous'))
    current.mkdir()
    previous.mkdir()
    scope_for(profile, current, previous)
    with closing(NativeProfileStore(profile)) as store:
        store.update(save_parent=current, previous_save_parents=(previous,), expected_revision=store.snapshot().revision)
    seed(current / STORAGE_FOLDER / ROOT_NAMES['novel_download_root'], active_case)
    seed(previous / STORAGE_FOLDER / ROOT_NAMES['novel_download_root'], previous_case)
    if not expected:
        # An unconfirmed current animation owner still controls its existing gate.
        (current / STORAGE_FOLDER / ROOT_NAMES['ugoira_root']).mkdir()
    before = _tree(tmp_path)
    run = subprocess.run([sys.executable, '-B', str(SCRIPT), str(profile)],
                         capture_output=True, text=True, timeout=25)
    assert _tree(tmp_path) == before
    assert run.returncode == 0 and not run.stderr and 'private-' not in run.stdout
    payload = json.loads(run.stdout)
    assert payload['settings_editable'] is expected
    assert payload['active'][f'novel_{active_case}'] == 1
    assert payload['previous'][f'novel_{previous_case}'] == 1
