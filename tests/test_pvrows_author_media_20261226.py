"""Synthetic replies only. No real account, body, image or network."""
import logging
from types import SimpleNamespace

import pytest

from pixivvault_nicegui.comm_diagnostics import record_failure
from pixivvault_nicegui.managed_novel_jobs import PinnedNovelSource
from pixivvault_nicegui.pixiv_read_client import (
    ApiRejected, DestinationRejected, InvalidPayload, LivePixivReadClient, ResponseLimitExceeded)

UID = '900'
MASK = 'https://s.pximg.net/common/images/limit_unknown_360.png'


def entry(wid, **changes):
    row = dict(id=wid, userId=UID, userName='synthetic', title='synthetic ' + wid, illustType=0, pageCount=1,
               updateDate='2026-01-02T03:04:05+09:00', createDate='2026-01-02T03:04:05+09:00',
               url='https://i.pximg.net/img-master/img/2026/01/02/03/04/05/%s_p0_square1200.jpg' % wid,
               tags=[], isMasked=False)
    return row | changes


def reader(works=(), novels=()):
    """The production parser over replies chosen by route."""
    client = object.__new__(LivePixivReadClient)
    works, novels = ({row['id']: row for row in rows} for rows in (works, novels))
    calls = []

    def reply(kind, _url, **_):
        calls.append(kind)
        if kind == 'author_all':
            return dict(illusts=dict.fromkeys(works), manga=[], novels=dict.fromkeys(novels))
        if kind == 'author_details':
            return dict(works=works)
        return dict(works={wid: novels[wid] for wid in list(novels)[::-1][:48]} if len(novels) <= 48 else
                    {wid: novels[wid] for wid in chunk(_url)})

    def chunk(url):
        from urllib.parse import parse_qsl, urlsplit
        return [value for key, value in parse_qsl(urlsplit(url).query) if key == 'ids[]']

    client._ensure_open = lambda: None
    client._identity_snapshot = lambda: ('55', 0)
    client.require_identity = lambda: '55'
    client._json = reply
    client.calls = calls
    return client


@pytest.mark.parametrize('owner', (UID, '0', 0))
@pytest.mark.parametrize('flag', ('isMasked', 'isDeleted'))
def test_one_inaccessible_work_keeps_the_author_inventory(owner, flag):
    client = reader([entry('11'), entry('12', title='-----', userName='-----', url=MASK, userId=owner, **{flag: True})])
    rows = client.get_author_artworks_with_unavailable(UID)
    assert [(row['id'], row.get('is_masked', False), row['update_date'] != '') for row in rows] == [
        ('12', True, False), ('11', False, True)]
    assert all('thumbnail_url' not in row for row in rows if row.get('is_masked'))
    if owner == UID:
        listed = reader([entry('11'), entry('12', title='-----', userName='-----', url='', userId=owner, **{flag: True})]).get_user_works(UID)
        assert [(row['id'], row['thumbnail_url'] != '') for row in listed] == [('12', False), ('11', True)]


@pytest.mark.parametrize('change', (dict(userId='901'), dict(isMasked='yes')))
def test_unproven_owner_or_marker_still_rejects_the_inventory(change):
    with pytest.raises(InvalidPayload):
        reader([entry('11'), entry('12', **(dict(isMasked=True) | change))]).get_author_artworks_with_unavailable(UID)


def test_deletion_evidence_still_needs_a_fully_visible_inventory():
    with pytest.raises(InvalidPayload):
        reader([entry('11'), entry('12', isMasked=True)]).get_author_artworks_complete(UID)


def test_novel_inventory_keeps_masked_and_missing_revision_within_existing_limit():
    rows = [entry(str(1000 + n)) for n in range(3)]
    rows[0]['isMasked'] = True
    rows[1].pop('updateDate')
    client = reader(novels=rows)
    found = client.get_user_novels(UID)
    assert len(found) == 3 and client.calls == ['author_all', 'author_novel_details']
    assert {row['id'] for row in found if not row['update_date']} == {'1000', '1001'}


def test_novel_pin_ignores_counters_and_detects_changed_text():
    body = dict(id='1', userId=UID, userName='a', title='t', content='text', coverUrl='', viewCount=1,
                bookmarkCount=2, seriesNavData=dict(seriesId='7', next=None), textEmbeddedImages=None)
    from pixivvault_nicegui.managed_novel_jobs import novel_source_pin
    pin = novel_source_pin(body)
    assert pin == novel_source_pin(body | dict(viewCount=99, bookmarkCount=5, likeCount=1))
    assert all(pin != novel_source_pin(body | change) for change in (
        dict(content='text2'), dict(title='u'), dict(userName='b'), dict(coverUrl='https://i.pximg.net/x'),
        dict(textEmbeddedImages={'5': dict(urls=dict(original='https://i.pximg.net/y'))})))

@pytest.mark.asyncio
async def test_media_preview_shows_all_four_difference_counts_without_saving():
    from nicegui import Client, ui
    from pixivvault_nicegui.author_download import Difference
    from pixivvault_nicegui.author_media import AuthorMediaCandidate
    from pixivvault_nicegui.ui.author_media_view import AuthorMediaView
    from test_author_media_view import parent
    from threading import Event

    p, accepted = parent()
    entered, release = Event(), Event()
    def read(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return tuple(AuthorMediaCandidate('illustration', str(n), '91', 'date', 1, str(n), diff)
                     for n, diff in enumerate((Difference.NEW, Difference.UPDATED, Difference.RESTORED, Difference.MISSING), 1))
    p.services.author_media_preview = read
    from asyncio import create_task, to_thread
    client = Client(ui.page('/_rev20_preview_difference_counts'))
    try:
        with client:
            view = AuthorMediaView(p)
            task = create_task(view.preview())
            assert await to_thread(entered.wait, 5)
            assert '差分を確認しています' in view.status.text
            release.set()
            assert await task
            assert all(x in view.status.text for x in ('新規 1 件','更新 1 件','復帰 1 件','欠損 1 件'))
            assert not accepted
    finally:
        release.set()
        client.delete()


@pytest.mark.asyncio
async def test_media_preview_supplies_an_owner_checkpoint_to_stop_stale_reads():
    from nicegui import Client, ui
    from pixivvault_nicegui.ui.author_media_view import AuthorMediaView
    from test_author_media_view import parent

    p, accepted = parent()
    captured = []
    async def read(reader, visit, author, *, is_current=None, **kwargs):
        captured.append(is_current)
        if is_current is not None:
            assert is_current()
        return visit(author, **kwargs)
    p.services._run_save_read = read
    client = Client(ui.page('/_rev20_preview_owner_checkpoint'))
    try:
        with client:
            view = AuthorMediaView(p)
            assert await view.preview()
            assert callable(captured[0]) and captured[0]()
            view.generation += 1
            assert not captured[0]()
            assert not accepted
    finally:
        client.delete()
