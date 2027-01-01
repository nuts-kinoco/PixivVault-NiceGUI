"""PV prepass rev3: storage ownership, isolated viewer save, and replacement parity."""
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

from PIL import Image
import pytest

from pixivvault_nicegui import author_storage, viewer_exports
from pixivvault_nicegui.legacy_zip_export import LegacyZipExporter
from pixivvault_nicegui.managed_download_requests import ManagedAuthorIntent
from pixivvault_nicegui.managed_downloads import ManagedDownloadError
from test_author_storage_20261219 import Job, open_writer
from test_managed_downloads import Context, png, record


@pytest.mark.parametrize('same_name', [False, True])
def test_unledgered_archive_is_never_adopted(tmp_path, same_name):
    # Historical case ID is fixed. Rev5 adopts a readable same-author legacy
    # ZIP in the selected save root without altering any of its old members.
    foreign = tmp_path / ('tester(456).zip' if same_name else 'another(456).zip')
    with ZipFile(foreign, 'w') as archive:
        archive.writestr('unrelated.bin', b'user-owned')
    target = tmp_path / ('tester(456).zip' if same_name else 'tester(another)(456).zip')
    writer = open_writer(tmp_path)
    try:
        writer.run(Job(), Context())
        assert list(tmp_path.glob('*.zip')) == [target]
        with ZipFile(target) as archive:
            assert archive.namelist() == [
                'unrelated.bin', 'synthetic title(123)_1.png', 'synthetic title(123)_2.png',
            ]
            assert archive.read('unrelated.bin') == b'user-owned'
            assert archive.read('synthetic title(123)_1.png') == png()
            assert archive.read('synthetic title(123)_2.png') == png()
        receipt = writer.verified_saved_receipt('123')
        assert writer.author_storage.binding('456', receipt[2])[0] == target.name
        assert not tuple(writer.author_storage.ledger.glob('*.pending'))
    finally:
        writer.close()


def test_unledgered_archive_with_matching_payload_cannot_be_adopted(tmp_path):
    # Historical case ID is fixed. Rev5 must reuse verified existing pages
    # without rewriting the ZIP or adding a second copy.
    foreign = tmp_path / 'tester(456).zip'
    with ZipFile(foreign, 'w') as archive:
        archive.writestr('synthetic title(123)_1.png', png())
        archive.writestr('synthetic title(123)_2.png', png())
    before = foreign.read_bytes()
    writer = open_writer(tmp_path)
    try:
        writer.run(Job(), Context())
        assert foreign.read_bytes() == before
        receipt = writer.verified_saved_receipt('123')
        assert writer.author_storage.binding('456', receipt[2]) == [
            foreign.name, ['synthetic title(123)_1.png', 'synthetic title(123)_2.png'],
        ]
        assert not tuple(writer.author_storage.ledger.glob('*.pending'))
    finally:
        writer.close()


@pytest.mark.parametrize('zip_on', [False, True])
@pytest.mark.parametrize('complete', [False, True])
def test_viewer_exports_only_selected_legacy_page(tmp_path, zip_on, complete):
    old = open_writer(tmp_path, native=False)
    old.client.get_artwork_original_pages = lambda wid: [
        'https://i.pximg.net/123_p0.png', 'https://i.pximg.net/123_p1.png']
    if complete:
        old.run(Job(), Context())
    saved = old.save_viewer_page('123', 1, 2, '456', record)
    old.run(Job('124'), Context())
    old.close()

    writer = open_writer(tmp_path, settings={'zip_all_after_download': str(int(zip_on)), '456': False})
    legacy = LegacyZipExporter(tmp_path / 'exports', writer)
    exp = SimpleNamespace(root=legacy.root, projection=legacy,
                          s=SimpleNamespace(closing=False, managed_downloads=writer))
    try:
        manifest = viewer_exports.publish(exp, saved, use_work_folder=False)
        assert viewer_exports.publish(exp, saved, use_work_folder=False) == manifest
        assert manifest.endswith('.viewer-export.json')
        proof_key = getattr(author_storage, '_ARCHIVE_WITNESS', None)
        tracked = [names for key, (_, names) in writer.author_storage._index('456').items() if key != proof_key]
        assert tracked == [['synthetic title(123)_2.png']]
        if zip_on:
            with ZipFile(tmp_path / 'tester(456).zip') as archive:
                assert archive.namelist() == ['synthetic title(123)_2.png']
                assert archive.read(archive.namelist()[0]) == png()
        else:
            assert not tuple(tmp_path.glob('*.zip'))
            folder = tmp_path / 'tester(456)'
            assert list(folder.iterdir()) == [folder / 'synthetic title(123)_2.png']
            assert (folder / 'synthetic title(123)_2.png').read_bytes() == png()
            assert Path(viewer_exports.saved_folder(exp, manifest)) == folder
        assert writer.verified_saved_receipt('124') is not None
        if complete:
            checked = writer.verified_saved_receipt('123')
            assert checked is not None and checked[1]['page_count'] == 2
    finally:
        legacy.close()
        writer.close()


