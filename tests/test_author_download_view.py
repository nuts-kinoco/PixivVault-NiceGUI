"""Author-ID UI is additive to direct-work lookup and preserves safe queue gates."""

import asyncio
from types import SimpleNamespace
from nicegui import Client, ui
import pytest

from pixivvault_nicegui.author_download import Difference
from pixivvault_nicegui.author_download import AuthorTarget
from pixivvault_nicegui.managed_download_requests import ManagedAuthorIntent
from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui.ui.managed_download_view import ManagedDownloadView


def record(wid='123'):
    return RemoteBookmark(wid, 'illustration', 'show', 'Synthetic', '91',
                          'Synthetic author', (), '', '', 1, 0, 0)


class Services:
    def __init__(self):
        self.managed_downloads = object()
        self.jobs = object()
        self.published = []
        self.enqueued = []
        self.hold = None
        self.author_calls = 0
        self.live_client = SimpleNamespace(get_author_artworks=self.validate_author)

    def validate_author(self, uid):
        assert uid == '91'
        return ()

    def download_candidates(self):
        return ()

    async def lookup_managed_author(self, uid, *, owner, publish=False):
        assert uid == '91' and not publish
        self.author_calls += 1
        if self.hold:
            await self.hold.wait()
        return (({'id': '123'}, Difference.NEW),
                ({'id': '124'}, Difference.UNKNOWN))

    async def lookup_managed_work_id(self, wid, *, owner, publish=False):
        return record(wid)

    def remember_managed_work_id(self, owner, rec):
        self.published.append(rec)

    def remember_managed_author_batch(self, owner, records):
        self.published.extend(records)
        return tuple(records)

    async def followed_download_authors(self, *, owner):
        return (AuthorTarget('91', 'Followed one', 'follow'),
                AuthorTarget('92', 'Followed two', 'follow'))

    def release_managed_owner(self, owner):
        pass

    def enqueue_managed_download(self, rec, operation, *, owner):
        self.enqueued.append(rec)


