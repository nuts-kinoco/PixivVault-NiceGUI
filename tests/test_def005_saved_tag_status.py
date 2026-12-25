"""DEF005: local AI-tag status is explicit without changing feature controls."""
from threading import Lock
from types import SimpleNamespace

from nicegui import ui
import pytest

from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.library_view import LibraryView
from pixivvault_nicegui.ui.preferences_view import PreferencesView


@pytest.mark.parametrize(('enabled', 'paused', 'expected'), [
    (False, False, ''),
    (False, True, ''),
    (True, True, 'AIタグ補完：一時停止中'),
    (True, False, 'AIタグ補完：2／5件'),
])
def test_saved_tag_status_in_both_views(enabled, paused, expected, nicegui_unit_client):
    services = SimpleNamespace(
        preferences=SimpleNamespace(get_setting=lambda key, default: '1' if enabled else '0'),
        _saved_tag_error=False,
        local_tagger=SimpleNamespace(status='利用可能'),
        _saved_tag_lock=Lock(),
        _saved_tag_backfill=SimpleNamespace(progress=lambda: (2, 5, paused)),
        _saved_tag_manual_paused=paused,
    )
    services.saved_tag_status = lambda: ApplicationServices.saved_tag_status(services)
    library = SimpleNamespace(
        services=services,
        saved_tag_status_label=ui.label('previous'),
        saved_tag_pause_button=ui.button(),
    )
    settings = SimpleNamespace(
        saved_tag_status=services.saved_tag_status,
        saved_tag_effective=ui.label('previous'),
        snapshot=SimpleNamespace(values={'local_tagger_enabled': '1',
                                         'local_saved_tag_backfill_enabled': '1' if enabled else '0'}),
        tagger=services.local_tagger,
        tagger_effective=ui.label(),
        tagger_runtime_hint=ui.label(),
        tagger_status=ui.label('利用可能'),
    )
    LibraryView._sync_saved_tag_status(library)
    PreferencesView._display_tagger_status(settings, '利用可能')
    assert (library.saved_tag_status_label.text, settings.saved_tag_effective.text) == (expected, expected)
    assert (library.saved_tag_status_label.visible, settings.saved_tag_effective.visible) == (bool(expected), bool(expected))
    assert library.saved_tag_pause_button.visible is enabled
