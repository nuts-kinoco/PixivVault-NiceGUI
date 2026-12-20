"""Windows/off-wire regression, selected real methods, no product launch or work fixtures."""
import ast
import asyncio
import contextvars
import subprocess
import sys
import types
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Lock, RLock
from time import monotonic
import logging
import time

root=Path(__file__).resolve().parents[1]
sha=sys.argv[1] if len(sys.argv)>1 else None
package='pvrev26_offwire'
for n in (package,package+'.ui'):
    sys.modules[n]=types.ModuleType(n)
    sys.modules[n].__path__=[]
def code(path, symbols, *, owner=None, extra=None):
    contents=subprocess.check_output(['git','-C',str(root),'show',sha+':src/pixivvault_nicegui/'+path]) if sha else (root/'src'/'pixivvault_nicegui'/path).read_bytes()
    tree=ast.parse(contents)
    nodes=tree.body
    if owner:
        nodes=next(n for n in nodes if isinstance(n,ast.ClassDef) and n.name==owner).body
    tree.body=[n for n in nodes if getattr(n,'name',None) in symbols]
    for n in tree.body:
        if isinstance(n,ast.FunctionDef):
            n.decorator_list=[d for d in n.decorator_list if ast.unparse(d)!='staticmethod']
    env={'__package__':package+'.ui' if path.startswith('ui/') else package,
         '__name__':package+'._exec','asyncio':asyncio,'Event':Event,'Lock':Lock,'RLock':RLock,
         'monotonic':monotonic,'logging':logging,'time':time,'contextmanager':contextmanager,'dataclass':dataclass}
    if extra:env.update(extra)
    exec(compile(tree,'<fixed '+path+'>','exec'),env)
    return env

scope_vars={n:contextvars.ContextVar('test_'+n,default=None) for n in ('_READ_REQUEST','_PAUSE_WAIT','_CHECKPOINT_EXIT','_SEND_ATTEMPT')}
scope_vars['_EXPLICIT_GATE_WAIT']=contextvars.ContextVar('test_explicit',default=False)
p=code('request_policy.py',('_Scope','ReadWaitOwnerRequired','ReadOperationCancelled','read_operation_owner',
      '_require_read_wait_owner','request_scope','explicit_gate_wait','_run_checkpoint','request_checkpoint',
      'request_send_checkpoint'),extra=scope_vars)
p['_SCOPE']=contextvars.ContextVar('test_scope',default=p['_Scope']())
policy=types.ModuleType(package+'.request_policy')
policy.__dict__.update({k:v for k,v in p.items() if not k.startswith('_')})
policy.interactive=lambda fn:fn
sys.modules[policy.__name__]=policy

class Expected(Exception): pass
class SummaryFetchFailed(Expected): pass
class SummaryNotFound(SummaryFetchFailed): pass
class BookmarkRefreshInterrupted(Expected): pass
class JobCancelled(Expected): pass
class RecommendationCancelled(Expected): pass
class ReadDeadlineExceeded(Expected): pass

def vals(**kwargs):return types.SimpleNamespace(**kwargs)
def nothing(*args,**kwargs):return None
def method(env, name, view): return types.MethodType(env[name],view)

def setmark(entered,resume,markers,label,also=None,*,wait=True):
    if wait:
        entered.set()
        assert resume.wait(3)
    if also:also()
    policy.request_checkpoint()
    policy.request_send_checkpoint()
    markers.append(label)

async def with_retire(name, setup, want_old, want_new, *, already_fixed=False):
    for retire in (True,False):
        entered,resume,markers=Event(),Event(),[]
        action,invalid=setup(entered,resume,markers)
        task=asyncio.create_task(action())
        assert await asyncio.to_thread(entered.wait,2), (name,'did not reach private wait')
        assert not task.done(),(name,'event loop not independently active')
        if retire:invalid()
        resume.set()
        await task
        want=want_new if retire else want_old
        if not hasattr(policy,'ReadWaitOwnerRequired') and retire and not already_fixed:
            want=want_old
        assert len(markers)==want,(name,retire,markers,want)
        print(f'{name} retired={int(retire)} markers={len(markers)}',flush=True)

