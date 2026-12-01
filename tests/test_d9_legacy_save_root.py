from contextlib import closing
from io import BytesIO
from zipfile import ZipFile

import pytest
from PIL import Image

from pixivvault_nicegui.bootstrap import parse_args
from pixivvault_nicegui.legacy.database import Database
from pixivvault_nicegui.native_profile import NativeProfileError, NativeProfileStore
from pixivvault_nicegui.services import ApplicationServices
from test_local_media_adapter import png


@pytest.mark.parametrize('setting', ['absolute', 'relative', 'default'])
def test_db_only_selection_reopens_legacy_folders_and_zip(tmp_path, setting):
    source = tmp_path / 'source'
    images = source / ('Images' if setting == 'default' else 'Selected Images')
    author = images / 'Author(12)' / 'First(101)'
    author.mkdir(parents=True)
    red, blue = png('red'), png('blue')
    (author / '101_p0.png').write_bytes(red)
    archive = images / 'Other(13).zip'
    with ZipFile(archive, 'w') as zipped:
        zipped.writestr('Second(102)_1.png', blue)
    path = source / 'pixiv_vault.db'
    with closing(Database(path, sandbox_root=source)) as db:
        if setting != 'default':
            db.set_setting('save_path', str(images) if setting == 'absolute' else images.name)
        db.conn.executemany(
            "INSERT INTO works(work_id,title,page_count,user_id) VALUES (?,?,?,?)",
            [('101', 'First', 1, '12'), ('102', 'Second_1', 1, '13')])
        db.conn.commit()
        db.conn.execute('PRAGMA journal_mode=DELETE')
    old_bytes = {file: file.read_bytes() for file in source.rglob('*') if file.is_file()}
    copies = tmp_path / 'copies'
    copies.mkdir()
    config = parse_args(['--library-readonly-db', str(path), '--legacy-copy-root', str(copies)])
    assert config.library_image_root == images
    profile = tmp_path / 'profile'
    with closing(NativeProfileStore(profile)) as store:
        selected = store.update(library_readonly_db=path, expected_revision=store.snapshot().revision)
        assert selected.library_image_root == images
    for _ in range(2):
        current = parse_args(['--native', '--profile-root', str(profile)])
        with closing(ApplicationServices(
            0, library_readonly_db=current.library_readonly_db,
            library_image_root=current.library_image_root, legacy_copy_root=copies,
        )) as services:
            with Image.open(BytesIO(services.images.local_bytes('101'))) as image:
                assert image.getpixel((0, 0)) == (255, 0, 0)
            with Image.open(BytesIO(services.images.local_bytes('102'))) as image:
                assert image.getpixel((0, 0)) == (0, 0, 255)
    assert {file: file.read_bytes() for file in source.rglob('*') if file.is_file()} == old_bytes


def test_unsafe_legacy_path_needs_an_explicit_choice_and_never_mutates_profile(tmp_path):
    source = tmp_path / 'source'
    source.mkdir()
    path = source / 'pixiv_vault.db'
    with closing(Database(path, sandbox_root=source)) as db:
        db.set_setting('save_path', r'..\outside')
        db.conn.execute('PRAGMA journal_mode=DELETE')
    explicit = tmp_path / 'alternate'
    explicit.mkdir()
    with closing(NativeProfileStore(tmp_path / 'profile')) as store:
        before = store.snapshot()
        with pytest.raises(NativeProfileError):
            store.update(library_readonly_db=path, expected_revision=before.revision)
        assert store.snapshot() == before
        after = store.update(library_readonly_db=path, library_image_root=explicit,
                             expected_revision=before.revision)
        assert after.library_image_root == explicit
    assert parse_args(['--library-readonly-db', str(path), '--library-image-root',
                       str(explicit)]).library_image_root == explicit
