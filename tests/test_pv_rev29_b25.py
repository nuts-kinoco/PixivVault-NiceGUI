from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from pixivvault_nicegui import viewer_exports
from pixivvault_nicegui.legacy_zip_export import LegacyZipExporter
from test_author_storage_20261219 import Context, Job, open_writer, png, record


@pytest.mark.parametrize('already_saved_flat', [False, True])
def test_b25_individual_one_page_uses_work_folder_after_toggle(tmp_path, already_saved_flat):
    settings = {'zip_all_after_download': '0', 'use_work_folder': '0'}
    writer = open_writer(tmp_path, settings=settings)
    one_page = replace(record(), page_count=1, author_name='tester')
    writer.resolve_record = lambda _wid: one_page
    writer.client.get_artwork_original_pages = lambda wid: [f'https://i.pximg.net/{wid}_p0.png']
    exp = LegacyZipExporter(tmp_path / 'exports', writer)
    exports = SimpleNamespace(root=exp.root, projection=exp,
                              s=SimpleNamespace(closing=False, managed_downloads=writer))
    author = tmp_path / 'tester(456)'
    flat = author / 'synthetic title(123).png'
    try:
        if already_saved_flat:
            writer.run(Job(), Context())
            assert flat.read_bytes() == png()
        settings['use_work_folder'] = '1'
        saved = writer.save_viewer_page('123', 0, 1, '456', lambda: one_page)
        manifest = viewer_exports.publish(exports, saved, use_work_folder=True,
                                          original_loader=lambda: '123_p0.png')
        folder = author / 'synthetic title(123)'
        assert (folder / '123_p0.png').read_bytes() == png()
        assert Path(viewer_exports.saved_folder(exports, manifest)) == folder
        if already_saved_flat:
            assert flat.read_bytes() == png()  # Do not move or overwrite an existing save.
    finally:
        exp.close()
        writer.close()