def library(which):
    v=code('ui/library_view.py',('_refresh_bookmarks_async',),owner='LibraryView')
    def setup(entered,resume,markers):
        async def restore():
            if which=='restore':
                await asyncio.to_thread(setmark,entered,resume,markers,'restore')
            return False
        async def refresh(*,automatic=False):
            await asyncio.to_thread(setmark,entered,resume,markers,'refresh',wait=which!='restore')
            return None,()
        view=vals(active=True,closed=False,subview='bookmarks',services=vals(restore_bookmark_cache=restore,
                  refresh_bookmark_cache=refresh,closing=False),bookmarks=None,
                  bookmark_state=vals(epoch=1,cancel_fetch=lambda *_:True),_bookmark_refreshing=True)
        def invalid():
            view.subview='downloaded';view.bookmark_state.epoch+=1
        return lambda:v['_refresh_bookmarks_async'](view,1,automatic=which!='manual'),invalid
    return setup

def managed(entered,resume,markers):
    v=code('ui/managed_download_view.py',('refresh_bookmarks',),owner='ManagedDownloadView',
           extra=dict(BOOKMARK_REFRESH_TIMEOUT=20,BookmarkRefreshInterrupted=BookmarkRefreshInterrupted,
                      ReadDeadlineExceeded=ReadDeadlineExceeded,ManagedNetworkStopped=Expected,
                      ManagedNetworkGateStorageError=Expected,AuthenticationMissing=Expected,
                      CookieSourceRejected=Expected,_REFRESH_LABELS={'lock':'lock'}))
    async def work(*,checkpoint,progress):
        await asyncio.to_thread(setmark,entered,resume,markers,'managed',checkpoint)
    view=vals(epoch=1,closed=False,active=True,refreshing=False,busy=False,author_loading=False,
        services=vals(refresh_bookmark_cache_with_progress=work,closing=False),_render_targets=nothing,
        refresh_button=vals(set_text=nothing,set_enabled=nothing),notice=vals(set_text=nothing),
        _load_cached=lambda:True,render=nothing)
    view._valid=lambda e=None:view.active and (e is None or view.epoch==e)
    def invalid():view.active=False;view.epoch+=1
    return lambda:v['refresh_bookmarks'](view),invalid

def initial(entered,resume,markers):
    v=code('discovery_learning.py',('_initialize_worker',),owner='DiscoveryLearningService')
    async def local(*args,**kwargs):return None
    async def context():
        await asyncio.to_thread(setmark,entered,resume,markers,'initial')
    view=vals(active=True,_initial_finished=False,trend_snapshot=local,fetch_candidates=local)
    view._initial_current=lambda:view.active
    def invalid():view.active=False
    return lambda:v['_initialize_worker'](view,context),invalid

def manual(entered,resume,markers):
    v=code('ui/learning_view.py',('fetch_discovery',),owner='LearningView')
    async def context():
        await asyncio.to_thread(setmark,entered,resume,markers,'manual')
    async def fetch(**kwargs):
        return None
    view=vals(_rate_stopped=False,_initial_task=None,active=True,state=vals(closed=False,saving=False),
        _managed_busy=False,_storage_busy=False,_refill_epoch=1,_stop_candidate_refill=nothing,
        _refill=vals(arm=nothing),_refill_clock=lambda:0,_update_buttons=nothing,
        services=vals(refresh_discovery_context=context),discovery=vals(fetch_candidates=fetch))
    view._refill_current=lambda epoch:view.active and view._refill_epoch==epoch
    def invalid():view.active=False;view._refill_epoch+=1
    return lambda:v['fetch_discovery'](view),invalid

