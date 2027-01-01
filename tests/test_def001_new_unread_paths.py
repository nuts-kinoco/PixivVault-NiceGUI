"""DEF-001: 新着未読が全起動・再構築経路で有効になり、既存基準と初回1件目を正しく扱う再現試験。"""
from __future__ import annotations

import asyncio
from contextlib import closing
import io
import json
from pathlib import Path
import re
import socket
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from PIL import Image
from nicegui import Client, app, core, ui
from nicegui.app.app import State
from nicegui.page import page
import pytest
from starlette.requests import Request

from pixivvault_nicegui import bootstrap, owned_https
from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui.legacy.database import Database
from pixivvault_nicegui.managed_downloads import ManagedPixivDownloads
from pixivvault_nicegui.managed_network_stop_profile_scope import ManagedProfileNetworkStopScope
from pixivvault_nicegui.managed_network_stop_storage_binding import (
    bind_new_native_storage, prepare_native_storage_binding,
)
from pixivvault_nicegui.native_profile import (
    NativeProfileSnapshot, NativeProfileStore, ROOT_NAMES, STORAGE_FOLDER,
    native_kwargs, provision_storage,
)
from pixivvault_nicegui.native_startup import native_entry_arguments
from pixivvault_nicegui.saved_media_guard import PENDING, verification_state
from pixivvault_nicegui.services import _APP_KEY
from pixivvault_nicegui.test_owner_runtime import isolated_test_workspace
from pixivvault_nicegui.ui.library_view import LibraryView
from test_bookmark_native_startup_20261130 import ACCOUNT, AUTHOR, WireSocket, home
from test_first_local_start_20261114 import workspace
from test_local_media_adapter import png as legacy_png
from test_p10_first_profile_20261130 import save_settings
from test_stage5_r1_native_first_draft_shared import _stub_native
from test_stage5_r1_native_storage_binding import _cookie


@pytest.fixture(autouse=True)
def _block_real_network(monkeypatch):
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect

    def guard_getaddrinfo(host, *args, **kwargs):
        if host in ('127.0.0.1', 'localhost', '::1', None, ''):
            return real_getaddrinfo(host, *args, **kwargs)
        raise AssertionError(f'unexpected DNS lookup in offline DEF-001 test: {host}')

    def guard_connect(self, address):
        host = address[0] if isinstance(address, tuple) and address else address
        if host in ('127.0.0.1', '::1', 'localhost'):
            return real_connect(self, address)
        raise AssertionError(f'unexpected network connect in offline DEF-001 test: {address}')

    monkeypatch.setattr(socket, 'getaddrinfo', guard_getaddrinfo)
    monkeypatch.setattr(socket.socket, 'connect', guard_connect)


def _png_bytes(seed: int) -> bytes:
    buf = io.BytesIO()
    color = ((seed * 37) % 250, (seed * 73) % 250, (seed * 109) % 250)
    Image.new('RGB', (4, 4), color=color).save(buf, format='PNG')
    return buf.getvalue()


def _record(work_id: str, *, author_id: str = AUTHOR) -> RemoteBookmark:
    return RemoteBookmark(
        work_id, 'illustration', 'show', f'Synthetic {work_id}', author_id, 'Author',
        ('tag',), f'https://i.pximg.net/img-original/img/2026/01/01/00/00/00/{work_id}_p0.png',
        '2026-10-01T00:00:00Z', 1, 0, 0,
    )


