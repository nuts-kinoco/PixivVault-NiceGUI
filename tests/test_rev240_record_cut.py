"""Synthetic, offline snapshot cut tests; application starts through native_kwargs."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from threading import Event
import sqlite3

import pytest
from pixivvault_nicegui import lightweight_backup as backup
from pixivvault_nicegui.portable_record_cut import record_scope, snapshot
from test_rev233_portable_records import profile, app, read_manifest, record


def test_backup_keeps_request_and_acceptance_at_same_cut(tmp_path,monkeypatch):
    p=profile(tmp_path/'source')
    dest=tmp_path/'backups';dest.mkdir()
    entered,attempt,release=Event(),Event(),Event()
    copy=backup._backup_sqlite_readonly
    def paused(source,target):
        if Path(source).name=='jobs.sqlite3' and not entered.is_set():
            entered.set();assert release.wait(5)
        return copy(source,target)
    def submit(s):
        token='e'*32
        rec=replace(record(),remote_id='810')
        s.remember_managed_work_id(token,rec)
        try:
            attempt.set()
            return s.enqueue_managed_download(rec,'simultaneous-810',owner=token)
        finally:s.release_managed_owner(token)
    with closing(app(p)) as s:
        # Hold only synthetic transport work outside the record transaction.
        # The backup must complete without starting any HTTP request or waiting for the job.
        blocked=Event();fetch_done=Event()
        def simulated_transport(job,context):
            blocked.set()
            if not fetch_done.wait(8):raise AssertionError('backup waited on the network/worker')
            return None
        monkeypatch.setattr(s.static_jobs,'_runner',simulated_transport)
        with monkeypatch.context() as m, ThreadPoolExecutor(2) as threads:
            m.setattr(backup,'_backup_sqlite_readonly',paused)
            saving=threads.submit(s.create_lightweight_backup,dest); assert entered.wait(5)
            active=threads.submit(submit,s);assert attempt.wait(5)
            try: assert not active.done()
            finally:release.set()
            previous=saving.result(timeout=6);job=active.result(timeout=6)
        following=s.create_lightweight_backup(dest)
        name=sha256(b'simultaneous-810').hexdigest()+'.json'
        for captured,count in ((previous,0),(following,1)):
            files=read_manifest(captured)
            assert int('data/jobs/managed/requests/'+name in files)==count
            db=captured.path/'data/jobs/managed/jobs.sqlite3'
            with closing(sqlite3.connect(db.as_uri()+'?mode=ro',uri=True)) as conn:
                assert conn.execute('SELECT count(*) FROM operations WHERE operation_id=?',('simultaneous-810',)).fetchone()==(count,)
        # Reuse actual on-disk control and remove only this fixture's intent.
        src=p.base/'artwork-originals/requests'/name;original=src.read_bytes()
        src.unlink()
        try:
            with pytest.raises(backup.LightweightBackupError) as err:s.create_lightweight_backup(dest)
            assert err.value.code=='verification_failed'
            assert {v.path for v in backup.list_valid_backups(dest)}=={previous.path,following.path}
        finally:src.write_bytes(original)
        assert blocked.is_set() and job.job_id and not p.calls
        fetch_done.set()

def test_independent_domains_do_not_block_each_other(tmp_path):
    other=tmp_path/'other'; first=tmp_path/'one'; reached=Event()
    def commit():
        with record_scope(other):reached.set()
    with ThreadPoolExecutor(1) as threads:
        with snapshot([first]):
            work=threads.submit(commit)
            assert reached.wait(3)
        work.result(timeout=3)
