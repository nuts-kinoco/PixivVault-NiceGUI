"""Targeted retained-media regression. Metadata-only, off-wire; no app/assets/ZIP."""
import ast
import asyncio
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from hashlib import sha256
import inspect
import json
from pathlib import Path
import subprocess
import sys
from threading import Lock
from types import ModuleType, SimpleNamespace, MethodType
from uuid import uuid4

root=Path(__file__).resolve().parents[1]
revision=sys.argv[1] if len(sys.argv)>1 else None
package='pvretained_offwire'
WID,AID='101','55'
FIXED='以前の保存先に保存済み'
checks=[]
def put_module(name, **attrs):
    module=ModuleType(name)
    module.__dict__.update(attrs)
    sys.modules[name]=module
put_module(package,__path__=[])
put_module(package+'.ui',__path__=[])
def code(path,names, cls=None, **extras):
    path='src/pixivvault_nicegui/'+path
    raw=(subprocess.check_output(['git','-C',str(root),'show',revision+':'+path])
         if revision else (root/path).read_bytes())
    tree=ast.parse(raw)
    source=tree.body
    if cls:source=next(n for n in source if isinstance(n,ast.ClassDef) and n.name==cls).body
    def keep(n):
        return getattr(n,'name',None) in names or (isinstance(n,ast.Assign) and
           any(isinstance(t,ast.Name) and t.id in names for t in n.targets))
    tree.body=[n for n in source if keep(n)]
    env=dict(__name__=package+'._part',__package__=package+('.ui' if '/ui/' in path else ''),
             asyncio=asyncio,uuid4=uuid4,inspect=inspect,dataclass=dataclass,field=field)
    env.update(extras)
    put_module(env['__name__'])
    exec(compile(tree,path,'exec'),env)
    return env
def bind(o,name,c): return MethodType(c[name],o)
def values(**k): return SimpleNamespace(**k)
def noop(*a,**k): pass
def yes(*a,**k): return True
def expect(name, result):
    checks.append(bool(result))
    print(f'{"PASS" if result else "FAIL"} {name}',flush=True)
class Unavailable(Exception):pass
class HTTP(Exception):pass
class Stop(Exception):pass
class Read(Exception):pass
class Detail(HTTP):pass
class Capacity(Exception):pass
class Cancel(Exception):pass
class JobError(Exception):pass
class ManagedError(Exception):pass
class Remote:pass
ret=code('retained_save.py',('RetainedAlreadySaved','retained_save','has_accepted_operation'))
Retained=ret['RetainedAlreadySaved']
put_module(package+'.retained_save', **{n:ret[n] for n in ('RetainedAlreadySaved','retained_save','has_accepted_operation')})
ugo=code('ugoira_practical.py',('UgoiraSelection',))
Selection=ugo['UgoiraSelection']
put_module(package+'.ugoira_practical',UgoiraSelection=Selection,digest=lambda raw:sha256(raw).hexdigest())
put_module(package+'.managed_ugoira',_json=lambda o:json.dumps(o).encode())
put_module(package+'.bookmark_remote_adapter',RemoteBookmark=Remote)
put_module(package+'.legacy_retry_errors',LegacyRetryRowUnavailable=Unavailable)
put_module(package+'.pixiv_read_client',_identifier=lambda value:str(value))
put_module(package+'.shared_events',emit_shared=lambda s,text,**k:s.events.append(text))
common=dict(RetainedAlreadySaved=Retained,RETAINED_SAVE_NOTICE=FIXED+'です。新しいキューには追加していません。',
            ArtworkDetailUnconfirmed=Detail,DETAIL_UNCONFIRMED='detail')
