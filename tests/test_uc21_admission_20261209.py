import asyncio
import logging
from dataclasses import replace
from threading import Event
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from pixivvault_nicegui.services import ApplicationServices
from test_managed_download_services import FakeSource


@pytest.mark.asyncio
async def test_orphan_and_eight_operations_allow_five_page_bookmark(tmp_path):
    source = FakeSource()
    source.gate = Event()
    services = ApplicationServices(live_client=source, pixiv_download_root=tmp_path / 'managed')
    try:
        await services.refresh_bookmark_cache()
        original = services.download_candidates()[0]
        for number in range(8):
            await asyncio.to_thread(services.enqueue_managed_download, original, f'existing-{number}')
        record = replace(original, remote_id='204', page_count=5)
        services._managed_requests.store('orphan', record)
        assert len(services.static_jobs.accepted_operations()) == 8
        # Register the selected record through the real owner admission path.
        owner = 'a' * 32
        services.remember_managed_work_id(owner, record)
        job = await asyncio.to_thread(services.enqueue_managed_download, record, 'orphan', owner=owner)
        assert job.target_id == record.work_id
        assert len(services.static_jobs.accepted_operations()) == 9
    finally:
        source.gate.set()
        await asyncio.to_thread(services.close)


@pytest.mark.asyncio
async def test_enqueue_failure_records_safe_stage_and_type(tmp_path, monkeypatch, caplog):
    source = FakeSource()
    services = ApplicationServices(live_client=source, pixiv_download_root=tmp_path / 'managed')
    try:
        await services.refresh_bookmark_cache()
        record = services.download_candidates()[0]
        def fail(*args, **kwargs):
            raise OSError('sensitive synthetic message')
        monkeypatch.setattr(services.static_jobs, 'enqueue', fail)
        with caplog.at_level(logging.WARNING), pytest.raises(OSError):
            await asyncio.to_thread(services.enqueue_managed_download, record, 'orphan')
        assert 'stage=enqueue' in caplog.text and 'type=OSError' in caplog.text
        assert 'sensitive synthetic message' not in caplog.text
    finally:
        await asyncio.to_thread(services.close)


@pytest.mark.parametrize('stage', ['capacity', 'work_lock', 'source', 'candidate', 'conflict'])
@pytest.mark.asyncio
async def test_pre_admission_failure_logs_stage_without_private_text(tmp_path, monkeypatch, caplog, stage):
    source = FakeSource()
    source.gate = Event()
    services = ApplicationServices(live_client=source, pixiv_download_root=tmp_path / 'managed')
    try:
        await services.refresh_bookmark_cache()
        record = services.download_candidates()[0]
        def fail(*args, **kwargs):
            raise RuntimeError('sensitive synthetic message')
        if stage == 'capacity':
            monkeypatch.setattr(services, '_assert_media_capacity', fail)
        elif stage == 'work_lock':
            @contextmanager
            def rejected(_):
                fail()
                yield
            monkeypatch.setattr(services.managed_downloads, 'work_lock', rejected)
        elif stage == 'source':
            services.legacy_author_bridge = SimpleNamespace(assert_source_unchanged=fail)
        elif stage == 'candidate':
            monkeypatch.setattr(services, 'bookmark_download_candidates', lambda: ())
        else:
            await asyncio.to_thread(services.enqueue_managed_download, record, 'previous')
            monkeypatch.setattr(services._managed_requests, 'equivalent', lambda *_: False)
        with caplog.at_level(logging.WARNING), pytest.raises((RuntimeError, ValueError)):
            await asyncio.to_thread(services.enqueue_managed_download, record, 'next')
        assert f'stage={stage}' in caplog.text
        assert 'sensitive synthetic message' not in caplog.text
    finally:
        services.legacy_author_bridge = None
        source.gate.set()
        await asyncio.to_thread(services.close)
