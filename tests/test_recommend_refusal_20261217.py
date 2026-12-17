import asyncio
from types import SimpleNamespace

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateBusy, ManagedNetworkGateStorageError, ManagedNetworkStopped
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected
from pixivvault_nicegui.recommendation_state import RecommendationController, RecommendationGroup, RecommendationSnapshot, RecommendationWork
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.recommend_view import RecommendView


def refusal(kind):
    if kind in ('403', '401'):
        return ManagedNetworkStopped(int(kind))
    if kind == '429':
        error = HTTPStatusRejected(429)
        error.process_rate_stopped = True
        return error
    if kind == 'unknown':
        return ManagedNetworkGateStorageError('unavailable')
    if kind in ('known_busy', 'busy'):
        error = ManagedNetworkGateBusy()
        if kind == 'known_busy':
            error._known_stop = ManagedNetworkStopped(403)
        return error
    return ValueError('ordinary failure')


class Preferences:
    def __init__(self):
        self.revision = 0
        self.settings = {}
    def snapshot(self):
        return self.revision, {}, dict(self.settings)
    def store_acquisition(self, env, revision):
        import json
        assert revision == self.revision
        self.settings['recommend_acquisition_state'] = json.dumps(env)
        self.revision += 1
    def close(self):
        pass


class Fetch:
    def __init__(self, kind):
        self.kind = kind
        self.calls = []
    def fail(self, name):
        self.calls.append(name)
        raise refusal(self.kind)
    def search(self, *args): return self.fail('search')
    def author(self, *args): return self.fail('author')
    def detail(self, *args): return self.fail('detail')


def make_controller(kind):
    work = RecommendationWork('12', author_id='1')
    group = RecommendationGroup('cat', '猫', (work,), total=10)
    author = RecommendationGroup('1', '作者', (work,), total=10)
    snapshot = RecommendationSnapshot(sections=(('certain', (group,)), ('boosted', (author,))),
        boosted=(('1', '作者'),), unavailable=())
    fetch = Fetch(kind)
    controller = RecommendationController(SimpleNamespace(load=lambda: snapshot), Preferences(),
        acquisition=fetch, trend_provider=lambda: [dict(tag='cat'), dict(tag='dog')])
    controller.refresh()
    return controller, fetch


KINDS = ('403', '401', '429', 'unknown', 'known_busy', 'busy', 'ordinary')


