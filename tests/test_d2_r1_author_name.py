"""R1: the library card and selected work keep a real legacy author name."""
import sqlite3

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.composite_library import compose_library
from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
from pixivvault_nicegui.library_models import LibrarySnapshot, LibraryWork
from pixivvault_nicegui.library_repository import ReadonlyLibraryRepository
from pixivvault_nicegui.media import DemoImageCatalog
from pixivvault_nicegui.models import Artwork
from pixivvault_nicegui.ui.library_view import LibraryView
from test_neon_k_locks_and_author_card import _make_library_services


@pytest.mark.parametrize('managed_name, expected', [('', 'P5合成データ'),
                                                      ('2001', 'P5合成データ'),
                                                      ('新しい作者名', '新しい作者名')])
@pytest.mark.parametrize('same_work', [True, False])
def test_legacy_name_reaches_library_card_and_work(tmp_path, managed_name, expected, same_work):
    db = tmp_path / 'legacy.db'
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE works (work_id TEXT, title TEXT, page_count INTEGER, tags TEXT, user_id TEXT, is_deleted INTEGER, content_type TEXT)')
        conn.execute('CREATE TABLE following_users (user_id TEXT, name TEXT)')
        conn.execute('INSERT INTO following_users VALUES (?, ?)', ('2001', 'P5合成データ'))
        conn.execute('INSERT INTO works VALUES (?, ?, 1, ?, ?, 0, ?)', ('101', '旧作品', '[]', '2001', 'illust'))
    repo = ReadonlyLibraryRepository(db)
    try:
        old = repo.library_snapshot()
    finally:
        repo.close()
    wid = '101' if same_work else '102'
    managed = LibraryWork(Artwork(wid, '管理作品', managed_name, author_id='2001'), '2001')
    new = LibrarySnapshot((managed,), author_names={'2001': managed_name})
    composition = compose_library(old, new, managed_source_pages={wid: (0,)},
                                  managed_original_page_counts={wid: 1})
    assert composition.snapshot.author_names['2001'] == expected
    assert composition.snapshot.work_for_id(wid).display_author_name == expected
    assert composition.snapshot.work_for_id(wid).artwork.author == expected
    registry = LibraryImageRegistry(DemoImageCatalog(()))
    client = Client(ui.page('/_test_d2_r1'))
    try:
        services = _make_library_services(composition.snapshot, registry, None, None, tmp_path, [], [])
        with client:
            view = LibraryView(services, navigation_view='downloaded')
            try:
                card_name = expected if same_work or not managed_name or managed_name == '2001' else 'P5合成データ'
                assert view.author_cards['2001']['title'] == card_name
            finally:
                view.close()
    finally:
        client.delete()
        registry.close()


def test_missing_legacy_name_keeps_managed_id_fallback():
    managed = LibraryWork(Artwork('102', 'Work', '', author_id='2001'), '2001')
    composition = compose_library(LibrarySnapshot(()), LibrarySnapshot((managed,)),
                                  managed_source_pages={'102': (0,)},
                                  managed_original_page_counts={'102': 1})
    assert composition.snapshot.authors[0].name == '2001'
    assert composition.snapshot.author_names['2001'] == '2001'