@pytest.mark.asyncio
async def test_author_new_only_requires_second_explicit_queue_action():
    services = Services()
    client = Client(ui.page('/_author_new'))
    try:
        with client:
            view = ManagedDownloadView(services)
            view.author_input.set_value('91')
            await view._author_add_event(type('Evt', (), {'args': {'epoch': '0'}})())
            assert len(view.author_targets) == 1
            assert await view.fetch_author_differences()
            assert set(view.selected) == {'123'}
            assert not services.enqueued
            assert await view.submit()
            assert [r.work_id for r in services.enqueued] == ['123']
            assert isinstance(services.enqueued[0], ManagedAuthorIntent)
            assert services.enqueued[0].update_date == ''
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_invalid_author_cannot_be_selected():
    services = Services()
    client = Client(ui.page('/_author_bad'))
    try:
        with client:
            view = ManagedDownloadView(services)
            view.author_input.set_value('00091')
            await view._author_add_event(type('Evt', (), {'args': {'epoch': '0'}})())
            assert not view.author_targets
            assert not view.selected
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_author_result_after_tab_switch_never_selects_or_publishes():
    services = Services()
    services.hold = asyncio.Event()
    client = Client(ui.page('/_author_stale'))
    try:
        with client:
            view = ManagedDownloadView(services)
            view.author_input.set_value('91')
            await view._author_add_event(type('Evt', (), {'args': {'epoch': '0'}})())
            task = asyncio.create_task(view.fetch_author_differences())
            await asyncio.sleep(0)
            view.set_active(False)
            services.hold.set()
            assert not await task
            assert not view.selected and not services.published and not services.enqueued
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_follow_selection_origin_and_search_independence():
    services = Services()
    client = Client(ui.page('/_author_follow'))
    try:
        with client:
            view = ManagedDownloadView(services)
            assert await view.refresh_follow_authors()
            view._follow_pick('91', view.epoch, view.follow_render_generation)
            assert view.author_targets[0].origin == 'follow'
            view.follow_query = 'Followed two'
            view._render_follow_list()
            assert tuple(a.user_id for a in view.author_targets) == ('91',)
            view.author_input.set_value('91')
            await view._author_add_event(type('Evt', (), {'args': {'epoch': '0'}})())
            assert len(view.author_targets) == 1
            assert view.author_targets[0].origin == 'follow'
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_two_fast_follow_author_clicks_are_not_lost_by_mark_repaint():
    services = Services()
    client = Client(ui.page('/_follow_double_click'))
    try:
        with client:
            view = ManagedDownloadView(services)
            assert await view.refresh_follow_authors()
            generation = view.follow_render_generation
            view._follow_pick('91', view.epoch, generation)
            view._follow_pick('92', view.epoch, generation)
            assert tuple(a.user_id for a in view.author_targets) == ('91', '92')
            view.follow_query = 'Followed two'
            view._render_follow_list()
            view._follow_pick('91', view.epoch, generation)
            assert tuple(a.user_id for a in view.author_targets) == ('91', '92')
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_old_author_fetch_event_cannot_use_new_target_selection():
    services = Services()
    client = Client(ui.page('/_author_old_fetch'))
    try:
        with client:
            view = ManagedDownloadView(services)
            stale = type('Evt', (), {'args': {'epoch': '0', 'authorRevision': '0'}})()
            view.author_input.set_value('91')
            await view._author_add_event(type('Evt', (), {'args': {'epoch': '0'}})())
            assert view.author_revision == 1
            await view._author_fetch_event(stale)
            assert services.author_calls == 0 and not view.selected
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_author_updated_generation_enqueues_frozen_v2_intent():
    class Updating(Services):
        async def lookup_managed_author(self, uid, *, owner, publish=False):
            return (({'id': '123', 'type': 0, 'page_count': 1,
                      'update_date': '2026-10-24',
                      'expected_receipt_sha256': 'a' * 64,
                      'expected_relative_receipt':
                          'generations/work-123-' + 'b' * 32 + '/receipt.json'},
                     Difference.UPDATED),)

    services = Updating()
    client = Client(ui.page('/_author_v2_update'))
    try:
        with client:
            view = ManagedDownloadView(services)
            view.author_input.set_value('91')
            await view._author_add_event(type('Evt', (), {'args': {'epoch': '0'}})())
            assert await view.fetch_author_differences()
            assert view.selected['123'] == record()
            assert await view.submit()
            assert len(services.enqueued) == 1
            intent = services.enqueued[0]
            assert isinstance(intent, ManagedAuthorIntent)
            assert intent.mode == 'updated' and intent.origin == 'id'
            assert intent.expected_receipt_sha256 == 'a' * 64
            assert intent.expected_relative_receipt.endswith('/receipt.json')
            assert intent.update_date == '2026-10-24'
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_existing_manual_selection_is_upgraded_to_author_v2_update():
    class Updating(Services):
        async def lookup_managed_author(self, uid, *, owner, publish=False):
            return (({'id': '123', 'type': 0, 'page_count': 1,
                      'update_date': '2026-10-24',
                      'expected_receipt_sha256': 'a' * 64,
                      'expected_relative_receipt':
                          'generations/work-123-' + 'b' * 32 + '/receipt.json'},
                     Difference.UPDATED),)

    services = Updating()
    client = Client(ui.page('/_author_upgrade_selected'))
    try:
        with client:
            view = ManagedDownloadView(services)
            view.records['123'] = record()
            view.select('123', True)
            view._operations['123'] = 'old-v1-failed-attempt'
            view.author_input.set_value('91')
            await view._author_add_event(type('Evt', (), {'args': {'epoch': '0'}})())
            assert await view.fetch_author_differences()
            assert view._operations.get('123') is None
            assert len(view.selected) == 1
            assert '123' in view._available_author_intents
            assert await view.submit()
            assert len(services.enqueued) == 1
            intent = services.enqueued[0]
            assert isinstance(intent, ManagedAuthorIntent)
            assert intent.mode == 'updated' and intent.update_date == '2026-10-24'
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_identical_author_repreview_retains_idempotent_operation_but_new_version_rotates():
    class Updating(Services):
        date = '2026-10-24'

        async def lookup_managed_author(self, uid, *, owner, publish=False):
            return (({'id': '123', 'type': 0, 'page_count': 1,
                      'update_date': self.date,
                      'expected_receipt_sha256': 'a' * 64,
                      'expected_relative_receipt':
                          'generations/work-123-' + 'b' * 32 + '/receipt.json'},
                     Difference.UPDATED),)

    services = Updating()
    client = Client(ui.page('/_author_repreview_idempotent'))
    try:
        with client:
            view = ManagedDownloadView(services)
            view.author_input.set_value('91')
            await view._author_add_event(type('Evt', (), {'args': {'epoch': '0'}})())
            assert await view.fetch_author_differences()
            view._operations['123'] = 'accepted-operation-previously-failed'
            assert await view.fetch_author_differences()
            assert view._operations['123'] == 'accepted-operation-previously-failed'
            services.date = '2026-10-25'
            assert await view.fetch_author_differences()
            assert '123' not in view._operations
            assert view._available_author_intents['123'].update_date == '2026-10-25'
    finally:
        client.delete()


@pytest.mark.asyncio
@pytest.mark.parametrize('saved_date', ['2026-10-29T00:00:00Z', None, '2026-10-28T00:00:00Z'],
                         ids=['up-to-date', 'bookmark-without-date', 'older-revision'])
