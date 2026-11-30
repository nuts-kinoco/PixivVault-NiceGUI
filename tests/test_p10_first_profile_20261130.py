"""First setup through the settings button, using the normal profile bootstrap."""
import asyncio
from threading import Event, Lock
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from nicegui import Client, app, background_tasks, core, ui
from nicegui.app.app import State
from nicegui.page import page
from starlette.requests import Request

from pixivvault_nicegui import bootstrap, owned_https
from pixivvault_nicegui.native_profile import STORAGE_FOLDER
from pixivvault_nicegui.native_startup import native_entry_arguments
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected
from pixivvault_nicegui.services import _APP_KEY
from pixivvault_nicegui.test_owner_runtime import isolated_test_workspace
from pixivvault_nicegui.ui.shell import build_demo_page
from test_bookmark_native_startup_20261130 import ACCOUNT, Wire
from test_first_local_start_20261114 import workspace
from test_stage5_r1_native_first_draft_shared import _stub_native
from test_stage5_r1_native_storage_binding import _cookie


def test_explicit_off_is_retained_when_reopening_a_migrated_profile(tmp_path):
    from pixivvault_nicegui.preferences import PreferencesStore

    path = tmp_path / 'preferences.sqlite3'
    store = PreferencesStore(path)
    try:
        store.set_setting('pixiv_actions_enabled', '0')
    finally:
        store.close()
    store = PreferencesStore(path)
    try:
        assert store.get_setting('pixiv_actions_enabled') == '0'
    finally:
        store.close()


def page_client():
    return Client(page('/'), request=Request({
        'type': 'http', 'path': '/', 'headers': [], 'query_string': b'',
    }))


async def save_settings(folder=None, cookie=None, model=None):
    client = page_client()
    try:
        with client:
            build_demo_page()
            shell = client.pixivvault_shell
            shell.open_preferences()
            view = shell.profile_view
            if folder is not None:
                view.draft_parent = folder
            if cookie is not None:
                view.draft_cookie = cookie
            if model is not None:
                view.draft_model = model
            click = next(event for event in view.save_button._event_listeners.values()
                         if event.type == 'click')
            running = set(background_tasks.running_tasks)
            click.handler(None)
            tasks = background_tasks.running_tasks - running
            if tasks:
                await asyncio.gather(*tasks)
            return view.status.text
    finally:
        client.delete()


