"""Native startup must report writer admission failure without starting a second UI."""
import sys
from io import BytesIO
from types import SimpleNamespace

import pytest

from pixivvault_nicegui import bootstrap, native_saved_artworks, native_startup, ugoira_storage
from pixivvault_nicegui.bootstrap import register_pages as real_register_pages
from pixivvault_nicegui.native_profile import STORAGE_FOLDER
from pixivvault_nicegui.native_save_drain import SaveDrainError
from pixivvault_nicegui.test_owner_runtime import isolated_test_workspace
from test_first_local_start_20261114 import workspace
from test_uc177_startup_progress import native_launch

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows native entry")


def test_denied_save_writer_shows_reason_and_exits_before_ui(tmp_path, monkeypatch, native_launch):
    args, events, _, calls, recovered = native_launch
    selected = tmp_path / 'test-save'
    (selected / STORAGE_FOLDER).mkdir(parents=True)
    notices = []
    attempted = []
    handles = []
    monkeypatch.setattr(bootstrap, '_registered', False)
    from pixivvault_nicegui import native_startup_progress
    from ctypes import windll
    pipe = BytesIO()
    waited = []
    child = SimpleNamespace(stdin=pipe, wait=lambda timeout: waited.append(timeout))
    monkeypatch.setattr(native_startup_progress, '_launch', lambda _layout: child)
    emit_notice = native_startup.show_profile_location_error

    def packaged_notice(message):
        # Only the presentation adapter sees frozen mode; no OS window is opened.
        assert pipe.closed and waited == [1]
        with monkeypatch.context() as patch:
            patch.setattr(sys, 'frozen', True, raising=False)
            patch.setattr(windll.user32, 'MessageBoxW',
                          lambda _hwnd, text, _title, _flags: notices.append(text))
            emit_notice(message)

    monkeypatch.setattr(native_startup, 'show_profile_location_error', packaged_notice)

    def register(**options):
        binding = options['native_profile']
        from pixivvault_nicegui.managed_network_stop_profile_scope import ManagedProfileNetworkStopScope
        scope = ManagedProfileNetworkStopScope(binding.store.root)

        def deny(fd):
            attempted.append(fd)
            raise PermissionError('private-path-not-for-display')

        monkeypatch.setattr(ugoira_storage, '_acquire_owner_lock', deny)
        monkeypatch.setattr(native_saved_artworks, 'assert_native_saved_parent', lambda parent, _: parent)
        from pixivvault_nicegui.native_save_drain import SaveRootLease
        original_close = SaveRootLease.close

        def close_own_handle(lease):
            handles.append(lease._handle)
            original_close(lease)

        monkeypatch.setattr(SaveRootLease, 'close', close_own_handle)
        reader = SimpleNamespace(close=lambda: events.append('reader-closed'))
        monkeypatch.setattr(bootstrap, '_build_owned_media_readers', lambda **kw: (reader, None, None, None, None))
        real_register_pages(native_profile=binding, managed_network_stop_scope=scope,
                            _save_snapshot=SimpleNamespace(save_parent=selected))

    monkeypatch.setattr(bootstrap, 'register_pages', register)
    with isolated_test_workspace(workspace(tmp_path)):
        assert bootstrap.main(args) == 2
    assert len(attempted) == len(handles) == 1 and handles[0].closed
    assert events == ['claim', 'reader-closed', 'release']
    assert not calls and not recovered and len(notices) == 1
    assert all(word in notices[0] for word in ('書き込み', '起動', '通常終了', '書き込み権限'))
    assert str(selected) not in notices[0] and 'private-path' not in notices[0]


def test_other_drain_error_not_misreported(tmp_path, monkeypatch, native_launch):
    args, events, _, calls, recovered = native_launch

    def fail(**options):
        raise SaveDrainError('handoff record inconsistent')

    monkeypatch.setattr(bootstrap, 'register_pages', fail)
    monkeypatch.setattr(native_startup, 'show_profile_location_error', lambda *_: pytest.fail('misreported'))
    with isolated_test_workspace(workspace(tmp_path)), pytest.raises(SaveDrainError, match='handoff'):
        bootstrap.main(args)
    assert events == ['claim', 'release'] and not calls and not recovered
