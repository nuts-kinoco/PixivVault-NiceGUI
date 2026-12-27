"""Regression tests for My Bookmarks '未読のみ' filtering with persisted view history."""
from __future__ import annotations

import asyncio

import pytest
from nicegui import Client, core, ui

from test_managed_download_services import FakeSource
from pixivvault_nicegui.library_filters import LibraryFilters
from pixivvault_nicegui.library_models import LibrarySnapshot, LibraryWork
from pixivvault_nicegui.models import Artwork
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.library_view import LibraryView


@pytest.mark.asyncio
async def test_bookmarks_unread_only_excludes_opened_works_live_and_after_restart_without_network(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    learning_dir = tmp_path / 'learning'
    source = FakeSource()

    services = ApplicationServices(live_client=source, learning_sandbox=learning_dir)
    client = Client(ui.page('/_bm_unread_live'))
    view = None
    try:
        # Initial bookmark fetch once (202 = illustration, 203 = illustration).
        remote_cache, _ = await services.refresh_bookmark_cache()
        assert remote_cache is not None
        # Mark 202 as locally saved (downloaded) and keep 203 undownloaded.
        saved_202 = Artwork('202', 'Saved Bookmark', 'Author', author_id='7')
        services.library = LibrarySnapshot((LibraryWork(saved_202, '7'),))
        services._cached_local_bookmarks = (saved_202,)
        source.calls.clear()

        with client:
            view = LibraryView(services, navigation_view='bookmarks', opening_bookmarks=True)
            view.set_active(True)
            assert view.apply_filters(LibraryFilters(unread_only=True))
            assert {card.work_id for card in view.bookmark_state.matched_items} == {'202', '203'}
            assert set(view.bookmarks.cards) == {'202', '203'}

            # Open undownloaded bookmark 203 in viewer -> recorded in discovery_view_history.
            art_203 = next(c.artwork for c in view.bookmark_state.items if c.work_id == '203')
            await services.learning.record_view('203', artwork=art_203)
            view.refresh_view_history()
            assert {card.work_id for card in view.bookmark_state.matched_items} == {'202'}
            assert set(view.bookmarks.cards) == {'202'}

            # Open downloaded bookmark 202 as well -> also excluded.
            await services.learning.record_view('202', artwork=saved_202)
            view.refresh_view_history()
            assert view.bookmark_state.matched_items == ()
            assert view.bookmarks.cards == {}

            # No additional network requests occurred.
            assert source.calls == []
    finally:
        if view is not None:
            view.close()
        client.delete()
        services.close()

    # Simulate restart with a fresh ApplicationServices sharing the persisted learning DB
    # and cached remote bookmarks (no network calls).
    source2 = FakeSource()
    services2 = ApplicationServices(live_client=source2, learning_sandbox=learning_dir)
    services2._cached_remote_bookmarks = remote_cache
    services2._cached_local_bookmarks = (saved_202,)
    services2.library = LibrarySnapshot((LibraryWork(saved_202, '7'),))
    client2 = Client(ui.page('/_bm_unread_restart'))
    view2 = None
    try:
        # Startup view history load (same call ViewHistoryView performs on boot).
        await services2.learning.view_history()
        with client2:
            view2 = LibraryView(services2, navigation_view='bookmarks', opening_bookmarks=True)
            view2.set_active(True)
            assert view2.apply_filters(LibraryFilters(unread_only=True))
            assert view2.bookmark_state.matched_items == ()
            assert view2.bookmarks.cards == {}
            assert source2.calls == []

            # Turning off unread_only shows both bookmarks again without network calls.
            assert view2.apply_filters(LibraryFilters(unread_only=False))
            assert {card.work_id for card in view2.bookmark_state.matched_items} == {'202', '203'}
            assert source2.calls == []
    finally:
        if view2 is not None:
            view2.close()
        client2.delete()
        services2.close()


@pytest.mark.asyncio
async def test_shell_view_history_update_notifies_bookmarks_host_and_clear_restores_unread(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS
    from pixivvault_nicegui.ui.shell import DemoShell

    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    source = FakeSource()
    services = ApplicationServices(live_client=source, learning_sandbox=tmp_path / 'learning')
    client = Client(ui.page('/_bm_unread_shell'))
    bookmarks_host = None
    try:
        await services.refresh_bookmark_cache()
        source.calls.clear()

        with client:
            bookmarks_host = LibraryView(services, navigation_view='bookmarks', opening_bookmarks=True)
            bookmarks_host.set_active(True)
            assert bookmarks_host.apply_filters(LibraryFilters(unread_only=True))
            assert {c.work_id for c in bookmarks_host.bookmark_state.matched_items} == {'202', '203'}

        # Wire minimal Shell attributes to exercise Shell.set_view_history_count directly.
        fake_shell = NS(
            closed=False,
            view_history_button=object(),
            view_history_badge=NS(set_text=lambda _t: None, set_visibility=lambda _v: None),
            view_history_tooltip=NS(set_text=lambda _t: None),
            view_history=NS(storage=services.learning),
            library=None,
            bookmarks_host=bookmarks_host,
        )

        # Simulate opening work 202 while on another tab (bookmarks_host inactive), then returning.
        bookmarks_host.set_active(False)
        art_202 = next(c.artwork for c in bookmarks_host.bookmark_state.items if c.work_id == '202')
        await services.learning.record_view('202', artwork=art_202)
        DemoShell.set_view_history_count(fake_shell, 1)
        bookmarks_host.set_active(True)
        assert {c.work_id for c in bookmarks_host.bookmark_state.matched_items} == {'203'}
        assert set(bookmarks_host.bookmarks.cards) == {'203'}

        # Clearing view history restores 202 as unread without network calls.
        rows = await services.learning.view_history()
        await services.learning.clear_view_history(rows)
        DemoShell.set_view_history_count(fake_shell, 0)
        assert {c.work_id for c in bookmarks_host.bookmark_state.matched_items} == {'202', '203'}
        assert set(bookmarks_host.bookmarks.cards) == {'202', '203'}
        assert source.calls == []
    finally:
        if bookmarks_host is not None:
            bookmarks_host.close()
        client.delete()
        services.close()
