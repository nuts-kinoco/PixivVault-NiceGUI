"""UC-0505 / UC-0509. Exercise the two views with synthetic HTTP only."""
import asyncio
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from nicegui import Client, core, ui
from required_network_guard import no_network
from test_original_author_follow import action_stack

from pixivvault_nicegui.managed_novel_jobs import PinnedNovelSource
from pixivvault_nicegui.pixiv_actions import ActionNeedsReconciliation
from pixivvault_nicegui.pixiv_write_client import WriteHTTPResponse, WriteIntent
from pixivvault_nicegui.ui.novel_save_view import NovelDownloadView, NovelLibraryView


@pytest.fixture
def novel(action_stack, no_network):
    remote = SimpleNamespace(
        detail=dict(id='123', userId='456', title='Novel', userName='Author',
                    content='Text', bookmarkData=None),
        reads=[], posts=[], delete_response=None,
        response=WriteHTTPResponse(200, b'{"error":false,"body":{}}'))

    def get(request, *args):
        path = urlsplit(request.full_url).path
        if path == '/ajax/novel/123':
            remote.reads.append(path)
            return json.dumps({'error': False, 'body': remote.detail}).encode()
        return action_stack.http.get(request, *args)

    def post(request, *args):
        path = urlsplit(request.full_url).path
        remote.posts.append((path, request.data))
        if path == '/ajax/novels/bookmarks/add':
            remote.detail['bookmarkData'] = {'id': 9876543210, 'private': False}
            if remote.response is None:
                raise TimeoutError()
            return remote.response
        assert path == '/ajax/novels/bookmarks/delete'
        if remote.delete_response is not None:
            return remote.delete_response
        remote.detail['bookmarkData'] = None
        return WriteHTTPResponse(200, b'{"error":false}')

    action_stack.reader._transport = get
    action_stack.actions._writer._transport = post
    return remote


async def click(view):
    buttons = view.pixiv_actions
    return await buttons.click('bookmark', buttons.bookmark.props['data-action-token'])


@pytest.mark.parametrize('in_reader', [False, True], ids=['preview', 'reader'])
async def test_result_check_then_remove_without_replaying_add(action_stack, novel, monkeypatch, in_reader):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    novel.response = None
    actions = action_stack.actions

    async def run_read(reader, method, *args, is_current):
        return await asyncio.to_thread(method, *args)

    services = SimpleNamespace(
        closing=False, pixiv_actions=actions, live_client=action_stack.reader,
        novel_fixture_source=PinnedNovelSource(action_stack.reader, {}),
        novel_jobs=SimpleNamespace(current=lambda *args, **kwargs: None), _run_save_read=run_read)
    client = Client(ui.page('/_novel_bookmark_' + str(in_reader)))
    with client:
        preview = NovelDownloadView(services, navigate=lambda _: None)
        library = NovelLibraryView(services)
        try:
            preview.change_work_id('123')
            preview.author_input.set_value('456')
            assert await preview.lookup(), preview.notice.text
            assert not await click(preview)
            assert preview.pixiv_actions.bookmark.text == 'ブクマ結果を確認'
            op = actions.state('7', 'novel', '123').operation_id
            assert novel.posts[0][0] == '/ajax/novels/bookmarks/add'
            assert json.loads(novel.posts[0][1])['novel_id'] == '123'
            view = preview
            if in_reader:
                preview.set_active(False)
                entry = SimpleNamespace(work_id='123', author='Author', title='Novel', output_format='EPUB',
                    saved=SimpleNamespace(author_id='456', relative_receipt='receipt', metadata={},
                                          output_names=['123.epub']))
                library.presentation.library = lambda: (entry,)
                library.presentation.read_saved = lambda _: 'Text'
                library.presentation.read_images = lambda _: ()
                library.set_active(True)
                assert await library._loading_task
                assert await library.read(entry)
                view = library
            assert view.pixiv_actions.bookmark.text == 'ブクマ結果を確認'
            before = len(novel.reads)
            assert await click(view), view.pixiv_actions.notice.text
            assert len(novel.reads) == before + 1 and len(novel.posts) == 1
            assert actions.result(op).status == 'indeterminate'
            assert actions.reconciliation_result(op).remote_state is True
            assert view.pixiv_actions.bookmark.text == 'ブクマ解除'
            assert await click(view), view.pixiv_actions.notice.text
            assert view.pixiv_actions.bookmark.text == 'ブクマ'
            assert len(novel.posts) == 2 and novel.posts[1][0] == '/ajax/novels/bookmarks/delete'
            assert parse_qs(novel.posts[1][1].decode()) == {'del': ['1'], 'book_id': ['9876543210']}
            novel.response = WriteHTTPResponse(200, b'{"error":false,"body":{}}')
            assert await click(view)
            assert view.pixiv_actions.bookmark.text == 'ブクマ解除'
            assert len(novel.posts) == 3 and novel.posts[2][0] == '/ajax/novels/bookmarks/add'
        finally:
            library.close()
            preview.close()
            client.delete()


