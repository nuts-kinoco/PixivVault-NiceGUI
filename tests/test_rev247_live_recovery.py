"""Recovery and writer progress when local records change or are incomplete."""
import asyncio, hashlib, json, os, shutil, sqlite3, threading, time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace as NS
import pytest
from pixivvault_nicegui import lightweight_backup as b
from pixivvault_nicegui.managed_novel_jobs import ManagedNovelJobs, NovelJobIntent
from pixivvault_nicegui.novel_save_presentation import build_novel_ui_fixture,FIXTURE_AUTHORS
from pixivvault_nicegui.fs_paths import native_io_path
from test_rev233_portable_records import profile,app
from test_author_storage_20261219 import wait_job

def evidence(name,**data):
    print('OBS',name,json.dumps(data,ensure_ascii=True),flush=True)
def settled(owner,id):
    deadline=time.monotonic()+5
    while time.monotonic()<deadline:
        j=owner.jobs.retained_job(id)
        if j and j.state in ('done','error','stopped'):return j
        time.sleep(.008)
    raise AssertionError(('local owner failed to settle',id))
def local_novel(p):
    from pixivvault_nicegui.services import ApplicationServices
    return ApplicationServices(novel_fixture_root=p.roots['novel_download_root'],
        novel_fixture_source=build_novel_ui_fixture(),preferences_root=p.roots['preferences_root'])
def native(p, startup=None):
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.native_profile_activation import NativeMediaStartup
    return ApplicationServices(profile_root=p.prof,native_save_parent=p.parent,
        managed_network_stop_scope=p.scope,shared_network_stop_scope=p.shared,
        _startup=startup if startup is not None else NativeMediaStartup(yield_seconds=0),
        novel_fixture_root=p.roots['novel_download_root'],novel_fixture_source=build_novel_ui_fixture(),
        preferences_root=p.roots['preferences_root'])
def issue(owner,wid):
    return owner.enqueue(NovelJobIntent(wid,FIXTURE_AUTHORS[wid],'TXT'),'receipt-'+wid)
def unit_to_fresh(p,unit,source):
    dst=p.roots['novel_download_root'];shutil.copytree(native_io_path(unit),native_io_path(dst),dirs_exist_ok=True)
    for f in native_io_path(source/'exports'/'outputs').rglob('*'):
        if f.is_file() and f.name in ('novel.txt','novel.epub'):
            rel=f.relative_to(native_io_path(source));q=native_io_path(dst)/rel;q.parent.mkdir(parents=True,exist_ok=True)
            if not q.exists():shutil.copyfile(f,q)
    return dst

@pytest.mark.parametrize('overlap',[False,True],ids=['control','retry-after-db'])
def test_retry_pair(tmp_path,monkeypatch,overlap):
    p=profile(tmp_path/'s');dst=tmp_path/'out';dst.mkdir()
    with closing(local_novel(p)) as s:
        owner=s.novel_jobs;root=owner.root;runner=owner.jobs._runner
        def failed(*args):raise ValueError('synthetic first read unavailable')
        owner.jobs._runner=failed
        job=issue(owner,'124');before=settled(owner,job.job_id);assert (before.state,before.attempt)==('error',1)
        owner.jobs._runner=runner
        def retry():
            assert owner.jobs.control(job.job_id,'retry')
            after=settled(owner,job.job_id);assert (after.state,after.attempt)==('done',2)
        copies=[]
        if not overlap:retry()
        orig=b._backup_sqlite_readonly
        def hook(src,out):
            res=orig(src,out)
            if Path(src).name=='jobs.sqlite3' and Path(src).parent==root:
                copies.append(1)
                if overlap and len(copies)==1:retry()
            return res
        with monkeypatch.context() as m:
            m.setattr(b,'_backup_sqlite_readonly',hook)
            saved=s.create_lightweight_backup(dst)
        assert b.verify_backup(saved.path)==saved and copies
        unit=saved.path/'data/jobs/novels';journal=json.loads((unit/'novel-journal.json').read_bytes())
        ledger_attempt=journal['jobs'][job.job_id]['pending']['attempt']
        with closing(sqlite3.connect((unit/'jobs.sqlite3').as_uri()+'?mode=ro',uri=True)) as db:
            payload=db.execute('SELECT payload FROM jobs WHERE job_id=?',(job.job_id,)).fetchone()[0]
            data=json.loads(payload);captured_attempt=data['attempt']
        q=profile(tmp_path/'fresh');restored=unit_to_fresh(q,unit,root)
    with closing(native(q)) as c:
        isolated=bool(c._novel_writer_unavailable);present=c.novel_jobs is not None
        out={'db_attempt':captured_attempt,'proof_attempt':ledger_attempt,'successful_backup':True,'verified_manifest':True,'job_id':job.job_id,'cold_writer_available':present,'native_write_isolated':isolated,'source_transport_calls':len(p.calls),'cold_transport_calls':len(q.calls),'archive_attempts':len(copies)}
        evidence('retry-'+str(overlap),**out)
        assert not q.calls
        assert (captured_attempt,ledger_attempt,isolated,present)==(2,2,False,True)
        assert len(copies)>=2 if overlap else len(copies)==1

