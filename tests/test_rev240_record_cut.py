"""Record consumer order, bidirectional queue progress and full offline restore under activity."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace as NS
from threading import Event,Thread
import json,os,shutil,sqlite3,time,traceback
import pytest
from pixivvault_nicegui import lightweight_backup as backup
from pixivvault_nicegui.viewer_gif import save_gif,DisplayedGif
from pixivvault_nicegui.managed_novel_jobs import NovelJobIntent
from pixivvault_nicegui.ugoira_fixtures import build_ugoira_fixture
from pixivvault_nicegui.extension_bridge import ExtensionDownload
from test_rev233_portable_records import (profile, app, read_manifest,recorded, record,STORAGE_FOLDER,
                                         FIXTURE_AUTHORS,test_roundtrip_empty_profile_and_next_backup as cold)
from test_author_storage_20261219 import Context
from test_managed_downloads import Client

def add(service,rec,op):
    token='a'*32;service.remember_managed_work_id(token,rec)
    try:return service.enqueue_managed_download(rec,op,owner=token)
    finally:service.release_managed_owner(token)

def test_slow_output_does_not_pin_queue_sqlite(tmp_path,monkeypatch):
    p=profile(tmp_path/'source'); dest=tmp_path/'backups';dest.mkdir()
    reached,continued,worker_started,finish,finished=Event(),Event(),Event(),Event(),Event()
    src_connect=sqlite3.connect; events=[];files=[]
    def measured(target,*a,**kw):
        db=src_connect(target,*a,**kw)
        text=str(target)
        if not files and backup.TEMP_PREFIX in text and text.endswith('jobs.sqlite3') and 'managed' in text:
            files.append(text);reached.set()
            # Force a real slow destination AFTER the source was detached.
            if not finished.wait(1.5):events.append('writer did not finish while destination blocked')
            time.sleep(.5);continued.set()
        return db
    def runner(job,ctx):
        worker_started.set();assert finish.wait(4);ctx.progress(1,1)
        return 'synthetic-terminal'
    with closing(app(p)) as s, ThreadPoolExecutor(1) as pool:
        monkeypatch.setattr(s.static_jobs,'_runner',runner)
        first=add(s,record(),'timing-first');assert worker_started.wait(4)
        with monkeypatch.context() as scoped:
            scoped.setattr(sqlite3,'connect',measured)
            saving=pool.submit(s.create_lightweight_backup,dest);assert reached.wait(4)
            finish.set()
            second=add(s,replace(record(),remote_id='810'),'timing-second')
            until=time.monotonic()+1
            while time.monotonic()<until and s.static_jobs.retained_job(second.job_id).state!='done':time.sleep(.005)
            assert [s.static_jobs.retained_job(x.job_id).state for x in (first,second)]==['done','done']
            finished.set();archive=saving.result(6)
        assert not events and continued.is_set() and backup.verify_backup(archive.path)==archive
        # If SQLite saw the first job but not the second, that is the earlier
        # valid cut. If it saw a job, its durable request must be present.
        opfile=lambda op:'data/jobs/managed/requests/'+sha256(op.encode()).hexdigest()+'.json'
        baseline=read_manifest(archive)
        with closing(src_connect((archive.path/'data/jobs/managed/jobs.sqlite3').as_uri()+'?mode=ro',uri=True)) as conn:
            assert all(opfile(k) in baseline for k, in conn.execute('SELECT operation_id FROM operations'))
        latest=s.create_lightweight_backup(dest);assert all(opfile(o) in read_manifest(latest) for o in ['timing-first','timing-second'])

def test_missing_stable_request_rejected_not_published(tmp_path,monkeypatch):
    p=profile(tmp_path/'source');dest=tmp_path/'backups';dest.mkdir()
    with closing(app(p)) as s:
        s.static_jobs._runner=lambda j,c:'synthetic-local'
        job=add(s,record(),'stable')
        limit=time.monotonic()+3
        while time.monotonic()<limit and s.static_jobs.retained_job(job.job_id).state!='done':time.sleep(.01)
        path=p.base/'artwork-originals/requests'/(sha256(b'stable').hexdigest()+'.json')
        path.unlink()
        attempts=[]; verify=backup.backup_unit_verify.verify
        def count_attempts(*args):
            attempts.append(1);return verify(*args)
        monkeypatch.setattr(backup.backup_unit_verify,'verify',count_attempts)
        with pytest.raises(backup.LightweightBackupError) as obs:s.create_lightweight_backup(dest)
        assert 1<=len(attempts)<=2
        assert obs.value.code=='verification_failed' and not backup.list_valid_backups(dest)

def test_20_live_cuts_each_cold_restore(recorded,tmp_path_factory,monkeypatch):
    return run_live_cuts(recorded,tmp_path_factory.mktemp('lc'),monkeypatch,20)

def run_live_cuts(recorded,tmp_path,monkeypatch,shots):
    e=recorded;p=e.p; stop=Event(); first_activity=Event();events=[];issues=[];captured=[]
    dest=tmp_path/'captures';dest.mkdir();s=app(p)
    s.live_client._verified_identity='55'
    writer=s.managed_downloads;writer.client=Client()
    original=writer.resolve_record
    def hot(wid):return replace(record(),remote_id=str(wid),author_id='910',author_name='hot-unique')
    revisions={}
    writer.resolve_record=lambda wid: revisions.get(wid,hot(wid)) if int(wid)>=85000 else original(wid)
    s.ugoira.source=build_ugoira_fixture();s.enable_batch_runs();ext=s.enable_extension_commands()
    s.static_jobs._runner=lambda j,c:writer.run(j,c)
    def mark(tag):events.append((time.monotonic_ns(),tag))
    def wait(owner,j):
        until=time.monotonic()+8
        while time.monotonic()<until:
            seen=owner.retained_job(j)
            if seen and seen.state in ('done','error','stopped'):
                assert seen.state=='done',(seen.kind,seen.error_code,seen.state)
                return seen
            time.sleep(.012)
        import sys
        frame=sys._current_frames().get(owner._thread.ident)
        raise AssertionError(('queue stalled',j,owner.retained_job(j),traceback.format_stack(frame)[-12:] if frame else 'worker stopped'))
    def produce():
        try:
            i=0
            while not stop.is_set():
                wid=str(85000+i);dto=hot(wid)
                static=add(s,dto,'live-static-'+wid);mark('accept');first_activity.set()
                wait(s.static_jobs,static.job_id);mark('managed_publish')
                from pixivvault_nicegui.managed_download_requests import ManagedAuthorIntent
                prev=writer.verified_saved_receipt(wid)
                date='2026-12-01'
                writer.client.get_artwork_update_revision=lambda work,aid:dict(
                    author_id=aid,page_count=2,illustration_type=0,update_date=date)
                revised=replace(dto,title='revised-'+wid);revisions[wid]=revised
                intent=ManagedAuthorIntent(revised,'follow',date,prev[2],'updated',prev[0])
                writer.run(NS(kind='pixiv-illust',target_id=wid,job_id=('%032x'%(90000+i))),Context(),intent=intent)
                assert writer.verified_saved_receipt(wid)[0]!=prev[0]
                mark('managed_update')
                # Local ZIP append, real saved page and displayed GIF publication.
                pagewid=str(185000+i);writer.client.get_artwork_original_pages=lambda w:[f'https://i.pximg.net/{w}_p0.png',f'https://i.pximg.net/{w}_p1.png']
                single=writer.save_viewer_page(pagewid,1,2,'910',lambda:hot(pagewid));mark('single')
                gifwid=str(285000+i);gif=save_gif(writer,DisplayedGif(replace(hot(gifwid),illustration_type=2,page_count=1),e.raw,sha256(e.raw).hexdigest()));mark('gif')
                from pixivvault_nicegui import viewer_exports
                viewer_exports.publish(s.save_exports,single,use_work_folder=False);mark('recent')
                run=s.batch_run_ledger.begin_run('authors','manual','illust',['910'],account_id='55');s.batch_run_ledger.set_run_state(run,'stopped');mark('batch')
                jid=ext.enqueue(ExtensionDownload('work','123',True));wait(ext.jobs,jid);mark('extension')
                current=s.novel_jobs.current('124','BOTH')
                args=() if current is None else (current.relative_receipt,current.receipt_sha256)
                nj=s.novel_jobs.enqueue(NovelJobIntent('124',FIXTURE_AUTHORS['124'],'BOTH',*args),'live-novel-'+wid);wait(s.novel_jobs.jobs,nj.job_id);mark('novel')
                ani=s.ugoira.enqueue_selection(s.ugoira.preview('124','91','gif'),'live-animation-'+wid)
                wait(s.ugoira.jobs,ani.job_id);s.ugoira.current('124','gif');mark('animation')
                ex=s.save_exports.enqueue_media('novel','124','BOTH',FIXTURE_AUTHORS['124'])
                wait(s.save_exports.jobs,ex.job_id);mark('export')
                ret=s.retire_settled_author_jobs([NS(job_id=static.job_id,kind='illustration')]);mark('retirement' if ret else 'retirement_checked')
                i+=1
        except BaseException:
            issues.append(traceback.format_exc())
            (tmp_path/'hot-producer-failure.txt').write_text(str((getattr(s.static_jobs._thread,'ident',None),bool(s.static_jobs._thread and s.static_jobs._thread.is_alive()),s.static_jobs._closing,s.static_jobs._fatal,s.static_jobs.snapshot()))+'\n'+issues[-1],'utf8')
            first_activity.set()
    import threading
    hook=threading.excepthook
    def note_unhandled(args):
        (tmp_path/'owned-thread-error.log').write_text(''.join(traceback.format_exception(args.exc_type,args.exc_value,args.exc_traceback)),'utf8')
        hook(args)
    monkeypatch.setattr(threading,'excepthook',note_unhandled)
    dispatch=s.static_jobs._dispatch_admission
    def trace_admission(job):
        try:return dispatch(job)
        except BaseException:
            (tmp_path/'admission-error.log').write_text(traceback.format_exc(),'utf8');raise
    monkeypatch.setattr(s.static_jobs,'_dispatch_admission',trace_admission)
    original_write=s.static_jobs._store.write
    def traced_write(*a,**kw):
        try:return original_write(*a,**kw)
        except BaseException:
            (tmp_path/'store-error.log').write_text(traceback.format_exc(),'utf8');raise
    monkeypatch.setattr(s.static_jobs._store,'write',traced_write)
    (tmp_path/'initial-queue.txt').write_text(str((getattr(s.static_jobs._thread,'ident',None),bool(s.static_jobs._thread and s.static_jobs._thread.is_alive()),s.static_jobs._closing,s.static_jobs._fatal,s.static_jobs.snapshot())),'utf8')
    thread=Thread(target=produce,name='generated-local-saves');thread.start()
    try:
        assert first_activity.wait(5)
        for i in range(shots):
            assert not issues,issues
            area=tmp_path/f'c{i:02d}';area.mkdir(); kept=area/'separate';kept.mkdir()
            def preserve(root,entries):
                verify(root,entries)
                # Copy only separately kept simulated contents alongside this exact managed cut.
                seen={}
                for f in p.parent.rglob('*'):
                    if not f.is_file():continue
                    rel=f.relative_to(p.parent)
                    if any(x in ('incomplete','.staging','gif-incomplete','mp4-incomplete','generation-incomplete','codec-incomplete') for x in rel.parts):continue
                    if f.suffix.lower() not in {'.png','.jpg','.jpeg','.gif','.mp4','.webp','.zip','.txt','.epub'} and '.bodies' not in rel.parts:continue
                    q=kept/rel;q.parent.mkdir(parents=True,exist_ok=True)
                    ident=(f.stat().st_dev,f.stat().st_ino)
                    if ident in seen and f.stat().st_nlink>1:os.link(seen[ident],q)
                    else:shutil.copyfile(f,q)
                    seen[ident]=q
            verify=backup._verify_managed_copy
            with monkeypatch.context() as m:
                m.setattr(backup,'_verify_managed_copy',preserve)
                archived=s.create_lightweight_backup(dest)
            captured.append(NS(**{**vars(e),'area':area,'saved':archived,'members':read_manifest(archived),
                'separate_parent':kept,'live_capture':True}))
            time.sleep(.10)
    finally:
        stop.set();thread.join(15);s.close()
    assert not thread.is_alive() and not issues,issues
    assert {'accept','managed_publish','managed_update','single','gif','recent','batch','extension','novel','animation','export','retirement'} <= {v for _,v in events},events
    for i,item in enumerate(captured):
        cold(item)
        assert len(backup.list_valid_backups(item.area/'next'))==1
        print('cold verified; no external lookup; next backup valid',i+1,flush=True)
        (item.area/'witness.json').write_text(json.dumps({
            'ordinal':i+1,'manifest_sha256':sha256(item.saved.manifest_path.read_bytes()).hexdigest(),
            'next_manifest_sha256':sha256(backup.list_valid_backups(item.area/'next')[0].manifest_path.read_bytes()).hexdigest(),
            'cold_public_reads':True,'cold_transport_calls':0},indent=2),'utf8')
    (tmp_path/'activity.json').write_text(json.dumps({'events':events,'issues':issues,'closed_producer':not thread.is_alive(),'snapshots':len(captured)}),'utf8')
    assert len(captured)==shots

def test_managed_retirement_after_sqlite_snapshot_retries(tmp_path,monkeypatch):
    p=profile(tmp_path/'source');dst=tmp_path/'out';dst.mkdir()
    with closing(app(p)) as s:
        s.static_jobs._runner=lambda j,c:'synthetic-local'
        one=add(s,record(),'retired-at-cut')
        until=time.monotonic()+4
        while time.monotonic()<until and s.static_jobs.retained_job(one.job_id).state!='done':time.sleep(.01)
        snap=backup._backup_sqlite_readonly;copies=[]
        def retire_after_db(src,dest):
            answer=snap(src,dest)
            if Path(src).parent.name=='artwork-originals' and Path(src).name=='jobs.sqlite3':
                copies.append(1)
                if len(copies)==1:
                    assert s.static_jobs.retire_jobs([one.job_id])==(one.job_id,)
                    assert s._managed_requests.release(['retired-at-cut'])==1
            return answer
        with monkeypatch.context() as m:
            m.setattr(backup,'_backup_sqlite_readonly',retire_after_db)
            out=s.create_lightweight_backup(dst)
        assert 2<=len(copies)<=6 and len(backup.list_valid_backups(dst))==1
        with closing(sqlite3.connect((out.path/'data/jobs/managed/jobs.sqlite3').as_uri()+'?mode=ro',uri=True)) as db:
            assert db.execute('SELECT COUNT(*) FROM operations WHERE job_id=?',(one.job_id,)).fetchone()==(0,)
        assert not any(x.endswith('/'+sha256(b'retired-at-cut').hexdigest()+'.json') for x in read_manifest(out))

def test_auto_zip_publication_at_database_cut(tmp_path,monkeypatch):
    from test_author_storage_20261219 import open_writer,Job,wait_job
    from pixivvault_nicegui.services import ApplicationServices
    area=tmp_path/'source';area.mkdir()
    with closing(open_writer(area,native=False)) as w:w.run(Job('710'),Context())
    root=area/STORAGE_FOLDER/'artwork-originals';out=tmp_path/'out';out.mkdir()
    from test_parity_b_recent_backup import MixedSource
    with closing(ApplicationServices(pixiv_download_root=root,live_client=MixedSource(),preferences_root=area/'preferences')) as s:
        exportdir=area/STORAGE_FOLDER/'export-staging';s.configure_save_exports(exportdir)
        ex=s.save_exports; proof=[(k['work_id'],d) for rel,k,d in ex.author_snapshot('456')];assert proof
        source_copy=backup._backup_sqlite_readonly;publication=[]
        def publish_between(src,dst):
            res=source_copy(src,dst)
            if not publication and Path(src).name=='jobs.sqlite3' and Path(src).parent.name=='export-staging':
                j=ex.enqueue('auto-zip',dict(author_id='456',proofs=proof));publication.append(j.job_id)
            return res
        with monkeypatch.context() as m:
            m.setattr(backup,'_backup_sqlite_readonly',publish_between)
            first=s.create_lightweight_backup(out)
        assert publication and backup.verify_backup(first.path)==first
        until=time.monotonic()+6
        while time.monotonic()<until and ex.jobs.retained_job(publication[0]).state not in ('done','stopped','error'):time.sleep(.01)
        done=ex.jobs.retained_job(publication[0]);assert done.state=='done'
        newer=s.create_lightweight_backup(out);keys=read_manifest(newer)
        assert 'data/jobs/exports/'+done.result in keys

def test_animation_fetch_and_publication_during_captured_db(tmp_path,monkeypatch):
    from pixivvault_nicegui.ugoira_practical import PracticalUgoiraJobs
    root=tmp_path/'ugoira';dest=tmp_path/'out';dest.mkdir()
    src=build_ugoira_fixture();archive=src.archive
    requested,ready,committed,proceed=Event(),Event(),Event(),Event()
    def local_payload(manifest):
        requested.set();assert ready.wait(5);return archive(manifest)
    src.archive=local_payload
    with closing(PracticalUgoiraJobs(root,src)) as owner:
        original_read=owner._read_stored_source
        def read_pair(spec,pointer,checkpoint):
            result=original_read(spec,pointer,checkpoint)
            if not committed.is_set():
                committed.set();assert proceed.wait(5)
            return result
        owner._read_stored_source=read_pair
        j=owner.enqueue_selection(owner.preview('123','91','frames'),'source-during-snapshot')
        assert requested.wait(4);copy=backup._backup_sqlite_readonly;events=[]
        def permit_local_fetch(source,out):
            saved=copy(source,out)
            if Path(source).name=='jobs.sqlite3' and not events:
                events.append('captured');ready.set();assert committed.wait(3)
            return saved
        try:
            with monkeypatch.context() as m:
                m.setattr(backup,'_backup_sqlite_readonly',permit_local_fetch)
                result=backup.create_service_backup(NS(ugoira=owner,ugoira_root=root),dest)
            manifest=read_manifest(result)
            proof=[k for k in manifest if k.endswith('/source-proof.json')]
            pointer=[k for k in manifest if k.endswith('/source-pointer.json')]
            assert len(proof)==len(pointer)==1
            from pixivvault_nicegui.fs_paths import native_io_path
            assert json.loads(native_io_path(result.path/proof[0]).read_bytes())==json.loads(native_io_path(result.path/pointer[0]).read_bytes())
        finally:ready.set();proceed.set()
        deadline=time.monotonic()+4
        while time.monotonic()<deadline and owner.jobs.retained_job(j.job_id).state!='done':time.sleep(.02)
        assert owner.jobs.retained_job(j.job_id).state=='done'
        assert backup.verify_backup(result.path)==result
