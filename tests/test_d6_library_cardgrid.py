"""Library author grid payload, selection and stale event contracts."""
from nicegui import Client, ui

from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.library_view import LibraryView


async def test_library_author_grid_reuses_one_element_and_scopes_open_events():
    services = ApplicationServices(120)
    client = Client(ui.page('/_d6_library_cardgrid'))
    try:
        with client:
            view = LibraryView(services)
            assert not list(view.author_grid.descendants())
            first = 'demo-author-01'
            epoch = view.author_grid.render_epoch
            assert first in {item['work_id'] for item in view.author_grid.props['cards']}
            view.search('0003')
            await view._author_grid_event(dict(work_id=first, action='open', epoch=epoch))
            assert view.state.selected_author_id is None
            await view._author_grid_event(dict(
                work_id=first, action='open', epoch=view.author_grid.render_epoch))
            assert view.state.selected_author_id == first
            assert not list(view.page_grid.descendants())
            assert len(view.page_grid.props['cards']) == 50
    finally:
        client.delete()
        services.close()


def test_saved_thumbnail_uses_the_pinned_thumb_provider_only():
    from types import SimpleNamespace

    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry

    registry = LibraryImageRegistry(SimpleNamespace(close=lambda: None))
    local = SimpleNamespace(works={
        '1': SimpleNamespace(work_type='illust'), '2': SimpleNamespace(work_type='manga'),
        '3': SimpleNamespace(work_type='ugoira'), '4': SimpleNamespace(work_type='novel'),
    }, close=lambda: None)
    remote = SimpleNamespace(works={'3': object(), '4': object(), '5': object()}, close=lambda: None)
    registry.publish(local, remote)
    pin = registry.acquire()
    try:
        registry.publish(None, None)
        assert [pin.is_saved_still_thumbnail(str(i)) for i in range(1, 7)] == [
            True, True, False, False, False, False]
    finally:
        pin.close()
        registry.close()
    assert not pin.is_saved_still_thumbnail('1')


