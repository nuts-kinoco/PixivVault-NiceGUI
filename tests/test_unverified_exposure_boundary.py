"""Deferred media must not escape through the saved-media consumers.

Only in-memory job metadata is used; no artwork or image is generated.
"""
from types import SimpleNamespace
from threading import local
from pathlib import Path
import ast

import pytest

from pixivvault_nicegui.bookmark_projection import ugoira_snapshot
from pixivvault_nicegui.ugoira_practical import PracticalUgoiraJobs
from pixivvault_nicegui.managed_downloads import ManagedPixivDownloads
from pixivvault_nicegui.managed_ugoira import ManagedUgoiraJobs
from pixivvault_nicegui.native_profile_activation import NativeMediaStartup
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui import managed_downloads
from pixivvault_nicegui.saved_media_guard import (
    CORRUPT, PENDING, PRODUCING, UNTRACKED, VERIFIED, MediaVerificationPending,
    MediaVerificationState, media_status, require_media_ready, require_ugoira_generation,
    saved_job_verification, published_verified,
)


@pytest.fixture
def deferred_owner():
    owner = PracticalUgoiraJobs.__new__(PracticalUgoiraJobs)
    jobs = {
        'pending': SimpleNamespace(job_id='pending', target_id='pending', kind='ugoira-gif',
                                   state='done', result='receipt'),
        'priority': SimpleNamespace(job_id='priority', target_id='priority', kind='ugoira-gif',
                                    state='done', result='receipt'),
    }
    owner.jobs = SimpleNamespace(
        accepted_operations=lambda: [(None, name, 'ugoira-gif', None, None) for name in jobs],
        retained_job=jobs.get,
    )
    owner._closed = owner._closing = False
    owner._fetch_state = local()
    owner._deferred_recover_job_ids = ('pending',)
    owner.flush_verify_cache = lambda: None
    owner._spec = lambda target: {'work_id': target, 'output': 'gif', 'author_id': '1'}
    owner._verify_count_receipt = lambda *_: None
    return owner, jobs


@pytest.mark.parametrize('consumer', ['completed', 'count', 'library', 'current'])
def test_deferred_ugoira_not_exposed_after_background_factory(deferred_owner, consumer):
    owner, _ = deferred_owner
    owner._background_recover_steps()
    owner.entry = lambda job, *, checkpoint=None: {
        'job_id': job.job_id, 'spec': owner._spec(job.target_id), 'proof': {'receipt': job.result}}
    if consumer == 'completed':
        assert [job.job_id for job in owner._completed_jobs()] == ['priority']
    elif consumer == 'count':
        assert owner.saved_work_keys() == {('1', 'priority')}
    elif consumer == 'library':
        assert [entry['job_id'] for entry in owner.library()] == ['priority']
    else:
        assert owner.current('pending', 'gif') is None


def test_deferred_ugoira_can_be_used_after_successful_background_check(deferred_owner):
    owner, _ = deferred_owner
    owner._recover_one_job = lambda job, checkpoint: (checkpoint(), True)[1]
    steps = owner._background_recover_steps()
    assert [job.job_id for job in owner._completed_jobs()] == ['priority']
    steps[0](lambda: False)
    assert {job.job_id for job in owner._completed_jobs()} == {'pending', 'priority'}


def test_corrupt_ugoira_is_not_exposed_after_background_check(deferred_owner):
    owner, jobs = deferred_owner
    owner._recover_one_job = lambda job, checkpoint: setattr(job, 'state', 'failed')
    steps = owner._background_recover_steps()
    steps[0](lambda: False)
    assert [job.job_id for job in owner._completed_jobs()] == ['priority']


def test_corrupt_retired_job_stays_hidden_when_job_history_cannot_be_demoted(deferred_owner):
    owner, jobs = deferred_owner
    owner._try_cached_recover_done = lambda _: False
    owner._load = lambda *_: None
    owner._verified_result = lambda *_: None
    owner._invalidate_ugoira_cache = lambda *_: None
    owner.jobs.reconcile_completed = lambda *_a, **_kw: False
    steps = owner._background_recover_steps()
    steps[0](lambda: False)
    assert jobs['pending'].state == 'done'  # Retired history may be read-only.
    assert media_status(owner, 'ugoira', 'pending', generation='receipt') == CORRUPT
    assert [job.job_id for job in owner._completed_jobs()] == ['priority']


