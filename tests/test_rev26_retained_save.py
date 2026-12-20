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