def test_saved_thumbnail_duplicate_read_and_purge_recheck(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from io import BytesIO
    from threading import Barrier
    from uuid import uuid4

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from PIL import Image
    from test_required_legacy_duplicates import select, setup

    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
    from pixivvault_nicegui.media import DemoImageCatalog
    from pixivvault_nicegui.media_routes import register_media_routes

    source, legacy, owner, snapshot, _, _ = setup(tmp_path)
    registry = LibraryImageRegistry(DemoImageCatalog(()))
    try:
        _, catalog = legacy.project(snapshot)
        registry.publish(catalog, None)
        app = FastAPI()
        register_media_routes(app, registry)
        sync = Barrier(2)
        pin = registry.acquire()
        try:
            assert pin.is_saved_still_thumbnail('2')
            url = pin.url('2', 0, 'thumb')

            def read():
                with TestClient(app) as client:
                    sync.wait(timeout=5)
                    response = client.get(url)
                    assert response.status_code == 200
                    with Image.open(BytesIO(response.content)) as image:
                        image.load()
                        assert image.format == 'PNG' and min(image.size) > 0
                    return response.content

            with ThreadPoolExecutor(2) as pool:
                a, b = pool.submit(read), pool.submit(read)
                assert a.result() == b.result()
            # The admission hint must never replace serving-time checks, even
            # if the same pinned source URL is still waiting on the client.
            with TestClient(app) as client:
                assert source.execute(select(source, {'2'}), operation_id=uuid4().hex).committed
                assert client.get(url).status_code == 404
                assert legacy.purge(expected_count=1, confirmed=True).removed == 1
                assert client.get(url).status_code == 404
        finally:
            pin.close()
    finally:
        registry.close()
        source.close()
        owner.close()


def test_still_view_is_not_queued_behind_thumbnail_but_writers_are(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from test_required_legacy_duplicates import setup, png

    from pixivvault_nicegui.managed_downloads import ManagedDownloadError
    from pixivvault_nicegui.managed_root_writer import writer_fence

    source, store, owner, snapshot, _, _ = setup(tmp_path)
    _, catalog = store.project(snapshot)
    thumbnail_started, release = Event(), Event()
    old_read = catalog.leaf._read_thumbnail_source

    def hold(*args, **kwargs):
        thumbnail_started.set()
        assert release.wait(6)
        return old_read(*args, **kwargs)

    def view():
        assert catalog.url('2',0,'view').endswith('/view.png')
        return catalog.get('2',0,'view').data

    def try_write(root):
        try:
            with writer_fence(root,blocking=False):
                return True
        except ManagedDownloadError:
            return False

    try:
        monkeypatch.setattr(catalog.leaf,'_read_thumbnail_source',hold)
        with ThreadPoolExecutor(2) as pool:
            thumb = pool.submit(catalog.get,'2',0,'thumb')
            try:
                assert thumbnail_started.wait(3)
                for root in (store.catalog.root, owner.root):
                    assert not try_write(root)
                assert pool.submit(view).result(timeout=2) == png()
                assert not thumb.done()
            finally:
                release.set()
            assert thumb.result(timeout=2).data.startswith(b'\x89PNG')
            assert all(try_write(root) for root in (store.catalog.root, owner.root))
    finally:
        release.set()
        catalog.close()
        source.close()
        owner.close()


def test_thumbnail_failure_keeps_writers_out_until_other_readers_return(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from test_required_legacy_duplicates import setup, png
    import pytest
    from pixivvault_nicegui.local_media_adapter import MediaUnavailable
    from pixivvault_nicegui.managed_downloads import ManagedDownloadError
    from pixivvault_nicegui.managed_root_writer import writer_fence

    source, store, owner, snapshot, _, _ = setup(tmp_path)
    _, catalog = store.project(snapshot)
    started, other_started, fail, failed, release = (Event() for _ in range(5))
    old_read = catalog.leaf._read_source_bytes

    def coordinate(*args, **kwargs):
        other_started.set()
        assert release.wait(6)
        return old_read(*args, **kwargs)

    def fail_thumbnail(*args, **kwargs):
        started.set()
        assert fail.wait(6)
        failed.set()
        raise MediaUnavailable('generated thumbnail failure')

    try:
        monkeypatch.setattr(catalog.leaf,'_read_source_bytes',coordinate)
        monkeypatch.setattr(catalog.leaf,'_read_thumbnail_source',fail_thumbnail)
        with ThreadPoolExecutor(2) as pool:
            thumb = pool.submit(catalog.get,'1',0,'thumb')
            try:
                assert started.wait(3)
                view = pool.submit(catalog.get,'4',0,'view')
                assert other_started.wait(2)
                fail.set()
                assert failed.wait(2)
                for root in (owner.root,store.catalog.root):
                    with pytest.raises(ManagedDownloadError):
                        with writer_fence(root,blocking=False):
                            pytest.fail('writer overlapped a live image read')
            finally:
                fail.set()
                release.set()
            with pytest.raises(MediaUnavailable):
                thumb.result(timeout=2)
            assert view.result(timeout=2).data == png()
            with writer_fence(owner.root,blocking=False),writer_fence(store.catalog.root,blocking=False):
                assert catalog.url('4',0,'view')
    finally:
        fail.set()
        release.set()
        catalog.close()
        source.close()
        owner.close()


def test_nested_thumbnail_never_admits_outsiders_through_writer(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from test_required_legacy_duplicates import setup, png
    from pixivvault_nicegui.managed_root_writer import writer_fence

    source, store, owner, snapshot, _, _ = setup(tmp_path)
    _, catalog = store.project(snapshot)
    entered, reading = Event(), Event()
    original = catalog.leaf._read_source_bytes
    original_thumb = catalog.leaf._read_thumbnail_source

    def read(*args, **kwargs):
        reading.set()
        return original(*args, **kwargs)

    def read_thumb(*args, **kwargs):
        entered.set()
        assert not reading.wait(.2)
        return original_thumb(*args, **kwargs)

    def outside():
        assert entered.wait(3)
        return catalog.get('4',0,'view').data

    try:
        monkeypatch.setattr(catalog.leaf, '_read_source_bytes', read)
        monkeypatch.setattr(catalog.leaf, '_read_thumbnail_source', read_thumb)
        with ThreadPoolExecutor(1) as pool:
            with writer_fence(owner.root),writer_fence(store.catalog.root):
                view = pool.submit(outside)
                assert catalog.get('1',0,'thumb').data
                assert not view.done()
            assert view.result(timeout=3) == png()
    finally:
        catalog.close()
        source.close()
        owner.close()


def test_guest_rechecks_exclusion_and_fails_closed_on_source_errors(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from uuid import uuid4
    import pytest
    from test_required_legacy_duplicates import setup, select
    from pixivvault_nicegui.local_media_adapter import MediaMissing, MediaUnavailable
    from pixivvault_nicegui.managed_downloads import ManagedDownloadError

    source, store, owner, snapshot, _, _ = setup(tmp_path)
    _, catalog = store.project(snapshot)
    started, release = Event(), Event()
    original = catalog.leaf._read_thumbnail_source

    def hold(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    def rejected():
        raise ManagedDownloadError('generated rejection')

    try:
        assert source.execute(select(source, {'2'}), operation_id=uuid4().hex).committed
        assert store.purge(expected_count=1, confirmed=True).removed == 1
        with ThreadPoolExecutor(1) as pool:
            monkeypatch.setattr(catalog.leaf, '_read_thumbnail_source', hold)
            other = pool.submit(catalog.get, '1', 0, 'thumb')
            try:
                assert started.wait(3)
                with pytest.raises(MediaMissing):
                    catalog.url('2', 0, 'view')
                with pytest.raises(MediaMissing):
                    catalog.get('2', 0, 'thumb')
                with monkeypatch.context() as mp:
                    mp.setattr(store, 'source_guard', rejected)
                    with pytest.raises(MediaUnavailable):
                        catalog.get('4', 0, 'view')
                assert not other.done()
            finally:
                release.set()
            assert other.result(timeout=3).data
    finally:
        release.set()
        catalog.close()
        source.close()
        owner.close()
