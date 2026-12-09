import pytest
from functools import partial
from types import SimpleNamespace
import json
import logging
import time
from urllib.parse import parse_qs, urlsplit

from pixivvault_nicegui.managed_novel_jobs import PinnedNovelSource
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped
from pixivvault_nicegui.pixiv_read_client import AuthenticationMissing, HTTPStatusRejected, ResponseLimitExceeded
from pixivvault_nicegui.ui.novel_save_view import catalog_failure_reason


class Reader:
    def require_identity(self):
        return '1'

    def get_bookmarked_novels(self, account, rest):
        for number in range(1, 301):
            yield {'id': str(number), 'user_id': '1', 'title': 'synthetic'}


def test_bookmark_catalog_pages_preserve_available_continuation():
    source = PinnedNovelSource(Reader(), {})
    first, more, account = source.catalog_page(None, 'show', offset=0)
    second, still_more, _ = source.catalog_page(None, 'show', offset=256)
    assert len(first) == 256 and more and account == '1'
    assert len(second) == 44 and not still_more
    assert not set(first) & set(second)


@pytest.mark.parametrize(('error', 'expected'), [
    (AuthenticationMissing(), 'auth'), (HTTPStatusRejected(401), 'auth'),
    (ManagedNetworkStopped(401), 'auth'), (ManagedNetworkStopped(403), 'auth'),
    (ManagedNetworkStopped(429), 'stopped'), (HTTPStatusRejected(429), 'stopped'),
    (ResponseLimitExceeded(), 'limit'), (OSError('private detail'), 'other'),
])
def test_catalog_errors_have_distinct_safe_classification(error, expected):
    assert catalog_failure_reason(error) == expected


def test_real_reader_paging_does_not_refetch_and_keeps_last_boundary(tmp_path):
    from pixivvault_nicegui.pixiv_read_client import LivePixivReadClient, _ReadResponse
    cookie = tmp_path / 'synthetic-cookie'
    cookie.write_text('# Netscape HTTP Cookie File\n.pixiv.net\tTRUE\t/\tTRUE\t' +
                      str(int(time.time()) + 3600) + '\tPHPSESSID\t1_synthetic\n', encoding='ascii')
    requests = []
    total = 300
    masked = set()
    def transport(request, timeout, limit, deadline):
        query = parse_qs(urlsplit(request.full_url).query)
        offset, size = int(query['offset'][0]), int(query['limit'][0])
        requests.append((offset, size))
        works = [{'id': str(n + 1), 'userId': '1', 'title': 'synthetic', 'userName': 'synthetic',
                  'url': 'https://i.pximg.net/synthetic.jpg', 'isMasked': n in masked}
                 for n in range(offset, min(offset + size, total))]
        return _ReadResponse(json.dumps({'error': False, 'body': {'works': works}}).encode(), ())
    reader = LivePixivReadClient(cookie, transport=transport)
    reader._verified_identity = '1'
    reader._assert_identity = lambda uid: uid
    try:
        source = PinnedNovelSource(reader, {})
        first, next_offset, _ = source.catalog_page(None, 'show', offset=0)
        boundary = len(requests)
        second, more, _ = source.catalog_page(None, 'show', offset=next_offset)
        assert len(first) == 256 and len(second) == 44 and not more
        assert not set(first) & set(second)
        assert [row[0] for row in first + second] == [str(n) for n in range(1, 301)]
        assert requests[boundary][0] >= max(start + size for start, size in requests[:boundary])
        requests.clear()
        masked.update(range(35))
        first, next_offset, _ = source.catalog_page(None, 'show', offset=0)
        boundary = len(requests)
        second, more, _ = source.catalog_page(None, 'show', offset=next_offset)
        assert [row[0] for row in first + second] == [str(n) for n in range(36, 301)]
        assert requests[boundary][0] >= max(start + size for start, size in requests[:boundary])
        total = 50000
        masked.clear()
        last, more, _ = source.catalog_page(None, 'show', offset=49920)
        assert len(last) == 80 and not more
    finally:
        reader.close()


@pytest.mark.asyncio
async def test_catalog_continuation_renders_through_service_and_view():
    from nicegui import Client, ui
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ui.novel_save_view import NovelDownloadView
    source = PinnedNovelSource(Reader(), {})
    services = SimpleNamespace(novel_jobs=object(), novel_fixture_source=source,
                               preferences=None, closing=False, save_exports=None,
                               pixiv_actions=None)
    services.novel_catalog_page = partial(ApplicationServices.novel_catalog_page, services)
    client = Client(ui.page('/novel-catalog-continuation'))
    try:
        with client:
            view = NovelDownloadView(services, navigate=lambda _: None)
            await view.load_catalog('show')
            assert '256' in view.notice.text and view._catalog_next is not None
            await view.load_catalog_next()
            assert '44' in view.notice.text and view._catalog_next is None
            view.close()
    finally:
        client.delete()


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['choose', 'work', 'format', 'tab', 'input'])
async def test_catalog_cursor_is_cleared_when_selection_changes(action):
    from nicegui import Client, ui
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ui.novel_save_view import NovelDownloadView
    services = SimpleNamespace(novel_jobs=object(), novel_fixture_source=PinnedNovelSource(Reader(), {}),
                               preferences=None, closing=False, save_exports=None, pixiv_actions=None)
    services.novel_catalog_page = partial(ApplicationServices.novel_catalog_page, services)
    client = Client(ui.page('/novel-catalog-invalidation'))
    try:
        with client:
            view = NovelDownloadView(services, navigate=lambda _: None)
            await view.load_catalog('show')
            assert view._catalog_next is not None
            if action == 'choose':
                view.choose_catalog('1', '1', view.epoch, view.selection_revision)
            elif action == 'work':
                view.change_work_id('1')
            elif action == 'format':
                view.change_format('TXT')
            elif action == 'tab':
                view.set_active(False)
            else:
                view.author_input.set_value('1')
            assert view._catalog_next is None
            assert not view.catalog_next_button.visible
            view.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_failed_continuation_keeps_retry_and_previous_rows(caplog):
    from nicegui import Client, ui
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ui.novel_save_view import NovelDownloadView
    services = SimpleNamespace(novel_jobs=object(), novel_fixture_source=PinnedNovelSource(Reader(), {}),
                               preferences=None, closing=False, save_exports=None, pixiv_actions=None)
    original = partial(ApplicationServices.novel_catalog_page, services)
    def page(*args, **kwargs):
        if kwargs.get('offset'):
            raise HTTPStatusRejected(429)
        return original(*args, **kwargs)
    services.novel_catalog_page = page
    client = Client(ui.page('/novel-catalog-retry'))
    try:
        with client:
            view = NovelDownloadView(services, navigate=lambda _: None)
            await view.load_catalog('show')
            before = view._catalog_next
            with caplog.at_level(logging.WARNING):
                await view.load_catalog_next()
            assert view._catalog_next == before and view.catalog_next_button.visible
            assert '停止' in view.notice.text
            assert 'status=429' in caplog.text and 'synthetic' not in caplog.text
            view.close()
    finally:
        client.delete()
