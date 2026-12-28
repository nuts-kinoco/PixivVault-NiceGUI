"""Original-format author folders: synthetic, read-only discovery contract."""
from zipfile import ZipFile

from test_author_storage_20261219 import open_writer, png


def test_author_folder_is_listed_and_readable(tmp_path):
    folder = tmp_path / 'author(456)'
    folder.mkdir()
    original = png()
    (folder / 'work(123)_1.png').write_bytes(original)
    (folder / 'work(123)_2.png').write_bytes(original)
    writer = open_writer(tmp_path)
    try:
        rows = writer.author_storage.discover(())
        assert [row[1]['work_id'] for row in rows] == ['123']
        row = rows[0]
        assert row[1]['page_count'] == 2
        binding = writer.author_storage.binding('456', row[2])
        assert writer.author_storage.read(binding, 1, row[1]['files'][1]) == original
    finally:
        writer.close()


def test_broken_zip_does_not_hide_author_folder(tmp_path):
    folder = tmp_path / 'author(456)'
    folder.mkdir()
    (folder / 'work(123).png').write_bytes(png())
    (tmp_path / 'author(456).zip').write_bytes(b'not a zip')
    writer = open_writer(tmp_path)
    try:
        assert [row[1]['work_id'] for row in writer.author_storage.discover(())] == ['123']
    finally:
        writer.close()


def test_cold_zip_listing_does_not_open_every_image(tmp_path, monkeypatch):
    with ZipFile(tmp_path / 'author(456).zip', 'w') as archive:
        for number in range(50):
            archive.writestr(f'work({100 + number}).png', png())
    writer = open_writer(tmp_path)
    opened = []
    original_open = ZipFile.open

    def traced(archive, member, *args, **kwargs):
        opened.append(member)
        return original_open(archive, member, *args, **kwargs)

    monkeypatch.setattr(ZipFile, 'open', traced)
    try:
        assert len(writer.author_storage.discover(())) == 50
        assert len(opened) < 50
    finally:
        writer.close()