ss=code('services.py',('save_explicit_work','enqueue_ugoira_selection','_enqueue_legacy_failed_original'),'ApplicationServices')
def service(mode):
    events=[];admissions=[]; waits=[]; proof_author='77' if mode=='old_wrong_author' else AID
    proof_work='303' if mode=='old_wrong_work' else WID
    proof_output='mp4' if mode=='old_wrong_format' else 'gif'
    proof_date='older' if mode=='old_stale' else 'current'
    saved=mode in ('retained','mixed','old_wrong_author','old_wrong_work','old_wrong_format','old_stale','replay')
    old_spec=dict(work_id=proof_work,author_id=proof_author,output=proof_output,update_date=proof_date)
    proof={'spec':old_spec} if saved else None
    # No media, no work files, no saved-file fabrication. This boundary is fed
    # the metadata that a successfully read receipt would provide.
    candidate=Selection(dict(work_id=WID,author_id=AID,output='gif',update_date='current',predecessor=None),
                        proof if mode not in ('ok', 'failure') else None)
    if mode=='stale_selection_only':
        candidate=Selection(dict(candidate.spec), {'spec': old_spec})
    job=values(job_id='original-id',target_id='queue-intent',state='done')
    jobs=values(snapshot=lambda:(job,) if mode=='replay' else (),
                operation_ids=lambda jid:{'prior-op'} if mode=='replay' else set())
    history=values(current=lambda *a,**k:(object(),proof) if proof else None)
    def accept(s,o,*,reuse_saved=False):
        admissions.append((o,reuse_saved))
        if mode=='failure':raise RuntimeError('confirmable real failure')
        return job
    reader=values(get_discovery_work=lambda wid:dict(id='303' if mode=='explicit_identity' else wid,illust_type=2,user_id=AID))
    async def read(reader,fn,*args,**kwargs): return fn(*args)
    async def preview(*a,**k): return candidate
    async def wait(j):waits.append(j.job_id);return 'verified-output'
    serv=values(closing=False,managed_downloads=object(),live_client=reader,static_jobs=None,preferences=None,
                _retained_ugoira=history,_media_admission_lock=Lock(),_assert_media_capacity=noop,
                ugoira=values(jobs=jobs,_spec=lambda target:candidate.spec,enqueue_selection=accept),
                _run_save_read=read,preview_ugoira_save=preview,_direct_owner=noop,
                _assert_legacy_retry_row=noop,_legacy_retry_author_matches=lambda row,aid:row.author_id==aid,
                wait_for_explicit_save=wait,jobs=jobs,events=events,_request_retry=None)
    serv.save_explicit_work=bind(serv,'save_explicit_work',ss)
    serv.enqueue_ugoira_selection=bind(serv,'enqueue_ugoira_selection',ss)
    serv.enqueue_legacy_failed_original=bind(serv,'_enqueue_legacy_failed_original',ss)
    return serv, candidate, admissions, waits
