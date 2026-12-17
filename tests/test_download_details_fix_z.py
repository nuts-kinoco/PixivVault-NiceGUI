"""Headless regressions at the download detail and queue entry points."""

import asyncio
import json
from threading import Event
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from nicegui import Client, core, ui
from nicegui.app.app import State

from pixivvault_nicegui.author_download import AuthorTarget, Difference
from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui.job_service import JobService
from pixivvault_nicegui.managed_novel_jobs import KIND as NOVEL_JOB_KIND
from pixivvault_nicegui.media_jobs import MediaJobs
from pixivvault_nicegui.pixiv_read_client import LivePixivReadClient
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ugoira_practical import PinnedUgoiraSource, PracticalUgoiraJobs
from pixivvault_nicegui.ui.download_status_details import DownloadStatusDetails
from pixivvault_nicegui.ui.managed_download_view import ManagedDownloadView
from pixivvault_nicegui.ui.ugoira_view import UgoiraDownloadView


async def eventually(check):
    async with asyncio.timeout(2):
        while not check():
            await asyncio.sleep(0.01)


@pytest.mark.parametrize(('given_author', 'remote_author', 'remote_work', 'accepted'), [
    ('', '91', '123', True),
    ('91', '91', '123', True),
    ('92', '91', '123', False),
    ('', '0', '123', False),
    ('', '91', '124', False),
])
async def test_ugoira_confirmation_pins_verified_author(
        tmp_path, given_author, remote_author, remote_work, accepted):
    paths = []

    def transport(request, *_):
        path = urlsplit(request.full_url).path
        paths.append(path)
        if path == '/':
            return b'<meta id="meta-global-data" content=\'{"userData":{"id":"99"}}\'>'
        if path == '/ajax/user/extra':
            body = {'userId': '99'}
        elif path == '/ajax/illust/123':
            body = dict(id=remote_work, userId=remote_author, illustType=2,
                        title='Animation', userName='Artist')
        elif path == '/ajax/illust/123/ugoira_meta':
            body = dict(originalSrc='https://i.pximg.net/img-zip-ugoira/offline/123_ugoira.zip',
                        frames=[{'file': '000000.png', 'delay': 40}])
        else:
            pytest.fail(f'unexpected request path: {path}')
        return json.dumps({'error': False, 'body': body}).encode()

    cookies = tmp_path / 'test-cookie.txt'
    cookies.write_text('# Netscape HTTP Cookie File\n'
                       '.pixiv.net\tTRUE\t/\tTRUE\t4102444800\tPHPSESSID\t99_fixture\n',
                       encoding='utf-8')
    reader = LivePixivReadClient(cookies, transport=transport)
    owner = PracticalUgoiraJobs(tmp_path / 'ugoira', PinnedUgoiraSource(reader))
    client = Client(ui.page('/_fix_z_ugoira'))
    try:
        with client:
            service = SimpleNamespace(ugoira=owner, live_client=reader, closing=False,
                                      enqueue_ugoira_selection=owner.enqueue_selection)
            for name in ('_save_read_scope', 'preview_ugoira_save'):
                setattr(service, name, getattr(ApplicationServices, name).__get__(service))
            view = UgoiraDownloadView(service, navigate=lambda _: None)
            view.work.set_value('123')
            view.author.set_value(given_author)
            await view.lookup()
            expected = ['/', '/ajax/user/extra', '/ajax/illust/123']
            if accepted:
                assert view.selection.spec['author_id'] == '91'
                assert view.submit_button.enabled
                assert not owner.jobs.snapshot()
                expected.append('/ajax/illust/123/ugoira_meta')
            else:
                assert view.selection is None
                assert not view.submit_button.enabled
            assert paths == expected
            if accepted and not given_author:
                # A changed author after preview must fail at the detail read
                # on the real save path, before any archive request can run.
                remote_author = '92'
                await view.submit()
                await eventually(lambda: any(job.state == 'error' for job in owner.jobs.snapshot()))
                assert paths == expected + ['/ajax/illust/123']
    finally:
        client.delete()
        owner.close()


MEDIA_KINDS = ('pixiv-illust', NOVEL_JOB_KIND, 'ugoira-gif')


