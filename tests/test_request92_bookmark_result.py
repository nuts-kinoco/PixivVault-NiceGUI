from types import SimpleNamespace

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.ui import pixiv_action_buttons as module
from test_original_author_follow import action_stack


@pytest.mark.asyncio
@pytest.mark.parametrize('status,state', [('confirmed', True), ('already', True), ('confirmed', False), ('already', False)])
async def test_follow_success_message_includes_verified_state(monkeypatch, status, state):
    class Actions:
        cached_verified_account_id = '999'
        def state(self, *args):
            return SimpleNamespace(pending=False, unknown=False, observed=not state)

    class Request:
        def __init__(self, services, current):
            self.actions = services.pixiv_actions
            self.account = '999'
            self.cancelled = lambda: not current()
        async def verify_account(self):
            return '999'
        async def submit(self, intent, **kwargs):
            return SimpleNamespace(status=status, remote_state=state, local_warning=False, reason=None)

    monkeypatch.setattr(module, 'PixivActionRequest', Request)
    client = Client(ui.page('/_follow_success_message'))
    try:
        with client:
            controls = module.PixivActionButtons(SimpleNamespace(closing=False, pixiv_actions=Actions()))
            controls.bind('123', '456')
            assert await controls.click('follow', controls.follow.props['data-action-token'])
            assert ('フォロー中' if state else '未フォロー') in controls.notice.text
            controls.close()
    finally:
        client.delete()


@pytest.mark.asyncio
@pytest.mark.parametrize('result', ['success', 'failure'])
async def test_bookmark_result_updates_button_and_releases_busy(monkeypatch, result):
    class Actions:
        cached_verified_account_id = '999'
        observed = False

        def state(self, *args):
            return SimpleNamespace(pending=False, unknown=False, observed=self.observed)

    actions = Actions()
    services = SimpleNamespace(closing=False, pixiv_actions=actions)

    class Request:
        def __init__(self, services, current):
            self.actions = actions
            self.account = '999'
            self.cancelled = lambda: not current()

        async def verify_account(self):
            return '999'

        async def submit(self, intent, **kwargs):
            if result == 'success':
                actions.observed = True
            return SimpleNamespace(status='confirmed' if result == 'success' else 'rejected',
                                   remote_state=actions.observed, local_warning=False, reason='failed')

    monkeypatch.setattr(module, 'PixivActionRequest', Request)
    client = Client(ui.page('/_request92_bookmark'))
    try:
        with client:
            controls = module.PixivActionButtons(services)
            controls.bind('123', '456')
            assert 'ブックマークします' in controls._tooltips['bookmark'].text
            token = controls.bookmark.props['data-action-token']
            assert await controls.click('bookmark', token) is (result == 'success')
            assert controls.bookmark.enabled
            assert controls.bookmark.text == ('ブクマ解除' if result == 'success' else 'ブクマ')
            assert controls.bookmark.props['icon'] == ('favorite' if result == 'success' else 'favorite_border')
            if result != 'success':
                assert controls.notice.text
            controls.close()
    finally:
        client.delete()


def test_hub_refresh_isolates_broken_binding():
    called = []
    def broken():
        raise RuntimeError('closed')
    hub = object.__new__(module._ClientActions)
    hub.closed = False
    hub._sync_timer = lambda: None
    hub.bindings = [SimpleNamespace(refresh=broken), SimpleNamespace(refresh=lambda: called.append(True))]
    hub.refresh()
    assert called == [True]


@pytest.mark.asyncio
async def test_message_exception_releases_busy(monkeypatch):
    actions = SimpleNamespace(cached_verified_account_id='999', state=lambda *args: SimpleNamespace(pending=False, unknown=False, observed=False))
    services = SimpleNamespace(closing=False, pixiv_actions=actions)
    client = Client(ui.page('/_request92_message'))
    try:
        with client:
            controls = module.PixivActionButtons(services)
            controls.bind('123', '456')
            token = controls.bookmark.props['data-action-token']
            monkeypatch.setattr(controls, '_message', lambda *_: (_ for _ in ()).throw(RuntimeError('closed')))
            try:
                await controls.click('bookmark', token)
            except RuntimeError:
                pass
            assert controls._busy is None
            controls.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_indeterminate_bookmark_reconciles_without_resending(action_stack, monkeypatch):
    from urllib.parse import urlsplit
    from nicegui import core
    import asyncio

    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    stack = action_stack
    reads, posts = [], []
    present = [False]
    def metadata(wid, aid):
        reads.append((wid, aid))
        return {'id': wid, 'userId': aid,
                'bookmarkData': {'id': '888', 'private': False} if present[0] else None}
    def post(request, *args):
        posts.append(urlsplit(request.full_url).path)
        raise TimeoutError('synthetic uncertain result')
    stack.reader.get_artwork_metadata_raw = metadata
    stack.actions._writer._transport = post
    client = Client(ui.page('/_request92_reconcile'))
    try:
        with client:
            services = SimpleNamespace(closing=False, pixiv_actions=stack.actions, live_client=stack.reader)
            controls = module.PixivActionButtons(services)
            controls.bind('123', '456')
            assert not await controls.click('bookmark', controls.bookmark.props['data-action-token'])
            assert controls._selections['bookmark'].action == 'reconcile'
            assert 'ブックマーク結果を確認' in controls._tooltips['bookmark'].text
            assert controls.bookmark.text in controls.notice.text
            assert posts == ['/ajax/illusts/bookmarks/add']
            before = len(reads)
            present[0] = True
            assert await controls.click('bookmark', controls.bookmark.props['data-action-token'])
            assert len(reads) > before
            assert posts == ['/ajax/illusts/bookmarks/add']
            assert controls.bookmark.text == '\u30d6\u30af\u30de\u89e3\u9664'
            assert 'ブックマークを解除' in controls._tooltips['bookmark'].text
            controls.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_hub_refresh_exception_releases_busy(monkeypatch):
    actions = SimpleNamespace(cached_verified_account_id='999', state=lambda *args: SimpleNamespace(pending=False, unknown=False, observed=False))
    client = Client(ui.page('/_request92_hub_error'))
    try:
        with client:
            controls = module.PixivActionButtons(SimpleNamespace(closing=False, pixiv_actions=actions))
            controls.bind('123', '456')
            token = controls.bookmark.props['data-action-token']
            original = controls.hub.refresh
            calls = []
            def fail_once():
                calls.append(True)
                if len(calls) == 1: raise RuntimeError('refresh failed')
                original()
            monkeypatch.setattr(controls.hub, 'refresh', fail_once)
            assert not await controls.click('bookmark', token)
            assert controls._busy is None and controls.bookmark.enabled
            assert len(calls) == 2
            controls.close()
    finally:
        client.delete()
