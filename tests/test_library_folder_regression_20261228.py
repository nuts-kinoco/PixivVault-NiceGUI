"""Original-format author folders: synthetic, read-only discovery contract."""
from zipfile import ZipFile
from io import BytesIO
from dataclasses import replace
import os

import pytest
from PIL import Image
from pixivvault_nicegui.managed_download_catalog import build_managed_library
from pixivvault_nicegui.local_media_adapter import MediaUnavailable

from test_author_storage_20261219 import open_writer, png


def test_retained_folder_manga_is_verified_before_reuse(tmp_path):
    from pixivvault_nicegui.native_saved_artworks import NativeSavedArtworks
    from test_native_saved_artworks_rev18 import scope_for

    old, current = tmp_path / 'old', tmp_path / 'current'
    old.mkdir()
    current.mkdir()
    scope = scope_for(tmp_path / 'profile', old, current)
    folder = old / 'author(456)'
    folder.mkdir()
    for page in (1, 2):
        (folder / f'story(123)_{page}.png').write_bytes(png())
    open_writer(old).close()
    history = NativeSavedArtworks(current, (old,), profile_scope=scope)
    _, catalog, _ = history.build(None)
    try:
        assert history.reusable_artwork('123', '456', 2, 1)
        (folder / 'story(123)_2.png').write_bytes(b'changed')
        assert history.reusable_artwork('123', '456', 2, 1) is None
    finally:
        catalog.close()


def test_six_original_gifs_complete_an_author_without_listing_payload_reads(tmp_path, monkeypatch):
    out = BytesIO()
    Image.new('RGB', (3, 4), 'green').save(out, 'GIF')
    with ZipFile(tmp_path / 'author(456).zip', 'w') as archive:
        for offset in range(257):
            archive.writestr(f'title({1000 + offset}).png', png())
        for offset in range(6):
            archive.writestr(f'old({2000 + offset}).gif', out.getvalue())
    writer = open_writer(tmp_path)
    try:
        with monkeypatch.context() as guard:
            guard.setattr(ZipFile, 'open', lambda *a, **kw: pytest.fail('opened a member during listing'))
            snap, _, _ = writer.catalog_snapshot_priority()
            lib, catalog, _ = build_managed_library(writer, snapshot=snap)
        assert len(snap.receipts) == lib.authors[0].work_count == 263
        assert catalog.get('2005', 0, 'view').data == out.getvalue()
    finally:
        writer.close()


@pytest.mark.parametrize('animated', [False, True])
@pytest.mark.asyncio
async def test_original_gif_visible_and_playable(tmp_path, animated):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from pixivvault_nicegui.media_routes import register_media_routes
    from pixivvault_nicegui.services import ApplicationServices
    image = Image.new('RGB', (4, 3), 'red')
    out = BytesIO()
    image.save(out, 'GIF', save_all=animated,
               append_images=[Image.new('RGB', (4, 3), 'blue')] if animated else [],
               duration=100)
    with ZipFile(tmp_path / 'author(456).zip', 'w') as archive:
        archive.writestr('work(123).gif', out.getvalue())
    writer = open_writer(tmp_path)
    services = ApplicationServices(3)
    try:
        library, catalog, _ = build_managed_library(writer)
        assert [w.work_id for w in library.works] == ['123']
        assert catalog.get('123', 0, 'view').data == out.getvalue()
        assert catalog.get('123', 0, 'thumb').media_type == 'image/png'
        services.images.publish(catalog, None)
        app = FastAPI()
        register_media_routes(app, services.images)
        pin = services.acquire_library_images()
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url='http://testserver') as http:
                response = await http.get(pin.url('123', 0, 'view'))
                assert response.status_code == 200 and response.headers['content-type'] == 'image/gif'
                assert response.content == out.getvalue()
        finally:
            pin.close()
    finally:
        services.close()
        writer.close()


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


def test_external_folder_coexists_with_known_legacy_manga_type(tmp_path):
    from types import SimpleNamespace
    from pixivvault_nicegui.library_models import LibrarySnapshot
    from pixivvault_nicegui.services import ApplicationServices
    folder = tmp_path / 'artist(456)'
    folder.mkdir()
    (folder / 'story(123)_1.png').write_bytes(png())
    (folder / 'story(123)_2.png').write_bytes(png())
    writer = open_writer(tmp_path)
    try:
        lib, catalog, local = build_managed_library(writer)
        old = LibrarySnapshot((replace(lib.works[0], work_type='manga', work_type_known=True),))
        services = SimpleNamespace(legacy_quarantine=None, library_image_root=tmp_path)
        provider, combined = ApplicationServices._prepare_managed_library(
            services, lib, catalog, local, old, ())
        try:
            work, = combined.snapshot.works
            assert work.work_type == 'manga' and work.page_count == 2
            assert provider.get('123', 1, 'view').data == png()
        finally:
            provider.close()
    finally:
        writer.close()