@pytest.mark.parametrize('kind', MEDIA_KINDS)
@pytest.mark.parametrize('terminal', ['done', 'error', 'stopped'])
async def test_details_refreshes_after_media_job_finishes(monkeypatch, kind, terminal):
    release = Event()

    def run_job(_job, context):
        assert release.wait(5)
        context.checkpoint()
        if terminal == 'error':
            raise ValueError('test runner failed')
        return 'test completed'

    async def connected():
        pass

    owners = {key: JobService(run_job) for key in MEDIA_KINDS}
    jobs = MediaJobs(*owners.values())
    client = Client(ui.page('/_fix_z_status'))
    # Run the client timer on this loop without starting a server or a browser.
    monkeypatch.setattr(core.app, '_state', State.STARTED)
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    monkeypatch.setattr(client, 'connected', connected)
    monkeypatch.setattr(DownloadStatusDetails, 'REFRESH_INTERVAL_SECONDS', 0.01, raising=False)
    try:
        job = owners[kind].enqueue(kind, '123')
        await eventually(lambda: jobs.snapshot()[0].state == 'running')
        with client:
            service = SimpleNamespace(managed_downloads=object(), jobs=jobs,
                                      download_candidates=lambda: ())
            view = ManagedDownloadView(service)
            view.set_active(False)
            view.set_active(True)
            assert view.details.state_label.text == '進行中 1件'
            if terminal == 'stopped':
                assert jobs.control(job.job_id, 'stop')
            release.set()
            await eventually(lambda: jobs.snapshot()[0].state == terminal)
            await eventually(lambda: view.details.state_label.text == '進行中 0件')
            label = {'done': '完了', 'error': 'エラー', 'stopped': '停止'}[terminal]
            assert view.details.queue_label.text == f'キュー：{label} 1件'
    finally:
        release.set()
        client.delete()
        for owner in owners.values():
            owner.close()


@pytest.mark.parametrize('remove_all', [False, True], ids=['remove-one', 'clear-authors'])
async def test_deselected_author_never_reaches_download_execution(tmp_path, monkeypatch, remove_all):
    authors = (AuthorTarget('91', 'Artist A', 'follow'), AuthorTarget('92', 'Artist B', 'follow'))
    records = {work_id: RemoteBookmark(work_id, 'illustration', 'show', work_id, author_id,
                                       'Artist', (), '', '', 1, 0, 0)
               for work_id, author_id in (('101', '91'), ('102', '92'), ('103', '91'))}
    executed = []

    async def lookup_author(author_id, **_):
        work_id = {'91': '101', '92': '102'}[author_id]
        return (({'id': work_id}, Difference.NEW),)

    async def lookup_artwork(work_id, **_):
        return records[work_id]

    def run_job(job, _context):
        executed.append(job.target_id)
        return 'test completed'

    services = ApplicationServices(live_client=SimpleNamespace(close=lambda: None),
                                   pixiv_download_root=tmp_path / 'downloads')
    monkeypatch.setattr(services, 'lookup_managed_author', lookup_author)
    monkeypatch.setattr(services, 'lookup_managed_work_id', lookup_artwork)
    monkeypatch.setattr(services, 'snapshot_author_saved_works', None)
    monkeypatch.setattr(services.static_jobs, '_runner', run_job)
    client = Client(ui.page('/_fix_z_reselect'))
    try:
        with client:
            # An independent direct selection can belong to the same artist.
            view = ManagedDownloadView(services)
            manual = records['103']
            services.remember_managed_work_id(view._owner, manual)
            view.records[manual.work_id] = manual
            view.select(manual.work_id, True)
            view.follow_authors = authors
            view._follow_pick('91', view.epoch, view.follow_render_generation)
            assert await view.fetch_author_differences()
            assert view.selection_count.text == '対象 2 件'
            if remove_all:
                assert view._clear_follow_selection()
            else:
                view._remove_author('91', view.epoch, view.author_revision)
            count_after_removal = view.selection_count.text
            view._follow_pick('92', view.epoch, view.follow_render_generation)
            assert await view.fetch_author_differences()
            count_before_submit = view.selection_count.text
            await view._submit_event(SimpleNamespace(args={
                'epoch': str(view.epoch), 'selectionRevision': str(view.selection_revision),
            }))
            await eventually(lambda: all(job.state == 'done' for job in services.jobs.snapshot()))
            assert executed == ['103', '102']
            assert {job.target_id for job in services.jobs.snapshot()} == {'102', '103'}
            assert count_after_removal == '対象 1 件'
            assert count_before_submit == '対象 2 件'
            assert '101' not in view.records
            assert all(record.work_id != '101'
                       for record in services.download_candidates(owner=view._owner))
    finally:
        client.delete()
        services.close()
