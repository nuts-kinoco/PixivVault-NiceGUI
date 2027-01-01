from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
from pixivvault_nicegui.remote_media import RemoteBookmarkImages
from z_learning_support_20261118 import FakeImages, FakeServices, open_discovery_view, settled


@pytest.fixture
async def learning(tmp_path, monkeypatch):
    registry = LibraryImageRegistry(FakeImages())

    def acquire(services, records, *, is_current):
        services.images = registry
        return registry.acquire_catalog(
            RemoteBookmarkImages(services.live_client, records, is_current=is_current))

    monkeypatch.setattr(FakeServices, 'acquire_ranking_images', acquire)
    view, _, _, cleanup = await open_discovery_view(tmp_path, monkeypatch)
    try:
        yield view
    finally:
        await cleanup()
        registry.close()


def judgment(view):
    return dict(work_id=view.state.current_artwork.work_id, generation=view.state.generation,
                operation_id='reentry')


async def test_reentry_keeps_loaded_picture_and_restores_judgment(learning, monkeypatch):
    view = learning
    src = view.picture.props['src']
    view._on_loaded(SimpleNamespace(args=src))
    assert src and view.buttons['like'].enabled
    old_action = judgment(view)
    pin = view._discovery_pin
    request_id = view.picture.props['request_id']
    request = Mock(wraps=view.request_image)
    monkeypatch.setattr(view, 'request_image', request)
    acquire = Mock(wraps=view.services.acquire_ranking_images)
    monkeypatch.setattr(view.services, 'acquire_ranking_images', acquire)

    with view.client:
        for _ in range(2):
            view.set_active(False)
            assert not view.buttons['like'].enabled and view._prefetch is None
            view.set_active(False)  # switching between two other tabs
            view.set_active(True)

        request.assert_not_called()
        acquire.assert_not_called()
        assert view.picture.visible and view.picture.props['src'] == src
        assert view.picture.props['request_id'] == request_id
        with pytest.raises(ValueError, match='no longer requested'):
            pin.url(old_action['work_id'], 0, 'view')
        assert not view.judge('like', old_action)
        assert view.buttons['like'].enabled and view.judge('like', judgment(view))
    await settled(view)
    assert pin.closed and view.state.index == 1 and view.picture.props['src'] != src


async def test_reentry_hides_previous_account(learning):
    view = learning
    with view.client:
        event = SimpleNamespace(args=view.picture.props['src'])
        view._on_loaded(event)
        pin = view._discovery_pin
        view.set_active(False)
        view.services.live_client._verified_identity = '52'
        view.set_active(True)
        view._on_loaded(event)
        assert pin.closed and not view.picture.visible and not view.picture.props['src']
        assert not view.buttons['like'].enabled and not view.judge('like', judgment(view))


@pytest.mark.parametrize('change', ['pending', 'candidate', 'expired', 'epoch', 'registry'])
async def test_reentry_requires_fresh_load_before_saving(learning, change):
    view = learning
    with view.client:
        old = SimpleNamespace(args=view.picture.props['src'])
        pin = view._discovery_pin
        if change != 'pending':
            view._on_loaded(old)
            assert view.state.ready
        view.set_active(False)
        if change == 'candidate':
            view.state.index += 1
        elif change == 'expired':
            pin.close()
        elif change == 'epoch':
            view.services.live_client._auth_epoch = 1
        elif change == 'registry':
            view.services.images = FakeImages()
        view.set_active(True)
        src = view.picture.props['src']
        assert pin.closed and src != old.args and view.state.current_artwork.work_id in src
        view._on_loaded(old)
        assert not view.buttons['like'].enabled and not view.judge('like', judgment(view))
        view._on_loaded(SimpleNamespace(args=src))
        assert view.buttons['like'].enabled


async def test_reentry_after_refill_keeps_only_the_displayed_pin(learning):
    view = learning
    with view.client:
        displayed = view._discovery_pin
        src = view.picture.props['src']
        view._on_loaded(SimpleNamespace(args=src))
        view._replace_discovery_media(view._discovery_records, retain=True)
        other = view._discovery_pin
        view.set_active(False)
        assert other.closed and not displayed.closed
        view.set_active(True)
        assert view.picture.props['src'] == src and view.buttons['like'].enabled
        view.close()
        assert displayed.closed


async def test_review_after_reentry_uses_current_catalog_without_reloading_picture(learning):
    view = learning
    with view.client:
        view._on_loaded(SimpleNamespace(args=view._image_url))
        assert view.judge('like', judgment(view))
        await settled(view)
        src = view.picture.props['src']
        view._on_loaded(SimpleNamespace(args=src))
        view.set_active(False)
        view.set_active(True)
        await view.open_review()
        assert view.review_status.text == '' and view._review_rows
        assert view._images.url(view._review_rows[0]['work_id'], 0, 'thumb')
        assert view.picture.props['src'] == src and view.state.ready