class _ManagedWire:
    """ソケット境界で複数作品の管理保存 API/CDN を応答する合成 Wire。"""

    def __init__(self, *, account: str = ACCOUNT):
        self.account = account
        self.requests = []
        self.raw_requests = []

    def response(self, method, url, headers, data):
        self.requests.append((method, url, headers, data))
        path = urlsplit(url).path
        if path == '/':
            return 200, 'text/html', home()
        if path == '/ajax/user/extra':
            body = {'id': self.account}
        elif path.endswith('/following'):
            body = {'users': []}
        elif path in (f'/ajax/user/{self.account}/illusts/bookmarks',
                      f'/ajax/user/{self.account}/novels/bookmarks'):
            body = {'works': []}
        elif path == f'/ajax/user/{AUTHOR}/profile/illusts':
            ids = parse_qs(urlsplit(url).query).get('ids[]', [])
            body = {'works': {
                wid: {
                    'id': wid, 'userId': AUTHOR, 'userName': 'Author',
                    'title': f'Synthetic {wid}', 'pageCount': 1, 'illustType': 0,
                    'xRestrict': 0, 'createDate': '2026-10-01T00:00:00+00:00',
                    'updateDate': '2026-10-01T00:00:00+00:00',
                    'tags': ['tag'], 'aiType': 1,
                }
                for wid in ids
            }}
        elif (match := re.fullmatch(r'/ajax/illust/([1-9][0-9]*)/pages', path)):
            wid = match.group(1)
            orig = f'https://i.pximg.net/img-original/img/2026/01/01/00/00/00/{wid}_p0.png'
            body = [{'urls': {'original': orig, 'small': orig, 'regular': orig}, 'width': 4, 'height': 4}]
        elif (match := re.fullmatch(r'/ajax/illust/([1-9][0-9]*)', path)):
            wid = match.group(1)
            body = {
                'id': wid, 'illustId': wid, 'userId': AUTHOR, 'userName': 'Author',
                'title': f'Synthetic {wid}', 'pageCount': 1, 'illustType': 0,
                'xRestrict': 0, 'createDate': '2026-10-01T00:00:00+00:00',
                'uploadDate': '2026-10-01T00:00:00+00:00',
                'tags': {'tags': [{'tag': 'tag'}]}, 'aiType': 1,
            }
        elif (match := re.fullmatch(r'/img-original/img/2026/01/01/00/00/00/([1-9][0-9]*)_p0\.png', path)):
            return 200, 'image/png', _png_bytes(int(match.group(1)))
        else:
            pytest.fail(f'unexpected synthetic HTTP route: {method} {path}')
        return 200, 'application/json', json.dumps({'error': False, 'body': body}).encode()

    def connect(self, connection):
        connection.auto_open = 0
        connection.sock = WireSocket(self)


class _WebSyntheticClient:
    """Web 起動用：起動時は未認証で verify_identity() により認証確定する合成クライアント。"""

    def __init__(self, account: str = ACCOUNT):
        self._account = account
        self._verified_identity = None

    def verify_identity(self):
        self._verified_identity = self._account
        return self._account

    def get_artwork_update_revision(self, work_id, author_id):
        return {
            'author_id': author_id, 'page_count': 1,
            'illustration_type': 0, 'update_date': '2026-10-01T00:00:00Z',
        }

    def get_artwork_original_pages(self, work_id):
        return (f'https://i.pximg.net/img-original/img/2026/01/01/00/00/00/{work_id}_p0.png',)

    def get_image_bytes(self, url):
        wid = int(url.rsplit('/', 1)[-1].split('_')[0])
        return _png_bytes(wid)

    def close(self):
        pass


def _seed_existing_managed_works(managed_root: Path, work_ids: tuple[str, ...]) -> dict[str, str]:
    """導入前から保存済みの管理作品を作成する。"""
    client = _WebSyntheticClient()
    records = {wid: _record(wid) for wid in work_ids}
    writer = ManagedPixivDownloads(managed_root, client, resolve_record=lambda wid: records[wid])
    ctx = SimpleNamespace(checkpoint=lambda: None, progress=lambda *_a: None)
    relatives = {}
    try:
        for wid in work_ids:
            job = SimpleNamespace(kind='pixiv-illust', target_id=wid, job_id=uuid4().hex)
            relatives[wid] = writer.run(job, ctx)
    finally:
        writer.close()
    return relatives