def test_original_store_containers_and_nested_names(tmp_path):
    folder = tmp_path / 'Images' / 'collection(99)' / 'artist(456)'
    (folder / '2014').mkdir(parents=True)
    (folder / '2014' / 'first(123).png').write_bytes(png())
    with ZipFile(folder.with_suffix('.zip'), 'w') as archive:
        archive.writestr('2015/second(124).png', png())
        archive.writestr('../outside(125).png', png())
    writer = open_writer(tmp_path)
    try:
        library, catalog, _ = build_managed_library(writer)
        assert {(w.author_id, w.work_id) for w in library.works} == {('456', '123'), ('456', '124')}
        for wid in ('123', '124'):
            assert catalog.get(wid, 0, 'view').data == png()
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


def test_author_detail_uses_pages_across_stores_once(tmp_path):
    folder = tmp_path / 'author(456)'
    folder.mkdir()
    (folder / 'title(123)_1.png').write_bytes(png())
    (folder / 'title(123)_2.png').write_bytes(png())
    with ZipFile(tmp_path / 'author(456).zip', 'w') as archive:
        archive.writestr('title(123)_2.png', png())
        archive.writestr('title(123)_3.png', png())
    writer = open_writer(tmp_path)
    try:
        library, catalog, _ = build_managed_library(writer)
        work, = library.authors[0].works
        assert work.page_count == 3
        # The ZIP counts once, including the duplicate; the two folder files
        # count separately even though page 3 comes from the archive.
        expected = (tmp_path / 'author(456).zip').stat().st_size + 2 * len(png())
        assert library.author_capacities['456'] == expected
        assert catalog.get(work.work_id, 2, 'original').data == png()
        assert catalog.get(work.work_id, 1, 'thumb').media_type == 'image/png'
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


@pytest.mark.asyncio
async def test_library_search_and_author_cards_open_folder_pages(tmp_path):
    from nicegui import Client, ui
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ui.library_view import LibraryView

    folder = tmp_path / '☆ブックマーク(99)' / 'original(456)' / 'needle(123)'
    folder.mkdir(parents=True)
    for i in range(2):
        (folder / f'123_p{i}.png').write_bytes(png())
    writer = open_writer(tmp_path)
    services = ApplicationServices(12)
    client = Client(ui.page('/_folder_library_unit'))
    try:
        lib, catalog, local = build_managed_library(writer)
        services._publish_managed_library(lib, catalog, local, legacy_snapshot=None, legacy_local=(), records=())
        with client:
            view = LibraryView(services, navigation_view='downloaded')
            view.search('needle')
            assert list(view.author_cards) == ['456']
            assert view.author_cards['456']['work_count'] == 1
            view.open_author('456')
            assert set(view.page_cards) == {('123', 0), ('123', 1)}
            view.open_page('123', 1)
            assert view._viewer_state.selected_page == 1
            assert catalog.get('123', 1, 'view').data == png()
    finally:
        client.delete()
        services.close()
        writer.close()


def test_folder_only_opens_requested_page_and_rechecks_identity(tmp_path, monkeypatch):
    from pixivvault_nicegui import author_zip_catalog
    folder = tmp_path / 'old(456)'
    folder.mkdir()
    target = folder / 'test(123)_2.png'
    (folder / 'test(123)_1.png').write_bytes(png())
    target.write_bytes(png())
    writer = open_writer(tmp_path)
    opened = []
    original = author_zip_catalog._open_archive_bytes
    def traced(path):
        opened.append(path.name)
        return original(path)
    monkeypatch.setattr(author_zip_catalog, '_open_archive_bytes', traced)
    try:
        lib, catalog, _ = build_managed_library(writer)
        assert lib.works[0].page_count == 2
        assert not opened
        assert catalog.get('123', 1, 'view').data == png()
        assert opened == [target.name]
        os.link(target, tmp_path / 'other.png')
        with pytest.raises(MediaUnavailable):
            catalog.get_fresh('123', 1, 'view')
        with pytest.raises(MediaUnavailable):
            catalog.get('123', 1, 'view')
    finally:
        writer.close()


@pytest.mark.parametrize('mutate', ['replace_zip', 'invalid_image'])
def test_external_list_is_not_a_verified_receipt(tmp_path, mutate):
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState
    archive = tmp_path / 'author(456).zip'
    with ZipFile(archive, 'w') as source:
        source.writestr('title(123).png', png() if mutate == 'replace_zip' else b'not an image')
    writer = open_writer(tmp_path)
    writer._media_verification = MediaVerificationState()
    try:
        snap, _, _ = writer.catalog_snapshot_priority()
        relative, receipt, digest = snap.receipts[0]
        assert receipt['files'][0]['sha256'] is None
        assert not writer._media_verification.is_verified_generation('image', '123', (relative, digest))
        _, catalog, _ = build_managed_library(writer, snapshot=snap)
        if mutate == 'replace_zip':
            archive.rename(tmp_path / 'original.zip')
            with ZipFile(archive, 'w') as changed:
                changed.writestr('title(123).png', png())
        with pytest.raises(MediaUnavailable):
            catalog.get('123', 0, 'thumb')
        assert not writer._media_verification.is_verified_generation('image', '123', (relative, digest))
    finally:
        writer.close()
