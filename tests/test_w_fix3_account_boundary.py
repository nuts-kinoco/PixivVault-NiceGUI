import asyncio
from threading import Event
from contextlib import closing
import json

import pytest

from pixivvault_nicegui.unified_download_state import status_text
from test_v_dl_priority_20261117 import ACCOUNT, sync
from test_w_review_bookmark_resume_20261118 import GeneratedReader, services_with_runs

@pytest.mark.asyncio
@pytest.mark.parametrize('synced', [False, True])
async def test_new_bookmark_run_records_verified_bookmark_account(tmp_path, monkeypatch, synced):
    class Reader(GeneratedReader):
        def verify_identity(self):
            self._verified_identity = '77'
            return self._verified_identity

    kwargs = {'following_sync_root': tmp_path / 'follow'} if synced else {}
    owner = services_with_runs(tmp_path, Reader(), **kwargs)
    ready, finish = Event(), Event()

    def hold(_visibility, _records):
        ready.set()
        assert finish.wait(8)
        return ()

    try:
        if synced:
            sync(owner.following_sync, 1)
            assert owner.following_sync.last_synced_account() == ACCOUNT != '77'
        monkeypatch.setattr(owner.batch_runs.port, 'list_bookmarks', hold)
        run_id = (await owner.start_bookmark_run(('show',))).run_id
        assert await asyncio.to_thread(ready.wait, 8)
        owner.batch_runs.stop(owner.batch_run_ledger.run(run_id).handle)
        finish.set()
        assert await asyncio.to_thread(owner.batch_runs.join, 8)
        run = owner.batch_run_ledger.run(run_id)
        assert run.state == 'stopped'
        assert run.account_id == '77'
    finally:
        finish.set()
        await asyncio.to_thread(owner.close)


def test_bookmark_mismatch_is_visible_in_progress_band():
    message = status_text('interrupted', outcome_code='bookmark_account_mismatch')
    assert 'アカウント' in message


@pytest.mark.parametrize('export_account, marker_count', [('12', 1), ('77', 0), (None, 0)])
@pytest.mark.parametrize('retire_before_marker', [False, True])
def test_novel_bookmark_catalog_only_records_markers_for_its_verified_account(
    tmp_path, monkeypatch, export_account, marker_count, retire_before_marker,
):
    from pixivvault_nicegui.managed_novel_jobs import PinnedNovelSource
    from pixivvault_nicegui.services import ApplicationServices
    from test_managed_download_services import FakeSource

    class Reader(FakeSource):
        def require_identity(self):
            return self.verify_identity()

        def get_bookmarked_novels(self, identity, rest_type):
            assert identity == '12' and rest_type == 'hide'
            yield {'id': '920', 'user_id': '23', 'title': '生成した非公開ブックマーク'}

    reader = Reader()
    exports = tmp_path / 'exports'
    with closing(ApplicationServices(
        live_client=reader, pixiv_download_root=tmp_path / 'managed',
        preferences_root=tmp_path / 'prefs', novel_fixture_root=tmp_path / 'novels',
        novel_fixture_source=PinnedNovelSource(reader, {}),
    )) as services:
        services.configure_save_exports(exports, export_account)
        if retire_before_marker:
            owner = services.save_exports
            remember = owner.remember_bookmark

            def retire(kind, work_id, author_id):
                owner.close()
                return remember(kind, work_id, author_id)

            monkeypatch.setattr(owner, 'remember_bookmark', retire)
        assert services.novel_catalog(rest='hide') == (('920', '23', '生成した非公開ブックマーク'),)
        markers = tuple(exports.glob('*.bookmark.json'))
        assert len(markers) == (0 if retire_before_marker else marker_count)
        if markers:
            assert json.loads(markers[0].read_bytes())['account'] == '12'
        assert not services.save_exports.jobs.snapshot()