@pytest.mark.parametrize('trigger', ['settings-cookie', 'extension-cookie', 'retry-in-flight'])
def test_request_safety_survives_two_profile_replacements(tmp_path, monkeypatch, trigger):
    register = bootstrap.register_pages
    _, recovered, _ = _stub_native(monkeypatch)
    monkeypatch.setattr(bootstrap, 'register_pages', register)
    monkeypatch.setattr(bootstrap, '_registered', False)
    monkeypatch.setattr(app.state, _APP_KEY, None, raising=False)
    monkeypatch.setattr(app, '_state', State.STOPPED)
    monkeypatch.setattr(core, 'loop', None)
    monkeypatch.setattr(ui.navigate, 'reload', lambda: None)
    wire = Wire()
    monkeypatch.setattr(owned_https.OwnedHTTPSConnection, 'connect', lambda connection: wire.connect(connection))
    folder = tmp_path / 'save'
    folder.mkdir()
    cookie = _cookie(tmp_path)
    root = tmp_path / 'profile'

    async def exercise():
        monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
        monkeypatch.setattr(app, '_state', State.STARTED)
        first = getattr(app.state, _APP_KEY)
        binding = first.native_profile
        retry = first._request_retry
        admission = first._request_admission
        waiting, resume = Event(), Event()
        tries = []
        in_flight = None

        if trigger == 'retry-in-flight':
            from pixivvault_nicegui import request_policy

            def wait(_delay, _deadline, *, clock, sleep):
                waiting.set()
                assert resume.wait(20), 'test did not release the retry'

            def transient_failure():
                tries.append(1)
                raise HTTPStatusRejected(503)

            def run_retry():
                with pytest.raises(HTTPStatusRejected) as failure:
                    retry.execute(transient_failure, deadline=time.monotonic() + 30)
                assert failure.value.status_code == 503

            monkeypatch.setattr(request_policy, '_wait', wait)
            first.preferences.set_setting('api_retry_count', '3')
            in_flight = asyncio.create_task(asyncio.to_thread(run_retry))
        else:
            first.preferences.set_setting('api_retry_count', '1')

            def rate_limited():
                raise HTTPStatusRejected(429)

            with pytest.raises(HTTPStatusRejected) as failure:
                retry.execute(rate_limited, deadline=time.monotonic() + 5)
            assert failure.value.status_code == 429

        try:
            if in_flight is not None:
                assert await asyncio.to_thread(waiting.wait, 5)
                assert tries == [1]
                first.preferences.set_setting('api_retry_count', '1')
            record = retry.progress_snapshot()[0]
            fields = ('notice_id', 'phase', 'attempt', 'limit', 'status')
            expected = tuple(record[key] for key in fields)

            if trigger == 'extension-cookie':
                binding.bind_loop(asyncio.get_running_loop())
                binding.store.update(cookie_file=cookie, expected_revision=binding.store.snapshot().revision)
                first._extension_cookie_received()
                assert binding._cookie_activation_task is not None
                await binding._cookie_activation_task
            else:
                await save_settings(cookie=cookie)
            second = getattr(app.state, _APP_KEY)
            assert second is not first and first.closed and second.live_client is not None
            assert {'auto_following_sync', 'display_image_concurrency'} <= second.preference_consumers()
            second.preferences.set_setting('display_image_concurrency', '10')
            second.apply_preferences()
            await binding.startup_auth_task
            first_activation_sends = len(wire.requests)

            await save_settings(folder=folder)
            third = getattr(app.state, _APP_KEY)
            assert third is not second and second.closed and third.managed_downloads is not None
            assert third.preferences.get_setting('display_image_concurrency') == '10'
            assert third._display_image_concurrency.limit == 10
            assert third.live_client._transport.cdn.concurrency.limit == 10
            assert binding.store.snapshot().cookie_file == cookie
            assert binding.store.snapshot().save_parent == folder
            await binding.startup_auth_task

            if in_flight is None:
                assert (first_activation_sends, len(wire.requests)) == (0, 0)
                assert binding.auth_status.status.level == 'stopped'
                assert '429' in binding.auth_status.status.text
                with pytest.raises(HTTPStatusRejected) as failure:
                    await asyncio.to_thread(third.live_client.verify_identity)
                assert failure.value.status_code == 429
                assert not wire.requests
                assert third.following_sync.snapshot(ACCOUNT).last_synced_at is None
            for services in (second, third):
                assert services._request_retry is retry
                assert services._request_admission is admission
            assert expected in {tuple(entry[key] for key in fields) for entry in retry.progress_snapshot()}
            assert retry.settings().retry_limit == 1
        finally:
            resume.set()
            if in_flight is not None:
                await in_flight
                assert tries == [1, 1, 1]

    monkeypatch.setattr(ui, 'run', lambda **_: asyncio.run(exercise()))
    with isolated_test_workspace(workspace(tmp_path)):
        assert bootstrap.main(native_entry_arguments(['--native', '--profile-root', str(root)])) == 0
    assert not recovered and getattr(app.state, _APP_KEY).closed