def intent(operation='add-novel-0001'):
    return WriteIntent(operation, '7', '123', 'bookmark_add', 'novel', '456', 0)


async def test_missing_post_receipt_verified_by_novel_detail(action_stack, novel):
    outcome = await action_stack.actions.execute(intent())
    assert outcome.status == 'observed' and outcome.remote_state is True
    assert outcome.write_result.status == 'indeterminate'
    assert len(novel.reads) == 2 and len(novel.posts) == 1


@pytest.mark.parametrize('status', [401, 403, 429])
async def test_stopped_add_does_not_read_back_or_repeat(action_stack, novel, status):
    novel.response = WriteHTTPResponse(status, b'{}')
    actions = action_stack.actions
    outcome = await actions.execute(intent())
    assert outcome.status == 'indeterminate' and outcome.write_result.http_status == status
    with pytest.raises(ActionNeedsReconciliation):
        await actions.execute(intent('add-novel-0002'))
    assert len(novel.reads) == len(novel.posts) == 1


async def test_rejected_novel_delete_keeps_bookmark_and_does_not_replay(action_stack, novel):
    novel.detail['bookmarkData'] = {'id': 9876543210}
    novel.delete_response = WriteHTTPResponse(200, b'{"error":true}')
    actions = action_stack.actions
    remove = WriteIntent('delete-novel-0001', '7', '123', 'bookmark_delete', 'novel', '456', 0)
    outcome = await actions.execute(remove)
    assert outcome.status == 'rejected' and outcome.remote_state is True
    assert (await actions.execute(remove)) == outcome
    assert novel.posts == [('/ajax/novels/bookmarks/delete', b'del=1&book_id=9876543210')]


@pytest.mark.parametrize('status', [401, 403, 429])
async def test_stopped_novel_delete_uses_novel_form_once(action_stack, novel, status):
    novel.detail['bookmarkData'] = {'id': 9876543210}
    novel.delete_response = WriteHTTPResponse(status, b'{}')
    actions = action_stack.actions
    remove = WriteIntent('delete-novel-0001', '7', '123', 'bookmark_delete', 'novel', '456', 0)
    outcome = await actions.execute(remove)
    assert outcome.status == 'indeterminate' and outcome.write_result.http_status == status
    with pytest.raises(ActionNeedsReconciliation):
        await actions.execute(WriteIntent('delete-novel-0002', '7', '123', 'bookmark_delete', 'novel', '456', 0))
    assert novel.posts == [('/ajax/novels/bookmarks/delete', b'del=1&book_id=9876543210')]


@pytest.mark.parametrize('invalid', [True, 0, -1, 1.0, '01', 10**20, None])
async def test_invalid_receipt_preserves_unknown_until_explicit_absence(action_stack, novel, invalid):
    novel.response = None
    actions = action_stack.actions
    original = await actions.execute(intent())
    novel.detail['bookmarkData'] = {'id': invalid}
    assert (await actions.reconcile(intent())).status == 'indeterminate'
    assert actions.state('7', 'novel', '123').unknown
    with pytest.raises(ActionNeedsReconciliation):
        await actions.execute(intent('add-novel-0002'))
    novel.detail['bookmarkData'] = None
    result = await actions.reconcile(intent())
    assert result.status == 'observed' and result.remote_state is False
    assert actions.result(intent().operation_id) is original and len(novel.posts) == 1


@pytest.mark.parametrize('field', ['id', 'userId', 'bookmarkData'])
async def test_unmatched_or_incomplete_detail_cannot_resolve_add(action_stack, novel, field):
    novel.response = None
    actions = action_stack.actions
    await actions.execute(intent())
    valid = novel.detail.copy()
    if field == 'bookmarkData':
        del novel.detail[field]
    else:
        novel.detail[field] = '999'
    assert (await actions.reconcile(intent())).status == 'indeterminate'
    assert actions.state('7', 'novel', '123').unknown
    novel.detail = dict(valid, bookmarkData={'id': '9876543210', 'private': False})
    assert (await actions.reconcile(intent())).remote_state is True
    assert len(novel.posts) == 1