def _seed_legacy_db(source_dir: Path, work_id: str = '101') -> tuple[Path, Path]:
    images = source_dir / 'Images'
    author = images / f'Author({AUTHOR})' / f'Legacy({work_id})'
    author.mkdir(parents=True)
    (author / f'{work_id}_p0.png').write_bytes(legacy_png('red'))
    db_path = source_dir / 'pixiv_vault.db'
    with closing(Database(db_path, sandbox_root=source_dir)) as db:
        db.conn.execute(
            'INSERT INTO works(work_id,title,page_count,user_id) VALUES (?,?,?,?)',
            (work_id, f'Legacy {work_id}', 1, AUTHOR),
        )
        db.conn.commit()
        db.conn.execute('PRAGMA journal_mode=DELETE')
    return db_path, images


def _drain_unread(services):
    executor = getattr(services, '_unread_executor', None)
    if executor is not None:
        executor.submit(lambda: None).result(timeout=5)


async def _enqueue_and_wait(services, work_id: str) -> None:
    rec = _record(work_id)
    before_rev = services._managed_save_revision
    with services._managed_target_lock:
        services._direct_download_candidates.setdefault(None, {})[work_id] = rec
    job = await asyncio.to_thread(services.enqueue_managed_download, rec, uuid4().hex)
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        current = next((item for item in services.static_jobs.snapshot() if item.job_id == job.job_id), None)
        if current is not None and current.state in ('done', 'failed', 'stopped'):
            assert current.state == 'done', f'work {work_id} failed: {current.error_code} {current.error_message}'
            if services._managed_save_revision > before_rev:
                await asyncio.to_thread(_drain_unread, services)
                return
        await asyncio.sleep(0.02)
    raise AssertionError(f'managed save did not finish for {work_id}')


async def _assert_library_new_unread(services, expected_ids: tuple[str, ...]) -> None:
    await asyncio.to_thread(_drain_unread, services)
    state = verification_state(services.managed_downloads)
    assert state is not None
    snapshot = await asyncio.to_thread(services.new_unread_snapshot)
    assert snapshot == expected_ids, f'expected {expected_ids}, got {snapshot}'
    client = Client(page('/_def001_library_check'), request=Request({
        'type': 'http', 'path': '/_def001_library_check', 'headers': [], 'query_string': b'',
    }))
    try:
        with client:
            view = LibraryView(services)
            await view._refresh_new_unread()
            count = len(expected_ids)
            assert view.new_unread_filter.enabled is True
            assert view.new_unread_filter.text == f'新着未読（{count}件）'
            assert view.new_unread_button.enabled is (count > 0)
    finally:
        client.delete()


def _reset_nicegui(monkeypatch):
    register = bootstrap.register_pages
    _, recovered, _ = _stub_native(monkeypatch)
    monkeypatch.setattr(bootstrap, 'register_pages', register)
    monkeypatch.setattr(bootstrap, '_registered', False)
    monkeypatch.setattr(app.state, _APP_KEY, None, raising=False)
    monkeypatch.setattr(app, '_state', State.STOPPED)
    monkeypatch.setattr(core, 'loop', None)
    monkeypatch.setattr(ui.navigate, 'reload', lambda: None)
    return recovered


def _bind_owned_storage(scope: ManagedProfileNetworkStopScope, profile_root: Path,
                        save_parent: Path, cookie: Path,
                        existing_works: tuple[str, ...] = ()) -> dict:
    save_parent.mkdir(parents=True, exist_ok=True)
    snap = NativeProfileSnapshot(1, cookie_file=cookie, save_parent=save_parent)
    prepare_native_storage_binding(scope, save_parent)
    provision_storage(snap, profile_root)
    bind_new_native_storage(scope, save_parent)
    planned = native_kwargs(snap, profile_root)
    if existing_works:
        _seed_existing_managed_works(planned['pixiv_download_root'], existing_works)
    return planned


def _prepare_profile_storage(profile_root: Path, save_parent: Path, cookie: Path,
                             existing_works: tuple[str, ...] = (), *,
                             legacy_db: Path | None = None,
                             legacy_images: Path | None = None):
    with closing(NativeProfileStore(profile_root)):
        pass
    scope = ManagedProfileNetworkStopScope(profile_root)
    planned = _bind_owned_storage(scope, profile_root, save_parent, cookie, existing_works)
    with closing(NativeProfileStore(profile_root)) as store:
        cur = store.snapshot()
        kwargs = dict(cookie_file=cookie, save_parent=save_parent, expected_revision=cur.revision)
        if legacy_db is not None:
            kwargs['library_readonly_db'] = legacy_db
            kwargs['library_image_root'] = legacy_images
        store.update(**kwargs)
    return scope, planned


