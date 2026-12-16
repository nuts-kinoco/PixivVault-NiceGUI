"""A pre-send stop counts the affected rows and never enqueues them."""
from types import SimpleNamespace

import pytest

from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped
from pixivvault_nicegui.ui.failed_records_view import FailedRecordsView


@pytest.mark.asyncio
async def test_retry_gate_stop_counts_all_unsubmitted_rows(monkeypatch):
    from pixivvault_nicegui.ui import failed_records_view as module
    class Scope:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
    class Label:
        def set_text(self, text): self.text = text
    sent = []
    async def lookup(*args, **kwargs): raise ManagedNetworkStopped(429)
    services = SimpleNamespace(closing=False, lookup_legacy_failed_original=lookup,
                               enqueue_legacy_failed_original=lambda *a, **k: sent.append(a),
                               jobs=SimpleNamespace(snapshot=lambda: ()))
    view = FailedRecordsView.__new__(FailedRecordsView)
    view.services, view.closed, view.active = services, False, True
    view._retry_busy, view._retry_generation, view._epoch, view._read_revision = False, 0, 1, 1
    view._retry_owner, view._retry_results = 'synthetic', {}
    view.retry_notice = Label()
    view._allowed = lambda: True
    view.render = lambda: None
    view._release_retry_owner = lambda: None
    monkeypatch.setattr(module, 'retry_batch_scope', lambda *a, **k: Scope())
    from pixivvault_nicegui import shared_events
    monkeypatch.setattr(shared_events, 'emit_shared', lambda *a, **k: None)
    assert not await view._retry_records((object(), object(), object()))
    assert '停止 3 件' in view.retry_notice.text
    assert '取得停止' in view.retry_notice.text
    assert not sent


def test_retry_accepted_job_blocked_by_admission_is_counted_as_stopped():
    class Label:
        def set_text(self, text): self.text = text
    job = SimpleNamespace(job_id='synthetic', state='paused', error_code='admission_blocked')
    view = FailedRecordsView.__new__(FailedRecordsView)
    view.closed = view._retry_busy = False
    view.services = SimpleNamespace(jobs=SimpleNamespace(snapshot=lambda: (job,)))
    view._retry_batch_summary = dict(total=1, failed=0, jobs=('synthetic',), interrupted=False)
    view._retry_results = {}
    view.retry_notice = Label()
    view._update_retry_summary()
    assert '停止 1 件' in view.retry_notice.text
    assert '取得停止中' in view.retry_notice.text
