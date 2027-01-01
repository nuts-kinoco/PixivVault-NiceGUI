"""Generated data, in-memory wire only. Exercise the normal gate and production reader."""
from io import BytesIO
import json
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import urlsplit

import pytest

from pixivvault_nicegui.batch_engine import GateClosed, ServicesPort
from pixivvault_nicegui.job_failure import job_failure_text
from pixivvault_nicegui.managed_downloads import ManagedDownloadError, ManagedPixivDownloads
from pixivvault_nicegui.managed_network_stop_integration import ManagedNetworkStopIntegration
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.request_status_view import retry_status_text
from stage5_generated_shared_owner import generated_shared_scope
from test_display_recovery_batch import Clock
from test_managed_downloads import Context, Job, png, record
from test_managed_network_stop_integration import _cookie, _owned_root
from test_t_dl_engine_20261117 import ACCOUNT, FakePort, cand, engine_for, env, stamps, wait_for


class RevisionWire:
    def __init__(self, probe):
        self.probe = probe
        self.calls = []
        self.responses = []
        self.payload = png()
        self.pages = [
            {'urls': {'original': 'https://i.pximg.net/img-original/img/2024/01/02/03/04/05/'
                       f'123_p{i}.png'}} for i in range(2)
        ]

    def __call__(self, request, *_):
        assert request.get_method() == 'GET' and request.data is None
        path = urlsplit(request.full_url).path
        self.calls.append(path)
        if path == '/':
            return b'<meta id="meta-global-data" content="{&quot;userData&quot;:{&quot;id&quot;:&quot;55&quot;}}">'
        if path == '/ajax/user/extra':
            body = {'userId': '55'}
        elif path == '/ajax/user/456/profile/illusts':
            if self.probe == ('staged' if '/ajax/illust/123/pages' in self.calls else 'before'):
                self.responses.append(BytesIO())
                raise HTTPError(request.full_url, 429, 'generated', {'Retry-After': '3'}, self.responses[-1])
            body = {'works': {'123': {'id': '123', 'userId': '456', 'pageCount': 2,
                                      'illustType': 0, 'updateDate': '2026-10-29T00:00:00Z'}}}
        elif path == '/ajax/illust/123/pages':
            body = self.pages
        elif path.startswith('/img-original/'):
            return self.payload
        else:
            pytest.fail('unexpected synthetic read')
        return json.dumps({'error': False, 'body': body}).encode()


@pytest.mark.parametrize('probe', ['before', 'staged'])
def test_real_gate_stops_publication_and_requires_manual_resume(tmp_path, probe, monkeypatch):
    from pixivvault_nicegui import managed_network_stop_gate as gate

    root, cookie = _owned_root(tmp_path), _cookie(tmp_path)
    wire = RevisionWire(probe)
    job = SimpleNamespace(job_id='a' * 32, kind=Job.kind, target_id=Job.target_id)
    # The durable gate and the in-memory retry policy must see the same
    # elapsed time, even when the simulated process is replaced.
    clock = Clock()
    monkeypatch.setattr(gate, '_retry_clocks', lambda: (clock.now, clock.now))

    def start():
        guard = ManagedNetworkStopIntegration(root)
        reader = guard.create_reader(cookie, transport=wire)
        policy = clock.policy(count=3, wait=3)
        reader.set_retry_policy(policy)
        return guard, reader, clock, policy, ManagedPixivDownloads(root, reader, resolve_record=lambda _: record())

    guard, reader, clock, policy, writer = start()
    try:
        before = guard.gate.snapshot()
        with pytest.raises(ManagedDownloadError) as stopped:
            writer.run(job, Context())
        assert len(wire.responses) == 3 and all(r.closed for r in wire.responses)
        assert sum(clock.waits) == pytest.approx(6)
        assert guard.gate.snapshot() == before and not before.blocked
        sent = tuple(wire.calls)
        assert sent[-3:] == ('/ajax/user/456/profile/illusts',) * 3
        parts = sorted(writer.incomplete.glob('partial-*/page-*.png'))
        assert len(parts) == (2 if probe == 'staged' else 0)
        assert all(page.read_bytes() == wire.payload for page in parts)
        assert not writer.saved_receipts() and not list(writer.generation_outputs.iterdir())
        wire.probe = None
        with pytest.raises(ManagedDownloadError):
            writer.run(job, Context())
        assert tuple(wire.calls) == sent and not writer.saved_receipts()
        assert '再起動後' in retry_status_text(policy.progress_snapshot())
        assert stopped.value.reason_code == 'process_rate_stopped'
        assert '手動' in job_failure_text(stopped.value.reason_code)
    finally:
        writer.close()
        reader.close()

    guard, reader, _, policy, writer = start()
    try:
        with pytest.raises(gate.RetryAfterPending):
            guard.require_allowed()
        clock.sleep(3)  # The final 429 also carried Retry-After: 3.
        assert tuple(wire.calls) == sent and not writer.saved_receipts()
        assert all(page.read_bytes() == wire.payload for page in parts)
        writer.run(job, Context())  # explicit action on the same job after restart
        (relative, receipt, digest), = writer.saved_receipts()
        assert receipt['page_count'] == 2 and len(wire.calls) > len(sent)
        assert all(writer.read_saved_page(relative, i, digest) == wire.payload for i in range(2))
        assert not list(writer.incomplete.glob('partial-*/page-*.png'))
        assert not guard.gate.snapshot().blocked
    finally:
        writer.close()
        reader.close()


