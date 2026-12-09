import asyncio
import json
from threading import Event, Thread

import pytest

from pixivvault_nicegui.discovery_summary_fetch import fetch_summary, SummaryFetchFailed
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateBusy, ManagedNetworkStopGate, ManagedNetworkStopped
from pixivvault_nicegui.managed_network_stop_reader import create_exact_managed_read_client
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected
from pixivvault_nicegui.services import ApplicationServices
from test_managed_download_services import FakeSource


def _cookie(tmp_path):
    path = tmp_path / 'synthetic-cookie.txt'
    path.write_text('# Netscape HTTP Cookie File\n.pixiv.net\tTRUE\t/\tTRUE\t4102444800\tPHPSESSID\t1_fake\n', encoding='ascii')
    return path


@pytest.mark.parametrize('status', [None, 401, 403, 429])
def test_summary_waits_for_real_gate_and_honours_stop(tmp_path, status):
    gate = ManagedNetworkStopGate(tmp_path / 'stop.sqlite')
    entered, release, done = Event(), Event(), Event()
    sent, results = [], []
    def holder():
        try:
            with gate.request():
                entered.set()
                assert release.wait(4)
                if status:
                    raise HTTPStatusRejected(status)
        except HTTPStatusRejected:
            pass
    def transport(*_):
        sent.append(True)
        return json.dumps({'error': False, 'body': {'id': '1', 'userId': '2', 'description': 'synthetic'}}).encode()
    reader = create_exact_managed_read_client(_cookie(tmp_path), gate, transport=transport)
    reader._verified_identity = '1'
    def fetch():
        try:
            results.append(fetch_summary(reader, '1', '2'))
        except SummaryFetchFailed:
            results.append('failed')
        finally:
            done.set()
    a, b = Thread(target=holder), Thread(target=fetch)
    a.start()
    try:
        assert entered.wait(2)
        b.start()
        assert not done.wait(.8)
        release.set()
        assert done.wait(3)
        assert results == (['failed'] if status else ['synthetic'])
        assert sent == ([] if status else [True])
    finally:
        release.set()
        a.join(5)
        if b.ident is not None:
            b.join(5)
        reader.close()
    assert not a.is_alive() and not b.is_alive()


@pytest.mark.asyncio
async def test_bookmark_precheck_waits_for_real_gate(tmp_path):
    gate = ManagedNetworkStopGate(tmp_path / 'stop.sqlite')
    entered, release = Event(), Event()
    def holder():
        with gate.request():
            entered.set()
            assert release.wait(4)
    thread = Thread(target=holder)
    services = ApplicationServices(live_client=FakeSource(), pixiv_download_root=tmp_path / 'managed')
    services.managed_network_stop = gate
    task = None
    thread.start()
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        task = asyncio.create_task(services.refresh_bookmark_cache_with_progress(checkpoint=lambda: None, progress=lambda _: None))
        await asyncio.sleep(.8)
        assert not task.done()
        release.set()
        await asyncio.wait_for(task, 4)
    finally:
        release.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await asyncio.to_thread(thread.join, 5)
        await asyncio.to_thread(services.close)
    assert not thread.is_alive()


def test_summary_gate_wait_stops_at_deadline(tmp_path, monkeypatch, caplog):
    from pixivvault_nicegui import request_policy
    monkeypatch.setattr(request_policy, 'EXPLICIT_GATE_WAIT_SECONDS', .2)
    gate = ManagedNetworkStopGate(tmp_path / 'stop.sqlite')
    entered, release = Event(), Event()
    sent = []
    def holder():
        with gate.request():
            entered.set()
            assert release.wait(3)
    thread = Thread(target=holder)
    reader = create_exact_managed_read_client(_cookie(tmp_path), gate, transport=lambda *_: sent.append(True))
    reader._verified_identity = '1'
    thread.start()
    try:
        assert entered.wait(2)
        with pytest.raises(SummaryFetchFailed):
            fetch_summary(reader, '1', '2')
        assert 'type=ReadDeadlineExceeded' in caplog.text
        assert not sent and not release.is_set()
    finally:
        release.set()
        thread.join(4)
        reader.close()
    assert not thread.is_alive()


def test_regular_managed_get_still_fails_closed_on_contention(tmp_path):
    import time
    gate = ManagedNetworkStopGate(tmp_path / 'stop.sqlite')
    entered, release = Event(), Event()
    sent = []
    def holder():
        with gate.request():
            entered.set()
            assert release.wait(3)
    thread = Thread(target=holder)
    reader = create_exact_managed_read_client(_cookie(tmp_path), gate, transport=lambda *_: sent.append(True))
    thread.start()
    try:
        assert entered.wait(2)
        start = time.monotonic()
        with pytest.raises(ManagedNetworkGateBusy):
            reader._get_once('image', 'https://i.pximg.net/synthetic.png', deadline=start + 3)
        assert time.monotonic() - start < 1.8 and not sent
    finally:
        release.set()
        thread.join(4)
        reader.close()
    assert not thread.is_alive()


@pytest.mark.asyncio
async def test_bookmark_precheck_can_be_interrupted_during_gate_wait(tmp_path):
    from pixivvault_nicegui.job_service import JobCancelled
    gate = ManagedNetworkStopGate(tmp_path / 'stop.sqlite')
    entered, release, cancelled = Event(), Event(), Event()
    def holder():
        with gate.request():
            entered.set()
            assert release.wait(4)
    thread = Thread(target=holder)
    source = FakeSource()
    services = ApplicationServices(live_client=source, pixiv_download_root=tmp_path / 'managed')
    services.managed_network_stop = gate
    def checkpoint():
        if cancelled.is_set():
            raise JobCancelled()
    thread.start()
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        task = asyncio.create_task(services.refresh_bookmark_cache_with_progress(checkpoint=checkpoint, progress=lambda _: None))
        await asyncio.sleep(.15)
        cancelled.set()
        with pytest.raises(JobCancelled):
            await asyncio.wait_for(task, 1)
        assert not source.calls and not release.is_set()
    finally:
        release.set()
        await asyncio.to_thread(thread.join, 5)
        await asyncio.to_thread(services.close)
    assert not thread.is_alive()


@pytest.mark.asyncio
async def test_bookmark_waiter_does_not_send_after_stop(tmp_path):
    gate = ManagedNetworkStopGate(tmp_path / 'stop.sqlite')
    entered, release = Event(), Event()
    def holder():
        try:
            with gate.request():
                entered.set()
                assert release.wait(4)
                raise HTTPStatusRejected(429)
        except HTTPStatusRejected:
            pass
    thread = Thread(target=holder)
    source = FakeSource()
    services = ApplicationServices(live_client=source, pixiv_download_root=tmp_path / 'managed')
    services.managed_network_stop = gate
    thread.start()
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        task = asyncio.create_task(services.refresh_bookmark_cache_with_progress(checkpoint=lambda: None, progress=lambda _: None))
        await asyncio.sleep(.7)
        assert not task.done()
        release.set()
        with pytest.raises(ManagedNetworkStopped) as caught:
            await asyncio.wait_for(task, 3)
        assert caught.value.status_code == 429 and not source.calls
    finally:
        release.set()
        await asyncio.to_thread(thread.join, 5)
        await asyncio.to_thread(services.close)
    assert not thread.is_alive()
