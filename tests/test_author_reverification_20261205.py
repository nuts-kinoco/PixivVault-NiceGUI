"""Exercise author admission during an in-flight identity proof."""

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from threading import Event

import pytest

from pixivvault_nicegui.account_scope import AccountMismatch
from pixivvault_nicegui.pixiv_read_client import AuthenticationMissing
from test_legacy_failed_retry_parity import isolated_service


@pytest.mark.parametrize("valid", (True, False), ids=("same-account", "failed-verification"))
def test_author_enqueue_waits_for_existing_reverification(tmp_path, monkeypatch, valid):
    services, _, _, _ = isolated_service(tmp_path, [])
    reader = services.live_client
    inventory = (dict(id="202", user_id="91", type=1, page_count=1,
                      title="Generated work", update_date="2026-11-27"),)
    monkeypatch.setattr(reader, "get_author_artworks_complete", lambda _: inventory)
    monkeypatch.setattr(reader, "get_artwork_update_revision", lambda work_id, author_id: {
        "work_id": work_id, "author_id": author_id, "illustration_type": 1,
        "page_count": 1, "update_date": "2026-11-27",
    })
    entered = Event()
    release = Event()
    admission_entered = Event()
    get = reader._get
    open_media = services.author_media._open

    def pause_at_home(kind, url, **kwargs):
        if kind == "home" and not release.is_set():
            entered.set()
            assert release.wait(5)
            if not valid:
                raise AuthenticationMissing()
        return get(kind, url, **kwargs)

    def open_for_enqueue():
        open_media()
        admission_entered.set()

    try:
        (candidate,) = services.author_media.preview_owned("91", "illust").rows
        monkeypatch.setattr(reader, "_get", pause_at_home)
        monkeypatch.setattr(services.author_media, "_open", open_for_enqueue)
        with ThreadPoolExecutor(max_workers=2) as workers:
            confirming = workers.submit(reader.verify_identity)
            pending = None
            try:
                assert entered.wait(5)
                pending = workers.submit(services.author_media.enqueue, candidate, "a" * 32)
                assert admission_entered.wait(5)
                with pytest.raises(FutureTimeout):
                    pending.result(timeout=0.2)
            finally:
                release.set()
            if valid:
                assert confirming.result(timeout=5) == candidate.account_id
                job, created, _ = pending.result(timeout=5)
                assert created and job.target_id == candidate.work_id
            else:
                with pytest.raises(AuthenticationMissing):
                    confirming.result(timeout=5)
                with pytest.raises(AccountMismatch):
                    pending.result(timeout=5)
                assert not services.jobs.snapshot()
    finally:
        services.close()