@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('operation', ('update', 'next_page', 'boost', 'more_author', 'add_trend'))
def test_acquisition_refusals(kind, operation):
    controller, fetch = make_controller(kind)
    acquisition = controller.acquisition
    acquisition.errors['certain:cat'] = 'fetch_failed_retry_same_page'
    revision = controller.snapshot()['revision']
    callbacks = {
        'update': lambda: controller.update(revision),
        'next_page': lambda: controller.next_page('certain', 'cat', revision),
        'boost': lambda: controller.boost('2', '作者2', True, revision),
        'more_author': lambda: controller.more_author('1', 24, revision),
        'add_trend': lambda: controller.add_trend('dog', '犬', revision),
    }
    if kind != 'ordinary' or operation in ('next_page', 'more_author', 'add_trend'):
        with pytest.raises(type(refusal(kind))): callbacks[operation]()
    else:
        callbacks[operation]()
    if kind != 'ordinary':
        assert len(fetch.calls) == 1
    if kind in ('403', '401', '429', 'unknown', 'known_busy'):
        assert not any(v.startswith('fetch_failed') for v in acquisition.errors.values())
    if kind == 'busy':
        assert acquisition.errors['certain:cat'] == 'fetch_failed_retry_same_page'
    if kind == 'ordinary' and operation == 'next_page':
        assert acquisition.errors['certain:cat'] == 'fetch_failed_retry_same_page'
    if operation == 'boost':
        assert ('2', '作者2') in controller.snapshot()['boosted']


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('operation', ('update', 'next_page', 'boost', 'more_author', 'add_trend', 'detail'))
async def test_client_refusal_controls(kind, operation, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    controller, fetch = make_controller(kind)
    if operation == 'detail':
        original = controller.source.load()
        works = (RecommendationWork('12', author_id='1'), RecommendationWork('13', author_id='1'))
        controller.source.load = lambda: RecommendationSnapshot(
            sections=original.sections + (('superlike', (RecommendationGroup('superlike', 'S', works),)),),
            boosted=original.boosted, unavailable=())
        controller.acquisition.trend_provider = lambda: []
        fetch.author = lambda *args: []
    controller.acquisition.errors['certain:cat'] = 'fetch_failed_retry_same_page'
    services = ApplicationServices(1)
    services.recommendations = controller
    client = Client(ui.page(f'/_fixb_{kind}_{operation}'))
    view = None
    try:
        with client:
            view = RecommendView(services)
            monkeypatch.setattr(view, '_queue_refresh', lambda **kwargs: None)
            view.active = True
            await view.refresh()
            assert view.update_button.enabled
            if operation in ('update', 'detail'): await view.update()
            elif operation == 'next_page': await view.next_page('certain', 'cat')
            elif operation == 'more_author': await view.more_author('1', 24)
            elif operation == 'add_trend': await view.toggle_trend('dog', '犬')
            else:
                revision = view.data['revision']
                await view._change(lambda: controller.boost('2', '作者2', True, revision))
            blocked = kind in ('403', '401', '429', 'unknown', 'known_busy')
            if operation == 'detail':
                assert fetch.calls == (['detail', 'detail'] if kind == 'ordinary' else ['detail'])
            assert view.update_button.enabled is not blocked
            buttons = [n for n in view.body.descendants() if isinstance(n, ui.button) and n.text in ('もっと見る', '取得に失敗しました。再試行')]
            assert buttons
            if blocked:
                assert not any(v.startswith('fetch_failed') for v in controller.acquisition.errors.values())
                assert all(not b.enabled and '再試行' not in b.text for b in buttons)
                assert view.notice.text and '再試行' not in view.notice.text
                view.set_active(False)
                view.set_active(True)
                await view.refresh()
                assert view.update_button.enabled
                buttons = [n for n in view.body.descendants() if isinstance(n, ui.button) and n.text == 'もっと見る']
                assert buttons and all(b.enabled for b in buttons)
            elif kind == 'busy':
                assert '待' in view.notice.text
                assert all(b.enabled for b in buttons)
            else:
                assert '再試行' in view.notice.text
                if operation == 'next_page':
                    assert any('再試行' in b.text and b.enabled for b in buttons)
    finally:
        if view is not None: view.close()
        client.delete()
        services.close()

@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ('403', 'unknown'))
async def test_client_refusal_fallback_hides_stale_retry(kind, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    controller, _ = make_controller(kind)
    controller.acquisition.errors['certain:cat'] = 'fetch_failed_retry_same_page'
    services = ApplicationServices(1)
    services.recommendations = controller
    client = Client(ui.page(f'/_fixe_fallback_{kind}'))
    view = None
    try:
        with client:
            view = RecommendView(services)
            monkeypatch.setattr(view, '_queue_refresh', lambda **kwargs: None)
            view.active = True
            await view.refresh()
            assert any('再試行' in n.text for n in view.body.descendants() if isinstance(n, ui.button))
            read = view._read_publication
            calls = 0
            async def fail_snapshot(callback):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise RuntimeError('snapshot unavailable')
                return await read(callback)
            monkeypatch.setattr(view, '_read_publication', fail_snapshot)
            await view.toggle_trend('dog', '犬')
            buttons = [n for n in view.body.descendants() if isinstance(n, ui.button) and n.text == 'もっと見る']
            assert buttons and all(not b.enabled for b in buttons)
            assert not any('再試行' in n.text for n in view.body.descendants() if isinstance(n, ui.button))
            assert view.notice.text and '再試行' not in view.notice.text
    finally:
        if view is not None: view.close()
        client.delete()
        services.close()

@pytest.mark.parametrize('kind', KINDS[:-1])
@pytest.mark.parametrize('stage', ('author', 'detail'))
def test_update_stops_in_each_later_shelf(kind, stage):
    controller, fetch = make_controller(kind)
    original = controller.source.load()
    work = RecommendationWork('12', author_id='1')
    second_work = RecommendationWork('13', author_id='1')
    controller.source.load = lambda: RecommendationSnapshot(
        sections=original.sections + (('superlike', (RecommendationGroup('superlike', 'S', (work, second_work)),)),),
        boosted=original.boosted, unavailable=())
    controller.acquisition.trend_provider = lambda: []
    if stage == 'detail':
        fetch.author = lambda *args: []
    with pytest.raises(type(refusal(kind))):
        controller.update(controller.snapshot()['revision'])
    assert fetch.calls == [stage]


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', KINDS[:-1])
async def test_ranking_reports_saved_registration_on_refusal(kind):
    from pixivvault_nicegui.ui.ranking_card_menus import RankingCardMenus
    controller, _ = make_controller(kind)
    host = SimpleNamespace(services=SimpleNamespace(recommendations=controller),
        _action_current=lambda: lambda: True)
    messages = []
    host._say_action = messages.append
    assert await RankingCardMenus.boost_author(host, '2', '作者2')
    assert ('2', '作者2') in controller.snapshot()['boosted']
    assert '登録は保存済み' in messages[0]
