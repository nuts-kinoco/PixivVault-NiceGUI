from types import SimpleNamespace as NS

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.ui.author_browse_view import _Services as AuthorServices
from pixivvault_nicegui.ui.pixiv_action_buttons import PixivActionButtons, refresh_client_pixiv_actions
from pixivvault_nicegui.ui.ranking_view import _ViewServices as RankingServices
from pixivvault_nicegui.ui.recommendation_viewer import _ViewerServices as RecommendationServices


@pytest.fixture
def action_bindings():
    client = Client(ui.page('/_fix2_action_bindings'))
    followed = False

    def state(account, kind, target):
        return NS(pending=False, unknown=False, observed=followed if kind == 'user' else False)

    async def execute(intent, *, cancelled, **kwargs):
        nonlocal followed
        assert not cancelled()
        followed = True
        return NS(status='confirmed', local_warning=False)

    actions = NS(cached_verified_account_id='7', state=state, execute=execute)
    services = NS(pixiv_actions=actions, images=None)
    author = AuthorServices(services)
    ranking = RankingServices(services)
    recommendation = RecommendationServices(ranking)
    try:
        with client:
            controls = [PixivActionButtons(proxy) for proxy in (services, author, ranking, recommendation)]
            for control in controls:
                control.bind('11', '12')
            yield client, services, ranking, actions, controls
    finally:
        client.delete()


async def test_follow_update_is_immediate_across_viewer_proxies(action_bindings):
    _, _, _, _, (main, author, ranking, recommendation) = action_bindings
    assert await main.click('follow', main.follow.props['data-action-token'])
    # The author viewer already shared the app hub at afcc8da6.
    assert author.follow.text == 'フォロー解除'
    assert ranking.follow.text == recommendation.follow.text == 'フォロー解除'


async def test_preference_notification_refreshes_all_proxies(action_bindings):
    client, services, proxy, _, controls = action_bindings
    services.pixiv_actions = None
    refresh_client_pixiv_actions(proxy, client)
    assert all(not control.follow.enabled and not control.bookmark.enabled for control in controls)


async def test_preference_reenable_restarts_one_timer_for_all_proxies(action_bindings):
    _, services, _, actions, controls = action_bindings
    timer = controls[0].hub.timer
    assert timer.active
    services.pixiv_actions = None
    refresh_client_pixiv_actions(services)
    assert not timer.active
    services.pixiv_actions = actions
    refresh_client_pixiv_actions(services)
    assert timer.active
    assert all(control.hub.timer is timer for control in controls)
    assert all(control.follow.enabled for control in controls)


@pytest.mark.parametrize('phase', ['start', 'result', 'action_error'])
async def test_notice_failure_does_not_escape_and_buttons_reenable(action_bindings, monkeypatch, phase):
    from pixivvault_nicegui.pixiv_actions import ActionBusy
    _, _, _, actions, controls = action_bindings
    control = controls[0]
    original = control.notice.set_text
    calls = []
    def set_text(message):
        calls.append(message)
        if phase == 'start' or (phase != 'start' and len(calls) > 1):
            raise RuntimeError('disconnected notice')
        original(message)
    monkeypatch.setattr(control.notice, 'set_text', set_text)
    if phase == 'action_error':
        async def busy(*args, **kwargs):
            raise ActionBusy()
        monkeypatch.setattr(actions, 'execute', busy)
    assert not await control.click('follow', control.follow.props['data-action-token'])
    assert control._busy is None
    assert control.follow.enabled and control.bookmark.enabled
    assert all(other.follow.enabled for other in controls)


async def test_timer_failure_does_not_prevent_button_refresh(action_bindings, monkeypatch):
    _, _, _, _, controls = action_bindings
    control = controls[0]
    def fail():
        raise RuntimeError('disconnected timer')
    monkeypatch.setattr(control.hub, '_sync_timer', fail)
    assert await control.click('follow', control.follow.props['data-action-token'])
    assert control._busy is None
    assert all(other.follow.enabled and other.bookmark.enabled for other in controls)
