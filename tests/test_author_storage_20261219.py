"""Exercise the real generation writer against synthetic native storage only."""
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from pixivvault_nicegui import author_storage as storage
from pixivvault_nicegui.managed_capacity import measure_managed_capacities
from pixivvault_nicegui.managed_download_catalog import build_managed_library
from pixivvault_nicegui.managed_downloads import ManagedDownloadError, ManagedPixivDownloads
from pixivvault_nicegui.native_profile import (
    STORAGE_FOLDER, STORAGE_IDENTITY, STORAGE_MARKER, _create_marker,
)
from test_managed_downloads import Client, Context, png, record


class Job:
    job_id = 'test'
    kind = 'pixiv-illust'

    def __init__(self, wid='123'):
        self.target_id = wid


def open_writer(parent, *, native=True, author='tester', settings=None):
    settings = {} if settings is None else settings
    base = parent / STORAGE_FOLDER
    _create_marker(base, STORAGE_MARKER, STORAGE_IDENTITY)
    writer = ManagedPixivDownloads(base / 'artwork-originals', Client(),
        resolve_record=lambda wid: replace(record(), remote_id=wid, author_name=author))
    if native:
        jobs = SimpleNamespace(operation_ids=lambda job: ('test',))
        services = SimpleNamespace(preferences=SimpleNamespace(get_setting=settings.get),
            author_media=SimpleNamespace(author_zip_setting=lambda aid: settings.get(aid),
                                         owner_jobs=lambda kind: jobs),
            save_exports=SimpleNamespace(account='11'), closing=False, library_repository=None,
            novel_jobs=None, ugoira=None)
        writer.author_storage = writer._generations.author_storage = storage.AuthorStorage(services, writer)
    return writer


def test_new_append_rename_restart_and_view(tmp_path):
    sentinel = tmp_path / 'leave.part'
    sentinel.write_bytes(b'mine')
    first = open_writer(tmp_path)
    relative = first.run(Job(), Context())
    assert [p.name for p in (first.root / relative).parent.iterdir()] == ['receipt.json']
    first.close()
    old = tmp_path / 'tester(456).zip'
    with ZipFile(old, 'a') as archive:
        archive.writestr('知らない/other.bin', b'keep')
        archive.writestr('directory/', b'')
    second = open_writer(tmp_path, author='新:名前')
    second.run(Job('124'), Context())
    second.close()
    target = tmp_path / '新_名前(tester)(456).zip'
    assert not old.exists()
    assert set(tmp_path.iterdir()) == {sentinel, target, tmp_path / STORAGE_FOLDER}
    with ZipFile(target) as archive:
        assert len(archive.infolist()) == 6
        assert archive.read('知らない/other.bin') == b'keep'
        assert archive.read('synthetic title(124)_2.png') == png()
        assert archive.testzip() is None
    third = open_writer(tmp_path, author='新:名前')
    snapshot, catalog, _ = build_managed_library(third)
    assert {row.work_id for row in snapshot.works} == {'123', '124'}
    assert snapshot.author_capacities['456'] == target.stat().st_size
    assert catalog.get('123', 1, 'original').data == png()
    assert Path(storage.logical_path(catalog.external_target('123'))) == target
    assert measure_managed_capacities(third, ['456'])[0] == {'456': target.stat().st_size}
    assert third.run(Job(), Context()) == relative and third.client.count == 0
    assert sentinel.read_bytes() == b'mine'
    third.close()


@pytest.mark.parametrize('problem,reason', [
    ('collision', 'target_exists_conflict'), ('broken', 'author_zip_invalid'),
    ('full', 'disk_full'), ('replace', 'permission_denied'), ('crc', 'author_zip_invalid'),
])
def test_hold_original(tmp_path, monkeypatch, problem, reason):
    writer = open_writer(tmp_path)
    # Establish ownership before injecting damage to an existing ZIP.
    writer.run(Job('124'), Context())
    archive = tmp_path / 'tester(456).zip'
    with ZipFile(archive, 'a') as out:
        out.writestr('existing', b'old bytes')
        if problem == 'collision':
            out.writestr('synthetic title(123)_2.png', b'other')
    if problem == 'broken':
        archive.write_bytes(b'not a ZIP')
    if problem == 'crc':
        archive.write_bytes(archive.read_bytes().replace(b'old bytes', b'new bytes'))
    if problem == 'full':
        monkeypatch.setattr(storage.shutil, 'disk_usage', lambda path: SimpleNamespace(free=0))
    if problem == 'replace':
        # Rev6 writes the existing interval rather than replacing the file.
        def fail(stream, redo, data, check):
            raise PermissionError()

        monkeypatch.setattr(storage, '_apply_zip_tail', fail)
    before = archive.read_bytes()
    if problem in ('broken', 'crc'):
        from pixivvault_nicegui.author_download import Difference
        assert writer.author_storage.existing('456', '123', 'title', 2) == Difference.UNKNOWN
    with pytest.raises(ManagedDownloadError) as exc:
        writer.run(Job(), Context())
    assert exc.value.reason_code == reason
    assert archive.read_bytes() == before
    assert writer._generations.current('123') is None
    writer.close()