def test_def001_first_settings_save_rebuild(tmp_path, monkeypatch):
    """経路1: 初回の設定保存後の再構築で新着未読が有効になり、最初の1件目も含む。"""
    recovered = _reset_nicegui(monkeypatch)
    wire = _ManagedWire()
    monkeypatch.setattr(owned_https.OwnedHTTPSConnection, 'connect', lambda conn: wire.connect(conn))
    folder = tmp_path / 'save-first'
    folder.mkdir()
    cookie = _cookie(tmp_path)
    root = tmp_path / 'profile'

    async def exercise():
        monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
        monkeypatch.setattr(app, '_state', State.STARTED)
        await save_settings(folder=folder, cookie=cookie)
        services = getattr(app.state, _APP_KEY)
        assert services.media_startup is None  # 再構築経路であること
        if services.native_profile.startup_auth_task is not None:
            await services.native_profile.startup_auth_task
        await _enqueue_and_wait(services, '2001')
        await _enqueue_and_wait(services, '2002')
        await services.refresh_library_snapshot()
        await _assert_library_new_unread(services, ('2002', '2001'))

    monkeypatch.setattr(ui, 'run', lambda **_: asyncio.run(exercise()))
    with isolated_test_workspace(workspace(tmp_path)):
        assert bootstrap.main(native_entry_arguments(['--native', '--profile-root', str(root)])) == 0
    assert not recovered


def test_def001_save_parent_change_rebuild(tmp_path, monkeypatch):
    """経路2: 保存先の変更後の再構築で既存作品を新着にせず、新規保存だけ新着になる。"""
    recovered = _reset_nicegui(monkeypatch)
    wire = _ManagedWire()
    monkeypatch.setattr(owned_https.OwnedHTTPSConnection, 'connect', lambda conn: wire.connect(conn))
    root = tmp_path / 'profile'
    folder_a = tmp_path / 'save-a'
    folder_b = tmp_path / 'save-b'
    cookie = _cookie(tmp_path)
    scope, _ = _prepare_profile_storage(root, folder_a, cookie, existing_works=('1001',))
    # 変更先フォルダ B にも同じプロファイル所有の既存導入前作品を配置しておく
    _bind_owned_storage(scope, root, folder_b, cookie, existing_works=('1002',))

    async def exercise():
        monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
        monkeypatch.setattr(app, '_state', State.STARTED)
        initial = getattr(app.state, _APP_KEY)
        if initial.media_startup is not None:
            initial.media_startup.start(initial)
            await initial.media_startup.drain(include_background=True)
        if initial.native_profile.startup_auth_task is not None:
            await initial.native_profile.startup_auth_task
        await save_settings(folder=folder_b)
        services = getattr(app.state, _APP_KEY)
        assert services is not initial
        assert services.media_startup is None  # 保存先変更後の再構築経路
        if services.native_profile.startup_auth_task is not None:
            await services.native_profile.startup_auth_task
        await _enqueue_and_wait(services, '2001')
        await _enqueue_and_wait(services, '2002')
        await services.refresh_library_snapshot()
        await _assert_library_new_unread(services, ('2002', '2001'))

    monkeypatch.setattr(ui, 'run', lambda **_: asyncio.run(exercise()))
    with isolated_test_workspace(workspace(tmp_path)):
        assert bootstrap.main(native_entry_arguments(['--native', '--profile-root', str(root)])) == 0
    assert not recovered


