from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.bookmark_state import BookmarkState
from pixivvault_nicegui.metadata_auto import MetadataStatus
from pixivvault_nicegui.preferences import PreferencesStore
from pixivvault_nicegui.ui.bookmark_view import BookmarkView
from pixivvault_nicegui.ui.job_views import DownloadView
from pixivvault_nicegui.ui.metadata_view import MetadataView
from pixivvault_nicegui.ui.preferences_view import PreferencesView


def test_download_links_to_settings_only_when_storage_is_unconfigured():
    client = Client(ui.page('/_ux_int_download'))
    callback = Mock()
    try:
        with client:
            unavailable = DownloadView(SimpleNamespace(jobs=None, artworks=()), on_open_preferences=callback)
            available = DownloadView(SimpleNamespace(jobs=SimpleNamespace(snapshot=lambda: ()), artworks=()), on_open_preferences=callback)
            assert unavailable.settings_button.visible
            assert not unavailable.submit_button.enabled
            assert not available.settings_button.visible
            listener, = unavailable.settings_button._event_listeners.values()
            listener.handler(None)
            callback.assert_called_once_with()
    finally:
        client.delete()


def test_unloaded_bookmark_refresh_is_with_the_centered_empty_message():
    client = Client(ui.page('/_ux_int_bookmarks'))
    try:
        with client:
            view = BookmarkView(BookmarkState())
            view.render()
            assert view.retry.parent_slot is view.message.parent_slot
            assert 'items-center' in view.message.parent_slot.parent.classes
            view.state.adopt_cache((), (), None)
            view.refresh()
            assert view.retry.parent_slot is view.freshness.parent_slot
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_metadata_manual_run_explains_why_zero_pending_is_runnable():
    client = Client(ui.page('/_ux_int_metadata'))
    services = SimpleNamespace(managed_metadata_status=lambda: MetadataStatus(2, 2))
    try:
        with client:
            view = MetadataView(services)
            await view.refresh_status()
            assert view.manual_run_hint.visible
            assert '再確認' in view.manual_run_hint.text
            services.managed_metadata_status = lambda: MetadataStatus(1, 2, 1)
            await view.refresh_status()
            assert not view.manual_run_hint.visible
    finally:
        view.close()
        client.delete()


def test_tagger_runtime_unavailable_preserves_the_configured_value(tmp_path):
    client = Client(ui.page('/_ux_int_tagger'))
    try:
        with client:
            view = PreferencesView(PreferencesStore(tmp_path / 'prefs.sqlite3'), tagger=SimpleNamespace())
            view.open()
            view._display_tagger_status('onnxruntime なし')
            assert view.tagger_enabled.enabled
            assert view.tagger_enabled.value == (view.snapshot.values['local_tagger_enabled'] == '1')
            assert '今回の起動: 停止中' in view.tagger_effective.text
            view._display_tagger_status('利用可能')
            assert view.tagger_enabled.enabled
    finally:
        view.close_dialog()
        client.delete()
