"""Measure real files opened during ranking, including quarantine and bookmark links."""
from contextlib import closing, contextmanager, ExitStack
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import struct
import sys
from zipfile import ZipFile

import pytest

from pixivvault_nicegui import managed_downloads as md
from pixivvault_nicegui.discovery_similarity import VerifiedSimilaritySearch
from pixivvault_nicegui.library_filters import LibraryFilters
from pixivvault_nicegui.local_media_adapter import MediaUnavailable
from pixivvault_nicegui.managed_download_catalog import build_managed_library, managed_card_urls
from pixivvault_nicegui.managed_similarity import (
    COMPOSITION, STYLE, CombinedSimilaritySource, ManagedSimilarityIndex,
)
from pixivvault_nicegui.saved_media_guard import CORRUPT, VERIFIED, MediaVerificationState
from pixivvault_nicegui.similar_saved import MODEL, SavedSimilaritySource

from test_author_storage_20261219 import Job, open_writer
from test_managed_downloads import Context, png, record
from test_managed_quarantine import owned, plan_for


@contextmanager
def page_reads(attempts=None):
    """Observe real calls without replacing any reader, path check or cache."""
    reads = []
    previous = sys.getprofile()

    def observe(frame, event, arg):
        if event != 'call':
            return
        if frame.f_code is Path.open.__code__:
            path = frame.f_locals['self']
            if path.suffix.lower() in ('.png', '.jpeg', '.jpg', '.webp'):
                reads.append(path.name)
        elif frame.f_code is ZipFile.open.__code__:
            reads.append('zip member')
        elif frame.f_code is md._image.__code__:
            reads.append('decode')
        elif attempts is not None and frame.f_code is CombinedSimilaritySource._search.__code__:
            attempts.append(frame.f_locals['allowed_page_keys'])

    sys.setprofile(observe)
    try:
        yield reads
    finally:
        sys.setprofile(previous)


def setup_search(stack, writer, tmp_path):
    writer._media_verification = MediaVerificationState()
    snapshot = writer.catalog_snapshot_tolerant()
    library, catalog, _ = build_managed_library(writer, snapshot=snapshot)
    stack.enter_context(closing(catalog))
    db = tmp_path / 'frozen.sqlite'
    with closing(sqlite3.connect(db)) as con:
        con.execute('CREATE TABLE work_embeddings(work_id TEXT,page INTEGER,kind TEXT,'
                    'model TEXT,dim INTEGER,vec BLOB)')
        con.executemany('INSERT INTO work_embeddings VALUES(?,1,?,?,2,?)',
                        [(wid, kind, MODEL, struct.pack('<2f', 1., 0.))
                         for wid in snapshot.source_pages for kind in ('composition', 'style')])
        con.commit()
    source = stack.enter_context(closing(SavedSimilaritySource(db)))
    return VerifiedSimilaritySearch(source, writer, lambda: library), catalog


def check_searches(search, catalog, expected):
    baseline = None
    for filters in (LibraryFilters(), LibraryFilters(), LibraryFilters(unread_only=True)):
        with page_reads() as reads:
            result = search.search('124', 1, filters, with_tags=True)
            assert result['status'] == 'ok' and result['omitted_unverified'] == 0
            assert result['pool_size'] == len(expected) + 1
            assert {key[0] for key, _ in result['results']} == expected
            assert all(search.page_available(wid, 1) for wid in expected)
            assert result['tag_options'] == search.available_tags()
            with managed_card_urls():
                for (wid, page), _ in result['results']:
                    assert catalog.url(wid, page - 1, 'thumb')
        assert reads == []
        if baseline is None:
            baseline = result['results']
        assert result['results'] == baseline


