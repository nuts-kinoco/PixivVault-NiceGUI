import pytest
from pixivvault_nicegui.ranking_source import RankingQuery, RankingSource, RankingUnavailable
from test_ranking_source import Reader

class Vault:
    def status(self):
        return {'open': True, 'mode': 'nana7mi', 'transport_available': True}

@pytest.mark.parametrize('content', ['manga', 'ugoira'])
def test_unsupported_borrowed_category_is_explained_without_request(content):
    reader = Reader()
    with pytest.raises(RankingUnavailable, match='借用プレミアム'):
        RankingSource(reader, Vault()).fetch(RankingQuery(content=content))
    assert reader.calls == []

@pytest.mark.asyncio
async def test_view_explains_unsupported_category_and_retains_old_results():
    from nicegui import Client, ui
    from test_ranking_ui import setup
    from pixivvault_nicegui.ui.ranking_view import RankingView
    services, reader, _ = setup()
    services.ranking_source = RankingSource(reader, Vault())
    client = Client(ui.page('/_uc34_explanation'))
    try:
        with client:
            view = RankingView(services); view.active = True
            view._syncing_controls = True
            view.content.set_value('manga')
            view._syncing_controls = False
            await view.load()
            assert '\u501f\u7528\u30d7\u30ec\u30df\u30a2\u30e0' in view.notice.text
            assert 'OFF' in view.notice.text
            assert reader.calls == []
            view.close()
    finally:
        client.delete(); services.close()
