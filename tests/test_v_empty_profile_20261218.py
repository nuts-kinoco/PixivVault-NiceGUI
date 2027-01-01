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


@pytest.mark.parametrize('startup', ['sign-in-after-launch', 'already-signed-in'])
def test_profile_shows_only_reader_data_after_sign_in(tmp_path, monkeypatch, startup):
    from nicegui.app.app import State
    from starlette.requests import Request

    from pixivvault_nicegui import owned_https
    from pixivvault_nicegui.managed_network_stop_storage_binding import bind_new_native_storage
    from test_bookmark_native_startup_20261130 import ACCOUNT, WORK, Wire
    from test_stage5_r1_native_storage_binding import _cookie, _profile

    register = bootstrap.register_pages
    _, recovered, _ = _stub_native(monkeypatch)
    monkeypatch.setattr(bootstrap, 'register_pages', register)
    monkeypatch.setattr(bootstrap, '_registered', False)
    monkeypatch.setattr(app.state, _APP_KEY, None, raising=False)
    monkeypatch.setattr(app, '_state', State.STOPPED)
    monkeypatch.setattr(core, 'loop', None)
    monkeypatch.setattr(services, 'generate_demo_artworks',
                        lambda *_: pytest.fail('normal profile must not generate demo works'))
    wire = Wire()
    monkeypatch.setattr(owned_https.OwnedHTTPSConnection, 'connect', lambda conn: wire.connect(conn))
    cookie = _cookie(tmp_path)
    root = tmp_path / 'profile'

    async def exercise():
        monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
        monkeypatch.setattr(app, '_state', State.STARTED)
        first = getattr(app.state, _APP_KEY)
        profile = first.native_profile
        activation = profile.apply_profile_settings.__self__
        assert first.artworks == ()
        assert first.bookmark_remote_snapshot() is None
        if startup == 'sign-in-after-launch':
            assert first.live_client is None and not wire.requests
            assert await activation.import_cookie(cookie, profile.store.snapshot(),
                                                  on_saved=lambda _: None) == 'applied'
            current = activation.current_services()
            assert current is not first and first.closed
        else:
            current = first

        client = Client(page('/v-signed-in'), request=Request(
            {'type': 'http', 'path': '/v-signed-in', 'headers': [], 'query_string': b''}))
        try:
            with client:
                await activation.build_page()
                assert client.pixivvault_shell.services is current
                assert current.live_client is not None and current.artworks == ()
                if startup == 'already-signed-in':
                    # A configured native launch starts auth and media recovery
                    # from the NiceGUI connection callback, after page creation.
                    assert profile.startup_auth_task is None
                    await client.handle_handshake('signed-in', client.id, None, client.id, None)
                    await asyncio.sleep(0)
                    await current.media_startup.drain()
                    assert current.media_startup.ready
                assert profile.startup_auth_task is not None
                await profile.startup_auth_task
                assert profile.auth_status.status.ok
                assert await asyncio.to_thread(current.live_client.verify_identity) == ACCOUNT
                await current.refresh_bookmark_cache(expected_account=ACCOUNT)
                assert [record.remote_id for record in current._remote_records] == [WORK]
                assert len(current.bookmark_remote_snapshot()) == 1
                assert current.bookmark_local_snapshot() == ()
                assert current.library_snapshot().works == ()
                assert all(method == 'GET' for method, *_ in wire.requests)
        finally:
            client.delete()

    monkeypatch.setattr(ui, 'run', lambda **_: asyncio.run(exercise()))
    with isolated_test_workspace(workspace(tmp_path)):
        if startup == 'already-signed-in':
            parent = tmp_path / 'save'
            parent.mkdir()
            scope, _ = _profile(tmp_path, root.name, cookie, parent, prepare=True)
            bind_new_native_storage(scope, parent)
        assert bootstrap.main(['--native', '--no-extension-bridge', '--profile-root', str(root)]) == 0
    assert not recovered and getattr(app.state, _APP_KEY).closed
