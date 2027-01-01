"""Complete portable units, real owners, no downloads or real profiles.

The fixture creates the source history once. The first backup is made only
after reopening, before either of the lazy history screens has been opened.
"""
import asyncio
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import shutil
import os
import sys
import sqlite3
import time
from types import SimpleNamespace as NS
from PIL import Image
import pytest

from pixivvault_nicegui import backup_registry as reg, lightweight_backup as backup
from pixivvault_nicegui.bootstrap import prepare_extension_receiver,register_pages
from pixivvault_nicegui.duplicate_inspection import ManagedDuplicateInspection
from pixivvault_nicegui.extension_bridge import ExtensionDownload
from pixivvault_nicegui.managed_network_stop_profile_scope import ManagedProfileNetworkStopScope
from pixivvault_nicegui.managed_network_stop_storage_binding import prepare_native_storage_binding, bind_new_native_storage
from pixivvault_nicegui.managed_network_stop_shared_transport import create_shared_profile_reader
from pixivvault_nicegui.managed_novel_jobs import NovelJobIntent
from pixivvault_nicegui.native_profile import NativeProfileStore, provision_storage, native_kwargs, STORAGE_FOLDER, ROOT_NAMES
from pixivvault_nicegui.native_profile_activation import NativeMediaStartup
from pixivvault_nicegui.novel_save_presentation import build_novel_ui_fixture,FIXTURE_AUTHORS
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ugoira_practical import PinnedUgoiraSource, PracticalUgoiraJobs
from pixivvault_nicegui.ugoira_fixtures import build_ugoira_fixture
from pixivvault_nicegui.viewer_gif import DisplayedGif, save_gif, read_gif
from stage5_generated_shared_owner import generated_shared_scope
from test_author_storage_20261219 import open_writer, Job, Context, record, png, wait_job
from test_managed_quarantine import plan_for

def profile(z, *, authenticated=True):
    z.mkdir(); parent=z/'save';parent.mkdir(); profile=z/'profile'; cred=z/'cred'/'generated.txt'; cred.parent.mkdir()
    cred.write_text('# Netscape HTTP Cookie File\n.pixiv.net\tTRUE\t/\tTRUE\t'+str(int(time.time())+86400)+'\tPHPSESSID\t55_syntheticOnly\n',encoding='utf8')
    NativeProfileStore(profile).close(); scope=ManagedProfileNetworkStopScope(profile)
    shared=generated_shared_scope(z);scope.shared_owner=shared
    # Run the unconfigured runtime first, exactly where preferences are created.
    # The second machine takes the same first-launch path before restoration.
    result = NS(z=z,parent=parent,prof=profile,cred=cred,scope=scope,shared=shared,calls=[])
    with closing(NativeProfileStore(profile)) as store:
        with closing(app(result)): pass
        snap=store.update(cookie_file=cred if authenticated else None,save_parent=parent,expected_revision=0)
        prepare_native_storage_binding(scope,parent)
        planned=provision_storage(snap,profile,defer_default_model=True)
        bind_new_native_storage(scope,parent)
        selected=native_kwargs(snap,profile,defer_default_model=True)
    result.base=parent/STORAGE_FOLDER
    # Only for populating synthetic inputs; service roots come exclusively
    # from the production launcher and register_pages, never from this map.
    result.roots={key:selected.get(key,value) for key,value in planned.items()}
    return result

def app(p):
    from unittest.mock import patch
    from pixivvault_nicegui import managed_network_stop_shared_transport as access
    with closing(NativeProfileStore(p.prof)) as store:
        snap=store.snapshot()
        selected=native_kwargs(snap,p.prof,defer_default_model=True)
    facade=NS(store=NS(root=p.prof),launch_snapshot=snap,cookie_expiry_coordinator=lambda:None)
    factory=access.create_shared_profile_reader
    def wire(req,*args):
        p.calls.append(req.full_url)
        raise AssertionError('unchecked external request')
    def fake_transport(*args,**kw):
        return factory(*args,transport=wire,**kw)
    # Normal non-listening registration/data-owner construction. Do not run
    # registered HTTP or external background jobs in a backup acceptance test.
    from pixivvault_nicegui import bootstrap
    build=bootstrap._build_owned_media_readers
    def with_fixture_sources(**kw):
        live,novel,nroot,ugo,uroot=build(**kw)
        if novel is not None and p.z.name=='s':
            # Only the source's media provider is synthetic, not its storage
            # selection, native route, queue, ownership or restore reader.
            novel._reader.close()
            novel=build_novel_ui_fixture()
        return live,novel,nroot,ugo,uroot
    with patch.object(access,'create_shared_profile_reader',fake_transport), patch.object(
            bootstrap,'_build_owned_media_readers',with_fixture_sources):
        return register_pages(**selected, bookmark_account_id=('55' if 'save_export_root' in selected else None),
                              native_profile=facade, _save_snapshot=snap,
                              managed_network_stop_scope=p.scope, shared_network_stop_scope=p.shared,
                              _runtime_startups=[])

