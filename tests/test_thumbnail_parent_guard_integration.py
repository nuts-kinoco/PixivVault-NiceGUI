"""Check the actual Windows owner-handle assumption on isolated directories."""
import os
import subprocess

import pytest

from pixivvault_nicegui.shared_image_cache import DiskThumbnailCache, ImageCacheError


@pytest.mark.skipif(os.name != 'nt', reason='Windows owner-handle semantics')
@pytest.mark.parametrize('ancestor', ['parent', 'grandparent'])
def test_open_cache_blocks_replacement_of_each_owned_ancestor(tmp_path, ancestor):
    grandparent = tmp_path / 'outer'
    parent = grandparent / 'inner'
    parent.mkdir(parents=True)
    cache = DiskThumbnailCache(parent / 'cache', max_bytes=1024 * 1024)
    target = parent if ancestor == 'parent' else grandparent
    renamed = target.with_name(target.name + '-renamed')
    try:
        try:
            os.rename(target, renamed)
        except PermissionError:
            pass
        else:
            os.rename(renamed, target)
            pytest.fail('open cache owner did not prevent ancestor rename')
    finally:
        cache.close()
    # The same directory is movable after releasing the owned handle; this
    # distinguishes the lock from a directory-permission failure.
    os.rename(target, renamed)
    os.rename(renamed, target)


def test_cache_rejects_a_linked_parent(tmp_path):
    source = tmp_path / 'source'
    source.mkdir()
    linked = tmp_path / 'linked'
    try:
        os.symlink(source, linked, target_is_directory=True)
    except OSError as error:
        if os.name == 'nt' and getattr(error, 'winerror', None) in (5, 1314):
            pytest.skip('Windows account cannot create a test symlink')
        raise
    with pytest.raises(ImageCacheError, match='link'):
        DiskThumbnailCache(linked / 'cache', max_bytes=1024 * 1024)


@pytest.mark.skipif(os.name != 'nt', reason='Windows junction semantics')
def test_cache_rejects_a_junction_parent(tmp_path):
    source = tmp_path / 'junction-source'
    source.mkdir()
    linked = tmp_path / 'junction-parent'
    env = dict(os.environ, PV_JUNCTION_PATH=str(linked), PV_JUNCTION_TARGET=str(source))
    subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
                    'New-Item -ItemType Junction -Path $env:PV_JUNCTION_PATH '
                    '-Target $env:PV_JUNCTION_TARGET -ErrorAction Stop | Out-Null'],
                   env=env, check=True, capture_output=True, text=True)
    with pytest.raises(ImageCacheError, match='link'):
        DiskThumbnailCache(linked / 'cache', max_bytes=1024 * 1024)
    assert not (source / 'cache').exists()
