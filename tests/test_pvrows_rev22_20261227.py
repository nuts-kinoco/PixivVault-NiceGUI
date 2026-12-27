"""Rev22 contract checks using only local synthetic replies."""
import pytest
from test_pvrows_author_media_20261226 import UID, entry, reader
from pixivvault_nicegui.managed_novel_jobs import novel_source_pin


@pytest.mark.parametrize('flag', ('isMasked', 'isDeleted'))
@pytest.mark.parametrize('owner', (int(UID), 0, None))
def test_unavailable_novel_keeps_inventory_without_becoming_saveable(flag, owner):
    unavailable = entry('12', userId=owner, **{flag: True})
    if owner is None:
        unavailable.pop('userId')
    rows = reader(novels=(entry('11'), unavailable)).get_user_novels(UID)
    lookup = {row['id']: row for row in rows}
    assert set(lookup) == {'11', '12'}
    assert lookup['12']['is_masked'] is True
    assert not lookup['12']['update_date']
    assert lookup['12']['user_id'] == UID


@pytest.mark.parametrize('kind,pages', ((0, 1), (1, 3), (2, 1)))
@pytest.mark.parametrize('owner', (0, None))
def test_new_only_listing_retains_inaccessible_artwork(kind, pages, owner):
    unavailable = entry('12', userId=owner, illustType=kind, pageCount=pages, isDeleted=True)
    if owner is None:
        unavailable.pop('userId')
    rows = reader(works=(entry('11'), unavailable)).get_author_artworks_with_unavailable(
        UID, early_exit_checker=lambda _row: False)
    lookup = {row['id']: row for row in rows}
    assert set(lookup) == {'11', '12'}
    assert lookup['12']['is_masked'] is True
    assert not lookup['12']['update_date']


def test_novel_source_pin_ignores_unsaved_dynamic_metadata():
    body = dict(id='1', userId=UID, userName='a', title='t', content='text',
                coverUrl='', textEmbeddedImages=None, commentCount=1, markerCount=0, userNovels=[])
    cosmetic = dict(body, commentCount=10, markerCount=8, userNovels=['2'])
    assert novel_source_pin(cosmetic) == novel_source_pin(body)
    assert novel_source_pin(dict(cosmetic, content='revised')) != novel_source_pin(body)


def test_novel_gate_check_does_not_own_admission_lock(monkeypatch):
    from threading import RLock
    from types import SimpleNamespace as S
    import pixivvault_nicegui.services as mod
    from pixivvault_nicegui.managed_novel_jobs import NovelJobIntent

    lock = RLock()
    seen = []
    def require_allowed():
        seen.append(lock._is_owned())
    service = object.__new__(mod.ApplicationServices)
    service._require_save_admission = lambda: None
    service._assert_media_capacity = lambda *args: None
    service.closing = False
    service._media_admission_lock = lock
    service.novel_jobs = S(jobs=S(snapshot=lambda: ()), enqueue=lambda *_: 'accepted')
    service.managed_network_stop = S(require_allowed=require_allowed)
    monkeypatch.setattr(mod, 'check_read_gate', lambda op, **_: op())
    assert service.enqueue_novel_export(NovelJobIntent('12', UID), 'op') == 'accepted'
    assert seen and not any(seen)


def test_ugoira_author_admission_keeps_listing_revision_when_detail_omits_it():
    from types import SimpleNamespace as S
    from pixivvault_nicegui.author_media import AuthorMediaCandidate, AuthorMediaService, Difference
    from pixivvault_nicegui.ugoira_practical import PracticalUgoiraJobs

    jobs = object.__new__(PracticalUgoiraJobs)
    jobs.source = S(describe=lambda wid, aid: (dict(work_id=wid, author_id=aid), None))
    jobs.current = lambda *args: None
    service = object.__new__(AuthorMediaService)
    service.services = S(ugoira=jobs)
    service._proof = lambda *args: None
    candidate = AuthorMediaCandidate('ugoira','12',UID,'date-listing',1,'a',Difference.NEW,'gif',work_type=2)
    result = service._refresh_candidate(candidate, None)
    assert result.payload.spec['update_date'] == 'date-listing'


def test_author_preparation_reads_novel_once_without_global_selection_slots():
    from types import SimpleNamespace as S
    from pixivvault_nicegui.author_media import AuthorMediaCandidate, AuthorMediaService, Difference
    from pixivvault_nicegui.managed_novel_jobs import PinnedNovelSource

    calls = []
    def get_payload(wid, aid):
        calls.append((wid, aid))
        return dict(id=wid, userId=aid, userName='novelist', title='a novel', content='text')
    source = PinnedNovelSource(S(get_novel_payload=get_payload, require_identity=lambda: '55'),
                               {str(i):UID for i in range(1000,1256)})
    jobs = S(current=lambda *args, **kwargs: None)
    service = object.__new__(AuthorMediaService)
    service.services = S(novel_fixture_source=source, novel_jobs=jobs, closing=False)
    service._proof = lambda *args: None
    candidate = AuthorMediaCandidate('novel','12',UID,'date-listing',1,'a',Difference.NEW,'EPUB')
    result = service._refresh_candidate(candidate, None)
    assert result.payload.intent.expected_source_sha256 and calls == [('12',UID)]
    assert '12' not in source.authors


@pytest.mark.parametrize('target,kind', (('illust','ugoira'), ('novel','novel')))
def test_missing_update_date_precedes_retained_copy(monkeypatch, target, kind):
    from types import SimpleNamespace as S
    import pixivvault_nicegui.author_media as mod

    reader = S(_verified_identity='55', verify_identity=lambda:'55',
               get_author_artworks_complete=lambda _: (dict(id='12',user_id=UID,type=2,page_count=1,
                                                          update_date='',title='old item'),),
               get_user_novels=lambda *a, **k: (dict(id='12',user_id=UID,type='novel',update_date='',title='old item'),))
    service = object.__new__(mod.AuthorMediaService)
    service.closed = False
    service.services = S(closing=False,live_client=reader,ugoira=S(),novel_jobs=S())
    service.reconcile = lambda **_: None
    service._proof = lambda *args: None
    calls = []
    def retained(_services, media_kind, *_args, **_kwargs):
        calls.append(media_kind)
        return object()
    monkeypatch.setattr(mod, 'retained_save', retained)
    (candidate,) = service.preview_owned(UID,target).rows
    assert candidate.kind == kind
    assert candidate.difference is mod.Difference.UNKNOWN
    assert not candidate.eligible and calls == []


@pytest.mark.parametrize('revisions,archive_calls', ((('new',),0), (('listed','new'),1)))
def test_ugoira_listing_fallback_checks_generation_before_and_after_archive(tmp_path,revisions,archive_calls):
    from types import SimpleNamespace as S
    from pixivvault_nicegui.ugoira_practical import ManagedUgoiraError, PracticalUgoiraJobs
    revisions = iter(revisions)
    packet = dict(work_id='12',author_id=UID,title='t',author='a',frames=[])
    manifest = object()
    fetched = []
    jobs = object.__new__(PracticalUgoiraJobs)
    jobs._spec = lambda _key: dict(packet,update_date='listed')
    jobs.requests = tmp_path
    jobs._fetch_state = S(allowed=True)
    jobs.source = S(describe=lambda *_: (packet,manifest),
                    archive=lambda supplied: fetched.append(supplied) or b'test only',
                    current_listing_revision=lambda wid,aid: next(revisions))
    with pytest.raises(ManagedUgoiraError):
        jobs._load('proof')
    assert fetched == [manifest] * archive_calls