@pytest.mark.parametrize('mode', ['copy', 'move'])
def test_quarantine_and_regular_pages_are_never_read_during_search(owned, tmp_path, mode):
    writer, inspector, _ = owned
    result = inspector.execute(plan_for(inspector, '123:2'), operation_id='a' * 32,
                               mode=mode, confirmed_move=mode == 'move')
    item, = result.committed
    backup, = (writer.root / 'quarantine' / 'operations').rglob('*.png')
    assert backup.is_file()
    assert (writer.root / item.relative_receipt).with_name('page-2.png').exists() == (mode == 'copy')
    with ExitStack() as stack:
        search, catalog = setup_search(stack, writer, tmp_path)
        assert catalog.source_pages['123'] == (0, 2)
        assert not search.page_available('123', 2)
        assert search.page_available('123', 3)
        check_searches(search, catalog, {'123', '223', '224'})
        with page_reads() as reads:
            assert writer.read_saved_page(item.relative_receipt, 0, item.receipt_sha256)
        assert 'page-1.png' in reads
        if mode == 'move':
            assert backup.name in reads
        with pytest.raises(md.ManagedPageQuarantined):
            writer.read_saved_page(item.relative_receipt, 1, item.receipt_sha256)
        # A different visible page disappearing must exclude just this work.
        (writer.root / item.relative_receipt).with_name('page-3.png').unlink()
        with page_reads() as reads:
            result = search.search('124', 1, LibraryFilters(), with_tags=True)
        assert reads == []
        assert result['status'] == 'ok' and result['omitted_unverified'] == 1
        assert {key[0] for key, _ in result['results']} == {'223', '224'}


@pytest.mark.parametrize('storage', ['linked', 'zip', 'local'])
def test_real_locations_and_failed_open(tmp_path, storage):
    with ExitStack() as stack:
        writer = stack.enter_context(closing(open_writer(tmp_path, native=storage != 'local')))
        writer.resolve_record = lambda wid: replace(record(), remote_id=wid, author_id=wid)
        for wid in ('123', '124', '125'):
            if storage == 'linked' and wid == '125':
                (tmp_path / 'tester(125)').mkdir()
                writer.author_storage.remember_bookmark('test', wid, 'illustration', wid)
            writer.run(Job(wid), Context())
        search, catalog = setup_search(stack, writer, tmp_path)
        relative, receipt, digest = next(row for row in catalog.receipts if row[1]['work_id'] == '125')
        binding = writer.author_binding(receipt, digest)
        if storage == 'linked':
            page = writer.author_storage.checked_location(binding, 0)
            master = writer.author_storage.location(binding[2], 0)
            # The product creates the bookmark with os.link. Both names must be live.
            assert page.samefile(master) and page.stat().st_nlink == 2
            assert relative not in writer._receipt_cache
        elif storage == 'local':
            page = (writer.root / relative).with_name('page-1.png')
        check_searches(search, catalog, {'123', '125'})
        with page_reads() as reads:
            assert writer.read_saved_page(relative, 0, digest) == png()
        assert reads
        if storage == 'zip':
            assert 'zip member' in reads
            ledger = writer.author_storage.ledger / '125.json'
            saved_ledger = ledger.read_bytes()
            entries = json.loads(saved_ledger)
            entries[digest][1][0] = 'displaced-member.png'
            ledger.write_text(json.dumps(entries), encoding='utf-8')
        else:
            page.write_bytes(b'broken')
        for _ in range(2):
            with page_reads() as reads:
                result = search.search('124', 1, LibraryFilters(), with_tags=True)
                assert not search.page_available('125', 1)
            assert reads == []
            assert result['status'] == 'ok' and result['omitted_unverified'] == 1
            assert [key for key, _ in result['results']] == [('123', 1)]
        with pytest.raises((ValueError, OSError)):
            writer.read_saved_page(relative, 0, digest)
        with pytest.raises(MediaUnavailable):
            catalog.get('125', 0, 'thumb')
        if storage == 'zip':
            ledger.write_bytes(saved_ledger)
            page = tmp_path / binding[0]
        else:
            page.write_bytes(png())
        assert not writer.catalog_snapshot_tolerant().unreadable
        assert search.page_available('125', 1)
        # Metadata alone cannot detect an equal-length replacement.
        original = page.read_bytes()
        changed = b'!' * receipt['files'][0]['bytes']
        if storage == 'zip':
            with ZipFile(page, 'w') as archive:
                for number, member in enumerate(binding[1]):
                    archive.writestr(member, png() if number else changed)
        else:
            page.write_bytes(changed)
        with page_reads() as reads:
            assert search.search('124', 1, LibraryFilters())['status'] == 'ok'
        assert reads == []
        assert writer._media_verification.status('image', '125') == VERIFIED
        with pytest.raises(MediaUnavailable):
            catalog.get_fresh('125', 0, 'view')
        assert writer._media_verification.status('image', '125') == CORRUPT
        with pytest.raises((ValueError, OSError)):
            writer.read_saved_page(relative, 0, digest)
        assert not search.page_available('125', 1)
        result = search.search('124', 1, LibraryFilters(), with_tags=True)
        assert result['status'] == 'ok' and result['omitted_unverified'] == 1
        assert [key for key, _ in result['results']] == [('123', 1)]
        page.write_bytes(original)
        assert not writer.catalog_snapshot_tolerant().unreadable
        assert search.page_available('125', 1)


