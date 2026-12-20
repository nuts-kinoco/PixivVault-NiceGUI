"""A real interrupted owned process leaves path selection and old writer provenance intact."""
from hashlib import sha256
from pathlib import Path
from subprocess import run
import os
import sqlite3
import sys
from zipfile import ZipFile

from pixivvault_nicegui.native_profile import NativeProfileStore, NativeSaveWriter


def test_abrupt_exit_after_selection_never_replays_old_writer(tmp_path):
    old, new, profile = (tmp_path / name for name in ('prior', 'chosen', 'profile'))
    old.mkdir()
    new.mkdir()
    old_zip = old / 'owned-fixture.zip'
    with ZipFile(old_zip, 'w') as archive:
        archive.writestr('prior-work.png', b'isolated-fixture')
    journal = old / 'owned-job-fixture.sqlite3'
    job = 'a' * 32
    with sqlite3.connect(journal) as database:
        database.execute('CREATE TABLE jobs (id TEXT PRIMARY KEY, state TEXT)')
        database.execute('INSERT INTO jobs VALUES (?,?)', (job, 'running'))
    database.close()
    baseline = [sha256(path.read_bytes()).hexdigest() for path in (old_zip, journal)]

    # The child writes the selected path and transition in one CAS, then
    # intentionally exits before any runtime callback or writer migration.
    child = """
from pathlib import Path
import os, sys
from pixivvault_nicegui.native_profile import NativeProfileStore, NativeSaveWriter
old, new, profile = map(Path, sys.argv[1:4])
store = NativeProfileStore(profile)
saved = store.update(expected_revision=0, save_parent=old)
store.update(expected_revision=saved.revision, save_parent=new,
             previous_save_parents=(old,),
             previous_save_writer=NativeSaveWriter(old, sys.argv[4], 1))
os._exit(73)
"""
    src = str(Path(__file__).resolve().parents[1] / 'src')
    result = run([sys.executable, '-B', '-c', child, str(old), str(new), str(profile), job],
                 env={**os.environ, 'PYTHONPATH': src}, timeout=15, check=False)
    assert result.returncode == 73
    read_only = NativeProfileStore.peek(profile)
    assert read_only.save_parent == new and read_only.previous_save_parents == (old,)
    assert read_only.previous_save_writer == NativeSaveWriter(old, job, 1)
    reopened = NativeProfileStore(profile)
    try:
        marked = reopened.record_interrupted_save_writer(reopened.snapshot())
        assert marked.save_parent == new and marked.previous_save_parents == (old,)
        assert marked.previous_save_writer == NativeSaveWriter(old, job, 1, 'interrupted')
        assert reopened.record_interrupted_save_writer(marked) == marked
    finally:
        reopened.close()
    assert [sha256(path.read_bytes()).hexdigest() for path in (old_zip, journal)] == baseline
    assert not list(new.iterdir())
    with sqlite3.connect(journal) as database:
        assert database.execute('SELECT id,state FROM jobs').fetchall() == [(job, 'running')]