def test_retired_completed_job_is_deferred_before_startup_publication():
    owner = ManagedUgoiraJobs.__new__(ManagedUgoiraJobs)
    priority = SimpleNamespace(job_id='priority', kind='ugoira-gif', state='done',
                               target_id='p', result='priority-receipt')
    retired = SimpleNamespace(job_id='retired', kind='ugoira-gif', state='done',
                              target_id='r', result='retired-receipt')
    jobs = {job.job_id: job for job in (priority, retired)}
    owner.jobs = SimpleNamespace(snapshot=lambda: (priority,), retained_job=jobs.get,
        accepted_operations=lambda: [(None, 'retired', 'ugoira-gif', None, None),
                                     (None, 'priority', 'ugoira-gif', None, None)])
    owner._media_verification = MediaVerificationState()
    owner._recover_one_job = lambda *_: None
    owner.flush_verify_cache = lambda: None
    owner._recover_priority()
    assert owner._media_verification.status('ugoira', 'retired', generation=retired.result) == PENDING
    assert 'retired' in owner._deferred_recover_job_ids


def test_untracked_completed_job_is_fully_checked_before_count(deferred_owner):
    owner, _ = deferred_owner
    checked = []
    owner.entry = lambda job: checked.append(job.job_id)
    assert owner.saved_work_keys() == {('1', 'pending'), ('1', 'priority')}
    assert set(checked) == {'pending', 'priority'}


def test_saved_author_count_stays_pending_for_deferred_ugoira():
    state = MediaVerificationState()
    state.mark('ugoira', 'job', PENDING, generation='receipt')
    owner = SimpleNamespace(_media_verification=state, saved_work_keys=lambda: set())
    services = SimpleNamespace(closing=False, library_repository=None, managed_downloads=None,
                               novel_jobs=None, ugoira=owner)
    with pytest.raises(MediaVerificationPending):
        ApplicationServices.saved_author_counts(services)
    state.finish_pending('ugoira', 'job', 'receipt', VERIFIED)
    assert ApplicationServices.saved_author_counts(services) == {}


@pytest.mark.asyncio
async def test_background_completion_refreshes_visible_author_counts():
    from pixivvault_nicegui.ui.unified_download_view import UnifiedDownloadView
    calls = []
    async def read(*, force):
        calls.append(force)
        return True
    view = SimpleNamespace(closed=False, active=True, _read_saved_counts=read,
                           render_list=lambda: calls.append('render'))
    await UnifiedDownloadView.refresh_counts_after_verification(view)
    assert calls == [True, 'render']


@pytest.mark.asyncio
async def test_shell_refreshes_author_counts_when_background_finishes():
    from pixivvault_nicegui.ui.shell import DemoShell
    calls = []
    async def drain(**_kwargs):
        pass
    async def refresh():
        calls.append('counts')
    shell = SimpleNamespace(closed=False, services=SimpleNamespace(closing=False),
        _startup=SimpleNamespace(ready=True, drain=drain),
        _startup_notice=SimpleNamespace(is_deleted=False, delete=lambda: None),
        _startup_preferences_view=None, library=None, bookmarks_host=None,
        job_views={'download': SimpleNamespace(refresh_counts_after_verification=refresh)})
    await DemoShell._watch_startup_background(shell)
    assert calls == ['counts']


@pytest.mark.parametrize('consumer', ['entry', 'playback', 'export'])
def test_pending_ugoira_rejects_direct_or_stale_entry(deferred_owner, consumer, monkeypatch):
    owner, jobs = deferred_owner
    owner._background_recover_steps()
    entry = {'job_id': 'pending', 'spec': {'work_id': 'pending', 'output': 'gif', 'title': 'test'},
             'proof': {'receipt': 'receipt'}, 'actual_output': 'gif'}
    owner.current = lambda *_: entry
    owner._load = lambda *_: pytest.fail('pending ugoira payload was opened')
    monkeypatch.setattr('pixivvault_nicegui.bookmark_projection._read_bounded',
                        lambda *_: pytest.fail('pending ugoira export was opened'))
    with pytest.raises(ValueError):
        if consumer == 'entry':
            owner.entry(jobs['pending'])
        elif consumer == 'playback':
            owner.playback(entry)
        else:
            owner.root = Path('unused')
            ugoira_snapshot(SimpleNamespace(ugoira=owner), 'pending', 'gif', entry=entry)