def test_archive_only_search_never_discovers_or_reads_new_members(tmp_path):
    from types import SimpleNamespace
    from pixivvault_nicegui.derived_tags import DerivedTagStore, SavedTagBackfill

    with ExitStack() as stack:
        writer = stack.enter_context(closing(open_writer(tmp_path)))
        writer.run(Job('124'), Context())
        archive = tmp_path / 'old(777).zip'
        with ZipFile(archive, 'w') as z:
            z.writestr('title(125).png', png())
        search, catalog = setup_search(stack, writer, tmp_path)
        store = stack.enter_context(closing(DerivedTagStore(tmp_path / 'tags')))
        tagger = SimpleNamespace(try_current_fingerprint=lambda: 'test-model')
        tags = stack.enter_context(closing(SavedTagBackfill(
            store, writer, tagger, search.library_snapshot, lambda: True)))
        identity = next(item for item in tags._identities(for_display=True) if item.work_id == '125')
        assert store.publish(identity, [('blue', 0.9)])
        search.derived_tags = tags.snapshot
        with ZipFile(archive, 'a') as z:
            z.writestr('other(126).png', png())
        check_searches(search, catalog, {'125'})
        with page_reads() as reads:
            result = search.search('124', 1, LibraryFilters(include=frozenset({'blue'})),
                                   include_ai=True, with_tags=True)
        assert not reads
        assert [key for key, _ in result['results']] == [('125', 1)]
        assert '126' not in writer.author_storage.external
        archive.unlink()
        result = search.search('124', 1, LibraryFilters())
        assert result['omitted_unverified'] == 1 and not result['results']


def test_repeated_search_ranks_once_after_detecting_missing_page(tmp_path):
    with ExitStack() as stack:
        writer = stack.enter_context(closing(open_writer(tmp_path, native=False)))
        for wid in ('123', '124', '125'):
            relative = writer.run(Job(wid), Context())
        writer._media_verification = MediaVerificationState()
        library, catalog, _ = build_managed_library(writer)
        stack.enter_context(closing(catalog))
        index = stack.enter_context(closing(ManagedSimilarityIndex(tmp_path / 'index')))
        vectors = dict.fromkeys((STYLE, COMPOSITION), struct.pack('<f', 1.) + bytes(4092))
        for _, receipt, digest in catalog.receipts:
            assert index.commit(receipt['work_id'], 1, receipt['files'][0]['sha256'], digest, vectors)
        source = stack.enter_context(closing(CombinedSimilaritySource(None, index, writer=writer)))
        search = VerifiedSimilaritySearch(source, writer, lambda: library)
        page = (writer.root / relative).with_name('page-1.png')
        original = page.read_bytes()
        page.unlink()
        counts = []
        caches = []
        for _ in range(3):
            attempts = []
            with page_reads(attempts) as reads:
                result = search.search('124', 1, LibraryFilters(), with_tags=True)
            assert not reads
            assert result['status'] == 'ok' and result['pool_size'] == 2
            assert [key for key, _ in result['results']] == [('123', 1)]
            counts.append(len(attempts))
            caches.append(source._cache)
        assert counts[1:] == [1, 1], counts
        assert caches[0] is not None and caches[0] is caches[1] is caches[2]
        page.write_bytes(original)
        assert search.page_available('125', 1)