def test_conversion_resume_no_fallback_after_commit(tmp_path, monkeypatch):
    writer = open_writer(tmp_path, native=False)
    path = (writer.root / writer.run(Job(), Context())).parent / 'page-1.png'
    writer.close()
    native = open_writer(tmp_path)
    assert build_managed_library(native)[1].get('123', 0, 'original').data == png()
    original = storage._json

    def crash(path, value):
        if path.name == '456.json':
            raise InterruptedError()
        return original(path, value)
    with monkeypatch.context() as scoped:
        scoped.setattr(storage, '_json', crash)
        assert '保留 1 作者' in native.author_storage.convert()
    native.close()
    target = tmp_path / 'tester(456).zip'
    before = target.read_bytes()
    reopened = open_writer(tmp_path)
    assert 'ZIP変換済み 0 作者' in reopened.author_storage.convert()
    assert target.read_bytes() == before and path.read_bytes() == png()
    assert build_managed_library(reopened)[1].get('123', 0, 'original').data == png()
    target.write_bytes(b'damaged')
    assert not build_managed_library(reopened)[0].works
    assert path.read_bytes() == png()
    reopened.close()


@pytest.mark.parametrize('flag', [False, True])
def test_work_folder_and_author_flag(tmp_path, flag):
    writer = open_writer(tmp_path, settings={'zip_all_after_download': '0', '456': flag,
                                             'use_work_folder': '1'})
    writer.client.get_artwork_original_pages = lambda wid: ['https://i.pximg.net/123_p0.png',
                                                           'https://i.pximg.net/123_p1.png']
    writer.run(Job(), Context())
    name = 'synthetic title(123)/123_p1.png'
    if flag:
        with ZipFile(tmp_path / 'tester(456).zip') as archive:
            assert archive.read(name) == png()
    else:
        assert (tmp_path / 'tester(456)' / name).read_bytes() == png()
        assert not list(tmp_path.glob('*.zip'))
    assert build_managed_library(writer)[1].get('123', 1, 'original').data == png()
    writer.close()


def test_foreign_archive_read_only(tmp_path):
    path = tmp_path / '旧作者(456).zip'
    with ZipFile(path, 'w') as out:
        out.writestr('作品(123)_1.png', png())
        out.writestr('作品(123)_2.png', png())
    before = sha256(path.read_bytes()).digest()
    writer = open_writer(tmp_path)
    snapshot, catalog, _ = build_managed_library(writer)
    assert len(snapshot.works) == 1
    assert catalog.get('123', 1, 'original').data == png()
    assert writer.verified_saved_receipt('123')[1]['page_count'] == 2
    assert writer._generations.current('123') is None
    assert 'ZIP変換済み 0 作者' in writer.author_storage.convert()
    assert sha256(path.read_bytes()).digest() == before
    writer.close()


def wait_job(owner, job):
    with owner.jobs._condition:
        assert owner.jobs._condition.wait_for(
            lambda: owner.jobs.retained_job(job.job_id).state in ('done', 'error'), timeout=20)
    result = owner.jobs.retained_job(job.job_id)
    assert result.state == 'done', result.error_code


@pytest.mark.parametrize('output', ['gif', 'frames'])
def test_ugoira_and_still_same_archive(tmp_path, output):
    from pixivvault_nicegui.ugoira_fixtures import build_ugoira_fixture
    from pixivvault_nicegui.ugoira_practical import PracticalUgoiraJobs
    writer = open_writer(tmp_path)
    owner = PracticalUgoiraJobs(tmp_path / STORAGE_FOLDER / 'ugoira', build_ugoira_fixture())
    try:
        owner.author_storage = writer.author_storage
        writer.author_storage.services.ugoira = owner
        selection = owner.preview('123', '91', output)
        wait_job(owner, owner.enqueue_selection(selection, 'ugoira-download'))
        writer.resolve_record = lambda wid: replace(record(), remote_id=wid, author_id='91',
                                                    author_name=selection.spec['author'])
        writer.run(Job('456'), Context())
        with ZipFile(next(tmp_path.glob('*(91).zip'))) as archive:
            assert 'synthetic title(456)_1.png' in archive.namelist()
            assert any(name.endswith('.gif' if output == 'gif' else '/ugoira_meta.json')
                       for name in archive.namelist())
        assert len(owner.playback(owner.library()[0])['frames']) == 3
    finally:
        owner.close()
        writer.close()