def test_image_receipt_requires_whole_generation_before_cheap_reads():
    owner = ManagedPixivDownloads.__new__(ManagedPixivDownloads)
    owner.author_storage = None
    owner._media_verification = state = MediaVerificationState()
    relative = 'generations/work-1-' + 'a' * 32 + '/receipt.json'
    generation = (relative, 'digest')
    state.mark('image', '1', PENDING, generation=generation)
    reads = []
    owner._verify_receipt = lambda *_a, **kw: (reads.append(kw['verify_pages']) or
                                              ({'work_id': '1'}, 'digest', None, None))
    with pytest.raises(MediaVerificationPending):
        owner._receipt(relative, verify_pages=False)
    assert reads == []
    owner._receipt(relative, verify_pages=True)
    assert media_status(owner, 'image', '1', generation=generation) == VERIFIED
    owner._receipt(relative, verify_pages=False)
    assert reads == [True, False]
    owner._verify_receipt = lambda *_a, **_kw: ({'work_id': '1'}, 'different', None, None)
    with pytest.raises(MediaVerificationPending):
        owner._receipt(relative, verify_pages=False)


@pytest.mark.parametrize('damaged', [False, True])
def test_priority_image_is_released_only_after_its_background_check(monkeypatch, damaged):
    monkeypatch.setattr(managed_downloads, '_safe_path', lambda *_a, **_kw: None)
    owner = ManagedPixivDownloads.__new__(ManagedPixivDownloads)
    owner.closed = False
    owner.root = owner.outputs = owner.generation_outputs = Path('unused')
    owner.author_storage = owner.legacy_quarantine = None
    owner.flush_verify_cache = lambda: None
    owner._media_verification = state = MediaVerificationState()
    entries = {wid: {'work_id': wid, 'relative_receipt': f'generations/work-{wid}-' + 'a' * 32 + '/receipt.json',
                     'sha256': wid} for wid in ('1', '2')}
    snapshot = {'revision': 'r', 'entries': entries, 'exclusions': {}}
    owner._generations = SimpleNamespace(state_snapshot=lambda: snapshot, _work_token=lambda *_: 'token')
    def verify(relative, *, verify_pages, **_kwargs):
        wid = relative.split('/')[1].split('-')[1]
        checksum = 'changed' if damaged and wid == '1' and verify_pages else wid
        return ({'work_id': wid, 'saved_at': wid, 'page_count': 1,
                 'files': [{'sha256': wid}]}, checksum, (), None)
    owner._verify_receipt = verify
    _, priority, deferred = owner.catalog_snapshot_priority(priority_limit=1)
    assert priority == ('2',) and deferred == ('1',)
    assert state.status('image', '1') == PENDING
    with pytest.raises(MediaVerificationPending):
        owner._receipt(entries['1']['relative_receipt'], verify_pages=False)
    count, unreadable, interrupted = owner.verify_works_batch(deferred)
    assert count == 1 and not interrupted
    assert state.status('image', '1') == (CORRUPT if damaged else VERIFIED)
    assert bool(unreadable) is damaged
    if damaged:
        with pytest.raises(ValueError):
            owner._receipt(entries['1']['relative_receipt'], verify_pages=False)
    else:
        owner._receipt(entries['1']['relative_receipt'], verify_pages=False)


