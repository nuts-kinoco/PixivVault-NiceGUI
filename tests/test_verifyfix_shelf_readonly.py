from uuid import uuid4

import pytest


def _interrupt_move(source, legacy, archive, monkeypatch):
    original = archive.read_bytes()
    from test_required_legacy_duplicates import select
    plan = select(source, {'2'})

    def interrupt(step):
        if step == 'physical-installed:2:1':
            raise OSError('synthetic interruption')

    def block_rollback(_):
        raise PermissionError('synthetic rollback denial')

    with monkeypatch.context() as patch:
        patch.setattr(legacy, '_checkpoint', interrupt)
        patch.setattr(legacy._physical, '_rollback', block_rollback)
        result = source.execute(plan, operation_id=uuid4().hex, mode='move', confirmed_move=True)
        assert result.recovery_required and result.failed

    interrupted = archive.read_bytes()
    assert interrupted != original
    return original, interrupted


@pytest.mark.parametrize('operation', ['warm', 'url', 'get', 'get_fresh', 'external_target', 'image_token'])
def test_shelf_read_leaves_unrelated_legacy_recovery_pending(tmp_path, monkeypatch, operation):
    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
    from pixivvault_nicegui.local_media_adapter import MediaUnavailable
    from pixivvault_nicegui.media import DemoImageCatalog
    from pixivvault_nicegui.shared_image_cache import SharedImageCache
    from test_required_legacy_duplicates import setup

    source, legacy, owner, snapshot, _, archive = setup(tmp_path)
    cache = SharedImageCache(max_bytes=4096)
    registry = LibraryImageRegistry(DemoImageCatalog(()), shared_cache=cache)
    _, catalog = legacy.project(snapshot)
    registry.publish(catalog, None)
    pin = registry.acquire()
    try:
        original, interrupted = _interrupt_move(source, legacy, archive, monkeypatch)
        assert not pin.warm_shelf_page('4', 0, lambda: True, cached_only=True)
        if operation == 'warm':
            assert pin.warm_shelf_page('4', 0, lambda: True)
        else:
            assert getattr(catalog, operation)('4', 0)
        assert archive.read_bytes() == interrupted
        with pytest.raises(MediaUnavailable):
            catalog.get('3', 0)
        assert archive.read_bytes() == interrupted

        _, recovered = legacy.project(snapshot)
        try:
            assert archive.read_bytes() == original
            assert recovered.get('2', 0).data
        finally:
            recovered.close()
    finally:
        pin.close()
        registry.close()
        cache.close()
        source.close()
        owner.close()


def test_managed_shelf_read_does_not_recover_legacy_media(tmp_path, monkeypatch):
    from pixivvault_nicegui.managed_download_catalog import build_managed_library
    from test_managed_downloads import Client, Context, Job, record
    from test_required_legacy_duplicates import setup

    source, legacy, owner, snapshot, _, archive = setup(tmp_path)
    owner.client, owner.resolve_record = Client(), lambda _: record()
    try:
        owner.run(Job(), Context())
        _, catalog, _ = build_managed_library(owner)
        try:
            original, interrupted = _interrupt_move(source, legacy, archive, monkeypatch)
            assert catalog.peek('123', 0, 'view', promote=False) is None
            assert archive.read_bytes() == interrupted
            assert catalog.get('123', 0).data
            assert archive.read_bytes() == interrupted
            _, recovered = legacy.project(snapshot)
            recovered.close()
            assert archive.read_bytes() == original
        finally:
            catalog.close()
    finally:
        source.close()
        owner.close()


def test_managed_media_reads_leave_committed_index_fold_to_publication(tmp_path, monkeypatch):
    from pixivvault_nicegui import managed_generations
    from pixivvault_nicegui.managed_download_catalog import build_managed_library
    from test_managed_downloads import Context, Job, create

    owner, _ = create(tmp_path)
    try:
        owner.run(Job(), Context())
        _, catalog, _ = build_managed_library(owner)
        generations = owner._generations
        original = generations.index_path.read_bytes()
        replace = managed_generations._replace_retrying

        def interrupt_install(source, target, *args, **kwargs):
            if target == generations.index_path:
                raise OSError('synthetic index installation interruption')
            return replace(source, target, *args, **kwargs)

        try:
            with monkeypatch.context() as patch:
                patch.setattr(managed_generations, '_replace_retrying', interrupt_install)
                with pytest.raises(OSError, match='synthetic index'):
                    generations._compact(generations._loaded)
            assert generations.index_path.read_bytes() == original
            assert catalog.get('123', 0).data
            assert generations.index_path.read_bytes() == original
            owner.catalog_snapshot()
            assert generations.index_path.read_bytes() != original
        finally:
            catalog.close()
    finally:
        owner.close()
