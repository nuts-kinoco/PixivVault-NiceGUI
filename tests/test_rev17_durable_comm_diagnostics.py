import json
import logging
from types import SimpleNamespace
from threading import RLock
from pixivvault_nicegui.services import ApplicationServices

def test_default_app_records_batches_beside_follow_log(tmp_path):
    # No logging configuration, no live client, no external I/O.
    preferences = tmp_path / "preferences"
    preferences.mkdir()
    later = tmp_path / "managed"
    later.mkdir()
    follow = preferences / "pixiv-follow-response-log.jsonl"
    follow.write_text("unchanged", encoding="utf-8")
    root = logging.getLogger()
    previous = root.level
    root.setLevel(logging.WARNING)
    try:
        s = SimpleNamespace(preferences_root=preferences,
            managed_downloads=SimpleNamespace(root=later), _batch_listener_lock=RLock(), _batch_listeners=[])
        ApplicationServices._fan_out_batch_event(s,{"event":"author_failed",
            "error_code":"TransportFailed","author_id":"secret-author","path":"secret-path"})
        ApplicationServices._fan_out_batch_event(s,{"event":"run_end",
            "outcome":"stopped","error_code":"unknown secret values"})
    finally:
        root.setLevel(previous)
    path = preferences / "pixiv-comm-failure-log.jsonl"
    raw = path.read_text(encoding="ascii")
    records = [json.loads(x) for x in raw.splitlines()]
    assert [(a["stage"],a["category"]) for a in records] == [
        ("batch_author","transport"),("batch_end","unknown")]
    assert all(set(x)=={"format","time_utc","stage","category"} for x in records)
    assert "secret" not in raw
    assert follow.read_text(encoding="utf-8") == "unchanged"
    assert not (later / path.name).exists()


def test_existing_foreign_file_is_never_overwritten(tmp_path):
    root = tmp_path / "managed"
    root.mkdir()
    path = root / "pixiv-comm-failure-log.jsonl"
    path.write_bytes(b'not owned\n')
    s = SimpleNamespace(preferences_root=None,managed_downloads=SimpleNamespace(root=root),
        _batch_listener_lock=RLock(), _batch_listeners=[])
    ApplicationServices._fan_out_batch_event(s,{"event":"author_failed","error_code":"TransportFailed"})
    assert path.read_bytes() == b'not owned\n'

# rev18 regression: only local app services, UI and synthetic log fixtures.
import threading
import pytest
from nicegui import Client, ui
from pixivvault_nicegui import comm_diagnostics as diagnostics
from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView
from pixivvault_nicegui.ui.author_media_view import AuthorMediaView
from test_author_media_view import parent as media_parent


def _damaged(root):
    path = root / "pixiv-comm-failure-log.jsonl"
    path.write_bytes(b"[" * 1800 + b"0" + b"]" * 1800 + b"\n")
    return path


def test_damaged_log_keeps_batch_notifications(tmp_path, monkeypatch):
    path = _damaged(tmp_path)
    def decode(first):
        assert first == path.read_bytes().rstrip()
        raise RecursionError('deeply nested log')
    monkeypatch.setattr(diagnostics, 'json', SimpleNamespace(dumps=json.dumps, loads=decode))
    delivered = []
    services = SimpleNamespace(preferences_root=tmp_path, _batch_listener_lock=RLock(),
                               _batch_listeners=[delivered.append])
    events = [{"event": "author_failed", "error_code": "TransportFailed"},
              {"event": "run_paused", "reason": "verification_pending"},
              {"event": "run_end", "outcome": "stopped", "error_code": "TransportFailed"}]
    for event in events:
        ApplicationServices._fan_out_batch_event(services, event)
    assert delivered == events
    assert path.read_bytes() == b"[" * 1800 + b"0" + b"]" * 1800 + b"\n"


def test_missing_preferences_never_creates_managed_root_log(tmp_path):
    services = SimpleNamespace(preferences_root=None, managed_downloads=SimpleNamespace(root=tmp_path),
                               _batch_listener_lock=RLock(), _batch_listeners=[])
    ApplicationServices._fan_out_batch_event(services, {"event": "author_failed", "error_code": "TransportFailed"})
    assert not list(tmp_path.iterdir())


def test_busy_append_lock_drops_without_waiting(tmp_path):
    complete = threading.Event()
    def worker():
        diagnostics.record_failure("author_list", "TransportFailed", root=tmp_path)
        complete.set()
    with diagnostics._LOG_LOCK:
        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        assert complete.wait(1)
        assert not list(tmp_path.iterdir())
    thread.join(3)
    assert not thread.is_alive()


def test_record_failure_never_propagates_internal_errors(monkeypatch):
    def fail(reason):
        raise RuntimeError("private")
    monkeypatch.setattr(diagnostics, "_category", fail)
    diagnostics.record_failure("author_list", "TransportFailed")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["browse", "media"])
async def test_ui_failure_stays_responsive_and_logs_off_thread_with_damaged_file(tmp_path, monkeypatch, mode):
    path = _damaged(tmp_path)
    failed_append_attempt = threading.Event()
    threads = []
    original = diagnostics._append
    def observed(*args):
        try:
            threads.append(threading.get_ident())
            return original(*args)
        finally:
            failed_append_attempt.set()
    monkeypatch.setattr(diagnostics, "_append", observed)
    if mode == "browse":
        messages, retry = [], []
        view = SimpleNamespace(services=SimpleNamespace(preferences_root=tmp_path),
            epoch=1, _refused_epoch=None, status=SimpleNamespace(set_text=messages.append),
            retry=SimpleNamespace(set_visibility=retry.append, set_text=lambda _: None),
            own_choice=SimpleNamespace(set_visibility=lambda _: None))
        AuthorBrowseView._show_failure(view, RuntimeError("private"), borrowed=False)
        assert messages and "private" not in messages[-1] and retry == [True]
    else:
        client = Client(ui.page("/_rev18_preview_damaged_log"))
        parent, accepted = media_parent()
        def fail(*args, **kwargs):
            raise RuntimeError("private")
        parent.services.author_media_preview = fail
        parent.services.preferences_root = tmp_path
        try:
            with client:
                view = AuthorMediaView(parent)
                previous = view.status.text
                assert await view.preview() is False
                assert view.status.text != previous and "private" not in view.status.text
                assert not view.busy and not accepted
        finally:
            client.delete()
    assert failed_append_attempt.wait(3)
    assert threads and all(t != threading.get_ident() for t in threads)
    assert path.read_bytes() == b"[" * 1800 + b"0" + b"]" * 1800 + b"\n"
