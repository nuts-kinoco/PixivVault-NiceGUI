"""PV rev5 P3: virtual elapsed time and fake raw GETs only."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from threading import Event, Lock
from contextlib import contextmanager
import json
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from pixivvault_nicegui import metadata_auto, request_policy
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped
from pixivvault_nicegui.managed_network_stop_reader import create_exact_managed_read_client
from pixivvault_nicegui.managed_network_stop_integration import ManagedNetworkStopIntegration
from pixivvault_nicegui.metadata_auto import MetadataAutoRunner
from pixivvault_nicegui.metadata_runner import MetadataRunSummary
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected, _PooledConnectionLost
from pixivvault_nicegui.preferences import RequestPreferences

from test_i_metadata_auto_20261117 import Transport, make_services


def test_startup_and_every_pass_respect_monotonic_floor_even_after_wakes(monkeypatch):
    now = 0.0
    enabled = True
    starts = []
    wait_until = iter((10, 599.999, 600, 619, 1219.999, 1220, 5000))
    calendar = datetime(2026, 10, 1)
    monkeypatch.setattr(metadata_auto, 'datetime', SimpleNamespace(now=lambda: calendar))

    def run_pass():
        nonlocal now
        starts.append(now)
        now += 20
        return MetadataRunSummary(target=1, filled=1)

    runner = MetadataAutoRunner(run_pass, lambda: enabled, initial_delay=0,
                                intervals={'after_work': 0}, clock=lambda: now)

    def wake(seconds):
        nonlocal now, enabled, calendar
        assert seconds > 0
        now = next(wait_until)
        calendar += timedelta(days=365 if now < 600 else -365)
        # OFF and ON cycle while initial timer/cooldown is still pending.
        if now in (10, 619):
            enabled = False
        elif now in (599.999, 1219.999):
            enabled = True
        elif now == 5000:
            runner._stop.set()

    monkeypatch.setattr(runner, '_wait', wake)
    runner._loop()
    assert starts == [600, 1220]
    assert runner.next_run_display is None


def test_observed_429_from_another_route_prevents_auto_dispatch(monkeypatch):
    now = 0.0
    wait_count = 0
    starts = []

    def run_pass():
        starts.append(now)
        return MetadataRunSummary(target=1, filled=1)

    runner = MetadataAutoRunner(run_pass, lambda: True, clock=lambda: now,
                                halted=request_policy.metadata_auto_rate_stopped)

    def advance(seconds):
        nonlocal now, wait_count
        wait_count += 1
        if wait_count == 1:
            now = 601
        else:
            # Simulate a 429 from a different route while the next batch is due.
            # No policy object or existing terminal stop is required to observe it.
            request_policy.record_request_rate_stop(429)
            now = 5000
            if wait_count > 2:
                pytest.fail('worker did not observe process-local rate latch')

    monkeypatch.setattr(runner, '_wait', advance)
    runner._loop()
    assert starts == [601]
    assert request_policy.metadata_auto_rate_stopped()
    assert runner.next_run_display is None


@contextmanager
def fake_wire(services, root, *, fail_at=None, error_factory=None, retry=True, on_get=None):
    generated = root / 'synthetic-source.txt'
    generated.write_text('# Netscape HTTP Cookie File\n'
                         '.pixiv.net\tTRUE\t/\tTRUE\t2147483647\tPHPSESSID\t12_fixture\n',
                         encoding='ascii')
    calls = []

    def send_leaf(request, timeout, limit, deadline):
        assert request.get_method() == 'GET'
        parsed = urlsplit(request.full_url)
        assert parsed.netloc == 'www.pixiv.net'
        path = parsed.path
        calls.append(path)
        if on_get is not None:
            on_get(path)
        if path == fail_at:
            raise error_factory()
        if path == '/':
            return b"""<meta id="meta-global-data" content='{ "userData": { "id": "12" } }'>"""
        if path == '/ajax/user/extra':
            body = {'userId': '12'}
        else:
            assert path.startswith('/ajax/illust/')
            body = {'id': path.rsplit('/', 1)[-1], 'userId': '23', 'bookmarkCount': 7}
        return json.dumps({'error': False, 'body': body}).encode()

    source = services.live_client
    # The synthetic service fixture doesn't create a Pixiv integration. Bind a
    # real gate to the isolated, generated media root for these reader tests.
    services.managed_network_stop = ManagedNetworkStopIntegration(services.managed_downloads.root)
    with create_exact_managed_read_client(
            generated, services.managed_network_stop.gate, transport=send_leaf) as reader:
        # Even if a user configured ten attempts, auto uses exactly one try
        # per intended GET; the same RequestRetryPolicy implementation runs.
        if retry:
            reader.set_retry_policy(request_policy.RequestRetryPolicy(
                lambda: RequestPreferences(0.6, 10, 30.0),
                sleep=lambda _seconds: pytest.fail('metadata auto attempted a retry wait')))
        services.live_client = reader
        try:
            yield calls
        finally:
            services.live_client = source
            services.managed_network_stop = None


def counted_catalog(services, monkeypatch, count=70):
    works = tuple((f'{n}', {'work_id': f'{n}', 'author_id': '23'}, f'{n:064x}')
                  for n in range(100, 100 + count))
    by_id = {r[1]['work_id']: r for r in works}
    monkeypatch.setattr(services.managed_downloads, 'catalog_snapshot_tolerant',
                        lambda **kw: SimpleNamespace(receipts=works))
    monkeypatch.setattr(services.managed_downloads, 'verified_saved_receipt', by_id.get)


@pytest.mark.asyncio
async def test_actual_reader_with_configured_retries_reserves_both_cold_identity_gets(tmp_path, monkeypatch):
    services = await make_services(tmp_path)
    try:
        counted_catalog(services, monkeypatch, 130)
        with fake_wire(services, tmp_path) as calls:
            first = await asyncio.to_thread(services.run_managed_metadata_all, automatic=True, limit=1000)
            assert (first.target, first.filled, first.stopped) == (48, 48, '')
            assert calls[:2] == ['/', '/ajax/user/extra']
            assert calls[2:] == [f'/ajax/illust/{n}' for n in range(100, 148)]
            assert len(calls) == 50

            calls.clear()
            second = await asyncio.to_thread(services.run_managed_metadata_all, automatic=True)
            assert (second.target, second.filled, second.stopped) == (48, 48, '')
            assert calls == [f'/ajax/illust/{n}' for n in range(148, 196)]
    finally:
        await asyncio.to_thread(services.close)


@pytest.mark.asyncio
@pytest.mark.parametrize(('path','error_factory','reason','expected'), [
    ('/', lambda: HTTPStatusRejected(429), 'network_stopped', ['/']),
    ('/ajax/user/extra', lambda: HTTPStatusRejected(429), 'network_stopped', ['/', '/ajax/user/extra']),
    ('/ajax/illust/100', lambda: HTTPStatusRejected(429), 'network_stopped',
     ['/', '/ajax/user/extra', '/ajax/illust/100']),
    ('/ajax/illust/100', lambda: HTTPStatusRejected(503), 'global_failure',
     ['/', '/ajax/user/extra', '/ajax/illust/100']),
    ('/ajax/user/extra', _PooledConnectionLost, 'authentication_or_state_unavailable',
     ['/', '/ajax/user/extra']),
])
async def test_actual_reader_early_failures_never_repeat_get_or_erase_stop(
        tmp_path, monkeypatch, path, error_factory, reason, expected):
    services = await make_services(tmp_path)
    try:
        counted_catalog(services, monkeypatch)
        with fake_wire(services, tmp_path, fail_at=path, error_factory=error_factory) as calls:
            actual = await asyncio.to_thread(services.run_managed_metadata_all, automatic=True)
            assert actual.stopped == reason
            assert calls == expected
            if reason == 'network_stopped':
                assert request_policy.metadata_auto_rate_stopped()
                with pytest.raises(HTTPStatusRejected) as stopped:
                    services.live_client._retry_policy.require_rate_open()
                assert stopped.value.status_code == 429
                assert stopped.value.process_rate_stopped
                for value in ('0', '1'):
                    services.preferences.set_setting('meta_backfill_enabled', value)
                    services.apply_preferences()
                denied = await asyncio.to_thread(services.run_managed_metadata_all, automatic=True)
                assert denied.stopped == 'network_stopped' and calls == expected
            else:
                assert not request_policy.metadata_auto_rate_stopped()
    finally:
        await asyncio.to_thread(services.close)


@pytest.mark.asyncio
async def test_direct_settings_off_between_claim_and_dispatch_releases_work(tmp_path):
    services = await make_services(tmp_path)

    class OffAtDispatch(Transport):
        def fetch_detail(self, work_id, author_id):
            services.preferences.set_setting('meta_backfill_enabled', '0')
            request_policy.request_send_checkpoint()
            return super().fetch_detail(work_id, author_id)

    try:
        fake = OffAtDispatch()
        assert services.metadata_auto_enabled()
        first = await asyncio.to_thread(services.run_managed_metadata_all, automatic=True, transport=fake)
        assert first.stopped == 'disabled' and fake.calls == ['identity']
        entry = services.managed_metadata_entry('202')
        assert entry.state == 'pending' and entry.attempts == 0

        # Manual is not tied to the automatic setting or its 48-item cap.
        following = Transport()
        manual = await asyncio.to_thread(services.run_managed_metadata_all, transport=following)
        assert manual.filled == 3
    finally:
        await asyncio.to_thread(services.close)


@pytest.mark.asyncio
async def test_observed_rate_latch_survives_service_rebuild_without_disabling_manual(tmp_path, monkeypatch):
    # A nonterminal 429 on another route may not establish durable STOP. The
    # automatic background worker still must not resume in this process.
    request_policy.record_request_rate_stop(429)
    old = await make_services(tmp_path / 'old')
    await asyncio.to_thread(old.close)
    services = await make_services(tmp_path / 'new')
    try:
        counted_catalog(services, monkeypatch)
        fake = Transport()
        auto = await asyncio.to_thread(services.run_managed_metadata_all, automatic=True, transport=fake)
        assert auto.stopped == 'network_stopped' and fake.calls == []
        manual = await asyncio.to_thread(services.run_managed_metadata_all, transport=fake)
        assert manual.target == manual.filled == 70 and len(fake.calls) == 71
    finally:
        await asyncio.to_thread(services.close)


@pytest.mark.asyncio
@pytest.mark.parametrize('status', [401, 403, 429])
async def test_existing_durable_gate_keeps_manual_and_auto_fenced(tmp_path, monkeypatch, status):
    services = await make_services(tmp_path)
    try:
        counted_catalog(services, monkeypatch)
        with fake_wire(services, tmp_path, fail_at='/', error_factory=lambda: HTTPStatusRejected(status),
                       retry=False) as calls:
            await asyncio.to_thread(services.run_managed_metadata_all, automatic=True)
            with pytest.raises(ManagedNetworkStopped) as stopped:
                services.managed_network_stop.require_allowed()
            assert stopped.value.status_code == status
            assert (await asyncio.to_thread(services.run_managed_metadata_all, automatic=True)).stopped == 'network_stopped'
            assert (await asyncio.to_thread(services.run_managed_metadata_all)).stopped == 'network_stopped'
            assert calls == ['/']
    finally:
        await asyncio.to_thread(services.close)

@pytest.mark.asyncio
async def test_off_on_during_one_in_flight_get_does_not_resume_the_pass(tmp_path, monkeypatch):
    services = await make_services(tmp_path)

    def on_get(path):
        if path == '/ajax/illust/100':
            for value in ('0', '1'):
                services.preferences.set_setting('meta_backfill_enabled', value)
                services.apply_preferences()

    try:
        counted_catalog(services, monkeypatch)
        # Simulate the worker being registered, so the real switch callback
        # converts OFF into the existing cancellation marker.
        services._metadata_auto = SimpleNamespace(wake=lambda: None)
        services._metadata_auto_seen = True
        with fake_wire(services, tmp_path, on_get=on_get) as calls:
            summary = await asyncio.to_thread(services.run_managed_metadata_all, automatic=True)
            # The one admitted GET returns; the existing after-read
            # cancellation checkpoint withholds its result and stops the pass.
            assert summary.filled == 0 and summary.stopped == 'cancelled'
            assert calls == ['/', '/ajax/user/extra', '/ajax/illust/100']
            entry = services.managed_metadata_entry('100')
            assert entry.state == 'pending' and entry.attempts == 0
    finally:
        services._metadata_auto = None
        await asyncio.to_thread(services.close)


def test_same_process_rate_stop_removes_automatic_next_time_from_status():
    from pixivvault_nicegui.ui.automation_dialog import summaries

    services = SimpleNamespace(
        managed_downloads=object(), managed_scheduler=None, managed_schedule_runner=None,
        _metadata_auto_seen=True, _metadata_run_lock=Lock(), _metadata_cancel_event=Event(),
        _metadata_auto=SimpleNamespace(next_run_display='later'), live_client=None)
    assert summaries(services)['metadata'].next == 'later'
    request_policy.record_request_rate_stop(429)
    stopped = summaries(services)['metadata']
    assert stopped.stopped and stopped.next is None
    assert 'アクセス制限' in stopped.state
