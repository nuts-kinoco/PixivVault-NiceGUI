"""First run through the Native bootstrap, settings picker and real gated services."""

import asyncio
import json
from types import SimpleNamespace
from urllib.parse import urlsplit

from nicegui import Client, app, core, ui
from nicegui.app.app import State
from nicegui.page import page
import pytest
from starlette.requests import Request

from pixivvault_nicegui import (
    bootstrap, crash_evidence, managed_network_stop_shared_scope, native_layout, native_startup, owned_https,
)
from pixivvault_nicegui.managed_network_stop_profile_scope import ManagedProfileNetworkStopScope
from pixivvault_nicegui.native_profile import NativeProfileStore, provision_storage
from pixivvault_nicegui.managed_network_stop_storage_binding import (
    bind_new_native_storage, prepare_native_storage_binding,
)
from pixivvault_nicegui.services import _APP_KEY
from pixivvault_nicegui.test_owner_runtime import isolated_test_workspace
from pixivvault_nicegui.ui.pixiv_action_buttons import PixivActionButtons
from pixivvault_nicegui.ui.shell import DemoShell
from stage5_generated_shared_owner import generated_shared_scope
from test_bookmark_native_startup_20261130 import AUTHOR, ORIGINAL, THUMBNAIL, WORK, Wire, click
from test_managed_download_services import png, terminal
from test_stage5_r1_native_storage_binding import _cookie
from tools.ui_smoke_browser import seed_all


class FirstRunWire(Wire):
    def __init__(self):
        super().__init__()
        self.followed = True
        self.image = png('blue')

    def response(self, method, url, headers, data):
        path = urlsplit(url).path
        if path == urlsplit(ORIGINAL).path:
            return 200, 'image/png', self.image
        if path.endswith('/recommends'):
            self.requests.append((method, url, headers, data))
            body = {'users': [], 'thumbnails': {'illust': []}}
            return 200, 'application/json', json.dumps({'error': False, 'body': body}).encode()
        if path.startswith('/ajax/search/artworks/'):
            self.requests.append((method, url, headers, data))
            row = {'id': WORK, 'userId': AUTHOR, 'title': 'Synthetic',
                   'userName': 'Synthetic', 'url': THUMBNAIL, 'tags': ['example']}
            body = {'illustManga': {'data': [row], 'total': 1}}
            return 200, 'application/json', json.dumps({'error': False, 'body': body}).encode()
        if method == 'GET' and path == f'/ajax/illust/{WORK}':
            self.requests.append((method, url, headers, data))
            body = {'id': WORK, 'userId': AUTHOR, 'title': 'Synthetic', 'userName': 'Synthetic',
                    'bookmarkData': self.bookmarks.get('illust'),
                    'illustType': 0, 'pageCount': 1, 'aiType': 1,
                    'urls': {'small': THUMBNAIL}, 'tags': {'tags': [{'tag': 'example'}]}}
            return 200, 'application/json', json.dumps({'error': False, 'body': body}).encode()
        return super().response(method, url, headers, data)


