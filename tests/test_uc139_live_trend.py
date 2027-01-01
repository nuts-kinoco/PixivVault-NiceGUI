import asyncio
from types import SimpleNamespace

from pixivvault_nicegui.discovery_learning import DiscoveryLearningService
from z_learning_support_20261118 import FakeReader, open_discovery_view, settled


async def test_saved_judgments_update_trend_without_restart(tmp_path, monkeypatch):
    view, _, service, cleanup = await open_discovery_view(tmp_path, monkeypatch, count=24)
    try:
        for number in range(21):
            with view.client:
                view._on_loaded(SimpleNamespace(args=view._image_url))
                assert view.judge('like' if number % 5 else 'skip', dict(
                    work_id=view.state.current_artwork.work_id,
                    generation=view.state.generation, operation_id=f'vote-{number}'))
            await view._save_task
            snapshot = await service.trend_snapshot()
            assert snapshot['judged'] == number + 1
            assert view._trend_snapshot['judged'] == snapshot['judged']
            assert view._trend_snapshot['rows'] == snapshot['rows']
            assert snapshot['ready'] == (number + 1 >= 20)
        assert snapshot['rows']
        with view.client:
            view._undo(dict(work_id=view.state.current_artwork.work_id,
                            generation=view.state.generation, operation_id='undo'))
        await view._save_task
        assert view._trend_snapshot['judged'] == 20
        assert view._trend_snapshot['rows'] == (await service.trend_snapshot())['rows']
        with view.client:
            view.reload_storage()
        await settled(view)
        assert view._trend_snapshot['judged'] == 20
        assert view._trend_snapshot['rows'] == (await service.trend_snapshot())['rows']
    finally:
        await cleanup()
    reopened = DiscoveryLearningService(tmp_path / 'discovery', FakeReader(), following=(), saved_ids=())
    try:
        restored = await reopened.trend_snapshot()
        assert restored['judged'] == 20
        assert restored['rows'] == view._trend_snapshot['rows']
    finally:
        await asyncio.to_thread(reopened.close)


async def test_newer_vote_updates_trend_while_previous_ranking_is_pending(tmp_path, monkeypatch):
    view, _, service, cleanup = await open_discovery_view(tmp_path, monkeypatch, count=24)
    entered, release = asyncio.Event(), asyncio.Event()
    original = service.rank_pending
    calls = 0

    async def delayed_rank(*args):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await release.wait()
        return await original(*args)

    monkeypatch.setattr(service, 'rank_pending', delayed_rank)
    try:
        with view.client:
            view._on_loaded(SimpleNamespace(args=view._image_url))
            assert view.judge('like', dict(work_id=view.state.current_artwork.work_id,
                                          generation=view.state.generation, operation_id='first'))
        first = view._save_task
        await asyncio.wait_for(entered.wait(), 5)
        assert view._trend_snapshot['judged'] == 1
        with view.client:
            view.set_active(False)
            view.set_active(True)
        assert view._trend_snapshot['judged'] == 1
        with view.client:
            view._on_loaded(SimpleNamespace(args=view._image_url))
            assert view.judge('skip', dict(work_id=view.state.current_artwork.work_id,
                                          generation=view.state.generation, operation_id='second'))
        await view._save_task
        release.set()
        await first
        assert view._trend_snapshot['judged'] == 2
        assert view._trend_snapshot == await service.trend_snapshot()
    finally:
        release.set()
        await cleanup()


async def test_older_trend_read_cannot_overwrite_newer_vote(tmp_path, monkeypatch):
    view, _, service, cleanup = await open_discovery_view(tmp_path, monkeypatch, count=24)
    entered, release = asyncio.Event(), asyncio.Event()
    original = service.trend_snapshot
    calls = 0

    async def delayed_snapshot():
        nonlocal calls
        calls += 1
        result = await original()
        if calls == 1:
            entered.set()
            await release.wait()
        return result

    monkeypatch.setattr(service, 'trend_snapshot', delayed_snapshot)
    try:
        with view.client:
            view._on_loaded(SimpleNamespace(args=view._image_url))
            assert view.judge('like', dict(work_id=view.state.current_artwork.work_id,
                                          generation=view.state.generation, operation_id='first'))
        first = view._save_task
        await asyncio.wait_for(entered.wait(), 5)
        with view.client:
            view._on_loaded(SimpleNamespace(args=view._image_url))
            assert view.judge('skip', dict(work_id=view.state.current_artwork.work_id,
                                          generation=view.state.generation, operation_id='second'))
        await view._save_task
        release.set()
        await first
        assert view._trend_snapshot['judged'] == 2
        assert view._trend_snapshot == await original()
    finally:
        release.set()
        await cleanup()


async def test_reranking_keeps_current_card_undo_event_valid(tmp_path, monkeypatch):
    view, _, service, cleanup = await open_discovery_view(tmp_path, monkeypatch, count=24)
    entered, release = asyncio.Event(), asyncio.Event()
    original = service.rank_pending

    async def delayed_rank(*args):
        entered.set()
        await release.wait()
        return await original(*args)

    monkeypatch.setattr(service, 'rank_pending', delayed_rank)
    try:
        with view.client:
            view._on_loaded(SimpleNamespace(args=view._image_url))
            assert view.judge('like', dict(work_id=view.state.current_artwork.work_id,
                                          generation=view.state.generation, operation_id='first'))
        first = view._save_task
        await asyncio.wait_for(entered.wait(), 5)
        payload = dict(work_id=view.state.current_artwork.work_id,
                       generation=view.state.generation, operation_id='undo')
        release.set()
        await first
        with view.client:
            view._undo(payload)
        assert view._save_task is not first
        await view._save_task
        assert (await service.trend_snapshot())['judged'] == 0
    finally:
        release.set()
        await cleanup()


async def test_rerank_failure_after_next_image_load_shows_notice(tmp_path, monkeypatch):
    view, _, service, cleanup = await open_discovery_view(tmp_path, monkeypatch, count=4)
    entered, release = asyncio.Event(), asyncio.Event()

    async def failed_rank(*args):
        entered.set()
        await release.wait()
        raise OSError('synthetic ranking failure')

    monkeypatch.setattr(service, 'rank_pending', failed_rank)
    try:
        with view.client:
            view._on_loaded(SimpleNamespace(args=view._image_url))
            assert view.judge('like', dict(work_id=view.state.current_artwork.work_id,
                                          generation=view.state.generation, operation_id='first'))
        await asyncio.wait_for(entered.wait(), 5)
        with view.client:
            view._on_loaded(SimpleNamespace(args=view._image_url))
        release.set()
        await view._save_task
        assert view.status.text == '判定は保存済みです。候補の並び替えを更新できませんでした。'
    finally:
        release.set()
        await cleanup()
