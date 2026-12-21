"""Display thumbnail shortcuts must not replace full-size source reads."""
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from pixivvault_nicegui.local_media_adapter import ReadonlyLocalMediaCatalog
from pixivvault_nicegui.shared_image_cache import DiskThumbnailCache, SharedImageCache
from test_local_thumb_cache_opt2 import _jpeg_bytes, _snapshot


@pytest.mark.parametrize('source_kind', ['file', 'zip'])
def test_view_original_and_fresh_reads_do_not_use_thumbnail_disk_shortcut(tmp_path, monkeypatch, source_kind):
    root = tmp_path / 'media'
    root.mkdir()
    original = _jpeg_bytes((40, 80, 120), pad_comment=256 * 1024)
    if source_kind == 'file':
        folder = root / 'Author(12)'
        folder.mkdir()
        (folder / 'Art(101)_1.jpg').write_bytes(original)
    else:
        with ZipFile(root / 'Author(12).zip', 'w', compression=ZIP_DEFLATED) as archive:
            archive.writestr('Art(101)_1.jpg', original)
    disk = DiskThumbnailCache(tmp_path / 'cache', max_bytes=16 * 1024 * 1024)
    shared = SharedImageCache(max_bytes=16 * 1024 * 1024, disk=disk)
    catalog = ReadonlyLocalMediaCatalog(root, _snapshot(['101']))
    catalog.configure_cache(shared)
    try:
        thumb = catalog.get('101', 0, 'thumb')
        def forbidden(*_args, **_kwargs):
            pytest.fail('non-thumbnail or fresh read used thumbnail disk identity')
        monkeypatch.setattr(catalog, '_regular_thumb_disk_key', forbidden)
        monkeypatch.setattr(catalog, '_zip_thumb_disk_key', forbidden)
        assert catalog.get('101', 0, 'view').data == original
        assert catalog.get('101', 0, 'original').data == original
        assert catalog.get_fresh('101', 0, 'thumb').data == thumb.data
        assert catalog.get_fresh('101', 0, 'view').data == original
    finally:
        catalog.close()
        shared.close()