def summary(entered,resume,markers):
    v=code('ui/learning_view.py',('request_summary',),owner='LearningView',
           extra=dict(SummaryNotFound=SummaryNotFound,SummaryFetchFailed=SummaryFetchFailed,summary_is_blank=lambda _:True))
    def fetch(*_):
        try:setmark(entered,resume,markers,'summary')
        except Exception:raise SummaryFetchFailed() from None
        raise SummaryFetchFailed()
    v['fetch_summary']=fetch
    view=vals(active=True,state=vals(current_artwork=vals(work_id='metadata-only',author_id='metadata-only')),
        discovery=vals(reader=vals(get_artwork_metadata_raw=nothing)),_summary_state=lambda:'unavailable',
        _summary_pending=set(),_summary_buttons=nothing,set_summary_failed=nothing)
    view._summary_click_current=lambda payload:view.active
    def invalid():view.active=False
    return lambda:v['request_summary'](view,{}),invalid

def recommend(entered,resume,markers):
    v=code('ui/recommend_view.py',('_change','_read_publication'),owner='RecommendView',
           extra=dict(RecommendationCancelled=RecommendationCancelled))
    view=vals(epoch=1,active=True,busy=False,closed=False,controller=object(),_media=None,
              _render_generation=1,visible={},_set_busy=nothing,_finish_operation=nothing,
              _publish=lambda *a,**k:True,_set_notice=nothing,_visual_binding=lambda:None)
    view._read_publication=method(v,'_read_publication',view)
    def call():
        setmark(entered,resume,markers,'recommend')
        return {}
    def invalid():view.active=False;view.epoch+=1
    return lambda:v['_change'](view,call),invalid

def follow(entered,resume,markers):
    v=code('ui/managed_download_view.py',('refresh_follow_authors',),owner='ManagedDownloadView',
           extra=dict(JobCancelled=JobCancelled))
    async def work(*,owner):
        await asyncio.to_thread(setmark,entered,resume,markers,'follow')
        return ()
    view=vals(epoch=1,closed=False,active=True,author_loading=False,busy=False,refreshing=False,
        looking_up=False,_owner='metadata-only',_set_author_loading=nothing,follow_favorites_only=False,
        follow_refresh_button=vals(set_enabled=nothing),author_status_label=vals(set_text=nothing),
        _render_follow_list=nothing, services=vals(followed_download_authors=work,closing=False))
    view._valid=lambda e=None:view.active and (e is None or view.epoch==e)
    def invalid():view.active=False;view.epoch+=1
    return lambda:v['refresh_follow_authors'](view),invalid

async def main():
    changed=hasattr(policy,'ReadWaitOwnerRequired')
    for name,enter in (('local',lambda:policy.request_scope(wait_for_local_read_gate=True)),('explicit',policy.explicit_gate_wait)):
        def attempt():
            with enter():
                return True
        if changed:
            try:attempt()
            except policy.ReadWaitOwnerRequired:print(name+' MISSING_OWNER_REFUSED')
            else:raise AssertionError(name+' unguarded admitted')
        else:
            assert attempt(); print(name+' MISSING_OWNER_REPRODUCED')
        with policy.request_scope(checkpoint=lambda:None):
            assert attempt()
    await with_retire('5_recommend_common',recommend,1,0,already_fixed=True)
    await with_retire('6_bookmark_manual',library('manual'),1,0)
    await with_retire('6_bookmark_auto_restore',library('restore'),2,0)
    await with_retire('6_bookmark_auto_refresh',library('auto'),1,0)
    await with_retire('7_managed_bookmark',managed,1,0)
    await with_retire('8_discovery_initial',initial,1,0)
    await with_retire('8_discovery_manual',manual,1,0)
    await with_retire('9_summary',summary,1,0)
    await with_retire('known_follow_common',follow,1,0,already_fixed=True)
    print('EXTERNAL_NETWORK=0 PRODUCT_LAUNCH=0 WORK_MATERIAL=0')

if __name__=='__main__':
    asyncio.run(main())
