"""PV rev3 #1/#3: isolated actual Windows ZIP files; no network or real data."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import os
from threading import Event
from time import monotonic
from zipfile import ZipFile

import pytest
from pixivvault_nicegui import author_storage as a
from pixivvault_nicegui.fs_paths import logical_path
from pixivvault_nicegui.job_failure import JobFailure
from pixivvault_nicegui.job_service import JobCancelled
from pixivvault_nicegui.managed_generations import _open_shared
from test_author_storage_20261219 import open_writer, png

BEFORE = 'a'*64
AFTER = 'b'*64
FIRST='work(100).png'
SECOND='work(101).png'
AID='456'


def make(tmp_path):
    w=open_writer(tmp_path)
    storage=w.author_storage
    src=tmp_path/'input.png'
    b=png()
    src.write_bytes(b)
    def output(name):
        return a.Source(src,name,len(b),sha256(b).hexdigest())
    storage.publish(AID,'author',{BEFORE:[output(FIRST)]},lambda: None)
    return w,storage,output,b


def test_prepublication_stop_then_edit_does_not_hold_existing_author(tmp_path):
    w,s,source,b=make(tmp_path)
    target=tmp_path/'author(456).zip'
    pending=logical_path(s.ledger)/'456.pending'
    try:
        initial=target.read_bytes()
        def stop():
            raise JobCancelled('synthetic stop')
        with pytest.raises(JobCancelled):
            s.publish(AID,'author',{AFTER:[source(SECOND)]},stop)
        stopped_pending=pending.exists()
        assert target.read_bytes()==initial
        with ZipFile(target,'a') as z:
            z.writestr('separate.bin',b'owner edit')
        directory=target.read_bytes()
    finally:
        w.close()
    reopen=open_writer(tmp_path)
    try:
        s=reopen.author_storage
        binding=s.binding(AID,BEFORE)
        print('REV3_STOP pending_after_stop='+str(stopped_pending)+' author_held='+str(s.author_held(AID)))
        assert not stopped_pending and not s.author_held(AID)
        assert s.read(binding,0,{'bytes':len(b),'sha256':sha256(b).hexdigest()})==b
        assert target.read_bytes()==directory and not pending.exists()
    finally:
        reopen.close()


@pytest.mark.skipif(os.name!='nt',reason='Windows NTFS share-delete behavior')
def test_zip_replaced_while_real_share_delete_reader_remains_open(tmp_path):
    w,s,source,b=make(tmp_path)
    target=tmp_path/'author(456).zip'
    pending=logical_path(s.ledger)/'456.pending'
    try:
        with _open_shared(target) as handle, ZipFile(handle) as old:
            assert old.namelist()==[FIRST]
            began=monotonic()
            s.publish(AID,'author',{AFTER:[source(SECOND)]},lambda: None)
            print('REV3_SHARED elapsed_s='+str(monotonic()-began)+' old_snapshot_open=1')
            assert old.namelist()==[FIRST] and old.read(FIRST)==b
            with ZipFile(target) as new:
                assert new.namelist()==[FIRST,SECOND] and new.read(SECOND)==b
        assert not pending.exists()
    finally:
        w.close()


@pytest.mark.skipif(os.name!='nt',reason='Windows NTFS sharing conflicts')
def test_external_nonsharing_reader_release_retries_and_preserves_zip(tmp_path,monkeypatch):
    w,s,source,b=make(tmp_path)
    target=tmp_path/'author(456).zip'
    pending=logical_path(s.ledger)/'456.pending'
    clash=Event()
    release=Event()
    actual=os.replace
    failures=[]
    def watched(src,dst):
        if logical_path(dst)!=target:
            return actual(src,dst)
        try:
            return actual(src,dst)
        except PermissionError as error:
            failures.append(error.winerror)
            clash.set()
            assert release.wait(5)
            raise
    monkeypatch.setattr(os,'replace',watched)
    reader=target.open('rb')  # a normal Windows handle: no share-delete
    try:
        with ThreadPoolExecutor(1) as pool:
            future=pool.submit(s.publish,AID,'author',{AFTER:[source(SECOND)]},lambda: None)
            try:
                assert clash.wait(5)
            finally:
                reader.close()
                release.set()
            future.result(8)
        with ZipFile(target) as new:
            assert new.namelist()==[FIRST,SECOND] and new.read(FIRST)==b
        assert not pending.exists()
        print('REV3_NONSHARING sharing_errors='+str(failures)+' retried=True')
    finally:
        reader.close()
        w.close()


@pytest.mark.skipif(os.name!='nt',reason='Windows NTFS sharing conflicts')
def test_held_external_reader_timeout_is_retryable_not_pending(tmp_path,monkeypatch):
    w,s,source,b=make(tmp_path)
    target=tmp_path/'author(456).zip'
    pending=logical_path(s.ledger)/'456.pending'
    before=target.read_bytes()
    monkeypatch.setattr(a,'_ZIP_REPLACE_BUDGET',0.06,raising=False)
    try:
        with target.open('rb'):
            try:
                s.publish(AID,'author',{AFTER:[source(SECOND)]},lambda: None)
            except (OSError,JobFailure) as exc:
                observed=getattr(exc,'reason_code',getattr(exc,'winerror',None))
            else:
                pytest.fail('replaced a non-share-delete handle')
        print('REV3_TIMEOUT code='+str(observed)+' pending='+str(pending.exists()))
        assert observed=='author_zip_busy' and not pending.exists()
        assert target.read_bytes()==before and not s.author_held(AID)
        s.publish(AID,'author',{AFTER:[source(SECOND)]},lambda: None)
        with ZipFile(target) as z:
            assert z.namelist()==[FIRST,SECOND]
    finally:
        w.close()


def test_commit_index_failure_keeps_real_recovery_record(tmp_path,monkeypatch):
    w,s,source,b=make(tmp_path)
    target=tmp_path/'author(456).zip'
    pending=logical_path(s.ledger)/'456.pending'
    actual=a._json
    def failed(path, value):
        if path.name=='456.json':
            raise OSError('synthetic index write failure')
        return actual(path,value)
    try:
        monkeypatch.setattr(a,'_json',failed)
        with pytest.raises(OSError):
            s.publish(AID,'author',{AFTER:[source(SECOND)]},lambda: None)
        assert pending.exists()
        with ZipFile(target) as z:
            assert z.namelist()==[FIRST,SECOND]
    finally:
        w.close()
        monkeypatch.setattr(a,'_json',actual)
    reopen=open_writer(tmp_path)
    try:
        assert not pending.exists() and reopen.author_storage.binding(AID,AFTER) is not None
    finally:
        reopen.close()


def test_real_held_author_restored_by_refresh_and_known_receipt_remains_readable(tmp_path):
    w,s,source,b=make(tmp_path)
    target=tmp_path/'author(456).zip'
    pending=logical_path(s.ledger)/'456.pending'
    before=target.read_bytes()
    a._json(pending,dict(name=target.name,old=target.name,before=sha256(before).hexdigest(),
                         after='e'*64,index={}))
    with ZipFile(target,'a') as z:
        z.writestr('separate.bin',b'owner edit')
    untouched=target.read_bytes()
    w.close()
    reopen=open_writer(tmp_path)
    try:
        s=reopen.author_storage
        assert s.author_held(AID) and pending.exists()
        binding=s.binding(AID,BEFORE)
        found=s.read(binding,0,{'bytes':len(b),'sha256':sha256(b).hexdigest()}) if binding else None
        assert target.read_bytes()==untouched and pending.exists()
        # Restore the exact original bytes in this synthetic fixture only.
        target.write_bytes(before)
        s.discover(())
        print('REV3_RECOVERY verified_old_receipt='+str(found==b)+' held_after_restoration='+str(s.author_held(AID)))
        assert found==b and not s.author_held(AID) and not pending.exists()
        assert target.read_bytes()==before
    finally:
        reopen.close()

def test_stop_after_durable_pending_before_replace_cleans_only_own_intent(tmp_path):
    w,s,source,b=make(tmp_path)
    target=tmp_path/'author(456).zip'
    pending=logical_path(s.ledger)/'456.pending'
    before=target.read_bytes()
    seen=[]
    def stop_at_publication():
        if pending.exists():
            seen.append(True)
            raise JobCancelled('synthetic stop after pending, before replace')
    try:
        with pytest.raises(JobCancelled):
            s.publish(AID,'author',{AFTER:[source(SECOND)]},stop_at_publication)
        assert seen and not pending.exists() and target.read_bytes()==before
        assert s.binding(AID,BEFORE) is not None and s.binding(AID,AFTER) is None
        print('REV3_LATE_STOP saw_pending='+str(len(seen))+' pending_after=False')
    finally:
        w.close()