@pytest.mark.skipif(os.name!='nt',reason='actual Windows byte-range lock')
@pytest.mark.parametrize('first',['writer','backup'])
def test_real_guard_order(tmp_path,monkeypatch,first):
    from pixivvault_nicegui.ugoira_practical import PracticalUgoiraJobs
    from pixivvault_nicegui.ugoira_fixtures import build_ugoira_fixture
    from pixivvault_nicegui import ugoira_storage as us
    d=tmp_path/'out';d.mkdir();root=tmp_path/'ugoira'
    with closing(PracticalUgoiraJobs(root,build_ugoira_fixture())) as owner:
        one=owner.enqueue_selection(owner.preview('123','91','frames'),'before-collection-123');assert settled(owner,one.job_id).state=='done'
        svc=NS(ugoira=owner,ugoira_root=root)
        if first=='writer':
            with us._owner_lock(root/'media',create=False):
                saved=b.create_service_backup(svc,d)
            two=owner.enqueue_selection(owner.preview('124','91','frames'),'control-after-collection-124');result=settled(owner,two.job_id)
            evidence('guard-writer',backup_ok=b.verify_backup(saved.path)==saved,second_job=result.state,stored_guard=(saved.path/'data/jobs/ugoira/media/.writer.lock').read_bytes().hex())
            assert result.state=='done';return
        locked=threading.Event();release=threading.Event();report={};errors=[];backup_lock_attempts=[]
        check=us._portable_guard_is_valid
        acquire=us._acquire_owner_lock
        def counted(fd):
            if threading.current_thread().name=='own-backup':backup_lock_attempts.append(1)
            return acquire(fd)
        def pause_with_normal_read_handle(stream):
            if threading.current_thread().name=='own-backup' and not locked.is_set():
                locked.set();assert release.wait(12)
            return check(stream)
        def collect():
            try:report['saved']=b.create_service_backup(svc,d)
            except Exception as e:errors.append(repr(e))
        with monkeypatch.context() as m:
            m.setattr(us,'_acquire_owner_lock',counted)
            m.setattr(us,'_portable_guard_is_valid',pause_with_normal_read_handle)
            t=threading.Thread(target=collect,name='own-backup');t.start()
            try:
                assert locked.wait(8)
                two=owner.enqueue_selection(owner.preview('124','91','frames'),'during-collection-124')
                result=settled(owner,two.job_id)
            finally:release.set();t.join(10)
        assert not t.is_alive() and not errors,errors
        saved=report['saved'];evidence('guard-backup',backup_ok=b.verify_backup(saved.path)==saved,second_job=result.state,code=result.error_code,backup_owned_os_locks=len(backup_lock_attempts),stored_guard=(saved.path/'data/jobs/ugoira/media/.writer.lock').read_bytes().hex())
        assert result.state=='done' and not backup_lock_attempts

def hist(dbfile):
    with closing(sqlite3.connect(dbfile.as_uri()+'?mode=ro',uri=True)) as db:
        return {'history_ids':[j for j, in db.execute('SELECT job_id FROM job_history ORDER BY job_id')],
            'operations':sorted([list(x) for x in db.execute('SELECT operation_id,job_id FROM operations')])}
