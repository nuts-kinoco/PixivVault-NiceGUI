"""Exercise author admission during an in-flight identity proof."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from pixivvault_nicegui.account_scope import AccountMismatch
from pixivvault_nicegui.pixiv_read_client import AuthenticationMissing
from test_legacy_failed_retry_parity import isolated_service


@pytest.mark.parametrize("valid", (True, False), ids=("same-account", "failed-verification"))
def test_author_enqueue_uses_proof_and_rechecks_epoch_after_media_read(tmp_path, monkeypatch, valid):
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
    detail = reader.get_artwork_download_record
    finish_admission = Event()

    def pause_at_home(kind, url, **kwargs):
        if kind == "home" and not release.is_set():
            entered.set()
            assert release.wait(5)
            if not valid:
                raise AuthenticationMissing()
        return get(kind, url, **kwargs)

    def read_detail(*args, **kwargs):
        result = detail(*args, **kwargs)
        admission_entered.set()
        assert finish_admission.wait(5)
        return result

    try:
        (candidate,) = services.author_media.preview_owned("91", "illust").rows
        monkeypatch.setattr(reader, "_get", pause_at_home)
        monkeypatch.setattr(reader, "get_artwork_download_record", read_detail)
        with ThreadPoolExecutor(max_workers=2) as workers:
            confirming = workers.submit(reader.verify_identity)
            pending = None
            try:
                assert entered.wait(5)
                pending = workers.submit(services.author_media.enqueue, candidate, "a" * 32)
                assert admission_entered.wait(5)
                # HTTP/reauthentication must not have acquired the media mutex.
                assert services._media_admission_lock.acquire(blocking=False)
                services._media_admission_lock.release()
                if valid:
                    finish_admission.set()
                    pending.result(timeout=2)
            finally:
                release.set()
            if valid:
                assert confirming.result(timeout=5) == candidate.account_id
                job, created, _ = pending.result(timeout=5)
                assert created and job.target_id == candidate.work_id
            else:
                with pytest.raises(AuthenticationMissing):
                    confirming.result(timeout=5)
                finish_admission.set()
                with pytest.raises(AccountMismatch):
                    pending.result(timeout=5)
                assert not services.jobs.snapshot()
    finally:
        finish_admission.set()
        services.close()
