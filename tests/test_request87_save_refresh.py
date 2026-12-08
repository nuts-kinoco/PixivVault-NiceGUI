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
async def test_saved_receipt_returns_destination_despite_refresh_failure(tmp_path):
    job = SimpleNamespace(kind='pixiv-illust', job_id='job', attempt=1, state='done', result='outputs/work/receipt.json')
    async def refresh():
        raise RuntimeError('refresh failed')
    service = SimpleNamespace(ugoira=None, static_jobs=SimpleNamespace(retained_job=lambda _: job),
                              managed_downloads=SimpleNamespace(root=tmp_path), closing=False, refresh_library_snapshot=refresh)
    assert await ApplicationServices.wait_for_explicit_save(service, job) == str(tmp_path / 'outputs' / 'work')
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
    assert await actions.enqueue('123', wait_for_save=True)
    assert str(tmp_path / 'outputs' / 'work') in messages[-1]


@pytest.mark.asyncio
async def test_one_broken_view_does_not_hide_success_or_block_other_views(tmp_path):
    job = SimpleNamespace(kind='pixiv-illust', job_id='job', attempt=1, state='done', result='work/receipt.json')
    updated = []
    def broken():
        raise RuntimeError('view closed')
    async def refresh():
        raise RuntimeError('snapshot unavailable')
    service = SimpleNamespace(ugoira=None, static_jobs=SimpleNamespace(retained_job=lambda _: job),
        managed_downloads=SimpleNamespace(root=tmp_path), closing=False, refresh_library_snapshot=refresh,
        _explicit_save_views=[SimpleNamespace(explicit_save_refreshed=broken),
                              SimpleNamespace(explicit_save_refreshed=lambda: updated.append(True))])
    assert await ApplicationServices.wait_for_explicit_save(service, job) == str(tmp_path / 'work')
    assert updated == [True]


@pytest.mark.asyncio
async def test_ugoira_saved_path_is_logical_and_real_view_refreshes(tmp_path):
    import asyncio
    from weakref import WeakSet
    from nicegui import Client, ui
    from pixivvault_nicegui.fs_paths import native_io_path
    from pixivvault_nicegui.ui.ugoira_view import UgoiraLibraryView
    job = SimpleNamespace(kind='ugoira-gif', job_id='job', attempt=1, state='done', result='work/receipt.json')
    entries = []
    ugoira = SimpleNamespace(root=native_io_path(tmp_path), jobs=SimpleNamespace(retained_job=lambda _: job),
                             library=lambda: tuple(entries))
    async def snapshot(): pass
    service = SimpleNamespace(ugoira=ugoira, closing=False, refresh_library_snapshot=snapshot, _explicit_save_views=WeakSet())
    client = Client(ui.page('/_request87_ugoira'))
    try:
        with client:
            view = UgoiraLibraryView(service)
            view.set_active(True)
            await asyncio.sleep(.1)
            entries.append(dict(spec=dict(title='sample', output='gif', work_id='123'), actual_output='gif'))
            result = await ApplicationServices.wait_for_explicit_save(service, job)
            await asyncio.sleep(.1)
            assert result == str(tmp_path / 'work')
            assert len(view.entries) == 1
            view.close()
    finally:
        client.delete()