@pytest.mark.parametrize('case', ['fresh', 'folder-first', 'default-images', 'fallback-images', 'registered', 'reference', 'cancel', 'invalid', 401, 403, 429])
def test_pick_cookie_from_a_newly_opened_profile(tmp_path, monkeypatch, case):
    (tmp_path / '.pixivvault-isolated-test-workspace').write_bytes(
        b'PixivVault isolated source test workspace v1\n')
    implicit = case in ('default-images', 'fallback-images', 'registered')
    app_folder = tmp_path / 'app'
    if implicit:
        local = tmp_path / 'local'
        local.mkdir()
        profile = local / 'PixivVault-NiceGUI-Profile'
        app_folder.mkdir()
        monkeypatch.setenv('LOCALAPPDATA', str(local))
        monkeypatch.delenv('PIXIVVAULT_PROFILE_ROOT', raising=False)
        monkeypatch.setattr(bootstrap.sys, 'argv', ['synthetic-pixivvault.exe'])
        monkeypatch.setattr(native_startup, '_application_folder', lambda: app_folder)
        if case == 'fallback-images':
            def deny(_parent):
                raise PermissionError
            monkeypatch.setattr(native_startup, '_probe_default_parent', deny)
    else:
        profile = tmp_path / 'profile'
    if case == 'registered':
        def unexpected_probe(_parent):
            raise AssertionError('an existing save parent must not be probed')
        monkeypatch.setattr(native_startup, '_probe_default_parent', unexpected_probe)
        registered_parent = tmp_path / 'registered-folder'
        registered_parent.mkdir()
        with_store = NativeProfileStore(profile)
        try:
            scope = ManagedProfileNetworkStopScope(profile)
            snapshot = with_store.update(save_parent=registered_parent, expected_revision=0)
            prepare_native_storage_binding(scope, registered_parent)
            provision_storage(snapshot, profile)
            bind_new_native_storage(scope, registered_parent)
        finally:
            with_store.close()
    cookie = _cookie(tmp_path)
    if case == 'invalid':
        cookie.write_text('unreadable input', encoding='utf-8')
    legacy = seed_all(tmp_path) if case == 'reference' else None
    if legacy is not None:
        before = legacy['db'].read_bytes()
        parent = tmp_path / 'selected-storage'
        parent.mkdir()
        store = NativeProfileStore(profile)
        try:
            scope = ManagedProfileNetworkStopScope(profile)
            snapshot = store.update(save_parent=parent, library_readonly_db=legacy['db'],
                                    library_image_root=legacy['images'], expected_revision=0)
            prepare_native_storage_binding(scope, parent)
            provision_storage(snapshot, profile)
            bind_new_native_storage(scope, parent)
        finally:
            store.close()

    if type(case) is int:
        shared = generated_shared_scope(tmp_path)
        shared.gate.trip(case)
        monkeypatch.setattr(managed_network_stop_shared_scope, 'open_existing_windows_user_stop', lambda: shared)
    monkeypatch.setattr(bootstrap, '_registered', False)
    monkeypatch.setattr(app.state, _APP_KEY, None, raising=False)
    monkeypatch.setattr(app.native, 'window_args', {})
    monkeypatch.setattr(app.native, 'settings', {})
    find_spec = bootstrap.importlib.util.find_spec
    monkeypatch.setattr(bootstrap.importlib.util, 'find_spec',
                        lambda name, *a, **kw: object() if name == 'webview' else find_spec(name, *a, **kw))
    monkeypatch.setattr(native_layout, 'current_startup_layout',
                        lambda: SimpleNamespace(width=960, height=720, x=0, y=0))
    monkeypatch.setattr(ui.navigate, 'reload', lambda: None)
    wire = FirstRunWire()
    monkeypatch.setattr(owned_https.OwnedHTTPSConnection, 'connect', lambda conn: wire.connect(conn))

    async def exercise():
        monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
        monkeypatch.setattr(app, '_state', State.STARTED)
        initial = getattr(app.state, _APP_KEY)
        binding = initial.native_profile
        activation = binding.apply_profile_settings.__self__
        initial_shell = final_shell = None
        route = '/_first_cookie'
        client = Client(page(route, reconnect_timeout=1),
                        request=Request({'type': 'http', 'path': route, 'headers': [], 'query_string': b''}))
        chosen_folder = tmp_path / 'picked-destination'
        chosen_folder.mkdir()
        binding.pick_folder = lambda: chosen_folder

        async def pick():
            return None if case == 'cancel' else cookie
        binding.pick_file = pick
        try:
            with client:
                if case == 'folder-first':
                    from pixivvault_nicegui.ui.gallery import GalleryView
                    from pixivvault_nicegui.ui.pixiv_action_buttons import _HUBS
                    from pixivvault_nicegui.ui.ranking_view import RankingView

                    close_calls = []
                    client_cleanup = []
                    gallery_type = RankingView if initial.ranking_source is not None else GalleryView
                    close_gallery = gallery_type.close

                    def record_close(gallery):
                        close_calls.append(gallery)
                        return close_gallery(gallery)

                    monkeypatch.setattr(gallery_type, 'close', record_close)
                    await activation.build_page()
                    initial_shell = client.pixivvault_shell
                    old_hub = _HUBS[client][id(initial)]
                    client.on_delete(lambda: client_cleanup.append('deleted'))
                else:
                    initial_shell = client.pixivvault_shell = DemoShell(initial)
                initial_shell.open_preferences()
                view = initial_shell.profile_view
                controls = {node.props.get('data-testid') for node in client.elements.values()}
                assert 'native-profile-library-section' not in controls
                assert 'native-profile-migration' not in controls
                if legacy is not None:
                    assert any(work.work_id == '101' for work in initial.library.works)
                assert not wire.requests
                if implicit:
                    expected = (app_folder / 'Images' if case == 'default-images' else
                                registered_parent if case == 'registered' else
                                profile.with_name(profile.name + '-storage'))
                    assert view.folder_value.text == str(expected)
                    assert not (app_folder / 'Images').exists()
                if case == 'folder-first':
                    initial_shell.preferences_view.controls['auto_following_sync'].value = '0'
                    view.provider_select.value = 'cpu'
                    await view.choose_folder()
                    assert binding.store.snapshot().save_parent == chosen_folder
                    assert not wire.requests
                    shell = client.pixivvault_shell
                    assert shell is not initial_shell and shell.preferences_view.opened
                    assert old_hub.closed and id(initial) not in _HUBS[client]
                    assert shell.preferences_view.controls['auto_following_sync'].value == '0'
                    view = shell.profile_view
                    assert view.provider_select.value == 'cpu'
                await view.choose_cookie()
                if case == 'folder-first':
                    settings = client.pixivvault_shell.preferences_view
                    assert settings.opened and settings.controls['auto_following_sync'].value == '0'
                    assert settings.native_profile.provider_select.value == 'cpu'
                    await settings.finish_editing()
                    assert not settings.opened
                    assert binding.store.snapshot().similarity_provider == 'cpu'
                    assert activation.current_services().preferences.get_setting('auto_following_sync') == '0'
                    assert binding.store.snapshot().cookie_file == cookie
                    assert binding.launch_snapshot.save_parent == chosen_folder
                    assert activation.current_services().managed_downloads is not None
                    await asyncio.wait_for(binding.startup_auth_task, timeout=35)
                    assert binding.auth_status.status.ok
                    return
                if implicit:
                    assert binding.store.snapshot().save_parent == expected
                    assert binding.launch_snapshot.save_parent == expected
                    assert expected.is_dir()
                    await asyncio.wait_for(binding.startup_auth_task, timeout=35)
                    assert binding.auth_status.status.ok
                    return
                if case in ('cancel', 'invalid'):
                    assert binding.store.snapshot().cookie_file is None
                    assert getattr(app.state, _APP_KEY) is initial
                    assert not wire.requests
                    if case == 'invalid':
                        assert 'Cookieを読み込めません' in view.status.text
                    return

                assert binding.store.snapshot().cookie_file == cookie, 'picker must save without another click'
                services = getattr(app.state, _APP_KEY)
                assert services is not initial and initial.closed
                assert binding.launch_snapshot.save_parent == (
                    parent if legacy is not None else profile.with_name('profile-storage'))
                assert binding.launch_snapshot.save_parent.drive.upper() == 'S:'
                assert services.managed_downloads is not None and services.pixiv_actions is not None
                if type(case) is not int:
                    final_shell = client.pixivvault_shell = DemoShell(services)
                    downloads = final_shell.job_views['download']
                    await downloads.reload()
                await asyncio.wait_for(binding.startup_auth_task, timeout=35)
                if type(case) is int:
                    state = shared.gate.snapshot()
                    assert state.blocked and state.status_code == case
                    assert not wire.requests
                    return
                assert binding.auth_status.status.ok
                if legacy is not None:
                    assert binding.store.snapshot().library_readonly_db == legacy['db']
                    assert services.library_source_db == legacy['db']
                    assert any(work.work_id == '101' for work in services.library.works)
                    assert binding.launch_snapshot.save_parent == parent
                    assert binding.store.snapshot().library_image_root == legacy['images']
                    assert legacy['db'].read_bytes() == before
                async with asyncio.timeout(4):
                    while AUTHOR not in {row['user_id'] for row in downloads.authors}:
                        await asyncio.sleep(.02)
                for tab in ('download', 'queue', 'ranking', 'library', 'bookmarks', 'recommend', 'learning', 'personal'):
                    assert final_shell.buttons[tab].enabled, tab
                    final_shell.show(tab)
                    assert final_shell.active_tab == tab
                assert final_shell.job_views['download'].services is services
                assert final_shell.job_views['queue'].services is services
                assert final_shell.library is not None and final_shell.bookmarks_host is not None
                assert final_shell.recommend_view.controller is services.recommendations
                assert final_shell.learning is not None
                assert final_shell.personal_view.source is not None
                job = await services.save_explicit_work(WORK, operation_id='first-run-save')
                await asyncio.to_thread(terminal, services.static_jobs, job.job_id)
                saved = await services.refresh_library_snapshot()
                assert any(item.work_id == WORK for item in saved.works)
                await final_shell.recommend_view.refresh()
                final_shell.show('ranking')
                await final_shell.gallery.load()
                assert WORK in final_shell.gallery.gallery.cards
                assert await services.refresh_bookmark_cache()
                assert any(item.work_id == WORK for item in services.bookmark_remote_snapshot())

                final_shell.show('personal')
                final_shell.personal_view.add_tag('example')
                await final_shell.personal_view.load(own_once=True)
                assert WORK in final_shell.personal_view.gallery.cards

                actions = PixivActionButtons(services)
                try:
                    actions.bind(WORK, AUTHOR)
                    assert await click(actions, 'bookmark'), actions.notice.text
                    assert await click(actions, 'follow'), actions.notice.text
                finally:
                    actions.close()
        finally:
            try:
                for shell in (initial_shell, final_shell):
                    if shell is not None and not shell.closed:
                        shell.close()
                client.delete()
                if case == 'folder-first':
                    assert close_calls.count(initial_shell.gallery) == 1
                    assert client_cleanup == ['deleted']
                    assert client not in _HUBS
            finally:
                await activation.shutdown()

    starts = []
    def launch(**kwargs):
        starts.append(kwargs['native'])
        asyncio.run(exercise())
    monkeypatch.setattr(ui, 'run', launch)
    previous_capture = crash_evidence._active
    try:
        with isolated_test_workspace(tmp_path):
            argv = None if implicit else ['--native', '--profile-root', str(profile)]
            assert bootstrap.main(argv) == 0
    finally:
        capture = crash_evidence._active
        if capture is not None and capture is not previous_capture:
            capture.close()
    assert starts == [True]
