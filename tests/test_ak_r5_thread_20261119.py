import asyncio
import threading
from types import SimpleNamespace
import pytest
from pixivvault_nicegui.discovery_learning import DiscoveryLearningService
from z_learning_support_20261118 import FakeReader, candidate, seed_candidates


@pytest.mark.asyncio
async def test_service_snapshot_reads_images_on_owned_validation_worker(tmp_path):
    class Tagger:
        def current_fingerprint(self): return 'model'
        def try_current_fingerprint(self): return 'model'
        def predict_with_fingerprint(self, data): return 'model', [('local', .9)]
    threads = []
    def image(_):
        threads.append(threading.current_thread().name)
        return b'image'
    service = DiscoveryLearningService(tmp_path / 'discovery', FakeReader(), tagger=Tagger(),
        local_image=image, saved_works=lambda: (SimpleNamespace(work_id='1', tags=()),), saved_ids=lambda: ('1',))
    try:
        await asyncio.wrap_future(service.refresh_saved_seeds())
        threads.clear()
        await service.trend_snapshot()
        assert not threads  # Cached trend access performs no image reads.
        await asyncio.wrap_future(service.refresh_saved_seeds())
        assert threads and all(name.startswith('pv-local-tag-view') for name in threads)
    finally:
        service.close()


async def test_restore_reads_display_state_in_one_storage_submission(tmp_path, monkeypatch):
    service = DiscoveryLearningService(tmp_path / 'restore', FakeReader())
    seed_candidates(service, [candidate(1), candidate(2)])
    descriptions = await service.description_snapshot()
    records = service.candidate_records()
    trend = await service.trend_snapshot()
    submitted = []
    submit = service._submit

    def counted(fn, *args, **kwargs):
        submitted.append(fn)
        return submit(fn, *args, **kwargs)

    monkeypatch.setattr(service, '_submit', counted)
    try:
        assert await service.restore_display_snapshot() == (descriptions, records, trend)
        assert len(submitted) == 1
        assert service.reader.calls == []
    finally:
        service.close()


def test_accepting_candidate_reuses_other_artworks(tmp_path):
    service = DiscoveryLearningService(tmp_path / 'append', FakeReader())
    try:
        seed_candidates(service, [candidate(1), candidate(2)])
        first, second = service.artworks
        service._submit(service._accept_metadata, candidate(3)).result()
        assert service.artworks[0] is first and service.artworks[1] is second
        revised = dict(candidate(1), title='Updated', description='Description')
        service._submit(service._accept_metadata, revised).result()
        assert service.artworks[0].title == 'Updated'
        assert service.artworks[0].description == 'Description'
        assert service.artworks[1] is second
    finally:
        service.close()