def test_novel_both(tmp_path):
    from pixivvault_nicegui.managed_novel_jobs import ManagedNovelJobs, NovelJobIntent
    from pixivvault_nicegui.novel_save_presentation import build_novel_ui_fixture, NovelSavePresentation, FIXTURE_AUTHORS
    writer = open_writer(tmp_path)
    services = writer.author_storage.services
    services.novel_fixture_source = build_novel_ui_fixture()
    owner = services.novel_jobs = ManagedNovelJobs(tmp_path / STORAGE_FOLDER / 'novels', services.novel_fixture_source)
    try:
        owner.author_storage = writer.author_storage
        wait_job(owner, owner.enqueue(NovelJobIntent('123', FIXTURE_AUTHORS['123'], 'BOTH'), 'novel'))
        with ZipFile(next(tmp_path.glob('*.zip'))) as archive:
            assert sorted(Path(n).suffix for n in archive.namelist()) == ['.epub', '.txt']
        view = NovelSavePresentation(services)
        assert '合成データ' in str(view.read_saved(view.library()[0]))
    finally:
        owner.close()
        writer.close()


@pytest.mark.parametrize('kind', ['novel', 'ugoira'])
def test_bookmark_media_jobs(tmp_path, kind):
    from threading import RLock
    from pixivvault_nicegui.account_scope import AccountMismatch
    from pixivvault_nicegui.author_media import AuthorMediaService
    from pixivvault_nicegui.batch_engine import ServicesPort
    from pixivvault_nicegui.managed_novel_jobs import ManagedNovelJobs
    from pixivvault_nicegui.novel_save_presentation import build_novel_ui_fixture, FIXTURE_AUTHORS
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ugoira_fixtures import build_ugoira_fixture
    from pixivvault_nicegui.ugoira_practical import PracticalUgoiraJobs

    writer = open_writer(tmp_path)
    services = writer.author_storage.services
    services.live_client = SimpleNamespace(_verified_identity='11')
    services.managed_downloads = writer
    services._media_admission_lock = RLock()
    services.jobs = None
    for name in ('_require_save_admission', '_save_read_checkpoint', '_assert_media_capacity', '_media_capacity_available',
                 'enqueue_novel_export', 'enqueue_ugoira_selection'):
        setattr(services, name, getattr(ApplicationServices, name).__get__(services))
    services.author_media = object.__new__(AuthorMediaService)
    services.author_media.services = services
    if kind == 'novel':
        services.novel_fixture_source = build_novel_ui_fixture()
        owner = services.novel_jobs = ManagedNovelJobs(tmp_path / STORAGE_FOLDER / 'novels', services.novel_fixture_source)
        aid, suffix = FIXTURE_AUTHORS['123'], '.epub'
    else:
        owner = services.ugoira = PracticalUgoiraJobs(tmp_path / STORAGE_FOLDER / 'ugoira', build_ugoira_fixture())
        aid, suffix = '91', '.gif'
    owner.author_storage = writer.author_storage
    try:
        port = ServicesPort(services)
        item = SimpleNamespace(remote_id='123', author_id=aid, kind=kind, illustration_type=2,
                               title='test', visibility='hide', page_count=1)
        assert not port.list_bookmarks('show', [item])
        candidate, = port.list_bookmarks('hide', [item])
        assert candidate.kind == kind and candidate.eligible
        services.live_client._verified_identity = '22'
        with pytest.raises(AccountMismatch):
            port.enqueue(candidate, 'mismatch')
        services.live_client._verified_identity = '11'
        job_id, created = port.enqueue(candidate, 'test-' + kind)
        assert created
        wait_job(owner, owner.jobs.retained_job(job_id))
        assert len(list((tmp_path / '☆ブックマーク(11)').glob('*' + suffix))) == 1
        assert not list(tmp_path.glob('*.zip'))
        assert not port.list_bookmarks('hide', [item])[0].eligible
    finally:
        owner.close()
        writer.close()