@pytest.mark.parametrize('kind', ['image', 'ugoira'])
def test_verification_result_is_bound_to_generation(kind):
    state = MediaVerificationState()
    owner = SimpleNamespace(_media_verification=state)
    state.mark(kind, '1', PENDING, generation='first')
    state.finish_pending(kind, '1', 'other', VERIFIED)
    assert media_status(owner, kind, '1', generation='first') == PENDING
    state.finish_pending(kind, '1', 'first', VERIFIED)
    assert media_status(owner, kind, '1', generation='first') == VERIFIED
    assert media_status(owner, kind, '1', generation='second') == PENDING
    with pytest.raises(MediaVerificationPending):
        require_media_ready(owner, kind, '1', generation='second')


def test_producing_generation_is_not_invented_as_verified():
    owner = SimpleNamespace(_media_verification=MediaVerificationState())
    assert require_media_ready(owner, 'ugoira', 'new-job', generation='new') == UNTRACKED


def test_inflight_ugoira_only_the_producer_can_inspect():
    job = SimpleNamespace(state='running', result=None)
    owner = SimpleNamespace(_media_verification=MediaVerificationState(),
                            jobs=SimpleNamespace(retained_job=lambda _: job))
    with pytest.raises(MediaVerificationPending):
        require_ugoira_generation(owner, 'new-job', 'new')
    assert require_ugoira_generation(owner, 'new-job', 'new', producing=True) == PRODUCING
    owner._media_verification.mark('ugoira', 'new-job', PENDING, generation='new')
    with pytest.raises(MediaVerificationPending):
        require_ugoira_generation(owner, 'new-job', 'new', producing=True)


@pytest.mark.parametrize('kind', ['image', 'ugoira'])
def test_untracked_saved_generation_is_pending_until_initial_scan_finishes(kind):
    startup = NativeMediaStartup()
    owner = SimpleNamespace(_media_verification=startup.media_verification)
    with pytest.raises(MediaVerificationPending):
        require_media_ready(owner, kind, 'unknown', generation='receipt')
    startup.media_verification.finish_initialization()
    assert require_media_ready(owner, kind, 'unknown', generation='receipt') == UNTRACKED


def test_initial_receipt_scan_is_separate_from_consumer_reads():
    owner = ManagedPixivDownloads.__new__(ManagedPixivDownloads)
    owner.author_storage = None
    owner._media_verification = NativeMediaStartup().media_verification
    owner._verify_receipt = lambda *_a, **_kw: ({'work_id': '1'}, 'digest', None, None)
    relative = 'generations/work-1-' + 'a' * 32 + '/receipt.json'
    with pytest.raises(MediaVerificationPending):
        owner._receipt(relative, verify_pages=False)
    assert owner._receipt(relative, verify_pages=False, _startup_scan=True)[1] == 'digest'


def test_producer_entry_is_not_public_until_job_finishes(monkeypatch):
    from pixivvault_nicegui.author_storage import AuthorStorage
    from pixivvault_nicegui import ugoira_practical, bookmark_projection
    owner = PracticalUgoiraJobs.__new__(PracticalUgoiraJobs)
    owner._media_verification = MediaVerificationState()
    owner._fetch_state = local()
    owner.root = Path('unused')
    real_job = SimpleNamespace(job_id='new-job', state='running', result=None)
    owner.jobs = SimpleNamespace(retained_job=lambda _: real_job)
    owner._spec = lambda _: {'work_id': '1', 'output': 'frames', 'author_id': '2',
                             'title': 'test', 'author': 'test'}
    owner._load = lambda _target, _checkpoint: None
    owner._verified_result = lambda *_: 'media/frames/receipt.json'
    monkeypatch.setattr(ugoira_practical, '_read_bounded', lambda *_: b'{}')
    monkeypatch.setattr(bookmark_projection, '_read_bounded', lambda *_: b'{"frames":[]}')
    candidate = SimpleNamespace(job_id='new-job', state='done', target_id='target',
                                result='media/frames/receipt.json')
    with pytest.raises(MediaVerificationPending):
        owner.entry(candidate)
    entry = owner.entry(candidate, _producing=True)
    storage = AuthorStorage.__new__(AuthorStorage)
    storage.services = SimpleNamespace(ugoira=owner)
    with pytest.raises(MediaVerificationPending):
        storage.media('ugoira', entry)
    source, _ = storage.media('ugoira', entry, _producing=True)
    assert source['proof'] == entry['proof']['sha256']
    real_job.state, real_job.result = 'done', candidate.result
    entry = owner.entry(candidate)
    assert media_status(owner, 'ugoira', 'new-job', generation=candidate.result) == VERIFIED
    assert storage.media('ugoira', entry)[0]['proof'] == source['proof']


