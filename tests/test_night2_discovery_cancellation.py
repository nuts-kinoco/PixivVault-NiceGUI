from types import SimpleNamespace

import pytest

from pixivvault_nicegui import discovery_engine
from pixivvault_nicegui.discovery_learning import DiscoveryLearningService
from pixivvault_nicegui.request_policy import request_checkpoint


def test_discovery_stops_between_sends_inside_one_source(tmp_path, monkeypatch):
    active = True
    sent = []

    class Reader:
        def require_identity(self):
            sent.append("identity")
            return "42"

        def search_illusts(self, *_args, **_kwargs):
            nonlocal active
            request_checkpoint()
            sent.append("page 1")
            active = False
            request_checkpoint()
            sent.append("page 2")
            return []

    def acquire(**kwargs):
        with pytest.raises(RuntimeError, match="discovery acquisition stopped"):
            kwargs["client"].search_illusts("synthetic")
        return SimpleNamespace(items=(), ok=(), failed=())

    monkeypatch.setattr(discovery_engine, "get_next_batch", acquire)
    service = DiscoveryLearningService(tmp_path / "discovery", Reader(), following=())
    try:
        service._submit(lambda: service._fetch_candidates((), is_current=lambda: active)).result(5)
        assert sent == ["identity", "page 1"]
    finally:
        service.close()


def test_discovery_does_not_verify_identity_after_claim_expires(tmp_path, monkeypatch):
    active = True
    sent = []
    reader = SimpleNamespace(require_identity=lambda: sent.append("identity") or "42")
    service = DiscoveryLearningService(tmp_path / "discovery", reader, following=())
    open_database = service._database

    def database():
        nonlocal active
        value = open_database()
        active = False
        return value

    monkeypatch.setattr(service, "_database", database)
    monkeypatch.setattr(discovery_engine, "get_next_batch",
                        lambda **_: SimpleNamespace(items=(), ok=(), failed=()))
    try:
        assert service._submit(lambda: service._fetch_candidates((), is_current=lambda: active)).result(5) is None
        assert sent == []
    finally:
        service.close()


@pytest.mark.asyncio
async def test_new_view_recovers_candidate_fetch_abandoned_by_old_view(tmp_path, monkeypatch):
    import asyncio
    from threading import Event

    sent = []
    reader = SimpleNamespace(require_identity=lambda: sent.append("identity") or "42")
    service = DiscoveryLearningService(tmp_path / "discovery", reader, following=())
    monkeypatch.setattr(discovery_engine, "get_next_batch",
                        lambda **_: SimpleNamespace(items=(), ok=(), failed=()))
    abandoned, release = Event(), Event()
    joined = asyncio.Event()
    original_fetch = service._fetch_claimed
    original_wait = service._wait
    active = False

    def fetch(excluded):
        result = original_fetch(excluded)
        if result is None and not abandoned.is_set():
            abandoned.set()
            assert release.wait(5)
        return result

    async def wait(future):
        if active:
            joined.set()
        return await original_wait(future)

    monkeypatch.setattr(service, "_fetch_claimed", fetch)
    monkeypatch.setattr(service, "_wait", wait)
    first = asyncio.create_task(service.fetch_candidates(is_current=lambda: False))
    try:
        assert await asyncio.to_thread(abandoned.wait, 5)
        active = True
        second = asyncio.create_task(service.fetch_candidates(is_current=lambda: active))
        await asyncio.wait_for(joined.wait(), timeout=5)
        release.set()
        assert await first is None
        assert await second is not None
        assert sent == ["identity"]
    finally:
        release.set()
        await asyncio.to_thread(service.close)


@pytest.mark.asyncio
async def test_new_view_restarts_initial_load_if_previous_claim_was_abandoned(tmp_path, monkeypatch):
    import asyncio

    sent = []
    reader = SimpleNamespace(require_identity=lambda: sent.append("identity") or "42")
    service = DiscoveryLearningService(tmp_path / "discovery", reader, following=())
    monkeypatch.setattr(discovery_engine, "get_next_batch",
                        lambda **_: SimpleNamespace(items=(), ok=(), failed=()))
    abandoned, release = asyncio.Event(), asyncio.Event()
    original_worker = service._initialize_worker

    async def worker(callback):
        result = await original_worker(callback)
        if result is None:
            abandoned.set()
            await release.wait()
        return result

    monkeypatch.setattr(service, "_initialize_worker", worker)
    first = asyncio.create_task(service.initialize_once(is_current=lambda: False))
    try:
        await asyncio.wait_for(abandoned.wait(), timeout=5)
        second = asyncio.create_task(service.initialize_once(is_current=lambda: True))
        await asyncio.sleep(0)
        release.set()
        assert await first is None
        assert await second is not None
        assert sent == ["identity"]
    finally:
        release.set()
        await asyncio.to_thread(service.close)
