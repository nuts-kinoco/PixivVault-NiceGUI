import asyncio
from threading import Lock
from types import SimpleNamespace as S

from pixivvault_nicegui.author_download import Difference
from pixivvault_nicegui.bookmark_run import classify_native
from pixivvault_nicegui.native_saved_artworks import NativeSavedArtworks
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ugoira_practical import PracticalUgoiraJobs

PAYLOAD={'id':'2','user_id':'1','type':0,'page_count':1,'title':'stub metadata','update_date':'old verified revision'}

def retained_services():
    retained=S(previous_parents=('isolated placeholder',),
               reusable=lambda *a,**k:'retained/prior/receipt.json',
               reusable_artwork=lambda *a,**k:'retained/prior/receipt.json')
    novel=S(current=lambda *a,**k:(S(),S(author_id='1',work_id='2',output_format='EPUB',metadata=None)))
    ugoira=S(current=lambda *a,**k:(S(),dict(spec=dict(work_id='2',author_id='1',output='gif',update_date=PAYLOAD['update_date']),proof={})))
    return dict(_native_saved_artworks=retained,_retained_novels=novel,_retained_ugoira=ugoira)

def test_author_preview_finds_old_storage(monkeypatch):
    async def run(self,reader,func): return func()
    monkeypatch.setattr(ApplicationServices,'_run_save_read',run)
    reader=S(require_identity=lambda:'1',_verified_identity='1',get_author_artworks=lambda x:(PAYLOAD,))
    services=S(closing=False,managed_downloads=S(author_storage=None),live_client=reader,
               _direct_owner=lambda x:x,library_repository=None,**retained_services())
    result=asyncio.run(ApplicationServices.lookup_managed_author(services,'1',owner='fixture',saved_snapshot={}))
    assert result[0][1] == Difference.SKIPPED

def test_bookmarks_classify_retained_owners():
    services=S(managed_downloads=S(author_storage=None,verified_saved_receipt=lambda x:None),
               novel_jobs=S(),ugoira=S(),author_media=S(_proof=lambda *x:None),**retained_services())
    records=(S(kind='illustration',illustration_type=0,author_id='1',remote_id='2',title='stub',
               page_count=1,page_count_known=True,visibility='show'),
             S(kind='illustration',illustration_type=2,author_id='1',remote_id='2',title='stub',
               page_count=1,page_count_known=True,visibility='show'),
             S(kind='novel',illustration_type=None,author_id='1',remote_id='2',title='stub',
               page_count=1,page_count_known=True,visibility='show'))
    assert all(x.difference==Difference.SKIPPED for x in classify_native(records,services))

def test_archive_only_is_verified_even_without_revision_metadata():
    owner=object.__new__(NativeSavedArtworks)
    owner.previous_parents=('isolated placeholder',)
    owner._historical_candidates=None
    owner._lock=Lock()
    touches=[]
    relative='archives/verified/receipt.json'
    reader=S(assert_owned=lambda:None,
             verified_saved_receipt=lambda *a,**k:(relative,dict(author_id='1',page_count=1,
                 illustration_type=0), 'digest placeholder',None,None),
             author_storage=S(external={'2':(relative,)}),
             _generations=S(current=lambda work_id:None),
             read_saved_page=lambda *args:touches.append(args))
    owner._readers={owner.previous_parents[0]:reader}
    assert owner.reusable_artwork('2','1',1,0,update_date=PAYLOAD['update_date'])=='retained/'+relative
    assert touches==[(relative,0,'digest placeholder')]

def test_ugoira_preview_preserves_active_cas_without_second_save():
    owner=object.__new__(PracticalUgoiraJobs)
    expected=dict(spec=dict(author_id='1',work_id='2',output='gif',update_date=PAYLOAD['update_date']),proof={})
    owner.source=S(describe=lambda *args:(dict(author_id='1',work_id='2',update_date=PAYLOAD['update_date']),None))
    owner.current=lambda *args:None
    owner.retained_lookup=lambda *args,**kwargs:expected
    result=owner.preview('2','1','gif')
    assert result.saved == expected and result.spec['predecessor'] is None