def test_def001_startup_tab_launch(tmp_path, monkeypatch):
    """経路3: --tab 指定（download/bookmarks 以外）の起動で既存基準を保ち新着未読が有効になる。"""
    recovered = _reset_nicegui(monkeypatch)
    wire = _ManagedWire()
    monkeypatch.setattr(owned_https.OwnedHTTPSConnection, 'connect', lambda conn: wire.connect(conn))
    root = tmp_path / 'profile'
    folder = tmp_path / 'save'
    cookie = _cookie(tmp_path)
    _prepare_profile_storage(root, folder, cookie, existing_works=('1001',))

    async def exercise():
        monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
        monkeypatch.setattr(app, '_state', State.STARTED)
        services = getattr(app.state, _APP_KEY)
        assert services.media_startup is None  # --tab library は NativeMediaStartup 非経由
        services.native_profile.start_startup_auth_check()
        if services.native_profile.startup_auth_task is not None:
            await services.native_profile.startup_auth_task
        # isolated_test_workspace では cookie_store_factory が抑止されるため
        # アプリ本体の live_client で認証を確立し、コールバック経由の自動初期化を検証する
        await asyncio.to_thread(services.live_client.verify_identity)
        await _assert_library_new_unread(services, ())
        await _enqueue_and_wait(services, '2001')
        await services.refresh_library_snapshot()
        await _assert_library_new_unread(services, ('2001',))

    monkeypatch.setattr(ui, 'run', lambda **_: asyncio.run(exercise()))
    with isolated_test_workspace(workspace(tmp_path)):
        assert bootstrap.main(native_entry_arguments([
            '--native', '--profile-root', str(root), '--tab', 'library',
        ])) == 0
    assert not recovered


@pytest.mark.asyncio
async def test_def001_web_launch(tmp_path, monkeypatch):
    """経路4: Web 起動（非 Native）で未認証から初回保存しても既存作品を除き 1 件目から新着になる。"""
    _reset_nicegui(monkeypatch)
    managed_root = tmp_path / 'managed'
    discovery_root = tmp_path / 'discovery'
    _seed_existing_managed_works(managed_root, ('1001',))
    client = _WebSyntheticClient()
    bootstrap.register_pages(
        pixiv_download_root=managed_root,
        discovery_root=discovery_root,
        live_client=client,
        desktop_enabled=False,
    )
    services = getattr(app.state, _APP_KEY)
    try:
        assert services.media_startup is None
        assert client._verified_identity is None
        # ライブラリ未表示のままいきなり1件目を管理保存
        await _enqueue_and_wait(services, '2001')
        await services.refresh_library_snapshot()
        await _assert_library_new_unread(services, ('2001',))
    finally:
        services.close()


def test_def001_legacy_db_coexistence(tmp_path, monkeypatch):
    """経路5: 旧 DB 併存起動で旧 DB 作品も既存管理作品も新着にせず、新規保存だけ新着になる。"""
    recovered = _reset_nicegui(monkeypatch)
    wire = _ManagedWire()
    monkeypatch.setattr(owned_https.OwnedHTTPSConnection, 'connect', lambda conn: wire.connect(conn))
    root = tmp_path / 'profile'
    folder = tmp_path / 'save'
    cookie = _cookie(tmp_path)
    legacy_db, legacy_images = _seed_legacy_db(tmp_path / 'legacy-source', work_id='101')
    _prepare_profile_storage(
        root, folder, cookie, existing_works=('1001',),
        legacy_db=legacy_db, legacy_images=legacy_images,
    )

    async def exercise():
        monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
        monkeypatch.setattr(app, '_state', State.STARTED)
        services = getattr(app.state, _APP_KEY)
        assert services.media_startup is None  # 旧 DB 併存は NativeMediaStartup 非経由
        assert services.library_readonly_db is not None
        services.native_profile.start_startup_auth_check()
        if services.native_profile.startup_auth_task is not None:
            await services.native_profile.startup_auth_task
        # isolated_test_workspace では cookie_store_factory が抑止されるため
        # アプリ本体の live_client で認証を確立し、コールバック経由の自動初期化を検証する
        await asyncio.to_thread(services.live_client.verify_identity)
        await _assert_library_new_unread(services, ())
        await _enqueue_and_wait(services, '2001')
        await services.refresh_library_snapshot()
        await _assert_library_new_unread(services, ('2001',))

    monkeypatch.setattr(ui, 'run', lambda **_: asyncio.run(exercise()))
    with isolated_test_workspace(workspace(tmp_path)):
        assert bootstrap.main(native_entry_arguments(['--native', '--profile-root', str(root)])) == 0
    assert not recovered