@pytest.mark.parametrize('order', [
    'folder-first', 'cookie-first', 'together', 'model-later', 'extension-first', 'stopped',
])
def test_first_settings_apply_inside_same_application(tmp_path, monkeypatch, order):
    register = bootstrap.register_pages
    _, recovered, _ = _stub_native(monkeypatch)
    monkeypatch.setattr(bootstrap, 'register_pages', register)
    monkeypatch.setattr(bootstrap, '_registered', False)
    monkeypatch.setattr(app.state, _APP_KEY, None, raising=False)
    monkeypatch.setattr(app, '_state', State.STOPPED)
    monkeypatch.setattr(core, 'loop', None)
    reloads = []
    monkeypatch.setattr(ui.navigate, 'reload', lambda: reloads.append(True))
    wire = Wire()
    monkeypatch.setattr(owned_https.OwnedHTTPSConnection, 'connect', lambda connection: wire.connect(connection))
    folder = tmp_path / 'save'
    folder.mkdir()
    cookie = _cookie(tmp_path)
    root = tmp_path / 'profile'
    model = tmp_path / 'model' / 'egara.onnx'
    model.parent.mkdir()
    model.write_bytes(b'synthetic unused model')

    async def exercise():
        monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
        monkeypatch.setattr(app, '_state', State.STARTED)
        first = getattr(app.state, _APP_KEY)
        assert first.live_client is None and first.managed_downloads is None
        # Preserve preferences explicitly saved before either prerequisite.
        first.preferences.set_setting('extension_bridge_enabled', '0')
        first.preferences.set_setting('pixiv_actions_enabled', '0')
        if order != 'model-later':
            first.preferences.set_setting('embed_auto_on_download', '0')
        if order == 'extension-first':
            binding = first.native_profile
            binding.bind_loop(asyncio.get_running_loop())
            binding.store.update(cookie_file=cookie, expected_revision=binding.store.snapshot().revision)
            first._extension_cookie_received()
            activation = getattr(binding, '_cookie_activation_task', None)
            if activation is not None:
                await activation
            assert getattr(app.state, _APP_KEY).live_client is not None
            status = await save_settings(folder=folder)
        elif order == 'folder-first':
            status = await save_settings(folder=folder)
            assert (folder / STORAGE_FOLDER).is_dir(), status
            assert getattr(app.state, _APP_KEY).live_client is None
            await save_settings(cookie=cookie)
        elif order == 'cookie-first':
            status = await save_settings(cookie=cookie)
            cookie_ready = getattr(app.state, _APP_KEY)
            assert cookie_ready.ranking_source is not None, status
            assert cookie_ready.following_sync is not None
            await cookie_ready.native_profile.startup_auth_task
            assert cookie_ready.following_sync.snapshot(ACCOUNT).last_synced_at is not None
            follow_root = cookie_ready.following_sync_root
            await save_settings(folder=folder)
            assert getattr(app.state, _APP_KEY).following_sync_root == follow_root
        else:
            if order == 'stopped':
                first.native_profile.shared_network_stop_scope.gate.trip(403)
            status = await save_settings(folder, cookie)
        if order == 'model-later':
            before_model = getattr(app.state, _APP_KEY)
            lease = before_model.tray.hold_idle_jobs()
            assert lease
            try:
                previous = before_model.native_profile.store.snapshot()
                assert '処理中' in await save_settings(model=model)
                assert before_model.native_profile.store.snapshot() == previous
            finally:
                before_model.tray.release_idle_jobs(lease)
            status = await save_settings(model=model)
        current = getattr(app.state, _APP_KEY)
        assert reloads and first.closed, status
        assert current.native_profile is first.native_profile
        assert current.managed_downloads is not None and current.live_client is not None
        assert current.novel_jobs is not None and current.ugoira is not None
        assert current.discovery is not None and current.duplicate_inspection is not None
        assert current.save_exports is not None and current.recommendations is not None
        assert current.preferences.path == first.preferences.path
        assert current.pixiv_actions is None
        if order == 'model-later':
            assert current.similarity_analysis_enabled, status
            assert current.similarity_analysis_status()['started']
            assert current.similarity_auto_enabled()
        else:
            assert not current.similarity_auto_enabled()
        assert not current.native_profile.cookie_replaced_since_launch()
        if order == 'stopped':
            await current.native_profile.startup_auth_task
            assert current.native_profile.shared_network_stop_scope.gate.snapshot().status_code == 403
            assert current.following_sync.snapshot(ACCOUNT).last_synced_at is None
            assert not wire.requests
            return

        client = page_client()
        try:
            with client:
                build_demo_page()
                shell = client.pixivvault_shell
                assert all(shell._tab_available(tab) for tab in (
                    'library', 'bookmarks', 'recommend', 'metadata', 'history', 'dedup'))
                shell.open_preferences()
                preferences = shell.preferences_view
                if order == 'model-later':
                    preferences.controls['embed_auto_on_download'].value = '0'
                    assert preferences.save() and not current.similarity_auto_enabled()
                    assert current.similarity_analysis_status()['phase'] == 'paused'
                preferences.controls['pixiv_actions_enabled'].value = '1'
                assert preferences.save() and current.pixiv_actions is not None
                preferences.controls['pixiv_actions_enabled'].value = '0'
                assert preferences.save() and current.pixiv_actions is None
            await current.native_profile.startup_auth_task
            saved = current.following_sync.snapshot(ACCOUNT)
            following = [parse_qs(urlsplit(url).query)['rest'][0]
                         for _, url, _, _ in wire.requests if '/following?' in url]
            auth = current.native_profile.auth_status.status
            assert auth.ok, (auth.level, auth.text, len(wire.requests))
            assert saved.last_synced_at is not None, following
            assert following[-2:] == ['show', 'hide']
            assert wire.posts == []
        finally:
            client.delete()

    monkeypatch.setattr(ui, 'run', lambda **_: asyncio.run(exercise()))
    with isolated_test_workspace(workspace(tmp_path)):
        assert bootstrap.main(native_entry_arguments(['--native', '--profile-root', str(root)])) == 0
    assert not recovered and getattr(app.state, _APP_KEY).closed


