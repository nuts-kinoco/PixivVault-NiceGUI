from types import SimpleNamespace

import pytest
from nicegui import Client, app, ui
from nicegui.page import page as Page

from pixivvault_nicegui import bootstrap, native_startup
from pixivvault_nicegui.native_profile import NativeProfileStore
from pixivvault_nicegui.test_owner_runtime import isolated_test_workspace
from test_stage5_r1_native_first_draft_shared import _stub_native


@pytest.mark.parametrize('problem', ['corrupt', 'pending-journal', 'open-error', 'snapshot-error'])
def test_unreadable_owned_profile_opens_offline_top(tmp_path, monkeypatch, problem):
    import socket
    monkeypatch.setattr(socket.socket, 'connect', lambda *a, **kw: pytest.fail('network attempted'))
    (tmp_path / '.pixivvault-isolated-test-workspace').write_bytes(
        b'PixivVault isolated source test workspace v1\n')
    root = tmp_path / 'profile'
    store = NativeProfileStore(root)
    store.close()
    db = root / 'profile.sqlite3'
    if problem == 'corrupt':
        db.write_bytes(b'corrupt test profile')
    elif problem == 'pending-journal':
        (root / 'profile.sqlite3-journal').write_bytes(b'pending test journal')
    before = db.read_bytes()
    actual_recovery = native_startup.register_profile_recovery
    _, _, registered = _stub_native(monkeypatch)
    from pixivvault_nicegui.native_profile import NativeProfileError
    if problem == 'open-error':
        def fail_open(*args, **kwargs):
            raise NativeProfileError('unreadable test profile')
        monkeypatch.setattr(NativeProfileStore, '__init__', fail_open)
    if problem == 'snapshot-error':
        snapshot, calls = NativeProfileStore.snapshot, []
        def fail_second_snapshot(self):
            calls.append(True)
            if len(calls) > 1:
                raise NativeProfileError('unreadable test profile')
            return snapshot(self)
        monkeypatch.setattr(NativeProfileStore, 'snapshot', fail_second_snapshot)
    monkeypatch.setattr(native_startup, 'register_profile_recovery', actual_recovery)
    monkeypatch.setattr(bootstrap, '_configure_window', lambda *a: (ui, app, None, None))
    from pixivvault_nicegui import native_instance, native_startup_progress
    monkeypatch.setattr(native_instance, 'claim_or_restore', lambda _: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(native_startup_progress.StartupProgress, 'start', lambda *a: None)
    pages = {}
    monkeypatch.setattr(ui, 'page', lambda route: lambda fn: pages.setdefault(route, fn))
    monkeypatch.setattr(app, 'get', lambda *a, **kw: lambda fn: fn)
    monkeypatch.setattr(app, 'on_shutdown', lambda fn: None)
    seen = []
    def run(**kwargs):
        import tempfile
        from pathlib import Path
        assert Path(tempfile.gettempdir()).parent == root / 'runtime'
        client = Client(Page('/_unreadable_profile'))
        try:
            with client:
                pages['/']()
                shell = client.pixivvault_shell
                shell.open_preferences()
                assert shell.profile_view.snapshot is None
                assert shell.profile_view.verify_auth is None
                assert '通信停止中' in shell.auth_label.text
                assert any('native-profile-recovery' in str(e._props) for e in client.elements.values())
                assert shell.services.live_client is None
                seen.append(True)
        finally:
            client.delete()
    monkeypatch.setattr(ui, 'run', run)
    with isolated_test_workspace(tmp_path):
        assert bootstrap.main(['--native', '--profile-root', str(root)]) == 0
    assert seen == [True] and not registered
    assert db.read_bytes() == before


def test_unowned_profile_is_never_adopted(tmp_path, monkeypatch):
    root = tmp_path / 'unknown'
    root.mkdir()
    monkeypatch.setattr(bootstrap, '_run_unavailable_profile',
                        lambda *a, **kw: pytest.fail('unowned directory entered'))
    with pytest.raises(SystemExit):
        bootstrap.main(['--native', '--profile-root', str(root)])
    assert list(root.iterdir()) == []


def test_unsafe_parent_reference_is_not_adopted(tmp_path, monkeypatch):
    root = tmp_path / 'profile'
    store = NativeProfileStore(root)
    store.close()
    (tmp_path / 'other').mkdir()
    unsafe = tmp_path / 'other' / '..' / 'profile'
    monkeypatch.setattr(bootstrap, '_run_unavailable_profile',
                        lambda *a, **kw: pytest.fail('unsafe profile entered'))
    with pytest.raises(SystemExit):
        bootstrap.main(['--native', '--profile-root', str(unsafe)])


def test_unreadable_profile_restores_existing_owner_without_second_window(tmp_path, monkeypatch):
    (tmp_path / '.pixivvault-isolated-test-workspace').write_bytes(
        b'PixivVault isolated source test workspace v1\n')
    root = tmp_path / 'profile'
    store = NativeProfileStore(root)
    store.close()
    db = root / 'profile.sqlite3'
    db.write_bytes(b'corrupt test profile')
    _stub_native(monkeypatch)
    monkeypatch.setattr(bootstrap, '_configure_window', lambda *a: (ui, app, None, None))
    from pixivvault_nicegui import native_instance
    monkeypatch.setattr(native_instance, 'claim_or_restore', lambda _: None)
    monkeypatch.setattr(ui, 'run', lambda **kw: pytest.fail('second window started'))
    with isolated_test_workspace(tmp_path):
        assert bootstrap.main(['--native', '--profile-root', str(root)]) == 0
    assert db.read_bytes() == b'corrupt test profile'