def test_untracked_supplied_ugoira_entry_is_rechecked_before_export(monkeypatch):
    job = SimpleNamespace(state='done', result='receipt')
    owner = SimpleNamespace(_media_verification=MediaVerificationState(),
        jobs=SimpleNamespace(retained_job=lambda _: job), current=lambda *_: None, root=Path('unused'))
    entry = {'job_id': 'job', 'proof': {'receipt': 'receipt'},
             'spec': {'work_id': '1', 'output': 'gif'}, 'actual_output': 'gif'}
    monkeypatch.setattr('pixivvault_nicegui.bookmark_projection._read_bounded',
                        lambda *_: pytest.fail('unchecked output was opened'))
    with pytest.raises(ValueError, match='generation changed'):
        ugoira_snapshot(SimpleNamespace(ugoira=owner), '1', 'gif', entry=entry)


def test_corrupt_generation_is_not_released_by_stale_success():
    state = MediaVerificationState()
    state.mark('image', '1', PENDING, generation='first')
    state.finish_pending('image', '1', 'first', CORRUPT)
    state.finish_pending('image', '1', 'first', VERIFIED)
    assert state.status('image', '1', generation='first') == CORRUPT


def test_newly_published_generation_replaces_corrupt_state():
    state = MediaVerificationState()
    owner = SimpleNamespace(_media_verification=state)
    state.mark('image', '1', CORRUPT, generation=('old', 'digest'))
    published_verified(owner, 'image', '1', ('new', 'digest'))
    state.reject_verified('image', '1', ('old', 'digest'))
    assert media_status(owner, 'image', '1', generation=('new', 'digest')) == VERIFIED
    assert media_status(owner, 'image', '1', generation=('old', 'digest')) == PENDING


@pytest.mark.parametrize('kind', ['image', 'ugoira'])
def test_failed_startup_blocks_direct_owner_queries(kind):
    state = MediaVerificationState()
    owner = SimpleNamespace(_media_verification=state)
    state.mark(kind, '1', VERIFIED, generation='first')
    state.fail()
    with pytest.raises(RuntimeError, match='確認できません'):
        require_media_ready(owner, kind, '1', generation='first')


@pytest.mark.parametrize('kind', ['image', 'ugoira'])
def test_completed_queue_job_uses_verification_state(kind):
    state = MediaVerificationState()
    owner = SimpleNamespace(_media_verification=state)
    services = SimpleNamespace(ugoira=owner, managed_downloads=owner)
    job = SimpleNamespace(state='done', kind='ugoira-gif' if kind == 'ugoira' else 'pixiv-illust',
                          job_id='j', target_id='1', result='receipt')
    key = 'j' if kind == 'ugoira' else '1'
    generation = 'receipt' if kind == 'ugoira' else None
    for status in (PENDING, VERIFIED, CORRUPT):
        state.mark(kind, key, status, generation=generation)
        assert saved_job_verification(services, job) == status


def test_pending_ugoira_fallback_notice_does_not_open_receipt(monkeypatch):
    owner = ManagedUgoiraJobs.__new__(ManagedUgoiraJobs)
    owner._media_verification = MediaVerificationState()
    owner._media_verification.mark('ugoira', 'j', PENDING, generation='receipt')
    job = SimpleNamespace(kind='ugoira-mp4', state='done', job_id='j', result='receipt')
    monkeypatch.setattr('pixivvault_nicegui.managed_ugoira._read_bounded',
                        lambda *_: pytest.fail('pending fallback receipt was opened'))
    assert owner.fallback_message(job) == ''