def guide_locations(services):
    return {line[1:].split(' → ',1)[0]:Path(line.split(' → ',1)[1])
            for _,_,lines in backup.restore_guide_sections(services) for line in lines
            if line.startswith('・data/') and ' → ' in line}

def settings(s, *, seed=False):
    from pixivvault_nicegui.failed_record_dismissals import source_namespace,FailureDismissals,FailureRecord
    pref=s.preferences; choices=s.recommendations.preferences
    activity=FailureRecord('123','456','fixture','novel','timeout','2027-01-01',1)
    ns=source_namespace(Path(__file__).parent/'offline_only.csv')
    with closing(FailureDismissals(s.preferences_root/'failure-dismissals')) as hidden:
        if seed:
            for k,v in [('novel_save_format','txt'),('ugoira_save_format','mp4'),('use_work_folder','1')]:
                pref.set_setting(k,v)
            choices.apply('author','456',True,expected_revision=choices.snapshot()[0])
            hidden.dismiss(ns,(activity,),expected_revision=hidden.snapshot(ns,(activity,))[0])
        return ([pref.get_setting(k) for k in ('novel_save_format','ugoira_save_format','use_work_folder')],
                choices.snapshot()[1].get(('author','456'),False),len(hidden.snapshot(ns,(activity,))[1])==0)

def read_manifest(saved):
    assert backup.verify_backup(saved.path)==saved
    return {e['path']:e['sha256'] for e in json.loads(saved.manifest_path.read_bytes())['files']}