@pytest.mark.parametrize('truncate',[False,True],ids=['control','one-broken'])
def test_two_retained_history(tmp_path,truncate):
    p=profile(tmp_path/'s');root=p.roots['novel_download_root'];dest=tmp_path/'out';dest.mkdir()
    with closing(local_novel(p)) as s:
        owner=s.novel_jobs; ids=[]
        for wid in ('123','124'):
            job=issue(owner,wid);assert settled(owner,job.job_id).state=='done';assert owner.jobs.control(job.job_id,'delete')
            assert owner.jobs.retained_job(job.job_id).state=='done';ids.append(job.job_id)
    # The real storage's checked read-only fallback is activated by a
    # transiently unavailable writer (control) or an incomplete local history record.
    before=hist(root/'jobs.sqlite3');assert sorted(ids)==before['history_ids']
    if truncate:
        with closing(sqlite3.connect(root/'jobs.sqlite3')) as db:
            db.execute('UPDATE job_history SET payload=substr(payload,1,length(payload)-1) WHERE job_id=?',(ids[0],));db.commit()
    # Force only the control down the same native read-only path through its
    # true exclusive job-writer owner. No lock modification in product.
    from contextlib import ExitStack
    with ExitStack() as ex:
        lock_owner = (ex.enter_context(closing(ManagedNovelJobs(root,build_novel_ui_fixture()))) if not truncate else None)
        s=ex.enter_context(closing(native(p)));assert s._novel_writer_unavailable and s.novel_jobs is None
        async def scan():
            await s.media_startup._recover(s);await s.media_startup.drain_background()
        asyncio.run(scan())
        seen=[d.work_id for o,rows in s._retained_novels.read_sources(None) if Path(o.root)==root for d in rows]
        assert sorted(seen)==['123','124'],seen
        saved=s.create_lightweight_backup(dest);assert b.verify_backup(saved.path)==saved
        unit=saved.path/'data/jobs/novels';after=hist(unit/'jobs.sqlite3')
        q=profile(tmp_path/'fresh');fresh=unit_to_fresh(q,unit,root)
    with closing(native(q)) as c:
        assert c.novel_jobs is not None
        books=[c.novel_jobs.current(wid,'TXT') for wid in ('123','124')]
        assert all(books)
        second=tmp_path/'next';second.mkdir()
        nxt=c.create_lightweight_backup(second);after2=hist(nxt.path/'data/jobs/novels/jobs.sqlite3')
        evidence('history-'+str(truncate),source=before,healthy_id=ids[1],first=after,second=after2,books=[z.work_id for z in books],no_get=len(q.calls)==0)
        assert not q.calls
        for state in [after,after2]:
            assert ids[1] in state['history_ids'] and ['receipt-124',ids[1]] in state['operations']
            assert (ids[0] in state['history_ids']) is (not truncate)
            assert (['receipt-123',ids[0]] in state['operations']) is (not truncate)

@pytest.mark.asyncio
@pytest.mark.parametrize('bad',[False,True],ids=['good-index','truncated-index'])
@pytest.mark.parametrize('starting',[False,True],ids=['normal','startup'])
async def test_settings_path(tmp_path,monkeypatch,bad,starting):
    from nicegui import ui,core,Client
    from pixivvault_nicegui.ui.shell import DemoShell
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.native_profile_activation import NativeMediaStartup
    monkeypatch.setattr(core,'loop',asyncio.get_running_loop())
    p=profile(tmp_path/'cfg');root=p.roots['novel_download_root'];store=p.roots['preferences_root']
    with closing(ManagedNovelJobs(root,build_novel_ui_fixture())) as owner:
        job=issue(owner,'124');assert settled(owner,job.job_id).state=='done'
        doc=owner.current('124','TXT')
    sidecar=root/'portable-retained-v1.json'
    correct=json.dumps({'version':1,'works':{'124:TXT':doc.receipt_sha256}}).encode('utf8')
    sidecar.write_bytes(correct[:-1] if bad else correct)
    if starting:s=native(p)
    else:s=ApplicationServices(novel_fixture_source=build_novel_ui_fixture(),novel_fixture_root=root,preferences_root=store)
    client=Client(ui.page('/_offline_settings_'+str(bad)+str(starting)))
    shell=None; err=None;has_guide=False;opened=False; transitioned='not_observed'
    try:
        assert s.novel_jobs is not None
        with client:
            shell=DemoShell(s,track_client=False)
            try:
                shell.open_preferences()
                view=shell._startup_preferences_view if starting else shell.preferences_view
                opened=bool(view is not None and view.opened)
                labels=[str(getattr(e,'text','')) for e in view.dialog.descendants()] if view else []
                has_guide=any('data/preferences' in v and str(store) in v for v in labels)
            except Exception as exc:err=type(exc).__name__
            if starting and opened:
                try:
                    await s.media_startup._recover(s); await s.media_startup.drain_background()
                    shell._sync_startup_preferences()
                    transitioned='ok' if s.media_startup.settings_generation(s) is not None else 'no_verified_generation'
                except Exception as exc:transitioned=type(exc).__name__
        evidence('settings-'+str(starting)+'-'+str(bad),normal=not starting,bad=bad,real_shell=True,opened=opened,exception=err,
                 effective_guide_visible=has_guide,after_priority_check=transitioned)
        assert opened and has_guide and err is None
        if starting: assert transitioned=='ok'
        if bad:
            assert '保存記録' in view.backup_unavailable.text and view.backup_unavailable.visible
            options=shell._settings_options()
            assert options['create_backup'] is None and '保存記録' in options['backup_unavailable_reason']
            assert sidecar.read_bytes()==correct[:-1]  # settings never repairs or overwrites the source.
    finally:
        if shell is not None:shell.close()
        client.delete();s.close()

