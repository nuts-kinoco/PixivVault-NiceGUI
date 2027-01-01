import logging
import pytest
from pixivvault_nicegui.comm_diagnostics import record_failure, record_batch_event
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected, ReadDeadlineExceeded

@pytest.mark.parametrize("reason,category", [
    (HTTPStatusRejected(403),"http_403"),(HTTPStatusRejected(429),"http_429"),
    (ReadDeadlineExceeded(),"deadline"),(ValueError("secret/handle"),"unknown"),
    ("secret/path?q=token","unknown"),
])
def test_only_stable_category_is_logged(caplog, reason, category):
    with caplog.at_level(logging.INFO):
        record_failure("author_list", reason)
        record_failure("secret-stage", reason)
    assert len(caplog.records)==1
    assert caplog.messages==["pv_comm_failure stage=author_list category="+category]

def test_batch_logs_no_record_details(caplog):
    with caplog.at_level(logging.INFO):
        record_batch_event({"event":"author_failed", "error_code":"TransportFailed",
                            "author_id":"sensitive", "message":"private"})
        record_batch_event({"event":"run_paused", "reason":"verification_pending", "path":"secret"})
        record_batch_event({"event":"run_end", "outcome":"stopped","error_code":"bad-identity"})
        record_batch_event({"event":"run_end", "outcome":"completed"})
    assert caplog.messages == [
        "pv_comm_failure stage=batch_author category=transport",
        "pv_comm_failure stage=batch_pause category=stop_pending",
        "pv_comm_failure stage=batch_end category=unknown"]