def test_next_backup_after_restore_without_cookie(tmp_path, record_property):
    from pixivvault_nicegui.backup_unit_verify import jobs
    from pixivvault_nicegui.batch_runs import BatchRunLedger
    from pixivvault_nicegui.managed_novel_jobs import ManagedNovelJobs
    from pixivvault_nicegui.novel_save_presentation import NovelSavePresentation

    source = profile(tmp_path / 's')
    restored = profile(tmp_path / 'r', authenticated=False)
    with closing(open_writer(source.parent)) as owner:
        owner.run(Job('310'), Context())
    novel_root = source.roots['novel_download_root']
    with closing(ManagedNovelJobs(novel_root, build_novel_ui_fixture())) as owner:
        for fmt in ('TXT', 'EPUB'):
            job = owner.enqueue(NovelJobIntent('123', FIXTURE_AUTHORS['123'], fmt), 'a3-' + fmt)
            wait_job(owner, job)
    with closing(BatchRunLedger(source.base / 'batch-runs')) as ledger:
        run = ledger.begin_run('authors', 'manual', 'illust', ['456'], account_id='55')
        ledger.set_run_state(run, 'done')
    out = tmp_path / 'backup'
    out.mkdir()
    with closing(app(source)) as services:
        services.preferences.set_setting('novel_save_format', 'txt')
        asyncio.run(services.discovery.record_view('310', artwork=replace(record(), remote_id='310')))
        first = services.create_lightweight_backup(out)
    original = read_manifest(first)
    for prefix in ('storage/author-storage', 'storage/managed', 'jobs/novels',
                   'jobs/batch-runs', 'learning/discovery', 'learning/recommendations', 'preferences'):
        assert any(name.startswith(f'data/{prefix}/') for name in original)

    with closing(app(restored)) as configured:
        destinations = guide_locations(configured)
    for unit in reg.UNITS:
        key = 'data/' + unit.destination
        contents = first.path / key
        if contents.is_dir():
            # The fixed guide uses paths relative to the selected save parent
            # for units whose effective root is not available yet.
            shutil.copytree(contents, restored.parent / destinations[key], dirs_exist_ok=True)
    for archive in source.parent.glob('*.zip'):
        shutil.copy2(archive, restored.parent / archive.name)
    for body in (novel_root / 'exports' / 'outputs').glob('*/*'):
        if body.suffix in ('.txt', '.epub'):
            shutil.copy2(body, restored.roots['novel_download_root'] / body.relative_to(novel_root))

    with closing(app(restored)) as reopened:
        assert reopened.managed_downloads is reopened.novel_jobs is reopened.live_client is None
        assert reopened.preferences.get_setting('novel_save_format') == 'txt'
        view = NovelSavePresentation(reopened, library=True)
        books = view.library()
        assert {book.output_format for book in books} == {'TXT', 'EPUB'}
        assert all(view.read_saved(book) for book in books)
        rows, _ = jobs(restored.roots['novel_download_root'])
        assert sorted(row.state for row in rows) == ['done', 'done']
        second = reopened.create_lightweight_backup(out)
        assert reopened.managed_downloads is reopened.novel_jobs is reopened.live_client is None

    next_members = read_manifest(second)
    record_property('original_files', len(original))
    record_property('next_files', len(next_members))
    assert not source.calls and not restored.calls
    assert len(next_members) == len(original)
    assert next_members.keys() == original.keys()
    assert destinations['data/storage/managed'] == restored.roots['pixiv_download_root']
    assert destinations['data/jobs/novels'] == restored.roots['novel_download_root']
    for saved in (first, second):
        history = saved.path / 'data' / 'learning' / 'discovery' / 'learning.sqlite3'
        with closing(sqlite3.connect(history.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
            assert db.execute('SELECT SUM(open_count) FROM discovery_view_history').fetchone() == (1,)


@pytest.fixture(scope='module')
def recorded(tmp_path_factory):
    area=tmp_path_factory.mktemp('pv-portable-roundtrip'); p=profile(area/'s')
    with closing(open_writer(p.parent,native=False)) as w:
        for wid in ('210','211','212'): w.run(Job(wid),Context())
        with closing(ManagedDuplicateInspection(w)) as ins:
            for key,op,mode in [('210:2','a'*32,'copy'),('211:2','b'*32,'move')]:
                r=ins.execute(plan_for(ins,key),operation_id=op,**({} if mode=='copy' else dict(mode='move',confirmed_move=True)))
                assert len(r.committed)==1 and not r.failed
    with closing(open_writer(p.parent)) as w:
        w.run(Job('310'),Context())
        w.client.get_artwork_original_pages=lambda _:['https://i.pximg.net/410_p0.png','https://i.pximg.net/410_p1.png']
        sp=w.save_viewer_page('410',1,2,'456',lambda:replace(record(),remote_id='410'))
        buf=BytesIO(); images=[Image.new('RGB',(11,9),color) for color in ('red','blue','yellow')]; images[0].save(buf,'GIF',save_all=True,append_images=images[1:],duration=[50,100,170],loop=0);raw=buf.getvalue()
        gif=save_gif(w,DisplayedGif(replace(record(),remote_id='510',illustration_type=2,page_count=1),
                          raw,sha256(raw).hexdigest()))
        from pixivvault_nicegui.saved_ai_metadata import record_observation
        record_observation(w,'410',sp.receipt_sha256,1)
        assert (p.base/'ai-facts'/sp.receipt_sha256).is_file()
        with closing(PracticalUgoiraJobs(p.roots['ugoira_root'],build_ugoira_fixture(),author_storage=w.author_storage)) as own:
            w.author_storage.services.ugoira=own
            animations={}
            for wid,fmt in [('123','gif'),('124','frames')]:
                j=own.enqueue_selection(own.preview(wid,'91',fmt),'test-ugoira-'+wid)
                wait_job(own,j)
                e=own.current(wid,fmt)
                assert len(own.playback(e)['frames'])==3
                animations[wid,fmt]=(j.job_id,e['proof']['sha256'])
    # Independent author-folder, single-page, displayed animation, bookmark
    # master and star paths coexist with (not instead of) all zipped routes.
    with closing(open_writer(p.parent,settings={'zip_all_after_download':'0','bookmark_download_mode':'link'})) as w:
        source=lambda wid:replace(record(),remote_id=wid,author_id='678',author_name='folder')
        w.resolve_record=source
        w.client.get_artwork_original_pages=lambda wid:[f'https://i.pximg.net/{wid}_p0.png',f'https://i.pximg.net/{wid}_p1.png']
        (p.parent/'folder(678)').mkdir()
        nonzip=w.save_viewer_page('610',1,2,'678',lambda:source('610'))
        ngif=save_gif(w,DisplayedGif(replace(source('611'),illustration_type=2,page_count=1),raw,sha256(raw).hexdigest()))
        w.author_storage.remember_bookmark('test','678','illustration','612')
        w.run(Job('612'),Context())
        primary=p.parent/'folder(678)'
        star=next(p.parent.glob('☆*'))
        left,right=next((f,g) for f in primary.rglob('*') if f.is_file()
                        for g in star.rglob('*') if g.is_file() and f.samefile(g))
        pair=(left.relative_to(p.parent),right.relative_to(p.parent))
    from pixivvault_nicegui.managed_novel_jobs import ManagedNovelJobs
    with closing(ManagedNovelJobs(p.roots['novel_download_root'], build_novel_ui_fixture())) as nj:
        novel={}
        for fmt in ('TXT','EPUB'):
            j=nj.enqueue(NovelJobIntent('123',FIXTURE_AUTHORS['123'],fmt),'test-novel-'+fmt)
            wait_job(nj,j); novel[fmt]=nj.current('123',fmt).receipt_sha256
        historical=nj.enqueue(NovelJobIntent('124',FIXTURE_AUTHORS['124'],'TXT'),'test-deleted-124')
        wait_job(nj,historical)
        historical_proof=nj.current('124','TXT').receipt_sha256
        assert nj.jobs.control(historical.job_id,'delete') and nj.jobs.retained_job(historical.job_id).state=='done'

    with closing(app(p)) as s:
        from pixivvault_nicegui.derived_tags import DerivedTagStore
        from pixivvault_nicegui.unread_ledger import UnreadLedger
        from pixivvault_nicegui.bookmark_cache_store import BookmarkCacheStore
        from pixivvault_nicegui.failed_record_dismissals import FailureDismissals
        assert settings(s,seed=True)==(['txt','mp4','1'],True,True)
        from pixivvault_nicegui.batch_engine import ServicesPort,AccountScope
        s.preferences.set_setting('bookmark_download_mode','link')
        s.live_client._verified_identity='55'  # previously verified synthetic account, no transport
        dto=replace(record(),remote_id='710',author_id='678',author_name='folder')
        scope=AccountScope('55',s.live_client);item=NS(record=dto,scope=scope,kind='illustration',
            work_id=dto.work_id,author_id=dto.author_id,page_count=2,work_type=0)
        # This case represents an accepted bookmark interrupted before data transfer.
        # Return the controlled local cancellation at dispatch, instead of issuing
        # a fake failing GET which would legitimately put the shared STOP owner
        # into its 'unknown previous outcome' state for unrelated subsequent work.
        from pixivvault_nicegui.job_service import JobCancelled
        original_runner=s.static_jobs._runner
        def before_fetch(_job,_context):raise JobCancelled('offline case: accepted before fetch')
        s.static_jobs._runner=before_fetch
        retained_id,created=ServicesPort(s).enqueue(item,'portable-bookmark-710')
        until=time.monotonic()+4
        while time.monotonic()<until and s.static_jobs.retained_job(retained_id).state!='stopped':time.sleep(.01)
        assert s.static_jobs.retained_job(retained_id).state=='stopped'
        s.static_jobs._runner=original_runner
        assert created and s.managed_downloads.author_storage.bookmark_for(
            s.static_jobs.retained_job(retained_id),aid='678')==('55','link')

        s.discovery._database()
        with closing(UnreadLedger(p.roots['discovery_root']/'d2-new-unread')) as unread:
            assert not unread.initialized('55')
        with closing(DerivedTagStore(p.roots['discovery_root']/'d2-tag-backfill')):
            pass
        with closing(BookmarkCacheStore(p.roots['preferences_root'])) as bookmarks:
            assert not bookmarks.has_snapshot()
        with closing(FailureDismissals(p.roots['preferences_root']/'failure-dismissals')):
            pass
        s.enable_batch_runs()
        run=s.batch_run_ledger.begin_run('authors','manual','illust',['456'],account_id='55')
        s.batch_run_ledger.set_run_state(run,'stopped')
        ext=s.enable_extension_commands()
        eid=ext.enqueue(ExtensionDownload('work','123',True))
        for _ in range(400):
            if ext.jobs.retained_job(eid).state in ('done','error','stopped'):break
            time.sleep(.02)
        assert ext.jobs.retained_job(eid).state=='done'
        # Activate local owners of the remaining Native storage roots, including
        # excluded ones, instead of certifying an empty directory by its name.
        from pixivvault_nicegui.shared_image_cache import DiskThumbnailCache
        from pixivvault_nicegui.managed_similarity import ManagedSimilarityIndex
        from pixivvault_nicegui.external_vault import ExternalVaultService
        from pixivvault_nicegui.legacy_zip_export import LegacyZipExporter
        from test_z02_policy import PolicyCrypto
        s.shared_image_cache.disk.put('fixture-control',NS(media_type='image/png',data=png()))
        with closing(ManagedSimilarityIndex(p.roots['similarity_index_root'])): pass
        from unittest.mock import patch
        with patch.object(s.external_vault,'crypto',PolicyCrypto()):
            s.external_vault.initialize('synthetic-test-only','17','synthetic-example')
        assert s.legacy_zip_exporter is not None
        from pixivvault_nicegui import viewer_exports
        assert s.save_exports.account=='55'
        export=s.save_exports
        # Produce both documented diagnostic names via their actual owners.
        from pixivvault_nicegui.comm_diagnostics import record_failure, _STAGES
        from pixivvault_nicegui.fs_paths import record_io_failure
        record_failure(sorted(_STAGES)[0],ValueError('synthetic'),root=s.preferences_root)
        record_io_failure(export.root,NS(job_id='1'*32,attempt=1),OSError(28,'fixture'),'stage')
        assert (s.preferences_root/'pixiv-comm-failure-log.jsonl').is_file()
        assert (export.root/('1'*32+'-1.io-error.json')).is_file()
        rel,row,digest,*ignored=s.managed_downloads.verified_saved_receipt('310')
        static=export.enqueue('bookmark-projection',dict(work_id='310',relative=rel,sha256=digest,
            author_id=row['author_id'],account='55',mode='link',use_work_folder=False))
        wait_job(export,static)
        assert export.jobs.retained_job(static.job_id).state=='done'
        assert (export.projection.root/'.bodies'/digest/'0').is_file()
        pub=viewer_exports.publish(export,sp,use_work_folder=False)
        first=viewer_exports.read(export,pub)
        rows,errors=viewer_exports.recent(export)
        assert not errors and any(x['manifest']==pub for x in rows)
        ej=export.enqueue_media('novel','123','TXT',FIXTURE_AUTHORS['123'])
        wait_job(export,ej)
        assert export.jobs.retained_job(ej.job_id).state=='done'


    out=area/'backup';out.mkdir()
    with closing(app(p)) as reopened:
        assert reopened.extension_commands.jobs.retained_job(eid).state=='done'
        roots_only=NS(**{**vars(reopened),'batch_run_ledger':None,'extension_commands':None})
        lazy,_=backup.collect_service_backup_targets(roots_only)
        names={t.relpath for t in lazy}
        assert {'data/jobs/batch-runs/batch-runs.sqlite3','data/jobs/extension-commands/bindings.sqlite3'} <= names
        saved=reopened.create_lightweight_backup(out); members=read_manifest(saved)
    return NS(area=area,p=p,saved=saved,members=members,single=sp,gif=gif,raw=raw,
              nonzip=nonzip,ngif=ngif,pair=pair,retained_bookmark=retained_id,
              deleted_novel=(historical.job_id,historical_proof),
              novel=novel,animations=animations,batch=run.run_id,ext=eid, export_id=ej.job_id, pub=pub, pub_at=first['saved_at'])

def bindings(p):
    return {f.name:sha256(f.read_bytes()).hexdigest() for f in p.base.glob('.pixivvault-*') if f.is_file()}

def test_restart_inventory_has_no_unclassified_files(recorded):
    e=recorded;native={v for v in ROOT_NAMES.values()}
    covered={u.native_target.split('/')[0] for u in reg.UNITS}
    assert native <= covered | set(reg.EXCLUDED_ROOTS)
    assert all(any(x.is_file() for x in e.p.roots[field].rglob('*')) for field in ROOT_NAMES)
    errors=[]
    generated=[(path,path.relative_to(e.p.base).as_posix()) for path in e.p.base.rglob('*') if path.is_file()]
    # Scan actual per-profile early stores too, rather than inferring coverage
    # from names of directories below the media root.
    for field,root in e.p.roots.items():
        if not root.is_relative_to(e.p.base) and root.is_dir():
            generated.extend((path,ROOT_NAMES[field]+'/'+path.relative_to(root).as_posix())
                             for path in root.rglob('*') if path.is_file())
    for path,rel in generated:
        possible=[]
        for u in reg.UNITS:
            prefix=u.native_target+'/'
            if rel.startswith(prefix) and u.matches(rel[len(prefix):]):
                key='data/'+u.destination+'/'+rel[len(prefix):]
                if key in e.members: possible.append(key)
        excluded=reg.exclusion(rel)
        if len(possible)+bool(excluded)!=1:
            errors.append((rel,possible,excluded))
    assert not errors,errors

def test_roundtrip_empty_profile_and_next_backup(recorded):
    e=recorded;p=e.p; c=profile(e.area/'c')
    separate=getattr(e,'separate_parent',p.parent);separate_base=separate/STORAGE_FOLDER
    with closing(app(c)) as configured:
        targets=guide_locations(configured)
        assert targets['data/preferences'] != c.base/'preferences'
    original_anchors=bindings(c)
    # Exactly the guide's two sources: category/unit folders plus separately
    # kept media in original positions. No old marker or job file from source.
    for u in reg.UNITS:
        orig=e.saved.path/'data'/u.destination
        if orig.is_dir():
            from pixivvault_nicegui.fs_paths import native_io_path
            shutil.copytree(native_io_path(orig),native_io_path(targets['data/'+u.destination]),dirs_exist_ok=True)
    for z in separate.glob('*.zip'):shutil.copyfile(z,c.parent/z.name)
    copied={}
    for folder_name in ('folder(678)',e.pair[1].parts[0]):
        for item in (separate/folder_name).rglob('*'):
            if not item.is_file():continue
            dest=c.parent/item.relative_to(separate);dest.parent.mkdir(parents=True,exist_ok=True)
            identity=(item.stat().st_dev,item.stat().st_ino)
            if identity in copied:os.link(copied[identity],dest)
            else:shutil.copyfile(item,dest);copied[identity]=dest
    assert (c.parent/e.pair[0]).samefile(c.parent/e.pair[1])
    formats={'.png','.jpg','.jpeg','.gif','.mp4','.webp','.zip','.txt','.epub'}
    previously_copied={}
    for orig in separate_base.rglob('*'):
        if orig.is_file() and (orig.suffix.lower() in formats or '.bodies' in orig.relative_to(separate_base).parts):
            dest=c.base/orig.relative_to(separate_base);dest.parent.mkdir(parents=True,exist_ok=True)
            st=orig.stat(); physical=(st.st_dev,st.st_ino)
            if st.st_nlink>1 and physical in previously_copied:
                os.link(previously_copied[physical],dest)
            else:
                shutil.copyfile(orig,dest)
                if st.st_nlink>1: previously_copied[physical]=dest
    assert bindings(c)==original_anchors
    # Windows background readers can transiently hold closed directories.
    # A scoped audit fence rejects Python file and SQLite access to the old
    # path instead of relying on a directory rename. Never changes the source.
    old=os.path.normcase(os.path.normpath(str(p.parent)))
    active=[True]
    unexpected=[]
    def fence(event,args):
        if not active[0] or event not in ('open','sqlite3.connect','os.listdir','os.scandir') or not args or not isinstance(args[0],(str,bytes,os.PathLike)):
            return
        raw=os.fsdecode(args[0]).removeprefix(chr(92)*2+'?'+chr(92))
        if raw.startswith('file:'):
            from urllib.parse import unquote,urlsplit
            raw=unquote(urlsplit(raw).path)
            if os.name=='nt' and raw.startswith('/') and raw[2:3]==':': raw=raw[1:]
        path=os.path.normcase(os.path.normpath(raw))
        if path==old or path.startswith(old+os.sep):
            unexpected.append(event)
            raise AssertionError('cold profile accessed old source')
    sys.addaudithook(fence)
    try:
        with closing(app(c)) as s:
            assert prepare_extension_receiver(s,False,True,True)
            assert settings(s)==(['txt','mp4','1'],True,True)
            if s.media_startup is not None:
                async def recover():
                    await s.media_startup._recover(s); await s.media_startup.drain_background()
                asyncio.run(recover())
                assert s.media_startup.ready and not s.media_startup.failed and not s.media_startup.background_failed
            w=s.managed_downloads; expected=sha256(png()).hexdigest()
            def read_page(wid,index):
                rel,_,digest,*_=w.verified_saved_receipt(wid,verify_pages=True)
                return sha256(w.read_saved_page(rel,index,digest)).hexdigest()
            assert read_page('310',0)==expected
            assert w.save_viewer_page('610',1,2,'678',lambda:pytest.fail('no fetch on restored page')).reused
            assert read_gif(w,e.ngif.relative_receipt,e.ngif.receipt_sha256)[1]==e.raw
            assert s.managed_downloads.author_storage.bookmark_for(
                s.static_jobs.retained_job(e.retained_bookmark),aid='678')==('55','link')
            for wid,op in [('210','a'*32),('211','b'*32)]:
                st=w._generations.state_snapshot()
                w.quarantine.restore(op,expected_revision=st['revision'])
                assert w._generations.state_snapshot()['operations'][op]['state']=='restored'
                assert read_page(wid,1)==expected
            sp=w.save_viewer_page('410',1,2,'456',lambda:pytest.fail('cold metadata fetch'))
            assert sp.reused and sp.receipt_sha256==e.single.receipt_sha256
            assert s.novel_jobs.jobs.retained_job(e.deleted_novel[0]).state=='done'
            assert s.novel_jobs.current('124','TXT').receipt_sha256==e.deleted_novel[1]
            assert {fmt:s.novel_jobs.current('123',fmt).receipt_sha256 for fmt in e.novel}==e.novel
            s.enable_batch_runs()
            assert s.batch_run_ledger.run(e.batch).state=='stopped'
            assert s.extension_commands.jobs.retained_job(e.ext).state=='done'
            assert read_gif(w,e.gif.relative_receipt,e.gif.receipt_sha256)[1]==e.raw
            for (wid,fmt),(jid,digest) in e.animations.items():
                entry=s.ugoira.current(wid,fmt)
                assert s.ugoira.jobs.retained_job(jid).state=='done' and entry['job_id']==jid
                assert entry['proof']['sha256']==digest and len(s.ugoira.playback(entry)['frames'])==3
            from pixivvault_nicegui import viewer_exports
            assert s.save_exports.account=='55'
            ex=s.save_exports
            job=ex.jobs.retained_job(e.export_id)
            assert job.state=='done'
            projection=json.loads((ex.root/job.result).read_bytes())
            for row in projection['files']:
                body=ex.projection.root/row['path']
                assert sha256(body.read_bytes()).hexdigest()==row['sha256']
                assert os.path.samefile(body,ex.projection.root/'.bodies'/'novel-123'/row['sha256'])
            assert viewer_exports.read(ex,e.pub)['saved_at']==e.pub_at
            rows,errors=viewer_exports.recent(ex)
            assert not errors and any(x['manifest']==e.pub for x in rows)
            assert viewer_exports.publish(ex,sp,use_work_folder=False)==e.pub
            assert ex.enqueue_media('novel','123','TXT',FIXTURE_AUTHORS['123']).job_id==e.export_id
            out=e.area/'next';out.mkdir()
            saved2=s.create_lightweight_backup(out)
            second=read_manifest(saved2)
            assert {k for k in e.members if k.startswith('data/jobs/')} <= second.keys()
            # Compare logical IDs and states, not an unstable byte image of SQLite.
            def persisted(path):
                result={}
                for name in ('novels','ugoira','batch-runs','extension-commands','exports'):
                    is_batch = name=='batch-runs'
                    file=path/'data/jobs'/name/('batch-runs.sqlite3' if is_batch else 'jobs.sqlite3')
                    with closing(sqlite3.connect(file.as_uri()+'?mode=ro&immutable=1',uri=True)) as db:
                        if is_batch: result[name]=dict(db.execute('SELECT run_id,state FROM runs'))
                        else: result[name]={i:json.loads(payload)['state'] for i,payload in db.execute('SELECT job_id,payload FROM jobs')}
                return result
            for export in (e.saved.path,saved2.path):
                with closing(sqlite3.connect((export/'data/jobs/novels/jobs.sqlite3').as_uri()+'?mode=ro',uri=True)) as db:
                    assert not db.execute('SELECT 1 FROM jobs WHERE job_id=?', (e.deleted_novel[0],)).fetchone()
                    assert db.execute('SELECT 1 FROM job_history WHERE job_id=?', (e.deleted_novel[0],)).fetchone()
                with closing(sqlite3.connect((export/'data/preferences/preferences.sqlite3').as_uri()+'?mode=ro',uri=True)) as db:
                    assert dict(db.execute("SELECT key,value FROM preferences_values WHERE key IN ('novel_save_format','ugoira_save_format','use_work_folder')"))=={
                        'novel_save_format':'txt','ugoira_save_format':'mp4','use_work_folder':'1'}
            first=persisted(e.saved.path); now=persisted(saved2.path)
            assert first['batch-runs'][e.batch]=='stopped' and first['extension-commands'][e.ext]=='done'
            assert len(first['novels'])>=2 and len(first['ugoira'])>=2
            if getattr(e,'live_capture',False):
                # Cold startup can explicitly stop a previously running job.
                # Every accepted ID and every terminal result must survive.
                for name,table in first.items():
                    assert table.keys() <= now[name].keys()
                    assert all(now[name][i]==state for i,state in table.items()
                               if state in ('done','error','stopped','discarded','completed'))
            else:
                assert all({(i,state) for i,state in table.items()} <= set(now[name].items()) for name,table in first.items())
            assert not c.calls
            assert (c.base/'ai-facts'/e.single.receipt_sha256).read_bytes().endswith(b':1')
            assert not unexpected
    finally: active[0]=False


@pytest.mark.parametrize('fault', ['learning-instance','novel-journal','animation-frame','extension-owner'])
def test_inconsistent_snapshot_never_reports_success(recorded,tmp_path,fault):
    e=recorded
    out=tmp_path/'destination';out.mkdir()
    def clone(unit):
        root=tmp_path/unit.split('/')[-1]
        shutil.copytree(e.saved.path/'data'/unit,root)
        return root
    if fault=='learning-instance':
        root=clone('learning/discovery')
        m=root/'.pixivvault-managed-discovery.json'
        v=json.loads(m.read_bytes());v['instance_id']='1'*32
        m.write_text(json.dumps(v),encoding='utf8')
        svc=NS(discovery_root=root)
    elif fault=='novel-journal':
        root=clone('jobs/novels'); (root/'novel-journal.json').unlink()
        svc=NS(novel_fixture_root=root)
    elif fault=='animation-frame':
        root=clone('jobs/ugoira')
        g=next((root/'gifs').glob('*/receipt.json'))
        (root/'media'/json.loads(g.read_bytes())['source_receipt']).unlink()
        svc=NS(ugoira_root=root)
    else:
        root=clone('jobs/extension-commands'); (root/'extension-owner-v1').unlink()
        svc=NS(extension_commands=NS(root=root))
    with pytest.raises(backup.LightweightBackupError) as error:
        backup.create_service_backup(svc,out)
    assert error.value.code=='verification_failed' and list(out.iterdir())==[]


def test_export_unfinished_vs_already_published(recorded,tmp_path):
    from pixivvault_nicegui.save_exports import digest
    root=tmp_path/'exports'
    shutil.copytree(recorded.saved.path/'data/jobs/exports',root)
    svc=NS(save_exports=NS(root=root))
    out=tmp_path/'out';out.mkdir()
    identity={'author_id':'17'}
    token=digest(identity)
    target='example(17).zip'
    (root/(token+'.json')).write_text(json.dumps(identity),encoding='utf8')
    note=dict(version=1,source=identity,archive=target,stage='zip-'+('a'*32)+'.tmp',sha256='1'*64)
    pending=root/(token+'.zip-pending.json')
    pending.write_text(json.dumps(note),encoding='utf8')
    with pytest.raises(backup.LightweightBackupError) as red:
        backup.create_service_backup(svc,out)
    assert red.value.code=='verification_failed' and not list(out.iterdir())
    assert pending.exists()  # read-only: did not resolve, change or consume it
    receipt={'archive':target,'sha256':note['sha256'],'source':identity}
    (root/(token+'.export.json')).write_text(json.dumps(receipt),encoding='utf8')
    # The owner can reopen this already-finished record even if the exported
    # media was subsequently moved by the user. Do not block all pending notes.
    saved=backup.create_service_backup(svc,out)
    members=read_manifest(saved)
    assert 'data/jobs/exports/'+token+'.zip-pending.json' in members
    mutation='zip-mutation-'+('a'*32)+'.json'
    raw=dict(version=1,archive=target,before='2'*64,after='3'*64,receipts=[token+'.export.json'])
    (root/mutation).write_text(json.dumps(raw),encoding='utf8')
    with pytest.raises(backup.LightweightBackupError) as red:
        backup.create_service_backup(svc,out)
    assert red.value.code=='verification_failed' and len(list(out.iterdir()))==1
    assert (root/mutation).is_file() and backup.verify_backup(saved.path)==saved
    # The same valid journal can reopen if its independently preserved archive
    # is at the 'before' revision; normal startup discards this settled note.
    archive=root/'archives'/target
    from zipfile import ZipFile
    with ZipFile(archive,'w') as stream: stream.writestr('example.txt','synthetic')
    raw['before']=sha256(archive.read_bytes()).hexdigest()
    (root/mutation).write_text(json.dumps(raw),encoding='utf8')
    kept=backup.create_service_backup(svc,out)
    assert 'data/jobs/exports/'+mutation in read_manifest(kept)
    assert not any(x.suffix=='.zip' for x in kept.path.rglob('*'))
    assert (root/mutation).exists()  # backup itself performed no recovery
