"""Original filtered batch through the real reader, queues and isolated storage."""

import asyncio
from http.cookiejar import CookieJar
import json
import sqlite3
from threading import RLock
from time import monotonic
from urllib.parse import urlsplit

from nicegui import Client, ui
import pytest

from pixivvault_nicegui.managed_novel_jobs import PinnedNovelSource
from pixivvault_nicegui.managed_network_stop_shared_scope import _SealedOwnerTransport
from pixivvault_nicegui.managed_network_stop_transport import ManagedNetworkStopTransport
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected, LivePixivReadClient
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ugoira_fixtures import FixtureUgoiraReader
from pixivvault_nicegui.ugoira_practical import PinnedUgoiraSource
from pixivvault_nicegui.ui import failed_records_view
from stage5_generated_shared_owner import generated_shared_scope
from test_managed_download_services import png
from test_r9_novel_preferences_retry import terminal


class GeneratedTransport:
    def __init__(self):
        self.calls = []
        self.animation = FixtureUgoiraReader()
        self.images = png('purple')
        self.missing = set()
        self.unavailable = set()

    def __call__(self, request, *_):
        assert request.get_method() == 'GET' and not request.has_header('Cookie')
        path = urlsplit(request.full_url).path
        self.calls.append(path)
        if path in self.missing:
            raise HTTPStatusRejected(404)
        if path in self.unavailable:
            raise HTTPStatusRejected(503)
        if path == '/':
            return b'<meta id="meta-global-data" content=\'{"userData":{"id":"99"}}\'>'
        if path == '/ajax/user/extra':
            return b'{"error":false,"body":{"userId":"99"}}'
        if path.startswith('/img-original/'):
            return self.images
        if path.startswith('/img-zip-ugoira/'):
            wid = path.rsplit('/', 1)[-1].split('_')[0]
            return self.animation.get_ugoira_archive(self.animation.get_ugoira_manifest(wid))
        route, wid, *suffix = path.split('/')[2:]
        if route == 'novel':
            body = dict(id=wid, userId='91', userName='Synthetic', title=f'Novel {wid}',
                        content='Synthetic offline text')
        elif suffix == ['pages']:
            body = [{'urls': {'original': 'https://i.pximg.net/img-original/img/'
                              f'2026/10/01/12/00/00/{wid}_p0.png'}}]
        elif suffix == ['ugoira_meta']:
            manifest = self.animation.get_ugoira_manifest(wid)
            body = dict(originalSrc=manifest.archive_url,
                        frames=[dict(file=f.filename, delay=f.delay_ms) for f in manifest.frames])
        else:
            art_type = 2 if wid in ('123', '124') else int(wid == '202')
            body = dict(id=wid, userId='91', userName='Synthetic', title=f'Artwork {wid}',
                        illustType=art_type, pageCount=1, tags={'tags': []}, urls={})
        return json.dumps(dict(error=False, body=body)).encode()


def isolated_service(tmp_path, rows):
    frozen = tmp_path / 'frozen'
    frozen.mkdir()
    db = frozen / 'failed.sqlite3'
    with sqlite3.connect(db) as con:
        con.execute('CREATE TABLE failed_queue(work_id TEXT PRIMARY KEY,user_id TEXT,title TEXT,'
                    'work_type TEXT,error_reason TEXT,failed_at TEXT,retry_count INTEGER)')
        con.executemany('INSERT INTO failed_queue VALUES(?,?,?,?,?,?,?)', [
            (wid, author, title, kind, 'Timeout', f'2026-11-05T00:00:{index:02}', 1)
            for index, (wid, author, kind, title) in enumerate(reversed(rows))])
    con.close()
    wire = GeneratedTransport()
    # Empty in-memory CookieJar, a synthetic verified account and the same
    # sealed shared STOP transport required by the product's CLI entry point.
    scope = generated_shared_scope(tmp_path)
    reader = object.__new__(LivePixivReadClient)
    reader._closed = False
    reader._verified_identity = '99'
    reader._identity_lock = RLock()
    reader._cookie_user_id = None
    reader._cookies = CookieJar()
    reader._owned_transport = None
    reader._transport = _SealedOwnerTransport(scope, ManagedNetworkStopTransport(scope.gate, wire))
    services = ApplicationServices(live_client=reader, pixiv_download_root=tmp_path/'images',
        failed_queue_readonly_db=db, novel_fixture_root=tmp_path/'novels',
        novel_fixture_source=PinnedNovelSource(reader, {}), ugoira_root=tmp_path/'animation',
        ugoira_source=PinnedUgoiraSource(reader), preferences_root=tmp_path/'prefs',
        shared_network_stop_scope=scope)
    snapshot = services.preferences.snapshot()
    services.preferences.update({'novel_save_format': 'txt', 'ugoira_save_format': 'folder'},
                                expected_revision=snapshot.revision)
    return services, wire, db, scope.gate


