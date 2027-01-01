"""Off-wire caller and display checks: no works, credentials, or product windows."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Event
from time import monotonic
from types import SimpleNamespace

import asyncio
import pytest

from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopGate, ManagedNetworkStopped
from pixivvault_nicegui.managed_network_stop_shared_transport import _dispatch_dual_stop
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected
from pixivvault_nicegui.request_policy import check_read_gate, request_scope, serial_get_wait


@pytest.mark.parametrize('status', [None, 401, 403, 429])
def test_waiting_preflight_and_borrowed_read_preserve_two_stop_owners(tmp_path, status):
    local = ManagedNetworkStopGate(tmp_path / 'local.sqlite3')
    shared = ManagedNetworkStopGate(tmp_path / 'shared.sqlite3')
    held, release, start = Event(), Event(), Event()
    req = SimpleNamespace(data=None, get_method=lambda: 'GET')
    entered = []
    def holder(*args):
        held.set()
        assert release.wait(4)
        if status:
            raise HTTPStatusRejected(status)
        return b''
    def candidate(*args):
        entered.append(1)
        return b''
    def dispatch(body):
        return _dispatch_dual_stop(local, shared, body, req, 2, 1, monotonic()+4)
    def wait():
        start.set()
        with request_scope(wait_for_local_read_gate=True, checkpoint=lambda: None):
            check_read_gate(local.require_allowed)
            check_read_gate(shared.require_allowed)
            with serial_get_wait(monotonic()+4, lambda: None):
                return dispatch(candidate)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(dispatch, holder)
        try:
            assert held.wait(4)
            second = pool.submit(wait)
            assert start.wait(3)
            assert not release.wait(.65)
            assert not second.done() and entered == []
        finally:
            release.set()
        if status:
            for future in (first,second):
                with pytest.raises(ManagedNetworkStopped) as result:
                    future.result(timeout=4)
                assert result.value.status_code == status
            assert entered == []
            assert local.snapshot().status_code == shared.snapshot().status_code == status
            assert local.snapshot().revision == shared.snapshot().revision == 1
        else:
            assert first.result(timeout=4) == second.result(timeout=4) == b''
            assert entered == [1]
            assert local.snapshot().revision == shared.snapshot().revision == 0


@dataclass(frozen=True)
class _Snapshot:
    cookie_file: Path | None
    save_parent: Path | None = None
    revision: int = 1


@pytest.mark.parametrize('initial', [None, 'selected'])
def test_cookie_render_is_generic_after_import_cancel_and_reopen(tmp_path, initial):
    from pixivvault_nicegui.ui.native_profile_view import NativeProfileView
    picker_path = tmp_path / 'nonsecret-path-marker' / 'filename-must-not-show.txt'
    view = object.__new__(NativeProfileView)
    view.snapshot = _Snapshot(picker_path if initial else None)
    view.draft_cookie = view.snapshot.cookie_file
    view.draft_parent = None
    view._expected_revision = 1
    view._auth_revision = 0
    shown, picks, label_updates = [], [None, picker_path], []
    view.cookie_value = SimpleNamespace(set_text=shown.append)
    for widget in ('folder_value', 'active_folder', 'pending_folder', 'model_value', 'model_button',
                   'auth_button', 'cookie_button', 'folder_button', 'move_storage_button', 'save_button'):
        setattr(view, widget, None)
    view.pick_file = object()
    async def choose(source):
        assert source is view.pick_file
        return picks.pop(0)
    view._choose = choose
    view._set_snapshot = lambda snapshot: setattr(view, 'snapshot', snapshot)
    def import_cookie(path, prior, *, on_saved, **changes):
        assert path == picker_path and prior.revision == 1 and not changes
        label_updates.append(path)
        # Existing import callback would have persisted by this point. The test
        # observes only the UI and passes no credential or fixture file.
        on_saved(replace(prior, cookie_file=path, revision=2))
    view.import_cookie = import_cookie
    async def apply(operation):
        operation()
        view._sync_values()
    view._apply_settings = apply
    def drive():
        view._sync_values()
        asyncio.run(view.choose_cookie())  # cancel leaves the current state untouched
        assert view.snapshot.revision == 1 and label_updates == []
        asyncio.run(view.choose_cookie())  # same existing persistence callback still used
        assert view.snapshot.revision == 2 and view.draft_cookie == picker_path
        view.draft_cookie = view.snapshot.cookie_file  # same render on view rebuild
        view._sync_values()
    drive()
    assert label_updates == [picker_path]
    assert shown == ([ '\u30d5\u30a1\u30a4\u30eb\u9078\u629e\u6e08\u307f' if initial else '\u672a\u8a2d\u5b9a'] +
                     ['\u30d5\u30a1\u30a4\u30eb\u9078\u629e\u6e08\u307f']*2)
    assert all('nonsecret-path-marker' not in text and 'filename-must-not-show' not in text for text in shown)
    assert not picker_path.exists()
