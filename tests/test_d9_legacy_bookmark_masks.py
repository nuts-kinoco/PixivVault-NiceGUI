import sqlite3

import pytest

from pixivvault_nicegui.library_repository import ReadonlyLibraryRepository


def test_legacy_bookmark_cache_static_masks_are_retained_without_remote_image(tmp_path):
    path = tmp_path / 'legacy.sqlite'
    with sqlite3.connect(path) as db:
        db.executescript('CREATE TABLE works(work_id TEXT,title TEXT,page_count INTEGER,user_id TEXT,tags TEXT,is_deleted INTEGER);'
                         'CREATE TABLE following_users(user_id TEXT,name TEXT);'
                         'CREATE TABLE bookmark_remote_cache(work_id TEXT,is_novel INTEGER,title TEXT,user_id TEXT,user_name TEXT,tags TEXT,create_date TEXT,thumb_url TEXT,rest_type TEXT,x_restrict INTEGER);')
        for index, suffix in enumerate(('360', 's'), 1):
            db.execute('INSERT INTO bookmark_remote_cache VALUES (?,?,?,?,?,?,?,?,?,?)',
                       (str(index), 0, 'fixture', '10', 'author', '[]', '',
                        f'https://s.pximg.net/common/images/limit_unknown_{suffix}.png' + ('?v=1' if suffix == 's' else ''), 'show', None))
    before = path.read_bytes()
    with ReadonlyLibraryRepository(path, immutable=True) as repo:
        records, local = repo.bookmark_bundle()
        assert len(records) == 2 and not local
        assert all(record.thumbnail == '' and record.as_artwork().thumbnail_url is None for record in records)
    assert path.read_bytes() == before


def test_legacy_bookmark_cache_does_not_allow_other_static_urls(tmp_path):
    from pixivvault_nicegui.bookmark_remote_adapter import parse_bookmark
    with pytest.raises(ValueError):
        parse_bookmark({'thumb_url': 'https://s.pximg.net/common/images/other.png'},
                       kind='illustration', visibility='show', legacy_mask=True)