@pytest.mark.asyncio
async def test_filtered_click_retries_every_page_with_remote_kind_and_author(tmp_path, monkeypatch, record_property):
    selected = [('123', '91', 'ugoira'), ('124', '', 'illust'),
                ('202', None, 'illust'), ('203', '91', 'manga'), ('204', 'Unknown', '0'),
                ('205', '91', 'ugoira'), ('206', '91', 'illust'), ('207', '91', 'illust'),
                ('301', '', 'novel'), ('302', '91', 'novel')]
    service, wire, db, _ = isolated_service(tmp_path, [(*row, 'selected') for row in selected]
                                        + [('208', '91', 'illust', 'excluded')])
    # The parity guarantee is queue coverage and durable results. Preserve the
    # production admission algorithm and its interval with a virtual sleep.
    clock_lock = RLock()
    start = now = monotonic()

    def clock():
        with clock_lock:
            return now

    def advance(seconds):
        nonlocal now
        with clock_lock:
            now += seconds

    admission = service._request_admission
    monkeypatch.setattr(admission, 'clock', clock)
    monkeypatch.setattr(admission, 'sleep', advance)
    monkeypatch.setattr(admission, 'jitter', lambda low, high: (low + high) / 2)
    original = db.read_bytes()
    worker_errors = []
    run = service.static_jobs._runner

    def capture_error(job, context):
        try:
            return run(job, context)
        except Exception as error:
            worker_errors.append((job.target_id, repr(error)))
            raise

    monkeypatch.setattr(service.static_jobs, '_runner', capture_error)
    client = Client(ui.page('/legacy-failed-retry-parity'))
    captured = []
    monkeypatch.setattr(failed_records_view.background_tasks, 'create', captured.append)
    try:
        with client:
            view = failed_records_view.FailedRecordsView(service)
            try:
                await view._refresh(view.state.begin_refresh())
                view.search('selected')
                view.change_page(1)
                assert view.retry_all.text == '10件を再試行'
                assert view.retry_all.enabled and wire.calls == []
                view.request_retry()
                assert len(captured) == 1 and await captured.pop(), view.retry_notice.text
                jobs = service.jobs.snapshot()
                assert len(jobs) == len(selected)
                done = [await terminal(service, job.job_id) for job in jobs]
                assert all(job.state == 'done' and job.attempt == 1 for job in done), worker_errors
                assert {job.target_id for job in done if job.kind == 'pixiv-illust'} == {
                    '202', '203', '204', '205', '206', '207'}
                assert all(service.ugoira.current(wid, 'frames') for wid in ('123', '124'))
                assert all(service.novel_jobs.current(wid, 'TXT') for wid in ('301', '302'))
                view._refresh_retry_states()
                assert '保存完了 10 件' in view.retry_notice.text
                assert not any('/208' in call for call in wire.calls)
                saved = {job.job_id: job.result for job in done}
                roots = {'pixiv-illust': service.managed_downloads.root,
                         'ugoira-frames': service.ugoira.root,
                         'novel-export': service.novel_jobs.store.root}
                receipts = {roots[job.kind] / job.result for job in done}
                saved_bytes = {path: path.read_bytes() for path in receipts}
                original_downloads = {path: wire.calls.count(path) for path in wire.calls
                                      if path.startswith(('/img-original/', '/img-zip-ugoira/'))}
                assert len(original_downloads) == 8
                view.request_retry()
                assert len(captured) == 1 and await captured.pop(), view.retry_notice.text
                for job in service.jobs.snapshot():
                    assert (await terminal(service, job.job_id)).state == 'done'
                assert all(wire.calls.count(path) == count == 1
                           for path, count in original_downloads.items())
                assert {job.job_id: job.result for job in service.jobs.snapshot()
                        if job.job_id in saved} == saved
                assert all(path.read_bytes() == data for path, data in saved_bytes.items())
                assert all(service.ugoira.current(wid, 'frames') for wid in ('123', '124'))
                assert all(service.novel_jobs.current(wid, 'TXT') for wid in ('301', '302'))
                assert db.read_bytes() == original
                elapsed = clock() - start
                assert elapsed >= 0.6 * len(original_downloads)
                record_property('virtual_pacing_seconds', round(elapsed, 2))
            finally:
                view.close()
    finally:
        client.delete()
        await asyncio.to_thread(service.close)


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['illust', 'ugoira', 'novel'])
async def test_retry_lookup_is_stopped_before_any_wire_request(tmp_path, kind):
    service, wire, _, gate = isolated_service(tmp_path, [('123', '', kind, 'selected')])
    try:
        from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped
        (row,) = await service.read_failed_records()
        gate.trip(429)
        with pytest.raises(ManagedNetworkStopped):
            await service.lookup_legacy_failed_original(row, owner='a'*32)
        assert wire.calls == [] and service.jobs.snapshot() == ()
    finally:
        await asyncio.to_thread(service.close)