def test_full_media_native_overlap_observation(tmp_path,monkeypatch):
    """Determine scope of finding 1 with native managed+author media also configured."""
    import sys,traceback
    p=profile(tmp_path/'s');dest=tmp_path/'out';dest.mkdir();checks=[]
    with closing(app(p)) as s:
        owner=s.novel_jobs; orig=owner.jobs._runner
        def fail(*args):raise ValueError('synthetic first read unavailable')
        owner.jobs._runner=fail;j=issue(owner,'124');assert settled(owner,j.job_id).state=='error';owner.jobs._runner=orig
        copy=b._backup_sqlite_readonly
        def record(src,out):
            result=copy(src,out)
            if not checks and Path(src).parent==owner.root and Path(src).name=='jobs.sqlite3':
                assert owner.jobs.control(j.job_id,'retry')
                limit=time.monotonic()+1
                while time.monotonic()<limit:
                    state=owner.jobs.retained_job(j.job_id).state
                    if state=='done':break
                    time.sleep(.015)
                thread=owner.jobs._thread;fr=sys._current_frames().get(thread.ident);stack=[] if fr is None else [k.name for k in traceback.extract_stack(fr)]
                checks.append({'state_before_return':state,'stack_functions':stack,'real_owner_thread_alive':thread.is_alive()})
            return result
        with monkeypatch.context() as m:
            m.setattr(b,'_backup_sqlite_readonly',record)
            archived=s.create_lightweight_backup(dest)
        done=settled(owner,j.job_id)
        assert checks and done.state=='done' and b.verify_backup(archived.path)==archived
        unit=archived.path/'data/jobs/novels';q=profile(tmp_path/'fresh');unit_to_fresh(q,unit,owner.root)
    with closing(native(q)) as restored:
        evidence('retry-native-all',during_db_cut=checks[0],state_after_backup=done.state,
                 restored_writer=restored.novel_jobs is not None,source_modes='Native application + artwork managed root and author media',
                 real_fetches=len(p.calls)+len(q.calls))
        ledger=json.loads((unit/'novel-journal.json').read_bytes());assert ledger['jobs'][j.job_id]['pending']['attempt']==2
        assert checks[0]['state_before_return']!='done' and restored.novel_jobs is not None and not restored._novel_writer_unavailable


@pytest.mark.skipif(os.name!='nt',reason='real Windows byte-range lock')
def test_foreign_held_guard_and_corrupt_unlocked_guard(tmp_path):
    import msvcrt
    from pixivvault_nicegui import ugoira_storage as us
    store=us.UgoiraFrameStore(tmp_path/'media');store._prepare_root()
    with us._owner_lock(store.root):pass
    guard=store.root/'.writer.lock'
    # An independent real file handle, not the registered in-process writer.
    with guard.open('r+b',buffering=0) as other:
        msvcrt.locking(other.fileno(),msvcrt.LK_NBLCK,1)
        try: assert us.portable_guard_value(guard)==b'0'
        finally:
            other.seek(0);msvcrt.locking(other.fileno(),msvcrt.LK_UNLCK,1)
    guard.write_bytes(b'X')
    with pytest.raises(us.UgoiraStorageError):us.portable_guard_value(guard)
    assert guard.read_bytes()==b'X'
