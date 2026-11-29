import asyncio
import threading
import pytest

from z_learning_support_20261118 import open_discovery_view


@pytest.mark.asyncio
async def test_review_details_progress_concurrently_and_ignore_closed_review(tmp_path, monkeypatch):
    entered = [threading.Event(), threading.Event()]
    release = threading.Event()

    def get_work(wid):
        entered[int(wid) - 1].set()
        assert release.wait(5)
        return {'id': wid, 'title': 'synthetic'}

    view, services, discovery, cleanup = await open_discovery_view(tmp_path, monkeypatch, route='/_p9c_review')
    monkeypatch.setattr(discovery.reader, 'get_discovery_work', get_work)
    view.active = view._review_open = True
    view._review_epoch = 1
    view._review_rows = ({'work_id': '1'}, {'work_id': '2'})
    view._review_detail_pending = {'1', '2'}
    view._review_detail_failed = set()
    view._review_detail_titles = {}
    view._discovery_image_ids = {'1', '2'}
    view._render_review = lambda: None
    tasks = [asyncio.create_task(view._review_fetch_detail(wid)) for wid in ('1', '2')]
    try:
        assert await asyncio.to_thread(entered[0].wait, 2)
        assert await asyncio.to_thread(entered[1].wait, 0.5)
        view._review_epoch += 1
    finally:
        release.set()
        await asyncio.gather(*tasks)
        await cleanup()
    assert view._review_detail_titles == {}
