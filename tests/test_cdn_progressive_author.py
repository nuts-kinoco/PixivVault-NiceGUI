"""Author details can start media work before a later page arrives."""
from urllib.parse import parse_qs, urlsplit

import pytest

from pixivvault_nicegui import pixiv_read_client as reads
from pixivvault_nicegui.viewer_metadata import read_author
from test_fix_notice_round7_20261122 import linked_owners
from test_fix_notice_round9_20261122 import guarded_reader


@pytest.mark.parametrize('invalid_later_batch', [False, True])
def test_author_reports_each_verified_prefix_before_fetching_the_tail(tmp_path, invalid_later_batch):
    local, shared, credential = linked_owners(tmp_path)
    batches = []
    ids = [str(1100 - i) for i in range(50)]
    checked = []

    def wire(request, *_):
        import json

        parts = urlsplit(request.full_url)
        if parts.path == '/':
            return b"""<meta id="meta-global-data" content='{"userData":{"id":"55"}}'>"""
        if parts.path == '/ajax/user/extra':
            body = {'userId': '55'}
        elif parts.path.endswith('/profile/all'):
            body = {'illusts': dict.fromkeys(reversed(ids)), 'manga': {}}
        else:
            chunk = parse_qs(parts.query)['ids[]']
            if checked:
                assert [r.remote_id for r in batches[0]] == ids[:48]
            checked.append(chunk)
            body = {'works': {wid: {
                'id': wid, 'userId': '56' if invalid_later_batch and len(checked) == 2 else '55',
                'userName': 'author', 'title': 'work', 'illustType': 0, 'pageCount': 1,
                'url': f'https://i.pximg.net/generated/{wid}.png',
            } for wid in reversed(chunk)}}
        return json.dumps({'error': False, 'body': body}).encode()

    with guarded_reader(local, shared, credential, wire) as reader:
        reader.verify_identity()
        if invalid_later_batch:
            with pytest.raises(reads.InvalidPayload):
                read_author(reader, '55', on_batch=batches.append)
            assert len(batches) == 1
        else:
            records = read_author(reader, '55', on_batch=batches.append)
            assert [r.remote_id for r in records] == ids
            assert tuple(r for batch in batches for r in batch) == records
    assert checked == [ids[:48], ids[48:]]


@pytest.mark.asyncio
@pytest.mark.parametrize('navigate_away', [False, True])
async def test_author_view_requests_verified_preview_during_pending_tail(tmp_path, navigate_away, monkeypatch):
    import asyncio
    from io import BytesIO
    from threading import Event
    from nicegui import Client, ui
    from nicegui import core
    from PIL import Image

    from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
    from pixivvault_nicegui.remote_media import RemoteBookmarkImages
    from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView
    from test_p3_viewer_author import Reader, services

    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    reader = Reader()
    preview_started = Event()
    release_details = Event()
    payload = BytesIO()
    Image.new('RGB', (2, 2)).save(payload, format='PNG')
    records = reader.get_user_works('91', lane='interactive')[:2]
    records[0]['thumbnail_url'] = 'https://i.pximg.net/first.png'
    records[1]['thumbnail_url'] = 'https://i.pximg.net/last.png'

    def read_batches(_author, on_batch, *, lane):
        assert lane == 'interactive'
        on_batch(records[:1])
        assert release_details.wait(5)
        on_batch(records[1:])
        return records

    def get_preview(request, *_):
        assert request.full_url in {row['thumbnail_url'] for row in records}
        if request.full_url == records[0]['thumbnail_url']:
            preview_started.set()
        return payload.getvalue()

    reader.get_user_work_batches = read_batches
    local, shared, credential = linked_owners(tmp_path)
    image_reader = guarded_reader(local, shared, credential, get_preview)
    svc = services(reader)
    registry = LibraryImageRegistry(svc.images)
    pins = []

    def acquire(rows):
        pin = registry.acquire_catalog(RemoteBookmarkImages(image_reader, rows))
        pins.append(pin)
        return pin

    svc.acquire_ranking_images = acquire
    client = Client(ui.page(f'/_author_incremental_{navigate_away}'))
    try:
        with client:
            view = AuthorBrowseView(svc, reader)
            showing = asyncio.create_task(view.show('91', 'Author'))
            try:
                assert await asyncio.to_thread(preview_started.wait, 5)
                assert not showing.done()
                if navigate_away:
                    view.hide()
            finally:
                release_details.set()
                await showing
            if navigate_away:
                assert view.pin is None and pins[0].closed
            else:
                assert len(pins) == 1 and view.pin is pins[0]
                assert list(view.gallery.cards) == [row['id'] for row in records]
                assert view.pin.url(records[1]['id'], 0, 'thumb')
            view.close()
    finally:
        client.delete()
        registry.close()
        image_reader.close()
