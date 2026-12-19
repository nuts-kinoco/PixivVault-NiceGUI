"""Exercise the profile page with only the native window and HTTP wire replaced."""
import asyncio
import json
import socket
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from nicegui import Client, app, core, ui
from nicegui.app.app import State
from nicegui.page import page
from starlette.requests import Request

from pixivvault_nicegui import bootstrap, native_startup, owned_https
from pixivvault_nicegui.services import _APP_KEY
from pixivvault_nicegui.test_owner_runtime import isolated_test_workspace
from pixivvault_nicegui.ui.author_browse_view import AuthorBrowseView
from pixivvault_nicegui.ui.shell import NAVIGATION
from test_bookmark_native_startup_20261130 import ACCOUNT, AUTHOR, WORK, Wire
from test_first_local_start_20261114 import workspace
from test_stage5_r1_native_first_draft_shared import _stub_native
from test_stage5_r1_native_storage_binding import _cookie


def assert_no_fixtures(client):
    for element in client.elements.values():
        text = str(getattr(element, 'text', ''))
        assert not any(word in text for word in ('合成', '架空', 'デモ', '保存試験', '試験保存先')), text


class DownloadWire(Wire):
    def response(self, method, url, headers, data):
        if urlsplit(url).path.endswith('/profile/illusts'):
            self.requests.append((method, url, headers, data))
            return 200, 'application/json', b'{"error":false,"body":{"works":{}}}'
        status, mime, payload = super().response(method, url, headers, data)
        if mime == 'image/png':
            payload = (Path(bootstrap.__file__).parent / 'assets' / 'icon.png').read_bytes()
        if urlsplit(url).path == f'/ajax/illust/{WORK}':
            result = json.loads(payload)
            result['body'].update(illustType=0, pageCount=1, tags={'tags': []})
            payload = json.dumps(result).encode()
        return status, mime, payload


