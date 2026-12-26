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
