"""AA regressions through the batch, download view and acceptance entry points."""
import asyncio
from contextvars import Context
from threading import Event
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.author_download import AuthorTarget, Difference
from pixivvault_nicegui.managed_network_stop_shared_transport import create_shared_profile_reader
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.managed_download_view import ManagedDownloadView
from test_bookmark_native_startup_20261130 import ACCOUNT, WORK, Wire
from test_fix_notice_round7_20261122 import linked_owners
from test_review_u_gate import observe_busy
from test_save_gate_contention import hold_gate
from test_w_dl_bookmarks_20261118 import BookmarkPort, engine_for, remote


@pytest.mark.parametrize('handoff', ['normal', 'fresh-loop-context'])
async def test_resume_bookmarks_waits_for_real_list_get(tmp_path, monkeypatch, handoff):
    wire = Wire()
    reached_list, allow_get = Event(), Event()

    def respond(request, *_):
        return wire.response(request.get_method(), request.full_url, {}, None)[2]

    owner, shared, credential = linked_owners(tmp_path)
    reader = create_shared_profile_reader(
        owner, credential, shared.gate, shared_owner_check=shared._check_owner, transport=respond)
    services = ApplicationServices(live_client=reader, managed_network_stop_scope=owner,
                                   shared_network_stop_scope=shared)
    port = BookmarkPort([remote('101')], hold=True)
    listed_inputs = []
    original_list = port.list_bookmarks

    def capture_list(visibility, records):
        listed_inputs.append((visibility, tuple(record.remote_id for record in records or ())))
        return original_list(visibility, records)

    monkeypatch.setattr(port, 'list_bookmarks', capture_list)
    engine, ledger, following, _ = engine_for(tmp_path, port)
    services.batch_runs = engine
    load = reader.bookmark_save_rows

    def after_preflight(*args, **kwargs):
        reached_list.set()
        assert allow_get.wait(5)
        return load(*args, **kwargs)

    monkeypatch.setattr(reader, 'bookmark_save_rows', after_preflight)
    port.verify_author_scope = lambda scope: scope.verify_current(services)
    refused = observe_busy(monkeypatch)
    if handoff == 'fresh-loop-context':
        submit = asyncio.run_coroutine_threadsafe
        monkeypatch.setattr(asyncio, 'run_coroutine_threadsafe',
                            lambda coro, loop: Context().run(submit, coro, loop))

    try:
        handle = engine.start(('show',), kind='bookmarks', account_id=ACCOUNT,
                              verified_bookmark_account=True)
        for _ in range(300):
            if port.enqueued:
                break
            await asyncio.sleep(0.01)
        assert port.enqueued
        assert engine.stop(handle)
        assert await asyncio.to_thread(engine.join, 5)
        port.hold = False

        listed_inputs.clear()
        complete = (remote('102'),)
        services._remote_records = complete
        resumed = await services.resume_batch_run(handle)
        assert await asyncio.to_thread(reached_list.wait, 4)
        with hold_gate(owner.gate):
            allow_get.set()
            # The ordinary gate times out after 0.5 s. Wait for longer than
            # that and check that this preflight remains active and unsent.
            assert await asyncio.to_thread(refused.wait, 3)
            await asyncio.sleep(0.65)
            assert engine.active_run(ACCOUNT) == resumed
            assert not any('/bookmarks' in url for _, url, *_ in wire.requests)
        assert await asyncio.to_thread(engine.join, 5)
        assert ledger.run(resumed.run_id).state == 'done'
        assert services._remote_records is complete
        assert listed_inputs == [('show', (WORK,))]
        list_requests = [(method, url) for method, url, *_ in wire.requests
                         if '/bookmarks' in urlsplit(url).path]
        assert len(list_requests) == 3 and all(method == 'GET' for method, _ in list_requests)
        assert [(urlsplit(url).path, parse_qs(urlsplit(url).query)['offset'],
                 parse_qs(urlsplit(url).query)['rest']) for _, url in list_requests] == [
            (f'/ajax/user/{ACCOUNT}/illusts/bookmarks', ['0'], ['show']),
            (f'/ajax/user/{ACCOUNT}/illusts/bookmarks', ['48'], ['show']),
            (f'/ajax/user/{ACCOUNT}/novels/bookmarks', ['0'], ['show']),
        ]
        assert len({url for _, url in list_requests}) == len(list_requests)
    finally:
        allow_get.set()
        await asyncio.to_thread(services.close)
        ledger.close()
        following.close()