def test_profile_replacement_drains_old_thumbnail_workers_and_cdn_batch(tmp_path, monkeypatch):
    from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
    from test_bookmark_native_startup_20261130 import PNG

    register = bootstrap.register_pages
    _stub_native(monkeypatch)
    monkeypatch.setattr(bootstrap, 'register_pages', register)
    monkeypatch.setattr(bootstrap, '_registered', False)
    monkeypatch.setattr(app.state, _APP_KEY, None, raising=False)
    monkeypatch.setattr(app, '_state', State.STOPPED)
    monkeypatch.setattr(core, 'loop', None)
    monkeypatch.setattr(ui.navigate, 'reload', lambda: None)

    wire = Wire()
    normal_response = wire.response
    sent_lock = Lock()
    release, batch_started, closing, replacing = Event(), Event(), Event(), Event()
    sent = []

    def response(method, url, headers, data):
        if not urlsplit(url).path.startswith('/thumbnail/'):
            return normal_response(method, url, headers, data)
        with sent_lock:
            sent.append(urlsplit(url).path)
            if len(sent) == 10:
                batch_started.set()
        assert release.wait(15), 'test did not release the image batch'
        return 200, 'image/png', PNG

    monkeypatch.setattr(wire, 'response', response)
    monkeypatch.setattr(owned_https.OwnedHTTPSConnection, 'connect', lambda connection: wire.connect(connection))
    cookie = _cookie(tmp_path)
    folder = tmp_path / 'save'
    folder.mkdir()
    root = tmp_path / 'profile'

    async def exercise():
        monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
        monkeypatch.setattr(app, '_state', State.STARTED)
        await save_settings(cookie=cookie)
        old = getattr(app.state, _APP_KEY)
        old.preferences.set_setting('display_image_concurrency', '10')
        old.apply_preferences()
        binding = old.native_profile
        await binding.startup_auth_task
        display = old.live_client._transport.cdn
        prefetch = old.images._thumbnail_prefetch
        records = tuple(
            RemoteBookmark(str(wid), 'illustration', 'show', 'Synthetic', '55', '', (),
                           f'https://i.pximg.net/thumbnail/{wid}.png', '', 1, 0, 0)
            for wid in range(1, 13)
        )
        pin = old.acquire_ranking_images(records)
        owner = object()
        activation = binding.apply_profile_settings.__self__
        settings_for, replace, close = activation._settings_for, activation._replace, prefetch.close

        def start_prefetch_after_settings(snapshot):
            values = settings_for(snapshot)
            pin.prefetch_thumbnails(owner, (record.work_id for record in records))
            assert batch_started.wait(8)
            return values

        def close_prefetch():
            closing.set()
            return close()

        def replace_services(*args):
            replacing.set()
            return replace(*args)

        monkeypatch.setattr(activation, '_settings_for', start_prefetch_after_settings)
        monkeypatch.setattr(activation, '_replace', replace_services)
        monkeypatch.setattr(prefetch, 'close', close_prefetch)
        saving = asyncio.create_task(save_settings(folder=folder))
        try:
            assert await asyncio.to_thread(closing.wait, 10)
            assert display.batch is not None
            replaced_before_drain = await asyncio.to_thread(replacing.wait, 1)
        finally:
            release.set()
            try:
                await saving
            finally:
                pin.close()

        assert not replaced_before_drain
        new = getattr(app.state, _APP_KEY)
        assert new is not old and old.closed
        assert new.managed_downloads is not None
        assert new._display_image_concurrency.limit == 10
        assert new.live_client._transport.cdn.concurrency.limit == 10
        assert not prefetch.workers and not prefetch.lists
        assert display.batch is None
        assert set(sent) == {f'/thumbnail/{wid}.png' for wid in range(1, 11)}
        await binding.startup_auth_task

    monkeypatch.setattr(ui, 'run', lambda **_: asyncio.run(exercise()))
    with isolated_test_workspace(workspace(tmp_path)):
        assert bootstrap.main(native_entry_arguments(['--native', '--profile-root', str(root)])) == 0
    assert getattr(app.state, _APP_KEY).closed
