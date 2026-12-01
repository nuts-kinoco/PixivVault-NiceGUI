import asyncio
from threading import Event
from types import SimpleNamespace

import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize('inside_reader', [False, True])
async def test_initial_discovery_hands_presend_cancellation_to_current_view(tmp_path, monkeypatch, inside_reader):
    from pixivvault_nicegui import discovery_engine, discovery_learning
    from pixivvault_nicegui.discovery_learning import DiscoveryLearningService
    from pixivvault_nicegui.request_policy import request_checkpoint

    admitted, cancel, stopped, release = Event(), Event(), Event(), Event()
    active = True
    sends = []

    def search():
        if inside_reader:
            admitted.set()
            assert cancel.wait(5)
        request_checkpoint()
        sends.append('source')
        return []

    reader = SimpleNamespace(require_identity=lambda: '42', search_illusts=search)
    service = DiscoveryLearningService(tmp_path / 'discovery', reader, following=())

    def source(*, client, **_):
        if not inside_reader:
            admitted.set()
            assert cancel.wait(5)
        try:
            return client.search_illusts()
        finally:
            if not active and not sends and not stopped.is_set():
                stopped.set()
                assert release.wait(5)

    monkeypatch.setattr(discovery_learning, 'SOURCES', ('synthetic',))
    monkeypatch.setitem(discovery_engine.CANDIDATE_SOURCES, 'synthetic', source)
    first = asyncio.create_task(service.initialize_once(is_current=lambda: active))
    try:
        assert await asyncio.to_thread(admitted.wait, 5)
        active = False
        cancel.set()
        assert await asyncio.to_thread(stopped.wait, 5)
        second = asyncio.create_task(service.initialize_once())
        await asyncio.sleep(0)
        assert len(service._initial_claims) == 2
        assert sends == []
        release.set()
        batch = await second
        await first
        assert sends == ['source']
        assert batch.succeeded == ('synthetic',) and not batch.failed
        assert service.initial_load_status == 'complete'
        assert await service.initialize_once() is batch
    finally:
        cancel.set()
        release.set()
        await asyncio.to_thread(service.close)
