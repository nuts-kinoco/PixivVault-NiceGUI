from types import SimpleNamespace

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.author_download import AuthorTarget
from pixivvault_nicegui.author_media import AuthorMediaService
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.author_media_view import AuthorMediaView
from test_author_storage_20261219 import Context, Job, open_writer


@pytest.mark.asyncio
async def test_b16_author_preview_after_committed_archive_is_moved(tmp_path):
    writer = open_writer(tmp_path)
    writer.run(Job(), Context())
    archive = tmp_path / 'tester(456).zip'
    archive.rename(tmp_path / 'held.zip')
    reader = writer.client
    reader._verified_identity = '10'
    reader.verify_identity = lambda: '10'
    reader.get_author_artworks_complete = lambda aid: (
        dict(id='123', user_id=aid, type=0, page_count=2,
             title='synthetic title', update_date='2026-12-26'),
        dict(id='124', user_id=aid, type=0, page_count=1,
             title='new work', update_date='2026-12-27'),
    )
    reader.get_user_novels = lambda *a, **kw: ()
    services = SimpleNamespace(closing=False, live_client=reader,
                               managed_downloads=writer, preferences=None)
    services.author_media = AuthorMediaService(services)
    services.author_media_preview = ApplicationServices.author_media_preview.__get__(services)
    services.author_media_preview_owned = ApplicationServices.author_media_preview_owned.__get__(services)
    parent = SimpleNamespace(services=services, author_targets=(AuthorTarget('456','tester','follow'),),
                             author_revision=0, _valid=lambda: True)
    client = Client(ui.page('/_rev29_b16_archive_moved'))
    before = {p for p in tmp_path.rglob('*') if p.is_file()}
    gets = reader.count
    try:
        with client:
            view = AuthorMediaView(parent)
            assert await view.preview(), view.status.text
            for count in ('新規 1 件', '更新 0 件', '復帰 0 件', '実物欠損 1 件'):
                assert count in view.status.text
            assert not archive.exists()
            assert reader.count == gets
            assert {p for p in tmp_path.rglob('*') if p.is_file()} == before
    finally:
        client.delete()
        writer.close()
