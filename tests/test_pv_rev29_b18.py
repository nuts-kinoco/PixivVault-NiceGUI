import asyncio
from dataclasses import replace

import pytest

from test_managed_library_refresh_20261218 import record
from test_parity_b_recent_backup import ScheduledSource
from test_w_review_bookmark_resume_20261118 import services_with_runs


@pytest.mark.asyncio
async def test_b18_id_batch_before_first_sync_retains_completed_dates_on_restart(tmp_path):
    class Reader(ScheduledSource):
        work = {'91': '202', '92': '204'}

        def get_artwork_download_record(self, wid):
            return replace(record(wid), author_id={'202': '91', '204': '92'}[wid])

        def get_following_users_detailed(self, _uid, rest):
            return () if rest == 'hide' else tuple(
                dict(user_id=aid, name='Synthetic ' + aid, account='', profile_img='')
                for aid in ('91', '92', '93'))

        def get_author_artworks_complete(self, aid):
            return (dict(id=self.work[aid], user_id=aid, type=0, page_count=1,
                         title='Synthetic ' + aid, update_date='2026-11-27'),)

    def open_services():
        return services_with_runs(tmp_path, Reader(), following_sync_root=tmp_path / 'following')

    first = open_services()
    try:
        first.batch_runs.between_authors = (0, 0)  # No server to pace in this fixture.
        assert first.unified_download_authors() == ()
        run = first.start_batch_run(('91','92'), account_id=None, origin='id', target_type='illust')
        assert await asyncio.to_thread(first.batch_runs.join, 30)
        authors = first.batch_run_ledger.authors(run.run_id)
        assert [(a.author_id, a.state, a.n_failed) for a in authors] == [
            ('91', 'done', 0), ('92', 'done', 0)]
        assert first.saved_author_counts() == {'91': 1, '92': 1}
        assert first.unified_download_authors() == ()
    finally:
        await asyncio.to_thread(first.close)

    reopened = open_services()
    try:
        await asyncio.to_thread(reopened.following_sync.sync, reopened.live_client)
        assert reopened.saved_author_counts() == {'91': 1, '92': 1}
        dates = {row['user_id']: row['last_downloaded'] for row in reopened.unified_download_authors()}
        assert dates == {'91': authors[0].finished_utc, '92': authors[1].finished_utc, '93': None}
    finally:
        await asyncio.to_thread(reopened.close)