async def test_author_managed_missing_difference_selected_and_repaired_with_intent(tmp_path, saved_date):
    from dataclasses import replace
    from pixivvault_nicegui.services import ApplicationServices
    from test_managed_downloads import Context, create, png, record as managed_record

    remote_date = '2026-10-29T00:00:00Z'
    runner, reader = create(tmp_path)
    observed_date = saved_date or remote_date
    reader.get_artwork_update_revision = lambda wid, aid: {
        'work_id': wid, 'author_id': aid, 'page_count': 2,
        'illustration_type': 0, 'update_date': observed_date,
    }
    reader.get_author_artworks = lambda uid: ({
        'id': '123', 'user_id': '456', 'type': 0, 'page_count': 2,
        'title': 'synthetic title', 'update_date': remote_date,
    },)
    try:
        # An existing bookmark download has no saved author revision.
        initial = ManagedAuthorIntent(managed_record(), 'id', saved_date, None, 'new') if saved_date else None
        relative_v1 = runner.run(
            SimpleNamespace(kind='pixiv-illust', target_id='123', job_id='1' * 32),
            Context(), intent=initial,
        )
        active_v1 = runner._generations.current('123')
        ((runner.root / relative_v1).parent / 'page-2.png').unlink()
        observed_date = remote_date

        # A different work with damaged bytes must not block this preview.
        runner.resolve_record = lambda wid: replace(managed_record(), remote_id=wid)
        unrelated = runner.run(
            SimpleNamespace(kind='pixiv-illust', target_id='124', job_id='2' * 32), Context(),
        )
        (runner.root / unrelated).with_name('page-1.png').write_bytes(b'corrupt')

        # 2) ApplicationServices.snapshot_author_saved_works + lookup_managed_author
        #    must classify the missing-page managed work as Difference.MISSING.
        svc_stub = SimpleNamespace(
            closing=False,
            managed_downloads=runner,
            live_client=reader,
            library_repository=None,
            legacy_author_bridge=None,
            account_session_revision=lambda: 1,
            _direct_owner=lambda owner: owner,
        )
        saved_snap = await ApplicationServices.snapshot_author_saved_works(svc_stub)
        preview = await ApplicationServices.lookup_managed_author(
            svc_stub, '456', owner='o', saved_snapshot=saved_snap,
        )
        assert set(saved_snap) == {'123'}
        assert saved_snap['123'][3] is False
        assert preview == await ApplicationServices.lookup_managed_author(svc_stub, '456', owner='o')
        assert len(preview) == 1
        work_row, diff_state = preview[0]
        assert diff_state is Difference.MISSING
        assert work_row['expected_receipt_sha256'] == active_v1['sha256']
        assert work_row['expected_relative_receipt'] == relative_v1
        assert work_row['legacy_diff_source'] is False

        # 3) ManagedDownloadView.fetch_author_differences must select the managed
        #    MISSING work and submit a valid ManagedAuthorIntent(mode='updated').
        class MissingServices(Services):
            def __init__(self):
                super().__init__()
                self.live_client = SimpleNamespace(get_author_artworks=lambda uid: ())

            async def snapshot_author_saved_works(self):
                return saved_snap

            async def lookup_managed_author(self, uid, *, owner, publish=False, saved_snapshot=None):
                assert uid == '456'
                return preview

            async def lookup_managed_work_id(self, wid, *, owner, publish=False):
                assert wid == '123'
                return managed_record()

        view_services = MissingServices()
        ui_client = Client(ui.page('/_author_managed_missing'))
        try:
            with ui_client:
                view = ManagedDownloadView(view_services)
                view.author_input.set_value('456')
                await view._author_add_event(type('Evt', (), {'args': {'epoch': '0'}})())
                assert await view.fetch_author_differences()
                assert '実物欠損 1 件を選択' in view.author_status_label.text
                assert '123' in view.selected
                assert await view.submit()
                assert len(view_services.enqueued) == 1
                enqueued_intent = view_services.enqueued[0]
                assert isinstance(enqueued_intent, ManagedAuthorIntent)
                assert enqueued_intent.mode == 'updated'
                assert enqueued_intent.expected_receipt_sha256 == active_v1['sha256']
                assert enqueued_intent.expected_relative_receipt == relative_v1
                assert enqueued_intent.update_date == remote_date
        finally:
            ui_client.delete()

        # 4) Running that exact enqueued intent restores all pages and turns the
        #    next author diff into Difference.SKIPPED.
        relative_v2 = runner.run(
            SimpleNamespace(kind='pixiv-illust', target_id='123', job_id='8' * 32),
            Context(), intent=enqueued_intent,
        )
        assert relative_v2 != relative_v1
        verified = runner.verified_saved_receipt('123')
        assert verified is not None and verified[0] == relative_v2
        assert runner.read_saved_page(relative_v2, 0, verified[2]) == png()
        assert runner.read_saved_page(relative_v2, 1, verified[2]) == png()

        saved_after = await ApplicationServices.snapshot_author_saved_works(svc_stub)
        preview_after = await ApplicationServices.lookup_managed_author(
            svc_stub, '456', owner='o', saved_snapshot=saved_after,
        )
        assert [state for _, state in preview_after] == [Difference.SKIPPED]
    finally:
        runner.close()
