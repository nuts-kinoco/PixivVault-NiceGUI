import pytest
from types import SimpleNamespace
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.card_actions import CardActions


@pytest.mark.asyncio
async def test_explicit_save_refreshes_library_after_committed_job():
    job = SimpleNamespace(kind='pixiv-illust', job_id='job', attempt=1, state='done', result='outputs/receipt')
    refreshed = []
    async def refresh():
        refreshed.append(True)
    service = SimpleNamespace(ugoira=None, static_jobs=SimpleNamespace(retained_job=lambda _: job),
                              closing=False, refresh_library_snapshot=refresh)
    assert await ApplicationServices.wait_for_explicit_save(service, job)
    assert refreshed == [True]


@pytest.mark.asyncio
async def test_saved_receipt_returns_destination_and_refresh_failure_propagates(tmp_path):
    job = SimpleNamespace(kind='pixiv-illust', job_id='job', attempt=1, state='done', result='outputs/work/receipt.json')
    async def refresh():
        raise RuntimeError('refresh failed')
    service = SimpleNamespace(ugoira=None, static_jobs=SimpleNamespace(retained_job=lambda _: job),
                              managed_downloads=SimpleNamespace(root=tmp_path), closing=False, refresh_library_snapshot=refresh)
    with pytest.raises(RuntimeError, match='refresh failed'):
        await ApplicationServices.wait_for_explicit_save(service, job)
    async def success():
        pass
    service.refresh_library_snapshot = success
    assert await ApplicationServices.wait_for_explicit_save(service, job) == str(tmp_path / 'outputs' / 'work')


@pytest.mark.asyncio
async def test_save_notifies_view_and_reports_destination_or_refresh_failure(tmp_path):
    job = SimpleNamespace(kind='pixiv-illust', job_id='job', attempt=1, state='done', result='outputs/work/receipt.json')
    updated = []
    async def refresh():
        updated.append('snapshot')
    async def enqueue(*args, **kwargs):
        return job
    service = SimpleNamespace(ugoira=None, static_jobs=SimpleNamespace(retained_job=lambda _: job),
                              managed_downloads=SimpleNamespace(root=tmp_path), closing=False,
                              refresh_library_snapshot=refresh, save_explicit_work=enqueue,
                              _explicit_save_views=[SimpleNamespace(explicit_save_refreshed=lambda: updated.append('view'))])
    service.wait_for_explicit_save = lambda accepted: ApplicationServices.wait_for_explicit_save(service, accepted)
    messages = []
    actions = CardActions(service, messages.append, lambda: True)
    assert await actions.enqueue('123', wait_for_save=True)
    assert updated == ['snapshot', 'view']
    assert str(tmp_path / 'outputs' / 'work') in messages[-1]
    async def fail():
        raise RuntimeError('refresh failed')
    service.refresh_library_snapshot = fail
    assert not await actions.enqueue('123', wait_for_save=True)
    assert '更新を確認できません' in messages[-1]