def test_def001_native_default_first_save_before_library(tmp_path, monkeypatch):
    """副因検証: 通常 Native 起動でライブラリを開く前に 1 件目を保存しても新着から漏れない。"""
    recovered = _reset_nicegui(monkeypatch)
    wire = _ManagedWire()
    monkeypatch.setattr(owned_https.OwnedHTTPSConnection, 'connect', lambda conn: wire.connect(conn))
    root = tmp_path / 'profile'
    folder = tmp_path / 'save'
    cookie = _cookie(tmp_path)
    _prepare_profile_storage(root, folder, cookie, existing_works=('1001',))

    async def exercise():
        monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
        monkeypatch.setattr(app, '_state', State.STARTED)
        services = getattr(app.state, _APP_KEY)
        assert services.media_startup is not None
        services.media_startup.start(services)
        await services.media_startup.drain(include_background=True)
        if services.native_profile.startup_auth_task is not None:
            await services.native_profile.startup_auth_task
        # ライブラリを一度も開かずに 1 件目を保存
        await _enqueue_and_wait(services, '2001')
        await services.refresh_library_snapshot()
        await _assert_library_new_unread(services, ('2001',))

    monkeypatch.setattr(ui, 'run', lambda **_: asyncio.run(exercise()))
    with isolated_test_workspace(workspace(tmp_path)):
        assert bootstrap.main(native_entry_arguments(['--native', '--profile-root', str(root)])) == 0
    assert not recovered


@pytest.mark.asyncio
async def test_def001_corrupt_pending_and_resaved_existing_works(tmp_path, monkeypatch):
    """Duet 必須条件: 導入前破損作品・既存再出現・検証保留は新着にならない。"""
    _reset_nicegui(monkeypatch)
    managed_root = tmp_path / 'managed'
    discovery_root = tmp_path / 'discovery'
    relatives = _seed_existing_managed_works(managed_root, ('1001', '1002'))
    # 導入前の 1002 を破損させる
    corrupt_page = (managed_root / relatives['1002']).parent / 'page-1.png'
    corrupt_page.write_bytes(b'corrupted-bytes')

    client = _WebSyntheticClient()
    bootstrap.register_pages(
        pixiv_download_root=managed_root,
        discovery_root=discovery_root,
        live_client=client,
        desktop_enabled=False,
    )
    services = getattr(app.state, _APP_KEY)
    try:
        # 認証確立後に既存基準が確定する
        client.verify_identity()
        services.schedule_unread_initialization()
        await _assert_library_new_unread(services, ())
        # 導入前既存作品 1001 を再保存しても新着にならない
        await _enqueue_and_wait(services, '1001')
        await _assert_library_new_unread(services, ())
        # 導入前破損作品 1002 は CORRUPT として基準に入っており、再出現しても新着にならない
        state = verification_state(services.managed_downloads)
        active_1002 = services.managed_downloads._generations.current('1002', recover=False)
        gen_1002 = (active_1002['relative_receipt'], active_1002['sha256'])
        assert state.status('image', '1002', generation=gen_1002) == 'corrupt'
        state.mark('image', '1002', 'verified', generation=gen_1002)
        services._managed_job_finished(SimpleNamespace(
            state='done', kind='pixiv-illust', target_id='1002', result=gen_1002[0]))
        await _assert_library_new_unread(services, ())
        # 新規作品 2001 だけが新着になる
        await _enqueue_and_wait(services, '2001')
        await _assert_library_new_unread(services, ('2001',))
        # 検証保留 (PENDING) に落ちた間は未検証作品を露出しない
        active = services.managed_downloads._generations.current('2001', recover=False)
        state.mark('image', '2001', PENDING, generation=(active['relative_receipt'], active['sha256']))
        assert await asyncio.to_thread(services.new_unread_snapshot) == ()
    finally:
        services.close()