def test_low_level_saved_media_call_sites_are_audited():
    """New direct calls must be reviewed as verifier, producer, or guarded consumer."""
    root = Path(__file__).resolve().parents[1] / 'src' / 'pixivvault_nicegui'
    allowed = {
        ('managed_downloads.py', 'ManagedPixivDownloads._receipt', '_verify_receipt'),
        ('managed_downloads.py', 'ManagedPixivDownloads._receipt_with_repair_status', '_verify_receipt'),
        ('managed_downloads.py', 'ManagedPixivDownloads._exclusion_repair_snapshot', '_verify_receipt'),
        ('managed_downloads.py', 'ManagedPixivDownloads.measure_active_receipt_bytes', '_read_saved_page_proof'),
        ('managed_downloads.py', 'ManagedPixivDownloads.read_saved_page', '_read_saved_page_proof'),
        ('managed_downloads.py', 'ManagedPixivDownloads._run_locked', '_read_saved_page_proof'),
        ('managed_quarantine.py', 'ManagedQuarantine.verify_repair_exclusions', '_verify_receipt'),
        ('managed_quarantine.py', 'ManagedQuarantine.restore', '_read_saved_page_proof'),
        ('managed_ugoira.py', 'ManagedUgoiraJobs._run_generation', '_verified_result'),
        ('managed_ugoira.py', 'ManagedUgoiraJobs._recover_one_job', '_verified_result'),
        ('ugoira_practical.py', 'PracticalUgoiraJobs.entry', '_verified_result'),
        ('duplicate_inspection.py', 'ManagedDuplicateInspection.scan', 'read_saved_page'),
        # D2: the worker admits only a current verified receipt before and
        # after inference; test_d2_derived_tags exercises pending and stale states.
        ('derived_tags.py', 'SavedTagBackfill._predict', 'read_saved_page'),
        ('legacy_zip_export.py', 'LegacyZipExporter.export_author', 'read_saved_page'),
        ('local_media_adapter.py', 'ReadonlyLocalMediaCatalog.reading_content_etag', '_read_source_bytes'),
        ('local_media_adapter.py', 'ReadonlyLocalMediaCatalog.get', '_read_source_bytes'),
        ('managed_downloads.py', 'ManagedPixivDownloads.save_pinned_page', 'read_saved_page'),
        ('managed_download_catalog.py', 'ManagedDownloadCatalog.external_target', 'read_saved_page'),
        ('managed_download_catalog.py', 'ManagedDownloadCatalog._decode', 'read_saved_page'),
        ('managed_download_catalog.py', 'ManagedDownloadCatalog.preload_blob_valid', 'read_saved_page'),
        ('managed_quarantine.py', 'ManagedQuarantine._verified_item', 'read_saved_page'),
        ('managed_similarity.py', 'ManagedSimilarityIndex.analyze_saved_page', 'read_saved_page'),
        ('managed_viewer_page.py', 'save_page', 'read_saved_page'),
        ('native_saved_artworks.py', '_PinnedArtworkRoutes.read_saved_page', 'read_saved_page'),
        ('native_saved_artworks.py', 'NativeSavedArtworks.reusable_artwork', 'read_saved_page'),
        ('save_exports.py', 'SaveExports._run_static_projection', 'read_saved_page'),
        ('viewer_exports.py', 'source', 'read_saved_page'),
        ('ugoira_practical.py', 'PracticalUgoiraJobs.current', '_completed_jobs'),
        ('ugoira_practical.py', 'PracticalUgoiraJobs.library', '_completed_jobs'),
        ('ugoira_practical.py', 'PracticalUgoiraJobs.saved_work_keys', '_completed_jobs'),
    }
    found = set()
    producer_calls = set()
    startup_scans = set()
    bounded_reads = set()
    publications = set()
    internal_proof_calls = set()
    internal_proof_flags = set()
    bounded_allowed = {
        ('author_storage.py', name) for name in (
            '_load', 'read_member', 'AuthorStorage._proven_archive', 'AuthorStorage.convert')
    } | {
        ('bookmark_projection.py', name) for name in (
            'novel_snapshot', 'ugoira_snapshot', 'export_media', 'export_media.verify')
    } | {
        ('managed_downloads.py', 'ManagedPixivDownloads.' + name) for name in (
            # Compare only receipt.json with the already verified generation before ranking.
            '_ranking_snapshot.include',
            '__init__', '_verify_receipt', 'measure_active_receipt_bytes', '_read_saved_page_proof',
            '_recover_unindexed_author', '_remove_recovery_witness', '_cleanup_job_partials', '_run_locked')
    } | {
        ('managed_ugoira.py', '_require_job_owner_marker'),
    } | {
        ('managed_ugoira.py', 'ManagedUgoiraJobs.' + name) for name in (
            '_legacy_diagnostic', '_load', '_find_source', '_verified_result',
            '_reference_gif', '_find_matching_gif', '_save_gif', 'fallback_message',
            '_verified_mp4', '_collect_ugoira_cache_parts')
    } | {
        ('ugoira_practical.py', 'PracticalUgoiraJobs.' + name) for name in (
            '_spec', '_read_stored_source', 'entry', '_damaged_gif_completion',
            '_verify_count_frames', '_verify_count_receipt', 'playback')
    }
    functions = {}

    class Visitor(ast.NodeVisitor):
        def __init__(self, path):
            self.path, self.stack = path, []

        def visit_ClassDef(self, node):
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        def visit_FunctionDef(self, node):
            self.stack.append(node.name)
            functions[self.path.name, '.'.join(self.stack)] = node
            self.generic_visit(node)
            self.stack.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Call(self, node):
            if isinstance(node.func, ast.Attribute) and node.func.attr == '_receipt_for_internal_proof':
                internal_proof_calls.add((self.path.name, '.'.join(self.stack)))
            if any(kw.arg == '_internal_proof' for kw in node.keywords):
                internal_proof_flags.add((self.path.name, '.'.join(self.stack)))
            if isinstance(node.func, ast.Name) and node.func.id == 'published_verified':
                publications.add((self.path.name, '.'.join(self.stack)))
            if (isinstance(node.func, ast.Name) and node.func.id == '_read_bounded'
                    and self.path.name in {'author_storage.py', 'bookmark_projection.py',
                                           'managed_downloads.py', 'managed_ugoira.py', 'ugoira_practical.py'}):
                bounded_reads.add((self.path.name, '.'.join(self.stack)))
            if isinstance(node.func, ast.Attribute) and node.func.attr in {
                    '_verify_receipt', '_read_saved_page_proof', '_verified_result',
                    'read_saved_page', '_read_source_bytes', '_completed_jobs'}:
                found.add((self.path.name, '.'.join(self.stack), node.func.attr))
            if any(kw.arg == '_producing' for kw in node.keywords):
                producer_calls.add((self.path.name, '.'.join(self.stack)))
            if any(kw.arg == '_startup_scan' for kw in node.keywords):
                startup_scans.add((self.path.name, '.'.join(self.stack)))
            self.generic_visit(node)

    for path in root.rglob('*.py'):
        Visitor(path).visit(ast.parse(path.read_text(encoding='utf-8')))
    assert found == allowed
    assert bounded_reads == bounded_allowed
    assert internal_proof_calls == {
        ('author_storage.py', 'AuthorStorage._proven_archive'),
        ('managed_downloads.py', 'ManagedPixivDownloads.measure_active_receipt_bytes'),
        ('managed_downloads.py', 'ManagedPixivDownloads._read_saved_page_proof'),
        ('managed_quarantine.py', 'ManagedQuarantine.list_entries.work_meta'),
        ('managed_quarantine.py', 'ManagedQuarantine._relocate_verified_page'),
        ('managed_quarantine.py', 'ManagedQuarantine.execute'),
        ('managed_quarantine.py', 'ManagedQuarantine.restore.checked_receipt'),
    }
    assert internal_proof_flags == {
        ('managed_downloads.py', 'ManagedPixivDownloads._receipt_for_internal_proof'),
    }
    assert publications == {
        ('managed_downloads.py', 'ManagedPixivDownloads._recover_unindexed_author'),
        ('managed_downloads.py', 'ManagedPixivDownloads._run_locked'),
        # Publishes only the result _run_generation() re-verified (A1 fallback notice).
        ('managed_ugoira.py', 'ManagedUgoiraJobs.run'),
        ('ugoira_practical.py', 'PracticalUgoiraJobs.run'),
    }
    assert producer_calls == {
        ('author_storage.py', 'AuthorStorage.media'),
        ('author_storage.py', 'AuthorStorage.publish_media'),
        ('managed_ugoira.py', 'ManagedUgoiraJobs._recover_one_job'),
        ('ugoira_practical.py', 'PracticalUgoiraJobs.run'),
    }
    assert startup_scans == {('managed_downloads.py', 'ManagedPixivDownloads.catalog_snapshot_priority')}
    gates = {
        ('managed_downloads.py', 'ManagedPixivDownloads._receipt'): 'require_media_ready',
        ('ugoira_practical.py', 'PracticalUgoiraJobs._completed_jobs'): 'media_status',
        ('managed_ugoira.py', 'ManagedUgoiraJobs.fallback_message'): 'media_status',
        ('ugoira_practical.py', 'PracticalUgoiraJobs.entry'): 'require_ugoira_generation',
        ('ugoira_practical.py', 'PracticalUgoiraJobs.playback'): 'require_ugoira_generation',
        ('bookmark_projection.py', 'ugoira_snapshot'): 'require_ugoira_generation',
    }
    for key, gate in gates.items():
        assert any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                   and node.func.id == gate for node in ast.walk(functions[key])), key

    # A pinned catalog can route to either the current writer or a retained root.
    # Speculative frames and derived results must use the receipt owner's proof.
    generation_gates = {
        ('managed_download_catalog.py', 'ManagedDownloadCatalog.preload_permitted'):
            {'receipt_owner', 'verification_state', 'is_verified_generation'},
        ('discovery_similarity.py', '_generations'): {'is_verified_generation'},
        ('discovery_similarity.py', 'verified_pages'): {'_generations'},
        ('discovery_similarity.py', 'verified_catalog'):
            {'verification_state', 'catalog_snapshot_tolerant', '_generations', 'read'},
        ('discovery_similarity.py', 'verified_catalog.read'): {'update', 'catalog_snapshot_tolerant'},
        ('managed_downloads.py', 'ManagedPixivDownloads._ranking_snapshot'):
            {'state_snapshot', 'verification_state', 'is_verified_generation', '_check_ranking_locations'},
        ('discovery_similarity.py', 'VerifiedSimilaritySearch.search'): {'verified_catalog'},
        ('discovery_similarity.py', 'VerifiedSimilaritySearch.available_tags'): {'verified_catalog'},
        ('discovery_similarity.py', 'VerifiedSimilaritySearch.page_available'):
            {'verification_state', 'catalog_snapshot_tolerant', 'verified_pages'},
        ('unread_ledger.py', 'UnreadCoordinator._catalog'):
            {'verification_state', 'is_checked_generation', 'is_verified_generation'},
        ('unread_ledger.py', 'UnreadCoordinator._work_current'):
            {'verification_state', 'is_verified_generation', 'work_state_token', 'assert_page_visible'},
        ('derived_tags.py', 'SavedTagBackfill._identities'):
            {'verification_state', 'is_verified_generation'},
        ('derived_tags.py', 'SavedTagBackfill._current'):
            {'verification_state', 'is_verified_generation'},
        ('native_profile_activation.py', 'NativeMediaStartup.settings_block_reason'): {'all_settled'},
    }
    for key, required in generation_gates.items():
        calls = {node.func.id if isinstance(node.func, ast.Name) else node.func.attr
                 for node in ast.walk(functions[key]) if isinstance(node, ast.Call)
                 and isinstance(node.func, (ast.Name, ast.Attribute))}
        assert required <= calls, (key, required - calls)

    preload = functions['managed_download_catalog.py', 'ManagedDownloadCatalog.preload_blob_valid']
    assert sum(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
               and node.func.attr == 'preload_permitted' for node in ast.walk(preload)) == 2



def test_metadata_only_count_does_not_verify_untracked_playback(deferred_owner):
    owner, _ = deferred_owner
    reads = []
    owner.entry = lambda job: reads.append(job.job_id)
    owner.saved_work_keys_metadata()
    assert reads == []