def notes(log): return values(set_text=lambda msg:log.append(msg))
async def accepted(fn,*args,**kwargs):return await asyncio.to_thread(fn,*args,**kwargs)
@asynccontextmanager
async def scope(*a,**k):yield
async def one_ui(route, mode):
    serv, candidate, admissions, waits=service(mode)
    messages=[]; model=values(active=True,closed=False,items=(values(work_id=WID),), selected_ids={WID},
                             current_artwork=values(work_id=WID),saving=False)
    if route=='card':
        f=code('ui/card_actions.py',('enqueue',),'CardActions',**common)
        obj=values(_operation_current=lambda cb:yes,can_enqueue=yes,_busy=set(),_save_operations={},
                   services=serv,_say=messages.append)
        await f['enqueue'](obj,WID,wait_for_save=True)
    if route in ('recommend-card','recommend-superlike'):
        f=code('ui/recommend_view.py',('save_work','save_preferred','_dismiss_saved_superlike'),'RecommendView',
               notify_action=lambda message,**kwargs:messages.append(message),**common)
        obj=values(active=True,closed=False,on_enqueue=serv.save_explicit_work,_saving=set(),epoch=1,
                   _has_action_card=yes,_save_operations={},services=serv,_set_notice=messages.append)
        if route=='recommend-card':
            await f['save_work'](obj,WID,wait_for_save=False)
        else:
            obj.save_work=bind(obj,'save_work',f)
            obj._dismiss_saved_superlike=bind(obj,'_dismiss_saved_superlike',f)
            obj.controller=values(dismiss_superlike=lambda *a:{'revision':1}); obj.client=nullcontext()
            obj._offer_superlike_undo=obj._queue_refresh=noop
            await f['save_preferred'](obj,WID,'superlike')
            if mode=='retained':
                expect('SuperLike followup states retained, not newly saved',
                       bool(messages) and FIXED in messages[-1] and 'SuperLikeから取り下げました' in messages[-1])
    if route=='discovery':
        f=code('ui/learning_view.py',('save_managed',),'LearningView',**common)
        obj=values(active=True,state=model,_managed_busy=False,_storage_busy=False,_update_buttons=noop,
                   _managed_operations={},services=serv,_review_watched_jobs={},_review_open=True,
                   review_status=notes(messages),status=notes(messages),_stop_notice='',_remember_stop=noop)
        await f['save_managed'](obj,WID)
    if route=='bookmarks':
        f=code('ui/bookmark_view.py',('download_selected',),'BookmarkView',**common)
        obj=values(state=model,_download_busy=False,refresh=noop,on_enqueue=serv.save_explicit_work,
                   _download_operations={},download_status=notes(messages))
        await f['download_selected'](obj)
    if route=='ugoira-submit':
        f=code('ui/ugoira_view.py',('submit',),'UgoiraDownloadView',**common)
        # The preview was not yet saved; the retained receipt arrives/changes
        # before admission. The real admission must recheck instead of the UI.
        candidate=Selection(candidate.spec)
        obj=values(valid=yes,busy=False,selection=candidate,operation='op',epoch=1,services=serv,
                   sync=noop,notice=notes(messages))
        await f['submit'](obj)
    if route=='legacy':
        f=code('ui/failed_records_view.py',('_retry_records','_update_retry_summary','_retry_operation'),
               'FailedRecordsView',**common,_accepted_call=accepted,request_scope=lambda **k:nullcontext(),
               retry_batch_scope=scope,RETRY_CAPACITY_WAIT_SECONDS=2,
               LegacyRetryCancelled=Cancel,LegacyRetryRowUnavailable=Unavailable,DownloadQueueCapacityReached=Capacity,
               HTTPStatusRejected=HTTP,PixivReadError=Read,ManagedNetworkStopped=Stop,ManagedRequestError=ManagedError,
               JobServiceError=JobError,is_network_stop=lambda e:isinstance(e,Stop),network_stop_message=lambda *a:'stop')
        row=values(work_type='illust',work_id=WID,author_id=AID)
        async def lookup(*a,**k):return candidate
        serv.lookup_legacy_failed_original=lookup
        obj=values(_allowed=yes,_retry_busy=False,_retry_generation=0,_epoch=1,_read_revision=1,
                   closed=False,active=True,_retry_owner=object(),services=serv,render=noop,
                   _retry_key=lambda row:row.work_id,_pending_accepts=set(),_retry_ops={},_retry_results={},
                   _accept_finished=noop,_release_retry_owner=noop,retry_notice=notes(messages))
        for n in ('_update_retry_summary','_retry_operation'):setattr(obj,n,bind(obj,n,f))
        if mode=='mixed':
            other=values(work_type='illust',work_id='202',author_id=AID)
            original=serv.enqueue_legacy_failed_original
            # Second row is merely a distinct empty queue marker. It is not an
            # artwork object, original file, browser response or remote lookup.
            def queue(row, item, operation, **kw):
                if row is other: admissions.append(('second-accepted',True));return values(job_id='second-id',state='queued')
                return original(row,item,operation,**kw)
            serv.enqueue_legacy_failed_original=queue
            await f['_retry_records'](obj,(row,other))
            result=obj._retry_batch_summary
            expect('legacy mixed rows continued and separate counts',
                   result.get('retained')==1 and result['failed']==0 and result['jobs']==('second-id',)
                   and WID not in obj._retry_ops and not result['interrupted'])
            return
        await f['_retry_records'](obj,(row,))
        if mode=='retained':
            result=obj._retry_batch_summary
            expect('legacy confirms zero accepted, zero failed and clears dead operation',
                   result.get('retained')==1 and result['failed']==0 and result['jobs']==()
                   and WID not in obj._retry_ops and not result['interrupted'])
    if mode=='retained':
        expect(route+' retained: known saved, no admitted job & no wait',
               any(FIXED in x for x in messages) and not admissions and not waits)
    else:
        expect(route+' true failure stays failure',len(admissions)==1 and not waits and
               not any(FIXED in x for x in messages) and
               any('失敗' in x or 'できま' in x or '確認できま' in x for x in messages))

async def main():
    for route in ('card','recommend-card','recommend-superlike','discovery','bookmarks','ugoira-submit','legacy'):
        for mode in ('retained','failure'):await one_ui(route,mode)
    await one_ui('legacy','mixed')
    for mode in ('ok','old_wrong_author','old_wrong_work','old_wrong_format','old_stale','stale_selection_only','replay'):
        serv,_,admissions,_=service(mode)
        result=await serv.save_explicit_work(WID,'prior-op')
        expect(mode+' keeps exact queue identity',result.job_id=='original-id' and len(admissions)==(mode!='replay'))
    serv,candidate,admissions,_=service('explicit_identity')
    try:await serv.save_explicit_work(WID,'prior-op')
    except ValueError as error: expect('explicit changed work fails before enqueue',str(error)=='work identity changed' and not admissions)
    else:expect('explicit changed work fails before enqueue',False)
    for row in (values(work_type='illust',work_id='303',author_id=AID),
                values(work_type='illust',work_id=WID,author_id='23')):
        serv,candidate,admissions,_=service('retained')
        try:serv.enqueue_legacy_failed_original(row,candidate,'prior-op',owner='only-owner')
        except Unavailable:expect('legacy mismatched row work or author fails before enqueue',not admissions)
        else:expect('legacy mismatched row work or author fails before enqueue',False)
    print(f'{sum(checks)}/{len(checks)} passed; network=0 product_launch=0 media_files=0',flush=True)
    return int(not all(checks))
if __name__=='__main__':
    sys.exit(asyncio.run(main()))
