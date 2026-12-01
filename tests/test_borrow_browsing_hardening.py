import pytest
from nicegui import Client, ui

from pixivvault_nicegui.external_vault import VaultError
from pixivvault_nicegui.ranking_source import RankingQuery, RankingSource
from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView
from test_p3_viewer_author import AuthorPremium, Reader, services
from test_premium_borrow_routes import ConfiguredPremium, OwnReader, row


@pytest.mark.asyncio
async def test_author_empty_page_then_redacted_cards_with_missing_owner():
    class Premium(AuthorPremium):
        def user_illusts(self, *args, **kwargs):
            payload = super().user_illusts(*args, **kwargs)
            if kwargs["offset"] == 0:
                return dict(payload, illusts=[])
            return dict(payload, illusts=[
                None, {"id": "101", "title": "hidden", "is_deleted": True},
                {"id": "102", "visible": False, "title": "hidden", "user": {"id": "91"}},
                {"id": "103", "user": {"id": "91"}, "type": "ugoira",
                 "page_count": "1", "total_bookmarks": 0},
            ])

    reader = Reader()
    svc = services(reader)
    vault = svc.external_vault = Premium()
    client = Client(ui.page("/_borrow_empty_author"))
    try:
        with client:
            overlay = AuthorBrowseView(svc, reader)
            try:
                await overlay.show("91", "Author")
                assert not overlay.gallery.cards and overlay.gallery.more_button.visible
                await overlay.load_more()
                assert tuple(overlay.gallery.cards) == ("101", "102", "103")
                assert overlay.unavailable_works == {"101", "102"}
                for wid in overlay.unavailable_works:
                    card = overlay.gallery.cards[wid].data
                    assert card["title"] != "hidden"
                    assert not card["open_without_image"] and not card["menu"] and not card["actions"]
                    overlay.gallery.open(wid)
                assert not overlay.gallery.more_button.visible
                assert len(vault.calls) == 2 and not reader.authors
            finally:
                overlay.close()
    finally:
        client.delete()


def test_ranking_keeps_redacted_positions_and_pins_continuation():
    class Premium(ConfiguredPremium):
        supports_page_sessions = True
        session = object()

        def ranking(self, **kwargs):
            self.calls.append(kwargs)
            if kwargs["offset"]:
                assert kwargs["page_session"] is self.session
                return {"illusts": [row(14)], "_borrow_session": self.session}
            return {
                "illusts": [None, dict(row(), visible=False, title="hidden"), row(13)],
                "next_url": "https://app-api.pixiv.net/v1/illust/ranking?mode=day&offset=3",
                "_borrow_session": self.session,
            }

    own, vault = OwnReader(), Premium()
    source = RankingSource(own, vault)
    query = RankingQuery()
    first = source.fetch(query)
    assert [(item.rank, item.unavailable) for item in first.items] == [(2, True), (3, False)]
    assert not first.items[0].record.thumbnail and first.items[0].record.title != "hidden"
    continuation = source.fetch(query, 2, previous=first)
    assert [item.rank for item in continuation.items] == [4]
    assert len(vault.calls) == 2 and not own.calls


def test_ranking_does_not_publish_or_use_a_changed_paging_account():
    class Premium(ConfiguredPremium):
        supports_page_sessions = True

        def ranking(self, **kwargs):
            self.calls.append(kwargs)
            return {
                "illusts": [row()],
                "next_url": "https://app-api.pixiv.net/v1/illust/ranking?offset=2",
            }

    own, vault = OwnReader(), Premium()
    with pytest.raises(VaultError, match="paging-account-unavailable"):
        RankingSource(own, vault).fetch(RankingQuery())
    assert len(vault.calls) == 1 and not own.calls
