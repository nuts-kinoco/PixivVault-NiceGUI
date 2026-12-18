"""Offline regression for saving an original image larger than 20 MiB."""
import hashlib
import io
import time
from email.message import Message

from pixivvault_nicegui.job_service import JobService
from pixivvault_nicegui.managed_download_catalog import build_managed_library
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopGate
from pixivvault_nicegui.managed_network_stop_reader import create_exact_managed_read_client
from pixivvault_nicegui.pixiv_read_client import _read_bounded_body
from test_managed_network_stop_exact_reader import _cookie

from test_managed_downloads import Context, Job, create, png


def test_original_larger_than_20_mib_is_saved(tmp_path):
    runner, client = create(tmp_path)
    client.payload = png() + b'\0' * (25 * 1024 * 1024)
    gate = ManagedNetworkStopGate(tmp_path / 'gate.sqlite')
    reader = create_exact_managed_read_client(
        _cookie(tmp_path), gate, transport=lambda request, timeout, limit, deadline: client.payload)
    client.get_image_bytes = reader.get_image_bytes
    try:
        relative = runner.run(Job(), Context())
        _, receipt, digest = runner.saved_receipts()[0]
        assert receipt['files'][0]['bytes'] == len(client.payload)
        assert receipt['files'][0]['sha256'] == hashlib.sha256(client.payload).hexdigest()
        assert runner.read_saved_page(relative, 0, digest) == client.payload
        runner._receipt_cache.clear()
        assert runner.saved_receipts()[0][1] == receipt
        _, catalog, _ = build_managed_library(runner)
        try:
            assert catalog.get_fresh('123', 0, 'view').data == client.payload
            assert catalog.get_fresh('123', 0, 'original').data == client.payload
        finally:
            catalog.close()
        assert not gate.snapshot().blocked
    finally:
        runner.close()
        reader.close()


def test_over_256_mib_fails_one_job_without_stopping_gate(tmp_path):
    gate = ManagedNetworkStopGate(tmp_path / 'gate.sqlite')
    calls = []

    def transport(request, timeout, limit, deadline):
        calls.append(limit)
        headers = Message()
        if len(calls) == 1:
            headers['Content-Length'] = str(256 * 1024 * 1024 + 1)
            return _read_bounded_body(io.BytesIO(), headers, request, limit, deadline, None)
        return png()

    reader = create_exact_managed_read_client(_cookie(tmp_path), gate, transport=transport)
    service = JobService(lambda job, context: (
        reader._get_once('image', 'https://i.pximg.net/generated.png',
                         deadline=time.monotonic() + 10) and 'saved'))
    try:
        first = service.enqueue('pixiv-illust', '123')
        second = service.enqueue('pixiv-illust', '124')
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            jobs = {job.job_id: job for job in service.snapshot()}
            if all(jobs[item.job_id].state in ('done', 'error') for item in (first, second)):
                break
            time.sleep(.02)
        assert calls == [256 * 1024 * 1024] * 2
        assert (jobs[first.job_id].state, jobs[first.job_id].error_code) == ('error', 'response_too_large')
        assert jobs[second.job_id].state == 'done'
        assert not gate.snapshot().blocked
    finally:
        service.close()
        reader.close()
