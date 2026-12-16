from types import SimpleNamespace

import pytest

from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped
from pixivvault_nicegui.recommendation_acquisition import RecommendationAcquisition
from pixivvault_nicegui.ui.recommend_view import RecommendView


def test_recommendation_update_stops_on_gate_before_later_fetches():
    calls = []
    controller = SimpleNamespace(refresh=lambda: None, _snapshot=SimpleNamespace(sections=()))
    acquisition = RecommendationAcquisition(controller)
    state = {'trends': [{'tag': 'a'}, {'tag': 'b'}], 'sections': {},
             'boosted': (), 'hidden_authors': ()}
    acquisition.begin = lambda revision: (state, {'added': [], 'cache': {}})
    acquisition.excluded = lambda state: set()
    acquisition.store = lambda env, revision: {}
    def search(tag, *args):
        calls.append(tag)
        raise ManagedNetworkStopped(429)
    acquisition.search = search
    with pytest.raises(ManagedNetworkStopped):
        acquisition.update(1)
    assert calls == ['a']


@pytest.mark.asyncio
async def test_recommendation_displays_gate_reason():
    view = RecommendView.__new__(RecommendView)
    view.active, view.closed, view.busy, view.epoch = True, False, False, 1
    view.controller = SimpleNamespace(snapshot=lambda: {})
    view.notice = SimpleNamespace(set_text=lambda text: setattr(view, 'message', text))
    view._set_busy = lambda *a, **k: None
    view._finish_operation = lambda: None
    view._publish = lambda *a, **k: True
    async def read(callback): return callback(), None
    view._read_publication = read
    def stopped(): raise ManagedNetworkStopped(429)
    assert not await view._change(stopped)
    assert '取得停止中です（アクセス制限）' in view.message
