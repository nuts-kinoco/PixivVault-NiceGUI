"""Saved shelf preloads must not admit a changed source generation."""

import pytest

from test_author_shelf_rollout_20261201 import _fixture_shelf


@pytest.mark.parametrize('operation', ['admission', 'serve'])
def test_changed_archive_is_not_admitted_or_served_as_verified_preload(tmp_path, operation):
    services, catalog, cache = _fixture_shelf(tmp_path)
    pin = services.images.acquire()
    try:
        assert pin.warm_shelf_page('101', 1, lambda: True)
        assert catalog.peek('101', 1, 'view', promote=False) is not None
        archive = tmp_path / 'Archive(92).zip'
        with archive.open('ab') as stream:
            stream.write(b'changed generation')
        if operation == 'admission':
            assert not pin.warm_shelf_page('101', 1, lambda: True, cached_only=True)
        else:
            with pytest.raises(ValueError):
                services.images.get_versioned(pin.token, '101', 1, 'view', verified_view=True)
    finally:
        pin.close()
        services.images.close()
        services.preferences.close()
        cache.close()