@pytest.mark.parametrize('scan', ['priority', 'tolerant'])
def test_archive_only_cards_and_view(tmp_path, scan):
    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
    from pixivvault_nicegui.media import DemoImageCatalog

    with closing(open_writer(tmp_path)) as writer, closing(LibraryImageRegistry(DemoImageCatalog(()))) as registry:
        writer.run(Job('124'), Context())
        with ZipFile(tmp_path / 'old(777).zip', 'w') as archive:
            archive.writestr('title(125).png', png())
        writer._media_verification = MediaVerificationState(initializing=True)
        snapshot = (writer.catalog_snapshot_priority()[0] if scan == 'priority'
                    else writer.catalog_snapshot_tolerant())
        writer._media_verification.finish_initialization()
        _, catalog, _ = build_managed_library(writer, snapshot=snapshot)
        registry.publish(catalog, None)
        with closing(registry.acquire()) as pin, managed_card_urls(), page_reads() as reads:
            assert pin.url('125', 0, 'thumb') and pin.bookmark_url('125')
            assert pin.can_open('125') and pin.url('124', 0, 'thumb')
        assert not reads
        assert catalog.get_fresh('125', 0, 'original').data == png()


@pytest.mark.parametrize('grid', ['authors', 'pages', 'bookmarks'])
@pytest.mark.parametrize('problem', ['corrupt', 'untracked'])
async def test_pinned_library_redraw(tmp_path, grid, problem):
    from nicegui import Client, ui
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ui.library_view import LibraryView

    with ExitStack() as stack:
        writer = stack.enter_context(closing(open_writer(tmp_path, native=False)))
        writer.resolve_record = lambda wid: replace(record(), remote_id=wid, author_id=wid)
        relative = writer.run(Job('125'), Context())
        writer._media_verification = MediaVerificationState()
        writer.run(Job('124'), Context())
        snapshot = writer.catalog_snapshot_tolerant(verify_pages=problem == 'corrupt')
        library, catalog, local = build_managed_library(writer, snapshot=snapshot)
        services = stack.enter_context(closing(ApplicationServices()))
        services.library = library
        services._cached_remote_bookmarks = services._cached_local_bookmarks = local
        services.images.publish(catalog, None)
        client = Client(ui.page('/_managed_redraw_' + grid))
        stack.callback(client.delete)
        with client:
            view = LibraryView(services)
            stack.callback(view.close)
            if grid == 'pages':
                view.open_author('125')
            if problem == 'corrupt':
                assert view.author_cards['125']['src']
                page = (writer.root / relative).with_name('page-1.png')
                page.write_bytes(b'!' * page.stat().st_size)
                with pytest.raises(MediaUnavailable):
                    catalog.get_fresh('125', 0, 'view')
                assert writer._media_verification.status('image', '125') == CORRUPT
            if grid == 'authors':
                view.sort('capacity')
                assert not view.author_cards['125']['src'] and view.author_cards['124']['src']
            elif grid == 'pages':
                view.render_pages()
                assert view.page_cards['125', 0]['disabled'] and not view.page_cards['125', 0]['src']
                view.close_author()
                view.open_author('124')
                assert view.page_cards['124', 0]['src']
            else:
                view.bookmarks.refresh()
                assert view.bookmarks.cards['125']['disabled'] and not view.bookmarks.cards['125']['src']
                assert view.bookmarks.cards['124']['src']
