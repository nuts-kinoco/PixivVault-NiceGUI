import asyncio
from threading import Event, Lock
from types import SimpleNamespace as S

import pytest

from pixivvault_nicegui.author_download import Difference
from pixivvault_nicegui.author_media import AuthorMediaService
from pixivvault_nicegui.bookmark_run import classify_native
from pixivvault_nicegui.managed_scheduler import submit_author_batch
from pixivvault_nicegui.native_saved_artworks import NativeSavedArtworks
from pixivvault_nicegui.services import ApplicationServices

REL = 'author-zip/work-2-' + 'a'*32 + '/receipt.json'
DIGEST = 'a'*64
DATE = '2026-12-19T10:00:00+09:00'
ROW = dict(id='2',user_id='1',type=1,page_count=2,title='metadata only',update_date=DATE)

def fixture(*, work='2', author='1', count=2, receipt_type=0, saved_date=None, active=False,
            mapping=True, mapping_matches=True, unreadable=False):
    reads = []
    receipt = dict(work_id=work,author_id=author,page_count=count,illustration_type=receipt_type)
    external = dict() if not mapping else {'2':(REL,receipt,DIGEST if mapping_matches else 'b'*64)}
    def read(relative, page, digest):
        assert relative == REL and digest == DIGEST
        reads.append(page)
        if unreadable and page == 1: raise ValueError('page could not be verified')
    reader = S(assert_owned=lambda:None,
               verified_saved_receipt=lambda *a,**kw:(REL,receipt,DIGEST,saved_date,None),
               author_storage=S(external=external),
               _generations=S(current=lambda wid:True if active else None),
               read_saved_page=read)
    history = object.__new__(NativeSavedArtworks)
    history.previous_parents=('isolated readonly metadata port',)
    history._historical_candidates=None
    history._lock=Lock()
    history._readers={history.previous_parents[0]:reader}
    return history,reads

def test_direct_worker_uses_verified_archive_manga_without_queue_write():
    history,reads=fixture()
    calls=[]
    record=S(author_id='1',work_id='2',page_count=2,illustration_type=1,page_count_known=True)
    app=S(_managed_enqueue_lock=Lock(),_managed_target_lock=Lock(),_managed_job_records={'job':record},
          _restored_job_account_matches=lambda job:True, _similarity_worker=None,
          _native_saved_artworks=history,
          managed_downloads=S(_generations=S(current=lambda wid:None),
                              run=lambda *a,**kw:pytest.fail('unexpected writer')))
    ctx=S(checkpoint=lambda:None,progress=lambda *n:calls.append(n))
    assert ApplicationServices._run_managed_job(app,S(job_id='job'),ctx)=='retained/'+REL
    assert reads==[0,1] and calls==[(2,2)]

def test_managed_author_diff_recognizes_archive_manga(monkeypatch):
    history,reads=fixture()
    async def run(self,reader,func): return func()
    monkeypatch.setattr(ApplicationServices,'_run_save_read',run)
    reader=S(require_identity=lambda:'1',_verified_identity='1',get_author_artworks=lambda aid:(ROW,))
    app=S(closing=False,managed_downloads=S(author_storage=None),live_client=reader,
          _direct_owner=lambda x:x,library_repository=None,_native_saved_artworks=history)
    result=asyncio.run(ApplicationServices.lookup_managed_author(app,'1',owner='fixture',saved_snapshot={}))
    assert result[0][1] == Difference.SKIPPED and reads==[0,1]

def test_author_bulk_skips_this_manga_without_truncating_the_inventory():
    history,reads=fixture()
    known=[]
    def inventory(aid,early_exit_checker):
        known.append(early_exit_checker(ROW))
        return (ROW,)
    reader=S(verify_identity=lambda:'1',_verified_identity='1',get_user_works=inventory)
    app=S(live_client=reader,managed_downloads=S(author_storage=None,verified_saved_receipt=lambda wid:None),
          _native_saved_artworks=history)
    owner=S(_open=lambda:None,services=app,reconcile=lambda **kw:None)
    result=AuthorMediaService.preview_owned(owner,'1','illust',new_only=True)
    assert len(result.rows)==1 and result.rows[0].difference==Difference.SKIPPED
    assert result.rows[0].eligible is False and known==[False] and reads==[0,1]

def test_legacy_scheduler_never_creates_a_second_archive_manga():
    history,reads=fixture()
    released=[]
    reader=S(verify_identity=lambda:'1',_verified_identity='1',
             get_author_artworks_complete=lambda aid:(ROW,),
             get_artwork_download_record=lambda *a:pytest.fail('unneeded repeat detail'))
    app=S(closing=False,live_client=reader,jobs=S(snapshot=lambda:()),
          managed_downloads=S(saved_receipts_with_dates=lambda:(),verified_saved_receipt=lambda *a,**kw:None),
          release_managed_owner=lambda owner:released.append(owner),_native_saved_artworks=history)
    assert submit_author_batch(app,('1',),cancellation=Event())==dict(accepted=0,deferred=1,authors=1)
    assert len(released)==1 and reads==[0,1]

def test_native_bookmark_skip_has_no_duplicate_manga_candidate():
    history,reads=fixture()
    app=S(managed_downloads=S(author_storage=None,verified_saved_receipt=lambda wid:None),
          _native_saved_artworks=history)
    record=S(kind='illustration',illustration_type=1,author_id='1',remote_id='2',
             title='metadata only',page_count=2,page_count_known=True,visibility='show')
    candidates=classify_native((record,),app)
    assert len(candidates)==1 and candidates[0].difference==Difference.SKIPPED
    assert reads==[0,1]

@pytest.mark.parametrize('kw', [
    dict(work='3'), dict(author='3'), dict(count=1), dict(receipt_type=2),
    dict(saved_date='earlier'), dict(active=True), dict(mapping=False), dict(mapping_matches=False),
    dict(unreadable=True),
])
def test_no_relaxation_for_wrong_or_unverified_manga(kw):
    history,_=fixture(**kw)
    assert history.reusable_artwork('2','1',2,1,update_date=DATE) is None

@pytest.mark.parametrize('typ',[2,False,True,-1])
def test_no_relaxation_for_nonstatic_or_noninteger_type(typ):
    history,_=fixture()
    assert history.reusable_artwork('2','1',2,typ,update_date=DATE) is None