@pytest.mark.parametrize('actions', ['none', 'recheck', 'select-all', 'clear-and-repreview'])
@pytest.mark.parametrize('first_repreview', [False, True])
@pytest.mark.parametrize('switch', ['remove-one', 'clear-authors', 'keep-b'])
async def test_author_origin_survives_selection_sequences(
        tmp_path, monkeypatch, actions, first_repreview, switch):
    records = {wid: remote(wid, author=author) for wid, author in (
        ('101', '91'), ('102', '92'), ('103', '91'), ('104', '91'))}
    services = ApplicationServices(live_client=SimpleNamespace(close=lambda: None),
                                   pixiv_download_root=tmp_path / 'downloads')
    services._remote_records = (records['104'],)
    client = Client(ui.page('/_aa_author'))

    async def author_lookup(author_id, **_):
        return (({'id': {'91': '101', '92': '102'}[author_id]}, Difference.NEW),)

    async def work_lookup(work_id, **_):
        return records[work_id]

    monkeypatch.setattr(services, 'lookup_managed_author', author_lookup)
    monkeypatch.setattr(services, 'lookup_managed_work_id', work_lookup)
    monkeypatch.setattr(services, 'snapshot_author_saved_works', None)
    monkeypatch.setattr(services.static_jobs, '_runner', lambda job, context: 'tested')
    try:
        with client:
            view = ManagedDownloadView(services)
            view.follow_authors = (AuthorTarget('91', 'A', 'follow'), AuthorTarget('92', 'B', 'follow'))
            view._follow_pick('91', view.epoch, view.follow_render_generation)
            assert await view.fetch_author_differences()
            stale = view._available_author_intents['101']
            if actions == 'recheck':
                view.select('101', False)
                view.select('101', True)
            elif actions == 'select-all':
                view.select('101', False)
                assert view._select_visible_bookmarks()
            elif actions == 'clear-and-repreview':
                assert view._clear_bookmark_selection()
                assert await view.fetch_author_differences()
            if first_repreview:
                assert await view.fetch_author_differences()

            view.direct_input.set_value('103')
            assert await view.lookup_work_id()
            view.search('')
            view.select('103', True)
            view.select('104', True)

            if switch == 'keep-b':
                view._follow_pick('92', view.epoch, view.follow_render_generation)
                assert await view.fetch_author_differences()
            if switch != 'clear-authors':
                view._remove_author('91', view.epoch, view.author_revision)
            else:
                assert view._clear_follow_selection()
            if switch != 'keep-b':
                view._follow_pick('92', view.epoch, view.follow_render_generation)
            assert await view.fetch_author_differences()
            assert view._select_visible_bookmarks()

            # Exercise admission directly as well as the UI pruning. Neither
            # old frozen input nor its plain DTO can authorize the removed work.
            for rejected in (stale, records['101']):
                with pytest.raises(ValueError, match='selection changed'):
                    await asyncio.to_thread(services.enqueue_managed_download, rejected,
                                            uuid4().hex, owner=view._owner)
            assert set(view.selected) == {'102', '103', '104'}
            assert await view.submit()
            assert {job.target_id for job in services.static_jobs.snapshot()} == {'102', '103', '104'}
    finally:
        client.delete()
        services.close()


@pytest.mark.parametrize('source', ['bookmark', 'direct-id'])
@pytest.mark.parametrize('same_metadata', [False, True], ids=['changed-record', 'same-record'])
async def test_author_generation_revoked_without_losing_same_work_direct_selection(
        tmp_path, monkeypatch, source, same_metadata):
    from dataclasses import replace

    original = remote('101', author='91')
    fresh = original if same_metadata else replace(original, title='Updated title')
    services = ApplicationServices(live_client=SimpleNamespace(close=lambda: None),
                                   pixiv_download_root=tmp_path / 'downloads')
    if source == 'bookmark':
        services._remote_records = (original,)

    async def author_lookup(*_, **__):
        return (({'id': '101', 'update_date': '2026-12-18', 'expected_receipt_sha256': 'a' * 64,
                  'expected_relative_receipt': 'generations/work-101-' + 'b' * 32 + '/receipt.json'},
                 Difference.UPDATED),)

    async def work_lookup(*_, **__):
        return fresh

    monkeypatch.setattr(services, 'lookup_managed_author', author_lookup)
    monkeypatch.setattr(services, 'lookup_managed_work_id', work_lookup)
    monkeypatch.setattr(services, 'snapshot_author_saved_works', None)
    monkeypatch.setattr(services.static_jobs, '_runner', lambda job, context: 'tested')
    client = Client(ui.page('/_aa_same_work'))
    try:
        with client:
            view = ManagedDownloadView(services)
            if source == 'direct-id':
                with monkeypatch.context() as lookup:
                    async def direct_lookup(*_, **__):
                        return original
                    lookup.setattr(services, 'lookup_managed_work_id', direct_lookup)
                    view.direct_input.set_value('101')
                    assert await view.lookup_work_id()
            view.select('101', True)
            view.follow_authors = (AuthorTarget('91', 'A', 'follow'),)
            view._follow_pick('91', view.epoch, view.follow_render_generation)
            assert await view.fetch_author_differences()
            stale = view._available_author_intents['101']
            assert view.selected['101'] == fresh
            assert view._clear_follow_selection()
            with pytest.raises(ValueError, match='selection changed'):
                services.enqueue_managed_download(stale, uuid4().hex, owner=view._owner)
            assert view.selected == {'101': original}
            assert await view.submit()
            (job,) = services.static_jobs.snapshot()
            assert services._managed_job_records[job.job_id] == original
    finally:
        client.delete()
        services.close()