def test_heavy_bookmark_hardlink_and_skip_zip(tmp_path):
    from pixivvault_nicegui.bookmark_run import classify_native
    from pixivvault_nicegui.author_download import Difference
    writer = open_writer(tmp_path)
    services = writer.author_storage.services
    services.managed_downloads = writer
    (tmp_path / 'tester(456)').mkdir()
    writer.author_storage.remember_bookmark('test', '456', 'illustration', '123')
    writer.run(Job(), Context())
    master = tmp_path / 'tester(456)/synthetic title(123)_1.png'
    star = tmp_path / '☆ブックマーク(11)/tester(456)_synthetic title(123)_1.png'
    assert master.samefile(star)
    assert build_managed_library(writer)[1].get('123', 0, 'original').data == png()
    target = tmp_path / 'tester(456).zip'
    with ZipFile(target, 'w') as archive:
        archive.writestr('foreign', b'untouched')
    before = target.read_bytes()
    assert classify_native([record()], services)[0].difference == Difference.SKIPPED
    assert '1 件' in writer.author_storage.warnings['bookmark']
    assert target.read_bytes() == before
    writer.close()


def test_viewer_single_page(tmp_path):
    writer = open_writer(tmp_path)
    writer.client.get_artwork_original_pages = lambda wid: ['https://i.pximg.net/123_p0.png',
                                                           'https://i.pximg.net/123_p1.png']
    saved = writer.save_viewer_page('123', 1, 2, '456', record)
    assert not (writer.root / saved.relative_image).exists()
    with ZipFile(tmp_path / 'tester(456).zip') as archive:
        assert archive.read('synthetic title(123)_2.png') == png()
    assert writer.save_viewer_page('123', 1, 2, '456', record).reused
    assert writer.client.count == 1
    writer.close()


def test_viewer_convert_first_page_is_not_a_complete_work(tmp_path):
    old = open_writer(tmp_path, native=False)
    old.client.get_artwork_original_pages = lambda wid: ['https://i.pximg.net/123_p0.png',
                                                        'https://i.pximg.net/123_p1.png']
    saved = old.save_viewer_page('123', 0, 2, '456', record)
    old.close()
    writer = open_writer(tmp_path)
    assert '変換済み 1 作者' in writer.author_storage.convert()
    assert (writer.root / saved.relative_image).read_bytes() == png()
    with ZipFile(tmp_path / 'tester(456).zip') as archive:
        assert archive.read('synthetic title(123)_1.png') == png()
    assert '変換済み 0 作者' in writer.author_storage.convert()
    writer.close()
    new = open_writer(tmp_path)
    assert not build_managed_library(new)[0].works
    assert new.save_viewer_page('123', 0, 2, '456', record).reused
    new.close()


def test_explicit_zip_keeps_direct_author_folder(tmp_path):
    writer = open_writer(tmp_path, settings={'zip_all_after_download': '0'})
    writer.run(Job(), Context())
    assert '変換済み 1 作者' in writer.author_storage.convert(only_author='456')
    assert (tmp_path / 'tester(456)/synthetic title(123)_1.png').read_bytes() == png()
    assert Path(storage.logical_path(build_managed_library(writer)[1].external_target('123'))) == tmp_path / 'tester(456).zip'
    writer.close()


def test_card_urls_share_one_generation_but_reads_still_check_quarantine(tmp_path, monkeypatch):
    from pixivvault_nicegui.local_media_adapter import MediaUnavailable
    from pixivvault_nicegui.managed_download_catalog import managed_card_urls
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState
    from test_managed_quarantine import ManagedDuplicateInspection, plan_for

    writer = open_writer(tmp_path)
    writer._media_verification = MediaVerificationState()
    writer.run(Job(), Context())
    writer.run(Job('124'), Context())
    _, catalog, _ = build_managed_library(writer)
    source = ManagedDuplicateInspection(writer)
    try:
        reads = []
        snapshot = writer._generations.state_snapshot

        def count(**kwargs):
            reads.append(kwargs)
            return snapshot(**kwargs)

        monkeypatch.setattr(writer._generations, 'state_snapshot', count)
        with managed_card_urls():
            for wid in ('123', '124'):
                assert catalog.url(wid, 0, 'view')
                assert catalog.url(wid, 1, 'thumb')
            assert reads == [{'verify_quarantine_payloads': False, 'recover': False}]
            assert catalog.get('123', 1, 'thumb').data
            assert len(reads) > 1
            source.execute(plan_for(source, '123:2'), operation_id='c' * 32)
            with pytest.raises(MediaUnavailable):
                catalog.get('123', 1, 'thumb')
        with managed_card_urls(), pytest.raises(MediaUnavailable):
            catalog.url('123', 1, 'thumb')
    finally:
        source.close()
        catalog.close()
        writer.close()


