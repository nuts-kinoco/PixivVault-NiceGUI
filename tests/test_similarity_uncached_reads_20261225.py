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
from pixivvault_nicegui.saved_media_guard import CORRUPT, VERIFIED, MediaVerificationState
from pixivvault_nicegui.similar_saved import MODEL, SavedSimilaritySource

from test_author_storage_20261219 import Job, open_writer
from test_managed_downloads import Context, png, record
from test_managed_quarantine import owned, plan_for


@contextmanager
def page_reads():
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

    sys.setprofile(observe)
    try:
        yield reads
    finally:
        sys.setprofile(previous)


def setup_search(stack, writer, tmp_path):
    writer._media_verification = MediaVerificationState()
    snapshot = writer.catalog_snapshot_tolerant()
    for relative, receipt, digest in snapshot.receipts:
        if relative.startswith('author-zip/'):
            assert writer._receipt(relative, verify_pages=True) == (receipt, digest)
            writer._media_verification.mark('image', receipt['work_id'], VERIFIED, generation=(relative, digest))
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
    with ExitStack() as stack:
        writer = stack.enter_context(closing(open_writer(tmp_path)))
        writer.run(Job('124'), Context())
        archive = tmp_path / 'old(777).zip'
        with ZipFile(archive, 'w') as z:
            z.writestr('title(125).png', png())
        search, catalog = setup_search(stack, writer, tmp_path)
        with ZipFile(archive, 'a') as z:
            z.writestr('other(126).png', png())
        check_searches(search, catalog, {'125'})
        archive.unlink()
        result = search.search('124', 1, LibraryFilters())
        assert result['omitted_unverified'] == 1 and not result['results']