@pytest.mark.parametrize('beside_exe', [False, True])
def test_first_run(tmp_path, monkeypatch, beside_exe):
    register = bootstrap.register_pages
    _, recovered, _ = _stub_native(monkeypatch)
    monkeypatch.setattr(bootstrap, 'register_pages', register)
    monkeypatch.setattr(bootstrap, '_registered', False)
    monkeypatch.setattr(app.state, _APP_KEY, None, raising=False)
    monkeypatch.setattr(app, '_state', State.STOPPED)
    monkeypatch.setattr(core, 'loop', None)
    wire = DownloadWire()
    monkeypatch.setattr(owned_https.OwnedHTTPSConnection, 'connect', lambda conn: wire.connect(conn))
    folder = tmp_path / 'app'
    folder.mkdir()
    cookie = _cookie(tmp_path)
    if beside_exe:
        cookie = cookie.rename(folder / 'cookies.txt')
    monkeypatch.setattr(native_startup, '_application_folder', lambda: folder)

    async def pick(**kwargs):
        assert not kwargs['allow_multiple']
        return (str(cookie),)

    monkeypatch.setattr(app.native, 'main_window', SimpleNamespace(create_file_dialog=pick))

    async def exercise():
        monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
        monkeypatch.setattr(app, '_state', State.STARTED)
        monkeypatch.setattr(socket.socket, 'connect', lambda *_: pytest.fail('external connection'))
        first = getattr(app.state, _APP_KEY)
        profile = first.native_profile
        assert profile.default_parent == folder / 'Images'
        from pixivvault_nicegui.extension_cookie_store import ExtensionCookieStore
        profile.cookie_store_factory = lambda: ExtensionCookieStore(tmp_path / 'credentials', profile=profile.store)
        client = Client(page('/first-run'), request=Request(
            {'type': 'http', 'path': '/first-run', 'headers': [], 'query_string': b''}))
        try:
            with client:
                await profile.apply_profile_settings.__self__.build_page()
                shell = client.pixivvault_shell
                assert first.data_mode == 'profile'
                assert first.artworks == () and not first.failed_records_available
                for key, _ in NAVIGATION:
                    shell.show(key)
                    assert shell.active_tab == key
                    assert_no_fixtures(client)
                assert shell.failed_records is None
                assert not shell.job_views['failed']._latest
                assert not shell.job_views['queue']._latest
                assert not shell.job_views['download'].artworks
                assert not shell.learning.state.artworks
                assert not shell.library.author_cards
                assert not shell.bookmarks_host.bookmark_state.items
                assert not shell.duplicate_view.scan_button.enabled
                shell.show('download')
                shell.show('scheduler')
                scheduler = shell.scheduler_view
                assert scheduler.interval.enabled and scheduler.startup.enabled
                assert not scheduler.run_button.enabled and not scheduler.authors.enabled
                scheduler.interval.set_value('0' if beside_exe else '6')
                assert scheduler.save_button.enabled
                await scheduler.save()
                shell.automation.dialog.close()
                shell.automation.hide()
                shell.open_preferences()
                assert_no_fixtures(client)
                labels = ' '.join(str(getattr(e, 'text', '')) for e in client.elements.values())
                for hint in ('フォロー中の作者がまだ取り込まれていません', '作品単位で選ぶ',
                             'Get cookies.txt LOCALLY', 'PixivVault-Extension', '失敗したジョブはありません'):
                    assert hint in labels
                metadata = shell.preferences_view.controls['meta_backfill_enabled']
                assert metadata.enabled
                metadata.set_value('0')
                await shell.preferences_view.finish_editing()
                assert not shell.preferences_view.opened
                shell.open_preferences()
                assert shell.preferences_view.controls['meta_backfill_enabled'].value == '0'
                assert not wire.requests
                view = shell.profile_view
                assert view.cookie_button.enabled
                next(e.handler for e in view.cookie_button._event_listeners.values()
                     if e.type == 'click')(None)
                await asyncio.sleep(0)
                async with asyncio.timeout(15):
                    while view.editing_busy and not shell.closed:
                        await asyncio.sleep(.02)
                assert profile.store.snapshot().cookie_file is not None, view.status.text
                current = getattr(app.state, _APP_KEY)
                assert current is not first and first.closed, view.status.text
                await profile.startup_auth_task
                assert profile.auth_status.status.ok
                saved = profile.store.snapshot()
                assert saved.save_parent == folder / 'Images'
                assert saved.revision == 1
                if beside_exe:
                    assert saved.cookie_file.is_relative_to(tmp_path / 'credentials')
                else:
                    assert saved.cookie_file == cookie
                assert current.managed_downloads.root.is_relative_to(folder / 'Images')
                assert await asyncio.to_thread(current.live_client.verify_identity) == ACCOUNT
                assert current.preferences.get_setting('meta_backfill_enabled') == '0'
                assert current.enable_managed_scheduler().snapshot().interval_hours == (0 if beside_exe else 6)
                shell = client.pixivvault_shell
                assert shell.services is current
                assert shell.profile_view.cookie_value.text != '未設定'
                await shell.preferences_view.finish_editing()
                shell.show('download')
                await shell.open_view_history()
                assert shell.view_history.opened and shell.view_history.empty.visible
                assert not shell.view_history.rows
                assert_no_fixtures(client)
                shell.view_history.dialog.close()
                author = AuthorBrowseView(current, current.live_client)
                try:
                    await author.show(AUTHOR, 'Author')
                    assert author.visible and author._rendered_records == ()
                    assert_no_fixtures(client)
                finally:
                    author.close()
                download = shell.job_views['download']
                assert download.open_details()
                for media in ('novel', 'ugoira', 'illustration'):
                    download.legacy.select(media)
                    assert download.legacy.selected == media
                    assert_no_fixtures(client)
                managed = download.managed
                managed.direct_input.set_value(WORK)
                assert await managed.lookup_work_id(), managed.notice.text
                managed.select(WORK, True)
                assert await managed.submit(), managed.notice.text
                async with asyncio.timeout(30):
                    while not any(j.state in ('done', 'error') for j in current.jobs.snapshot()):
                        await asyncio.sleep(.05)
                assert current.jobs.snapshot()[0].state == 'done'
                relative, _, digest, *_ = current.managed_downloads.verified_saved_receipt(WORK)
                assert current.managed_downloads.read_saved_page(relative, 0, digest) == (
                    Path(bootstrap.__file__).parent / 'assets' / 'icon.png').read_bytes()
                assert all(method == 'GET' for method, *_ in wire.requests)
        finally:
            client.delete()

    monkeypatch.setattr(ui, 'run', lambda **_: asyncio.run(exercise()))
    monkeypatch.setattr(sys, 'argv', ['PixivVault.exe'])
    monkeypatch.setenv('PIXIVVAULT_PROFILE_ROOT', str(tmp_path / 'profile'))
    from pixivvault_nicegui import crash_evidence
    monkeypatch.setattr(crash_evidence, 'install', lambda **_: None)
    with isolated_test_workspace(workspace(tmp_path)):
        assert bootstrap.main() == 0
    assert not recovered