def test_author_static_executor_uses_retained_readonly_and_preserves_active_cas():
    from pixivvault_nicegui.managed_download_requests import ManagedAuthorIntent
    record=S(author_id='1',work_id='2',page_count=3,illustration_type=0,page_count_known=True)
    rows={}
    calls=[]
    def retired(work, author, pages, kind, **kwargs):
        calls.append(('retained',work,author,pages,kind,kwargs['update_date']))
        return 'retained/path/receipt.json'
    svc=S(_managed_enqueue_lock=Lock(),_managed_target_lock=Lock(),_managed_job_records=rows,
          _restored_job_account_matches=lambda job:True, _similarity_worker=None,
          _native_saved_artworks=S(previous_parents=(1,),reusable_artwork=retired),
          managed_downloads=S(_generations=S(current=lambda wid:None),
                              run=lambda *a, **kw:calls.append(('writer',kw.get('intent')))))
    job=S(job_id='job')
    ctx=S(checkpoint=lambda:None,progress=lambda *a:calls.append(('progress',*a)))
    def run(expected):
        rows['job']=ManagedAuthorIntent(record,'follow',PAYLOAD['update_date'],expected,
                                        'updated' if expected else 'new','active' if expected else None)
        return ApplicationServices._run_managed_job(svc,job,ctx)
    assert run(None) == 'retained/path/receipt.json'
    assert calls == [('retained','2','1',3,0,PAYLOAD['update_date']),('progress',3,3)]
    calls.clear()
    run('expected active digest')
    assert calls == [('writer',rows['job'])]


def test_archive_proof_does_not_end_an_inventory_or_excuse_unreadable_wrong_or_dated_media():
    owner=object.__new__(NativeSavedArtworks)
    owner.previous_parents=('isolated placeholder',)
    owner._historical_candidates=None
    owner._lock=Lock()
    relative='archive/receipt.json'
    generation=[None]
    saved_date=[None]
    read_error=[False]
    def proof(*args,**kw):
        return relative,dict(author_id='1',page_count=1,illustration_type=0),'hash',saved_date[0],None
    def consume(*args):
        if read_error[0]: raise ValueError('unverified')
    reader=S(assert_owned=lambda:None,verified_saved_receipt=proof,
             author_storage=S(external={'2':(relative,)}),
             _generations=S(current=lambda wid:generation[0]),read_saved_page=consume)
    owner._readers={owner.previous_parents[0]:reader}
    def decide(**kwargs):
        values=dict(work_id='2',author_id='1',page_count=1,illustration_type=0,update_date='new')
        return owner.reusable_artwork(**(values|kwargs))
    assert decide() == 'retained/'+relative
    assert decide(allow_archive_only=False) is None
    assert decide(author_id='8') is None
    assert decide(page_count=2) is None
    assert decide(illustration_type=1) is None
    read_error[0]=True
    assert decide() is None
    read_error[0]=False
    saved_date[0]='older'
    generation[0]=object()
    assert decide() is None
    assert decide(update_date='older') == 'retained/'+relative


def test_bookmark_admission_skips_before_remembering_new_operation():
    import pytest
    from pixivvault_nicegui.batch_engine import ServicesPort
    from pixivvault_nicegui.bookmark_run import BookmarkCandidate
    from pixivvault_nicegui.retained_save import RetainedAlreadySaved
    proof_owner=retained_services()
    svc=S(managed_downloads=S(author_storage=S(remember_bookmark=lambda *a:pytest.fail('unexpected write'))),
          **proof_owner)
    port=ServicesPort(svc)
    for kind,work_type in [('illustration',0),('novel',0),('ugoira',2)]:
        item=BookmarkCandidate('2','1','stub','show',Difference.NEW,record=S(),kind=kind,work_type=work_type)
        with pytest.raises(RetainedAlreadySaved):
            port.enqueue(item,'unaccepted')


def test_direct_retained_novel_ugoira_and_exact_replay_do_not_share_predecessor():
    import pytest
    from pixivvault_nicegui.retained_save import RetainedAlreadySaved
    queued=[]
    owner=S(snapshot=lambda:[S(job_id='known')],operation_ids=lambda jid:('accepted',))
    svc=S(closing=False,_media_admission_lock=Lock(),_assert_media_capacity=lambda *a:None,
          novel_jobs=S(jobs=owner,enqueue=lambda intent,op:queued.append(('novel',op))),
          ugoira=S(jobs=owner,enqueue_selection=lambda sel,op,**kw:queued.append(('ugoira',op))),
          **retained_services())
    svc._require_save_admission = ApplicationServices._require_save_admission.__get__(svc)
    novel=S(work_id='2',author_id='1',expected_relative_receipt=None,output_format='EPUB',
            chapter_ids=(),target='novel target')
    active=S(spec=dict(work_id='2',author_id='1',output='gif',update_date=PAYLOAD['update_date'],
                       predecessor=None))
    with pytest.raises(RetainedAlreadySaved): ApplicationServices.enqueue_novel_export(svc,novel,'new')
    with pytest.raises(RetainedAlreadySaved): ApplicationServices.enqueue_ugoira_selection(svc,active,'new')
    assert queued == []
    ApplicationServices.enqueue_novel_export(svc,novel,'accepted')
    ApplicationServices.enqueue_ugoira_selection(svc,active,'accepted')
    active.spec['update_date']='different'
    ApplicationServices.enqueue_ugoira_selection(svc,active,'new revision')
    assert queued == [('novel','accepted'),('ugoira','accepted'),('ugoira','new revision')]