@pytest.mark.parametrize('zip_on', [False, True])
def test_updated_work_retains_proven_existing_member_and_metadata_advances(tmp_path, zip_on):
    writer = open_writer(tmp_path, settings={'zip_all_after_download': str(int(zip_on)), '456': False})
    first = writer.run(Job(), Context())
    before = (tmp_path / 'tester(456).zip').read_bytes() if zip_on else None
    previous = writer.verified_saved_receipt('123')
    new_date = '2026-12-19T00:00:00+09:00'
    updated = replace(record(), tags=('after',))
    writer.resolve_record = lambda wid: updated
    writer.client.get_artwork_update_revision = lambda wid, aid: {
        'author_id': aid, 'page_count': 2, 'illustration_type': 0, 'update_date': new_date}
    writer.client.get_artwork_original_pages = lambda wid: [
        'https://i.pximg.net/123_p0.png', 'https://i.pximg.net/123_p1.png']
    alternative = BytesIO()
    Image.new('RGB', (9, 7), color='red').save(alternative, format='PNG')
    writer.client.payload = alternative.getvalue()
    writer.client.count = 0
    accepted_job = Job()
    accepted_job.job_id = 'f' * 32
    intent = ManagedAuthorIntent(updated, 'id', new_date, previous[2], 'updated', first)
    try:
        result = writer.run(accepted_job, Context(), intent=intent)
        verified = writer.verified_saved_receipt('123')
        assert result != first and verified[0] == result and verified[1]['tags'] == ['after']
        assert writer.client.count == 0
        assert writer.read_saved_page(result, 1, verified[2]) == png()
        assert writer._generations.current('123')['update_date'] == new_date
        if zip_on:
            assert (tmp_path / 'tester(456).zip').read_bytes() == before
        assert writer.run(accepted_job, Context(), intent=intent) == result
        assert writer.client.count == 0
    finally:
        writer.close()


@pytest.mark.parametrize('pre_witness', [False, True])
def test_swapped_zip_is_not_owned_even_with_matching_member_names(tmp_path, pre_witness):
    writer = open_writer(tmp_path)
    writer.run(Job('124'), Context())
    owned = tmp_path / 'tester(456).zip'
    if pre_witness:
        index = dict(writer.author_storage._index('456'))
        index.pop(getattr(author_storage, '_ARCHIVE_WITNESS', None), None)
        author_storage._json(writer.author_storage.ledger / '456.json', index)
    writer.close()
    with ZipFile(owned, 'w') as replacement:
        replacement.writestr('synthetic title(124)_1.png', b'X' * len(png()))
        replacement.writestr('synthetic title(124)_2.png', b'Y' * len(png()))
    before = owned.read_bytes()
    reopened = open_writer(tmp_path, author='renamed')
    try:
        with pytest.raises(ManagedDownloadError) as exc:
            reopened.run(Job(), Context())
        assert exc.value.reason_code == 'target_exists_conflict'
        assert owned.read_bytes() == before
        assert list(tmp_path.glob('*.zip')) == [owned]
        assert not tuple(reopened.author_storage.ledger.glob('*.pending'))
    finally:
        reopened.close()


def test_pre_witness_archive_is_recognized_by_old_receipt(tmp_path):
    writer = open_writer(tmp_path)
    writer.run(Job('124'), Context())
    index = dict(writer.author_storage._index('456'))
    index.pop(getattr(author_storage, '_ARCHIVE_WITNESS', None), None)
    author_storage._json(writer.author_storage.ledger / '456.json', index)
    original = tmp_path / 'tester(456).zip'
    with ZipFile(original, 'a') as archive:
        archive.writestr('additional.bin', b'user-owned')
    try:
        writer.run(Job(), Context())
        with ZipFile(original) as archive:
            assert archive.read('additional.bin') == b'user-owned'
            assert archive.read('synthetic title(124)_1.png') == png()
            assert archive.read('synthetic title(123)_2.png') == png()
    finally:
        writer.close()