@pytest.mark.parametrize('damage,mode', [
    ('zip_move', 'tags'), ('zip_corrupt', 'plain'), ('zip_bad_member', 'tags'),
    ('image_delete', 'plain'), ('image_corrupt', 'tags'),
    ('receipt_delete', 'tags'), ('receipt_corrupt', 'plain'), ('receipt_rewrite', 'filtered'),
    ('zip_move', 'filtered'), ('image_delete', 'empty_pool'),
    ('receipt_corrupt', 'no_query_embedding'),
])
def test_similarity_skips_damage_before_search_and_on_retry(tmp_path, damage, mode):
    from contextlib import closing
    import os
    import sqlite3
    import struct
    from pixivvault_nicegui.discovery_similarity import VerifiedSimilaritySearch
    from pixivvault_nicegui.library_filters import LibraryFilters
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState
    from pixivvault_nicegui.similar_saved import MODEL, SavedSimilaritySource

    writer = open_writer(tmp_path, native=damage.startswith('zip'))
    writer.resolve_record = lambda wid: replace(record(), remote_id=wid, author_id=wid)
    writer._media_verification = MediaVerificationState()
    with closing(writer):
        ids = ('123', '124', '125')
        paths = {wid: writer.root / writer.run(Job(wid), Context()) for wid in ids}
        assert len(writer.catalog_snapshot_tolerant().receipts) == 3
        library = SimpleNamespace(works=[SimpleNamespace(artwork=SimpleNamespace(
            work_id=wid, tags=('broken' if wid == '125' else 'keep',), viewed=False)) for wid in ids])
        embedded = {'empty_pool': ids[2:], 'no_query_embedding': ids[1:]}.get(mode, ids)
        db = tmp_path / 'frozen.sqlite'
        with closing(sqlite3.connect(db)) as con:
            con.execute('CREATE TABLE work_embeddings(work_id TEXT,page INTEGER,kind TEXT,'
                        'model TEXT,dim INTEGER,vec BLOB)')
            con.executemany('INSERT INTO work_embeddings VALUES(?,1,?,?,2,?)',
                            [(wid, kind, MODEL, struct.pack('<2f', 1., 0.))
                             for wid in embedded for kind in ('composition', 'style')])
            con.commit()
        with closing(SavedSimilaritySource(db)) as source:
            search = VerifiedSimilaritySearch(source, writer, lambda: library)
            filters = LibraryFilters() if mode in ('tags', 'plain') else LibraryFilters(include=('keep',))
            victim = paths['125']
            if damage == 'zip_bad_member':
                victim = writer.author_storage.ledger / '125.json'
            elif damage.startswith('zip'):
                victim = tmp_path / 'tester(125).zip'
            elif damage.startswith('image'):
                victim = next(victim.parent.glob('*.png'))
            original = victim.read_bytes()
            if damage == 'zip_bad_member':
                import json
                entries = json.loads(original)
                entries[sha256(paths['125'].read_bytes()).hexdigest()][1][0] = None
                victim.write_text(json.dumps(entries), encoding='utf-8')
            elif damage == 'receipt_rewrite':
                info = victim.stat()
                changed = original.replace(b'tester', b'edited')
                assert changed != original
                victim.write_bytes(changed)
                os.utime(victim, ns=(info.st_atime_ns, info.st_mtime_ns))
            elif damage.endswith('move'):
                victim.rename(victim.with_suffix('.moved'))
            elif damage.endswith('delete'):
                victim.unlink()
            else:
                victim.write_bytes(b'{}')
            for _ in range(2):
                result = search.search('123', 1, filters, with_tags=mode == 'tags')
                assert result['status'] == (mode if mode in ('empty_pool', 'no_query_embedding') else 'ok')
                assert result['omitted_unverified'] == 1
                assert result['pool_size'] == len(embedded) - 1
                if mode == 'tags':
                    assert result['tag_options'] == ['keep']
                if result['status'] == 'ok':
                    assert [key for key, _ in result['results']] == [('124', 1)]
            assert search.page_available('124', 1)
            assert not search.page_available('125', 1)
            victim.write_bytes(original)
            restored = search.search('123', 1, LibraryFilters(), with_tags=True)
            assert restored['omitted_unverified'] == 0
            assert restored['pool_size'] == len(embedded)
            assert restored['tag_options'] == ['broken', 'keep']


