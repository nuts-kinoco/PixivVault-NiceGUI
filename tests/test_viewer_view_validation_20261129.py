from io import BytesIO
from zipfile import ZipFile

import pytest
from PIL import Image
from PIL.JpegImagePlugin import JpegImageFile

from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui.image_original import verified_view_blob
from pixivvault_nicegui.legacy_quarantine import LegacyQuarantineCatalog
from pixivvault_nicegui.library_models import LibrarySnapshot, LibraryWork
from pixivvault_nicegui.local_media_adapter import MediaUnavailable, ReadonlyLocalMediaCatalog
from pixivvault_nicegui.models import Artwork
from pixivvault_nicegui.remote_media import RemoteBookmarkImages

from test_viewer_speed_media_20261128 import _make_jpeg, _managed_catalog


@pytest.mark.parametrize('progressive', [False, True])
def test_view_checks_jpeg_at_reduced_resolution_without_changing_served_bytes(monkeypatch, progressive):
    size = (1201, 903)
    source = BytesIO()
    Image.effect_noise(size, 60).save(source, format='JPEG', progressive=progressive)
    raw = source.getvalue()
    original_load = JpegImageFile.load
    decoded = []

    def count_load(image):
        decoded.append(image.size)
        return original_load(image)

    monkeypatch.setattr(JpegImageFile, 'load', count_load)
    assert verified_view_blob(raw, expected_size=size).data == raw
    assert decoded == [(151, 113)]
    for end in (len(raw) // 2, len(raw) - 2):
        with pytest.raises(ValueError, match='could not be verified'):
            verified_view_blob(raw[:end], expected_size=size)


@pytest.mark.parametrize('entry', ['local', 'remote', 'zip', 'managed'])
def test_view_rejects_jpeg_with_valid_header_but_missing_pixels(tmp_path, entry):
    raw = _make_jpeg()
    truncated = raw[:len(raw) // 2]
    with Image.open(BytesIO(truncated)) as image:
        image.verify()
    with Image.open(BytesIO(truncated)) as image, pytest.raises(OSError, match='truncated'):
        image.load()

    if entry in ('local', 'zip'):
        if entry == 'local':
            folder = tmp_path / 'Author(12)'
            folder.mkdir()
            (folder / 'Art(101)_1.jpg').write_bytes(truncated)
        else:
            with ZipFile(tmp_path / 'Author(12).zip', 'w') as archive:
                archive.writestr('Art(101)_1.jpg', truncated)
        snap = LibrarySnapshot((
            LibraryWork(Artwork('101', 'Art', 'Author', page_count=1, author_id='12'), '12'),
        ))
        catalog = ReadonlyLocalMediaCatalog(tmp_path, snap)
        work_id = '101'
    elif entry == 'managed':
        catalog = _managed_catalog(truncated, 1200, 900)
        work_id = '1'
    else:
        class Reader:
            def get_artwork_pages(self, wid):
                return [f'https://i.pximg.net/img-master/img/{wid}_p0_master1200.jpg']

            def get_image_bytes(self, url):
                return truncated

        work_id = '101'
        record = RemoteBookmark(work_id, 'illustration', 'show', 'Art', '12', 'Author', (),
                                'https://i.pximg.net/thumb.jpg', '2026-11-01', 1, 0, 0,
                                page_count_known=True)
        catalog = RemoteBookmarkImages(Reader(), (record,))
    try:
        problem = RuntimeError if entry == 'remote' else MediaUnavailable
        with pytest.raises(problem):
            catalog.get(work_id, 0, 'view')
    finally:
        catalog.close()


@pytest.mark.parametrize('corrupt', [False, True], ids=['source-bytes', 'truncated'])
def test_rebuilt_legacy_zip_uses_common_view_validation(tmp_path, corrupt):
    root = tmp_path / 'legacy'
    root.mkdir()
    original = root / 'Author(12).zip'
    active = tmp_path / 'rebuilt.zip'
    member = 'Art(101)_1.jpg'
    raw = _make_jpeg()
    with ZipFile(original, 'w') as archive:
        archive.writestr(member, raw)
    with ZipFile(active, 'w') as archive:
        archive.writestr(member, raw[:len(raw) // 2] if corrupt else raw)
    snap = LibrarySnapshot((
        LibraryWork(Artwork('101', 'Art', 'Author', page_count=1, author_id='12'), '12'),
    ))
    state = {'exclusions': {}}
    def active_archive(source, _state):
        assert source == original
        return active
    from pixivvault_nicegui.legacy_quarantine import LegacyQuarantine
    store = LegacyQuarantine(root, snap)
    store.state = lambda **_: state
    store.active_archive = active_archive
    catalog = LegacyQuarantineCatalog(store, snap, snap, {'101': (0,)}, state)
    try:
        if corrupt:
            with pytest.raises(MediaUnavailable):
                catalog.get('101', 0, 'view')
        else:
            blob = catalog.get('101', 0, 'view')
            assert blob.data == raw
            assert blob.media_type == 'image/jpeg'
    finally:
        catalog.close()
