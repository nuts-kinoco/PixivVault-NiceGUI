import pytest
from nicegui import Client, ui

from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped
from pixivvault_nicegui.ui.ranking_view import RankingView
from test_y_ranking_r18_20261118 import make


@pytest.mark.asyncio
async def test_ranking_stop_is_shown():
    services, _ = make()
    def stopped(*args, **kwargs):
        raise ManagedNetworkStopped(429)
    services.ranking_source.fetch = stopped
    client = Client(ui.page('/fix9-ranking-stop'))
    try:
        with client:
            view = RankingView(services)
            view.active = True
            await view.load()
            assert '取得停止中です（アクセス制限）' in view.notice.text
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_real_ranking_source_preserves_gate_stop():
    services, _ = make()
    services.ranking_source.vault = None
    sent = []
    def stopped(): raise ManagedNetworkStopped(429)
    services.ranking_source.reader.require_identity = stopped
    services.ranking_source.reader.get_ranking = lambda *a, **k: sent.append(a)
    client = Client(ui.page('/fix9-ranking-real-source-stop'))
    try:
        with client:
            view = RankingView(services)
            view.active = True
            await view.load()
            assert '取得停止中です（アクセス制限）' in view.notice.text
            assert not sent
            view.close()
    finally:
        client.delete()
        services.close()
