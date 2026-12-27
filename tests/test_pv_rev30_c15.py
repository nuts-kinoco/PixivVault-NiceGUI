"""C15: an offline bookmark write rejected before entering its transport."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace
from threading import Event
from time import monotonic

import pytest

from pixivvault_nicegui import pixiv_write_client as write
from pixivvault_nicegui.managed_network_stop_gate import (
    ManagedNetworkGateBusy, ManagedNetworkGateStorageError, ManagedNetworkStopped,
)
from pixivvault_nicegui.managed_network_stop_write import write_admission
from pixivvault_nicegui.ui.pixiv_action_request import pixiv_action_failure_message
from stage5_generated_shared_owner import generated_shared_scope
from test_rev5_p1_write_and_vault_send_fences import SterileReader, deny_physical_calls, policy


def test_bookmark_gate_timeout_is_a_distinct_unsent_result(tmp_path, monkeypatch, deny_physical_calls):
    scope = generated_shared_scope(tmp_path)
    baseline = scope.gate.snapshot()
    reader = SterileReader(policy())
    reader._transport = None
    sends, marks = [], []
    attempt = Event()
    with closing(write.PixivWriteClient(reader, transport=lambda *_: sends.append(True))) as writer:
        def admission():
            attempt.set()
            return write_admission(reader, None, scope)

        writer._post_admission = admission
        monkeypatch.setattr(writer, '_csrf_token', lambda *_: None)
        monkeypatch.setattr(writer, '_request', lambda *_: object())
        intent = write.WriteIntent('offline-bookmark', '11', '22', 'bookmark_add', author_id='33')
        with ThreadPoolExecutor(max_workers=1) as pool, scope.gate.request():
            active = monotonic()
            future = pool.submit(writer.execute, intent, mark_dispatch=lambda: marks.append(True))
            assert attempt.wait(2)
            assert not Event().wait(0.65)
            result = future.result(2)
            assert monotonic() - active >= 0.6
        assert sends == marks == []
        assert scope.gate.snapshot() == baseline
        assert (result.status, result.reason, result.http_status) == ('rejected', 'network_gate_busy', None)
        busy = pixiv_action_failure_message(SimpleNamespace(write_result=result), '')
        unknown = pixiv_action_failure_message(SimpleNamespace(reason='stop_state_unavailable'), '')
        stopped = pixiv_action_failure_message(SimpleNamespace(reason='network_stopped'), '')
        assert '送信しませんでした' in busy
        assert busy not in {stopped, unknown}


@pytest.mark.parametrize('kind', ['storage', 'busy_without_contention', 'busy_with_stop', 'busy_with_cleanup', 'stop'])
def test_c15_does_not_classify_ambiguous_or_known_stop_as_plain_contention(kind):
    stopped = ManagedNetworkStopped(403)
    if kind == 'storage':
        error = ManagedNetworkGateStorageError()
    elif kind == 'stop':
        error = stopped
    else:
        error = ManagedNetworkGateBusy(lock_contended=kind != 'busy_without_contention')
        if kind == 'busy_with_stop':
            error._known_stop = stopped
        if kind == 'busy_with_cleanup':
            error.cleanup_failed = True
    assert write.pixiv_failure_reason(error, '') == (
        'network_stopped' if kind == 'stop' else 'stop_state_unavailable')