@pytest.mark.parametrize('damage', ['receipt', 'zip'])
def test_verified_ranking_rechecks_disk_after_using_cached_receipts(tmp_path, damage):
    from pixivvault_nicegui.discovery_similarity import verified_catalog, SimilaritySourceChanged
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState

    writer = open_writer(tmp_path)
    writer._media_verification = MediaVerificationState()
    try:
        relative = writer.run(Job(), Context())
        writer.catalog_snapshot_tolerant()
        assert writer._receipt_cache[relative][3]
        excluded = set()
        with pytest.raises(SimilaritySourceChanged):
            with verified_catalog(writer, excluded) as (_, allowed, used):
                assert allowed == {('123', 1), ('123', 2)}
                used.add('123')
                victim = writer.root / relative if damage == 'receipt' else tmp_path / 'tester(456).zip'
                victim.write_bytes(b'{}')
        assert excluded == {'123'}
        with verified_catalog(writer, excluded) as (snapshot, allowed, _):
            assert not allowed and not snapshot.receipts
    finally:
        writer.close()


def test_verified_catalog_keeps_verified_archive_only_pages(tmp_path):
    from pixivvault_nicegui.discovery_similarity import verified_catalog
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState, VERIFIED

    writer = open_writer(tmp_path)
    writer._media_verification = MediaVerificationState()
    try:
        with ZipFile(tmp_path / 'old(456).zip', 'w') as archive:
            archive.writestr('title(123).png', png())
        relative, receipt, digest = writer.author_storage.discover({})[0]
        writer._media_verification.mark('image', receipt['work_id'], VERIFIED,
                                        generation=(relative, digest))
        with verified_catalog(writer, set()) as (_, allowed, used):
            assert allowed == {('123', 1)}
            used.add('123')
    finally:
        writer.close()


def test_similarity_index_and_quarantine(tmp_path):
    import struct
    from pixivvault_nicegui.managed_similarity import ManagedSimilarityIndex, EGARA_BB_SHA256, STYLE, COMPOSITION
    from test_managed_quarantine import ManagedDuplicateInspection, plan_for
    writer = open_writer(tmp_path)
    writer.run(Job(), Context())
    writer.run(Job('124'), Context())
    source = ManagedDuplicateInspection(writer)
    index = ManagedSimilarityIndex(tmp_path / STORAGE_FOLDER / 'similarity-index')
    archive = tmp_path / 'tester(456).zip'
    original = archive.read_bytes()
    try:
        def infer(raw):
            assert raw == png()
            return dict.fromkeys((STYLE, COMPOSITION), struct.pack('<f', 1.) + bytes(4092))
        inference = SimpleNamespace(model_sha256=EGARA_BB_SHA256, infer=infer)
        assert index.analyze_saved_page(writer, inference, '123', 1)
        plan = plan_for(source, '123:2')
        result = source.execute(plan, operation_id='b' * 32)
        assert [item.key for item in result.committed] == ['123:2']
        assert writer.visible_source_pages('123') == (0,)
        assert build_managed_library(writer)[1].source_pages['123'] == (0,)
        assert archive.read_bytes() == original
    finally:
        source.close()
        index.close()
        writer.close()


def test_old_archive_ambiguous_title_and_page_count(tmp_path):
    from pixivvault_nicegui.author_download import Difference
    writer = open_writer(tmp_path)
    store = writer.author_storage
    with ZipFile(tmp_path / 'old(456).zip', 'w') as archive:
        archive.writestr('旧題(123)_1.png', png())
        archive.writestr('題名.png', png())
    assert store.existing('456', '123', '改題', 2) == Difference.MISSING
    assert store.existing('456', '124', '題名', 1) == Difference.UNKNOWN
    assert store.existing('456', '123', '改題', 1) == Difference.SKIPPED
    writer.close()


def test_bookmark_only(tmp_path):
    writer = open_writer(tmp_path)
    writer.author_storage.remember_bookmark('test', '456', 'illustration', '123')
    writer.run(Job(), Context())
    assert not list(tmp_path.glob('*.zip'))
    assert (tmp_path / '☆ブックマーク(11)/tester(456)_synthetic title(123)_1.png').read_bytes() == png()
    writer.close()