@pytest.mark.asyncio
async def test_unavailable_rows_count_as_failures_and_later_works_still_save(tmp_path):
    service, wire, db, _ = isolated_service(tmp_path, [
        ('123', '92', 'ugoira', 'different author'),
        ('301', '', 'novel', 'unavailable novel'),
        ('207', '', 'legacy kind', 'valid artwork'),
    ])
    original = db.read_bytes()
    wire.missing.add('/ajax/novel/301')
    client = Client(ui.page('/legacy-failed-retry-unavailable'))
    try:
        with client:
            view = failed_records_view.FailedRecordsView(service)
            try:
                await view._refresh(view.state.begin_refresh())
                assert view.retry_all.text == '3件を再試行'
                assert not await view._retry_records(view.state.records)
                (job,) = service.jobs.snapshot()
                assert job.target_id == '207' and (await terminal(service, job.job_id)).state == 'done'
                view._refresh_retry_states()
                assert '再失敗 2 件' in view.retry_notice.text
                assert '未処理 0 件' in view.retry_notice.text
                assert '/ajax/illust/123/ugoira_meta' not in wire.calls
                assert wire.calls.count('/ajax/novel/301') == 1
                assert db.read_bytes() == original
            finally:
                view.close()
    finally:
        client.delete()
        await asyncio.to_thread(service.close)


@pytest.mark.asyncio
@pytest.mark.parametrize(('kind', 'path'), [
    ('ugoira', '/ajax/illust/123/ugoira_meta'), ('novel', '/ajax/novel/123'),
])
async def test_new_preflight_steps_do_not_automatically_resend(tmp_path, kind, path):
    service, wire, _, _ = isolated_service(tmp_path, [('123', '', kind, 'selected')])
    wire.unavailable.add(path)
    try:
        (row,) = await service.read_failed_records()
        with pytest.raises(HTTPStatusRejected) as failure:
            await service.lookup_legacy_failed_original(row, owner='a'*32)
        assert failure.value.status_code == 503
        assert wire.calls.count(path) == 1 and service.jobs.snapshot() == ()
    finally:
        await asyncio.to_thread(service.close)

@pytest.mark.asyncio
async def test_failed_tab_keeps_managed_retry_with_legacy_failures(tmp_path, monkeypatch):
    from nicegui import core
    from pixivvault_nicegui.ui.shell import DemoShell

    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())

    service, wire, db, _ = isolated_service(tmp_path, [
        ('203', '91', 'illust', 'archived failure'),
    ])
    original = db.read_bytes()
    client = Client(ui.page('/legacy-and-managed-failed'))
    shell = None
    try:
        with client:
            shell = DemoShell(service)
            shell.show('failed')
            legacy = shell.failed_records
            async with asyncio.timeout(10):
                while legacy.state.loading:
                    await asyncio.sleep(0.01)
            assert legacy.state.records[0].work_id == '203'
            assert legacy.root.visible
            assert 'failed' not in shell.job_views or not shell.job_views['failed'].root.visible

            wire.images = b'invalid generated image'
            job = await service.save_explicit_work('202')
            failed = await terminal(service, job.job_id)
            assert failed.state == 'error'
            assert failed.error_code == 'image_format_invalid'

            shell.show('queue')
            shell.show('failed')
            managed = shell.job_views['failed']
            assert managed.root.visible and legacy.root.visible
            row = managed.rows[job.job_id]
            assert row['result'].visible and '画像形式' in row['result'].text
            assert row['buttons']['retry'].enabled

            wire.images = png('purple')
            assert await managed.command(job.job_id, 'retry', control_revision=failed.control_revision)
            recovered = await terminal(service, job.job_id)
            assert recovered.attempt == failed.attempt + 1
            assert service.managed_downloads.verified_saved_receipt('202') is not None
            managed.refresh()
            assert not managed.root.visible
            assert legacy.root.visible and legacy.state.records[0].work_id == '203'
            assert db.read_bytes() == original
    finally:
        if shell is not None:
            with client:
                shell.close()
        client.delete()
        await asyncio.to_thread(service.close)
