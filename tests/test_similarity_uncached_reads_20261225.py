"""Uncacheable works (hard-linked pages) must not be fully re-read on every search."""
from contextlib import closing
from dataclasses import replace
import os
import sqlite3
import struct
from types import SimpleNamespace

from pixivvault_nicegui import managed_downloads as md

from test_author_storage_20261219 import Job, open_writer
from test_managed_downloads import Context, record


def _setup(tmp_path):
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState
    from pixivvault_nicegui.similar_saved import MODEL
    writer = open_writer(tmp_path, native=False)
    writer.resolve_record = lambda wid: replace(record(), remote_id=wid, author_id=wid)
    writer._media_verification = MediaVerificationState()
    ids = ('123', '124', '125')
    paths = {wid: writer.root / writer.run(Job(wid), Context()) for wid in ids}
    assert len(writer.catalog_snapshot_tolerant().receipts) == 3
    db = tmp_path / 'frozen.sqlite'
    with closing(sqlite3.connect(db)) as con:
        con.execute('CREATE TABLE work_embeddings(work_id TEXT,page INTEGER,kind TEXT,'
                    'model TEXT,dim INTEGER,vec BLOB)')
        con.executemany('INSERT INTO work_embeddings VALUES(?,1,?,?,2,?)',
                        [(wid, kind, MODEL, struct.pack('<2f', 1., 0.))
                         for wid in ids for kind in ('composition', 'style')])
        con.commit()
    library = SimpleNamespace(works=[SimpleNamespace(artwork=SimpleNamespace(
        work_id=wid, tags=('keep',), viewed=False)) for wid in ids])
    return writer, paths, db, library


def test_uncacheable_work_pages_are_read_once_across_searches(tmp_path, monkeypatch):
    from pixivvault_nicegui.discovery_similarity import VerifiedSimilaritySearch
    from pixivvault_nicegui.library_filters import LibraryFilters
    from pixivvault_nicegui.similar_saved import SavedSimilaritySource

    writer, paths, db, library = _setup(tmp_path)
    with closing(writer):
        page = next(paths['125'].parent.glob('*.png'))
        # A linked bookmark pair (st_nlink == 2) or a relocated page leaves
        # the bound signature unavailable, so _receipt_cache never holds it.
        real_bound = writer._bound_signature
        monkeypatch.setattr(writer, '_bound_signature', lambda receipt, digest: (
            None if receipt.get('work_id') == '125' else real_bound(receipt, digest)))
        writer.__dict__.get('_receipt_cache', {}).clear()
        decoded = []
        real_image = md._image
        monkeypatch.setattr(md, '_image', lambda data: decoded.append(1) or real_image(data))
        with closing(SavedSimilaritySource(db)) as source:
            search = VerifiedSimilaritySearch(source, writer, lambda: library)
            first = search.search('123', 1, LibraryFilters(), with_tags=True)
            assert first['status'] == 'ok' and first['omitted_unverified'] == 0
            after_first = len(decoded)
            for _ in range(3):
                result = search.search('123', 1, LibraryFilters(include=('keep',)), with_tags=True)
                assert result['omitted_unverified'] == 0
                assert search.page_available('125', 1)
            assert len(decoded) == after_first

            # Damage is still detected: corrupt the hard-linked page.
            page.write_bytes(b'broken')
            damaged = search.search('123', 1, LibraryFilters(), with_tags=True)
            assert damaged['omitted_unverified'] == 1
            assert not search.page_available('125', 1)