def test_policy_stop_blocks_managed_dispatch_and_batch_without_durable_stop(tmp_path):
    shared = generated_shared_scope(tmp_path)
    sends = []

    def wire(*_):
        sends.append(429)
        raise HTTPStatusRejected(429)

    reader = shared.create_reader(_cookie(tmp_path), transport=wire)
    services = ApplicationServices(live_client=reader, pixiv_download_root=tmp_path / 'fresh',
                                   shared_network_stop_scope=shared)
    try:
        policy = services._request_retry
        clock = Clock()
        policy.clock, policy.sleep = lambda: clock.now, clock.sleep
        port = ServicesPort(services)
        port.require_allowed()
        assert services.static_jobs._dispatch_admission(Job())
        with pytest.raises(HTTPStatusRejected) as stopped:
            reader.get_image_bytes('https://i.pximg.net/generated.png')
        assert stopped.value.process_rate_stopped and not shared.gate.snapshot().blocked
        assert sends == [429] * 3
        assert not services.static_jobs._dispatch_admission(Job())
        jobs = services.static_jobs
        queued = jobs.enqueue('pixiv-illust', '321', operation_id='generated-only')
        with jobs._condition:
            assert jobs._condition.wait_for(
                lambda: any(j.job_id == queued.job_id and j.state == 'paused'
                            and j.error_code == 'admission_blocked' for j in jobs.snapshot()), timeout=5)
        with pytest.raises(GateClosed) as closed:
            port.require_allowed()
        assert closed.value.code == 'process_rate_stopped'
        assert sends == [429] * 3
    finally:
        services.close()


def test_last_job_rate_error_pauses_batch_instead_of_completing_row(env):
    port = FakePort({'41': (cand('41', 1),)})
    port.job_states = lambda refs: {r.job_id: ('error', 'process_rate_stopped') for r in refs}
    ledger, following = env
    engine = engine_for(port, env)
    run_id = engine.start(('41',)).run_id
    try:
        assert wait_for(lambda: ledger.run(run_id).state not in ('queued', 'running'))
        assert ledger.run(run_id).state == 'paused'
        assert ledger.run(run_id).error_code == 'process_rate_stopped'
        assert ledger.authors(run_id)[0].state != 'done' and stamps(following)['41'] is None
    finally:
        if engine.active_run(ACCOUNT) is not None:
            engine.stop(engine.active_run(ACCOUNT))
        assert engine.join(5)


def test_last_bookmark_rate_error_keeps_the_visibility_row_pending(tmp_path):
    from pixivvault_nicegui.unified_download_state import status_text
    from test_w_dl_bookmarks_20261118 import ACCOUNT, BookmarkPort, engine_for, remote

    port = BookmarkPort([remote(11)])
    port.job_states = lambda refs: {r.job_id: ('error', 'process_rate_stopped') for r in refs}
    engine, ledger, following, _ = engine_for(tmp_path, port)
    try:
        handle = engine.start(('show',), kind='bookmarks')
        assert wait_for(lambda: ledger.run(handle.run_id).state == 'paused')
        reason = ledger.run(handle.run_id).error_code
        assert reason == 'process_rate_stopped'
        assert '再起動後' in status_text('paused', pause_reason=reason)
        assert ledger.authors(handle.run_id)[0].state != 'done'
        assert port.enqueued == ['11']
    finally:
        if engine.active_run(ACCOUNT) is not None:
            engine.stop(engine.active_run(ACCOUNT))
        assert engine.join(5)
        ledger.close()
        following.close()
