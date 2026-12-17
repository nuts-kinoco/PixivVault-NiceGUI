"""通常プロファイルと明示的なデモ起動を区別する。"""
import asyncio
import socket

import pytest
from nicegui import Client, app, core, ui
from nicegui.page import page

from pixivvault_nicegui import bootstrap, services
from pixivvault_nicegui.services import _APP_KEY, ApplicationServices
from pixivvault_nicegui.test_owner_runtime import isolated_test_workspace
from pixivvault_nicegui.ui.shell import NAVIGATION, build_demo_page
from test_first_local_start_20261114 import workspace
from test_stage5_r1_native_first_draft_shared import _stub_native


@pytest.mark.asyncio
async def test_profile_start_has_no_demo_and_tabs_are_safe(tmp_path, monkeypatch):
    register = bootstrap.register_pages
    _, recovered, _ = _stub_native(monkeypatch)
    monkeypatch.setattr(bootstrap, 'register_pages', register)
    monkeypatch.setattr(bootstrap, '_registered', False)
    monkeypatch.setattr(app.state, _APP_KEY, None, raising=False)
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    monkeypatch.setattr(socket.socket, 'connect', lambda *a, **kw: (_ for _ in ()).throw(AssertionError('network')))
    original_generator = services.generate_demo_artworks
    calls = []
    monkeypatch.setattr(services, 'generate_demo_artworks', lambda count: (calls.append(count), original_generator(count))[1])
    observed = []

    def run(**kwargs):
        service = getattr(app.state, _APP_KEY)
        client = Client(page('/v-empty'))
        try:
            with client:
                build_demo_page()
                shell = client.pixivvault_shell
                for key, _ in NAVIGATION:
                    shell.show(key)
                    observed.append((key, shell.active_tab))
                    if key == 'ranking':
                        print('TAB ranking cards', len(shell.gallery.cards) if hasattr(shell.gallery, 'cards') else len(shell.gallery.gallery.cards))
                    elif key == 'learning':
                        print('TAB learning candidates', len(shell.learning.state.artworks))
                    elif key == 'library':
                        print('TAB library author cards', len(shell.library.author_cards))
                    elif key == 'bookmarks':
                        print('TAB bookmarks cards', len(shell.bookmarks_host.bookmarks.cards),
                              'items', len(shell.bookmarks_host.bookmark_state.items))
                print('SWEEP', observed, 'artworks', len(service.artworks),
                      'remote', len(service.bookmark_remote_snapshot() or ()),
                      'local', len(service.bookmark_local_snapshot()),
                      'library', len(service.library_snapshot().works))
                assert service.artworks == ()
                assert calls == []
                assert service.bookmark_remote_snapshot() is None
                assert service.bookmark_local_snapshot() == ()
                assert service.library_snapshot().works == ()
                shell.show('bookmarks')
                assert shell.bookmarks_host.bookmarks.message.text == 'まだブックマーク一覧を取得していません'
                assert shell.bookmarks_host.bookmarks.retry.text == '更新'
                shell.bookmarks_host.refresh_bookmarks()
                assert shell.bookmarks_host.bookmarks.message.text == 'まだブックマーク一覧を取得していません'
                shell.show('ranking')
                assert shell.gallery.notice.text == '条件を選び、取得してください。'
                with pytest.raises(StopIteration):
                    shell.gallery.refresh().send(None)
                shell.show('learning')
                assert shell.learning.state.artworks == ()
                assert shell.learning.empty_card.visible
                assert not shell.learning.candidate_header.visible
        finally:
            client.delete()

    monkeypatch.setattr(ui, 'run', run)
    with isolated_test_workspace(workspace(tmp_path)):
        assert bootstrap.main(['--native', '--no-extension-bridge', '--profile-root', str(tmp_path / 'profile')]) == 0
    assert not recovered
    assert len(observed) == len(NAVIGATION)


def test_profileless_demo_keeps_existing_fixtures():
    service = ApplicationServices()
    try:
        assert len(service.artworks) == 120
        assert len(service.bookmark_remote_snapshot()) == 110
        assert len(service.bookmark_local_snapshot()) == 40
    finally:
        service.close()
