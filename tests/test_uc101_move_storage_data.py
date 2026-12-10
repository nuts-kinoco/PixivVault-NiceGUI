"""UC-101 acceptance tests: moving existing saved artworks and index when changing save_parent."""

from __future__ import annotations

import asyncio
import errno
import json
import os
from pathlib import Path
from shutil import disk_usage as real_disk_usage
from threading import Event
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from nicegui import Client, app, core, ui
from nicegui.app.app import State
from nicegui.page import page
from starlette.requests import Request

from pixivvault_nicegui import (
    bootstrap, crash_evidence, native_layout, owned_https,
)
from pixivvault_nicegui.managed_download_catalog import build_managed_library
from pixivvault_nicegui.managed_downloads import ManagedPixivDownloads
from pixivvault_nicegui.native_profile import (
    NativeProfileStore, STORAGE_FOLDER, STORAGE_IDENTITY, STORAGE_MARKER,
)
from pixivvault_nicegui.services import _APP_KEY
from pixivvault_nicegui.test_owner_runtime import isolated_test_workspace
from pixivvault_nicegui.ui.shell import DemoShell
from test_bookmark_native_startup_20261130 import AUTHOR, THUMBNAIL, Wire
from test_managed_download_services import png, terminal
from test_stage5_r1_native_storage_binding import _cookie


WORKS = (
    ('901', '朝焼けの風景', ('風景', 'テスト'), ('red',)),
    ('902', '二枚組のイラスト', ('漫画', '連作'), ('blue', 'green')),
    ('903', '静かな夜', ('夜景',), ('purple',)),
)


class MultiWorkWire(Wire):
    def __init__(self):
        super().__init__()
        self.followed = True
        self.work_map = {
            wid: {
                'title': title,
                'tags': tags,
                'images': [png(color) for color in colors],
            }
            for wid, title, tags, colors in WORKS
        }

    def response(self, method, url, headers, data):
        path = urlsplit(url).path
        for wid, spec in self.work_map.items():
            if method == 'GET' and path == f'/ajax/illust/{wid}':
                self.requests.append((method, url, headers, data))
                body = {
                    'id': wid,
                    'userId': AUTHOR,
                    'title': spec['title'],
                    'userName': 'Synthetic',
                    'bookmarkData': None,
                    'illustType': 1 if len(spec['images']) > 1 else 0,
                    'pageCount': len(spec['images']),
                    'aiType': 1,
                    'createDate': '2026-01-02T03:04:05+00:00',
                    'urls': {'small': THUMBNAIL},
                    'tags': {'tags': [{'tag': tag} for tag in spec['tags']]},
                }
                return 200, 'application/json', json.dumps({'error': False, 'body': body}).encode()
            if method == 'GET' and path == f'/ajax/illust/{wid}/pages':
                self.requests.append((method, url, headers, data))
                pages = [
                    {
                        'urls': {
                            'original': f'https://i.pximg.net/img-original/img/2026/01/01/00/00/00/{wid}_p{idx}.png',
                        },
                        'width': 16,
                        'height': 16,
                    }
                    for idx in range(len(spec['images']))
                ]
                return 200, 'application/json', json.dumps({'error': False, 'body': pages}).encode()
            for idx, img_bytes in enumerate(spec['images']):
                if path == f'/img-original/img/2026/01/01/00/00/00/{wid}_p{idx}.png':
                    return 200, 'image/png', img_bytes
        if path.endswith('/recommends'):
            self.requests.append((method, url, headers, data))
            body = {'users': [], 'thumbnails': {'illust': []}}
            return 200, 'application/json', json.dumps({'error': False, 'body': body}).encode()
        return super().response(method, url, headers, data)


def _setup_workspace(tmp_path: Path) -> None:
    (tmp_path / '.pixivvault-isolated-test-workspace').write_bytes(
        b'PixivVault isolated source test workspace v1\n'
    )


def _patch_native_bootstrap(monkeypatch, wire: Wire) -> None:
    monkeypatch.setattr(bootstrap, '_registered', False)
    monkeypatch.setattr(app.state, _APP_KEY, None, raising=False)
    monkeypatch.setattr(app, '_state', State.STOPPED)
    monkeypatch.setattr(core, 'loop', None)
    monkeypatch.setattr(app.native, 'window_args', {})
    monkeypatch.setattr(app.native, 'settings', {})
    find_spec = bootstrap.importlib.util.find_spec
    monkeypatch.setattr(
        bootstrap.importlib.util,
        'find_spec',
        lambda name, *a, **kw: object() if name == 'webview' else find_spec(name, *a, **kw),
    )
    monkeypatch.setattr(
        native_layout,
        'current_startup_layout',
        lambda: SimpleNamespace(width=960, height=720, x=0, y=0),
    )
    monkeypatch.setattr(ui.navigate, 'reload', lambda: None)
    monkeypatch.setattr(
        owned_https.OwnedHTTPSConnection,
        'connect',
        lambda conn: wire.connect(conn),
    )


def _catalog_signature(services) -> dict[str, dict]:
    snapshot, catalog, _ = build_managed_library(services.managed_downloads)
    try:
        sig = {}
        for work in snapshot.works:
            pages = []
            for pno in range(work.page_count):
                blob = catalog.get(work.work_id, pno, 'original')
                pages.append((len(blob.data), blob.etag, blob.media_type))
            sig[work.work_id] = {
                'title': work.artwork.title,
                'author_id': work.author_id,
                'page_count': work.page_count,
                'tags': work.artwork.tags,
                'capacity_bytes': work.capacity_bytes,
                'work_type': work.work_type,
                'pages': pages,
            }
        return sig
    finally:
        catalog.close()


def _seed_storage_tree(base: Path) -> dict[str, bytes]:
    base.mkdir(parents=True)
    (base / STORAGE_MARKER).write_bytes(STORAGE_IDENTITY)
    files = {
        'artwork-originals/outputs/work-901-0123456789abcdef0123456789abcdef/receipt.json': b'{"work_id":"901"}',
        'artwork-originals/outputs/work-901-0123456789abcdef0123456789abcdef/page-1.png': b'PNGDATA-901-P1' * 64,
        'artwork-originals/outputs/work-902-fedcba9876543210fedcba9876543210/receipt.json': b'{"work_id":"902"}',
        'artwork-originals/outputs/work-902-fedcba9876543210fedcba9876543210/page-1.png': b'PNGDATA-902-P1' * 128,
        'preferences/preferences.sqlite3': b'SQLITE-FIXTURE-BYTES',
    }
    for rel, content in files.items():
        path = base / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    (base / 'artwork-originals' / 'incomplete').mkdir(parents=True, exist_ok=True)
    return files


def test_copy_and_verify_storage_success_and_preserves_original(tmp_path):
    from pixivvault_nicegui.native_storage_move import (
        copy_and_verify_storage, inspect_storage_move,
    )

    _setup_workspace(tmp_path)
    src_parent = tmp_path / 'old_parent'
    dst_parent = tmp_path / 'new_parent'
    dst_parent.mkdir()
    seeded = _seed_storage_tree(src_parent / STORAGE_FOLDER)

    with isolated_test_workspace(tmp_path):
        summary = inspect_storage_move(src_parent, dst_parent)
        assert summary.has_data is True
        assert summary.work_count == 2
        assert summary.file_count == len(seeded) + 1  # + STORAGE_MARKER
        assert summary.total_bytes == sum(len(v) for v in seeded.values()) + len(STORAGE_IDENTITY)
        assert summary.dest_base == dst_parent / STORAGE_FOLDER
        assert summary.destination_exists is False

        result = copy_and_verify_storage(src_parent, dst_parent)
        assert result.file_count == summary.file_count
        assert result.total_bytes == summary.total_bytes
        assert result.work_count == 2

    # Original files must remain completely untouched (never auto-deleted)
    for rel, content in seeded.items():
        assert (src_parent / STORAGE_FOLDER / rel).read_bytes() == content
        assert (dst_parent / STORAGE_FOLDER / rel).read_bytes() == content
    assert (dst_parent / STORAGE_FOLDER / 'artwork-originals' / 'incomplete').is_dir()


def test_storage_move_internal_hardlinks_are_independent_copies(tmp_path):
    from pixivvault_nicegui import native_storage_move as nsm

    _setup_workspace(tmp_path)
    source = tmp_path / 'old_parent' / STORAGE_FOLDER
    destination = tmp_path / 'new_parent'
    destination.mkdir()
    expected = _seed_storage_tree(source)
    original = next(rel for rel in expected if rel.endswith('page-1.png'))
    projection = 'export-staging/projection/.bodies/image/0'
    (source / projection).parent.mkdir(parents=True)
    os.link(source / original, source / projection)
    expected[projection] = expected[original]
    expected[STORAGE_MARKER] = STORAGE_IDENTITY
    original_id = (source / original).stat()

    with isolated_test_workspace(tmp_path):
        summary = nsm.inspect_storage_move(source.parent, destination)
        result = nsm.copy_and_verify_storage(source.parent, destination)

    assert summary.work_count == result.work_count == 2
    assert summary.file_count == result.file_count == len(expected)
    assert summary.total_bytes == result.total_bytes == sum(map(len, expected.values()))
    for rel, content in expected.items():
        assert (source / rel).read_bytes() == (result.dest_base / rel).read_bytes() == content
    for rel in (original, projection):
        source_info = (source / rel).stat()
        dest_info = (result.dest_base / rel).stat()
        assert source_info.st_nlink == 2 and os.path.samestat(source_info, original_id)
        assert dest_info.st_nlink == 1 and not os.path.samestat(source_info, dest_info)
    assert not (result.dest_base / original).samefile(result.dest_base / projection)


@pytest.mark.parametrize('internal_alias', [False, True])
def test_storage_move_rejects_external_hardlinks(tmp_path, internal_alias):
    from pixivvault_nicegui import native_storage_move as nsm

    _setup_workspace(tmp_path)
    source = tmp_path / 'old_parent' / STORAGE_FOLDER
    destination = tmp_path / 'new_parent'
    destination.mkdir()
    _seed_storage_tree(source)
    external = source.parent / 'outside-storage.bin'
    external.write_bytes(b'outside the owned storage tree')
    inside = source / 'external-link.bin'
    os.link(external, inside)
    if internal_alias:
        os.link(inside, source / 'internal-alias.bin')

    with isolated_test_workspace(tmp_path):
        for operation in (nsm.inspect_storage_move, nsm.copy_and_verify_storage):
            with pytest.raises(nsm.StorageMoveOwnershipError):
                operation(source.parent, destination)

    assert list(destination.iterdir()) == []
    assert inside.samefile(external)
    assert external.read_bytes() == b'outside the owned storage tree'
    assert external.stat().st_nlink == 2 + internal_alias


def test_storage_move_refuses_hardlink_that_leaves_tree_before_publication(tmp_path):
    from pixivvault_nicegui import native_storage_move as nsm

    _setup_workspace(tmp_path)
    source = tmp_path / 'old_parent' / STORAGE_FOLDER
    destination = tmp_path / 'new_parent'
    destination.mkdir()
    _seed_storage_tree(source)
    first = source / 'first.bin'
    alias = source / 'second.bin'
    external = source.parent / 'outside-storage.bin'
    first.write_bytes(b'linked data')
    os.link(first, alias)

    def move_alias(phase, count, total, *_):
        if phase == 'verify' and count == total:
            alias.rename(external)

    with isolated_test_workspace(tmp_path):
        with pytest.raises(nsm.StorageMoveOwnershipError):
            nsm.copy_and_verify_storage(source.parent, destination, on_progress=move_alias)

    assert list(destination.iterdir()) == []
    # Moving the alias preserves nlink, so recounting only the first file is insufficient.
    assert first.samefile(external)
    assert first.stat().st_nlink == 2
    assert first.read_bytes() == b'linked data'


def test_copy_and_verify_storage_insufficient_space_preflight_and_enospc(tmp_path, monkeypatch):
    from pixivvault_nicegui import native_storage_move as nsm

    _setup_workspace(tmp_path)
    src_parent = tmp_path / 'old_parent'
    dst_parent = tmp_path / 'new_parent'
    dst_parent.mkdir()
    _seed_storage_tree(src_parent / STORAGE_FOLDER)

    def tiny_disk(_path):
        return SimpleNamespace(total=1024, used=1000, free=24)

    with isolated_test_workspace(tmp_path):
        with pytest.raises(nsm.StorageMoveInsufficientSpaceError):
            nsm.copy_and_verify_storage(src_parent, dst_parent, disk_usage_fn=tiny_disk)
        assert not (dst_parent / STORAGE_FOLDER).exists()
        assert list(dst_parent.iterdir()) == []

        # Mid-copy ENOSPC simulation
        real_copy = nsm._copy_regular_file
        calls = []

        def fail_enospc(src, dst, *, cancel_event=None, **copy_options):
            calls.append(src.name)
            if len(calls) >= 2:
                raise OSError(errno.ENOSPC, 'No space left on device')
            return real_copy(src, dst, cancel_event=cancel_event, **copy_options)

        monkeypatch.setattr(nsm, '_copy_regular_file', fail_enospc)
        with pytest.raises(nsm.StorageMoveInsufficientSpaceError):
            nsm.copy_and_verify_storage(src_parent, dst_parent, disk_usage_fn=real_disk_usage)
        assert not (dst_parent / STORAGE_FOLDER).exists()
        assert list(dst_parent.iterdir()) == []


def test_copy_and_verify_storage_midway_failure_verify_mismatch_and_cancel(tmp_path, monkeypatch):
    from pixivvault_nicegui import native_storage_move as nsm

    _setup_workspace(tmp_path)
    src_parent = tmp_path / 'old_parent'
    dst_parent = tmp_path / 'new_parent'
    dst_parent.mkdir()
    _seed_storage_tree(src_parent / STORAGE_FOLDER)

    real_copy = nsm._copy_regular_file

    # 1. Mid-copy I/O failure cleans up staging and leaves no destination folder
    calls = []

    def fail_midway(src, dst, *, cancel_event=None, **copy_options):
        calls.append(src.name)
        if len(calls) == 3:
            raise OSError(errno.EIO, 'simulated mid-copy failure')
        return real_copy(src, dst, cancel_event=cancel_event, **copy_options)

    with isolated_test_workspace(tmp_path):
        monkeypatch.setattr(nsm, '_copy_regular_file', fail_midway)
        with pytest.raises(nsm.StorageMoveError):
            nsm.copy_and_verify_storage(src_parent, dst_parent)
        assert not (dst_parent / STORAGE_FOLDER).exists()
        assert list(dst_parent.iterdir()) == []

        # 2. Hash verification mismatch refuses promotion and cleans up staging
        def corrupt_on_copy(src, dst, *, cancel_event=None, **copy_options):
            digest, size = real_copy(src, dst, cancel_event=cancel_event, **copy_options)
            if src.name == 'page-1.png':
                data = bytearray(dst.read_bytes())
                data[0] ^= 0xFF
                dst.write_bytes(bytes(data))
            return digest, size

        monkeypatch.setattr(nsm, '_copy_regular_file', corrupt_on_copy)
        with pytest.raises(nsm.StorageMoveVerificationError):
            nsm.copy_and_verify_storage(src_parent, dst_parent)
        assert not (dst_parent / STORAGE_FOLDER).exists()
        assert list(dst_parent.iterdir()) == []

        # 3. User cancellation aborts cleanly without leaving partial files
        cancel_event = Event()
        copied = []

        def cancel_midway(src, dst, *, cancel_event=None, **copy_options):
            res = real_copy(src, dst, cancel_event=cancel_event, **copy_options)
            copied.append(src.name)
            if len(copied) == 2 and cancel_event is not None:
                cancel_event.set()
            return res

        monkeypatch.setattr(nsm, '_copy_regular_file', cancel_midway)
        with pytest.raises(nsm.StorageMoveCancelledError):
            nsm.copy_and_verify_storage(src_parent, dst_parent, cancel_event=cancel_event)
        assert not (dst_parent / STORAGE_FOLDER).exists()
        assert list(dst_parent.iterdir()) == []


def test_copy_and_verify_refuses_existing_destination_without_overwrite(tmp_path):
    from pixivvault_nicegui import native_storage_move as nsm

    _setup_workspace(tmp_path)
    src_parent = tmp_path / 'old_parent'
    dst_parent = tmp_path / 'new_parent'
    _seed_storage_tree(src_parent / STORAGE_FOLDER)
    existing = dst_parent / STORAGE_FOLDER / 'keep-me.txt'
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b'precious')

    with isolated_test_workspace(tmp_path):
        with pytest.raises(nsm.StorageMoveDestinationExistsError):
            nsm.copy_and_verify_storage(src_parent, dst_parent)
    assert existing.read_bytes() == b'precious'


def test_uc101_end_to_end_move_multiple_works_ui_catalog_and_restart(tmp_path, monkeypatch):
    """Full UC-101 acceptance: save 3 works -> UI confirmation dialog -> move -> catalog matches live & after restart."""
    from pixivvault_nicegui import native_storage_move as nsm

    _setup_workspace(tmp_path)
    profile = tmp_path / 'profile'
    old_parent = tmp_path / 'save-old'
    new_parent = tmp_path / 'save-new'
    fail_parent = tmp_path / 'save-fail'
    low_space_parent = tmp_path / 'save-low-space'
    for folder in (old_parent, new_parent, fail_parent, low_space_parent):
        folder.mkdir()
    cookie = _cookie(tmp_path)

    wire = MultiWorkWire()
    _patch_native_bootstrap(monkeypatch, wire)

    captured = {}

    async def exercise_first_session():
        monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
        monkeypatch.setattr(app, '_state', State.STARTED)
        initial = getattr(app.state, _APP_KEY)
        binding = initial.native_profile
        activation = binding.apply_profile_settings.__self__

        route = '/_uc101_move'
        client = Client(
            page(route, reconnect_timeout=1),
            request=Request({'type': 'http', 'path': route, 'headers': [], 'query_string': b''}),
        )
        selected_folder = {'path': old_parent}
        binding.pick_folder = lambda: selected_folder['path']
        binding.pick_file = lambda: cookie
        try:
            with client:
                await activation.build_page()
                shell = client.pixivvault_shell
                shell.open_preferences()
                view = shell.profile_view
                # First-time setup: no existing data -> no move confirmation dialog
                await view.choose_folder()
                assert binding.store.snapshot().save_parent == old_parent
                view = client.pixivvault_shell.profile_view
                await view.choose_cookie()

            services = getattr(app.state, _APP_KEY)
            await asyncio.wait_for(binding.startup_auth_task, timeout=35)
            assert binding.auth_status.status.ok

            # Save 3 real artworks (including a 2-page manga) into old_parent
            for wid, _, _, _ in WORKS:
                job = await services.save_explicit_work(wid, operation_id=f'uc101-save-{wid}')
                await asyncio.to_thread(terminal, services.static_jobs, job.job_id)
            saved_snapshot = await services.refresh_library_snapshot()
            assert {w.work_id for w in saved_snapshot.works} == {'901', '902', '903'}
            before_catalog = _catalog_signature(services)
            captured['before_catalog'] = before_catalog

            # --- Case A: Insufficient disk space simulation ---
            real_du = nsm.shutil.disk_usage
            monkeypatch.setattr(
                nsm.shutil, 'disk_usage',
                lambda p: SimpleNamespace(total=1024, used=1000, free=24),
            )
            with client:
                shell = client.pixivvault_shell
                shell.open_preferences()
                view = shell.profile_view
                selected_folder['path'] = low_space_parent
                await view.choose_folder()
                # Dialog must open showing count, capacity, destination, and default to NOT moving ('keep')
                assert view.move_dialog is not None and view.move_dialog.value is True
                assert view.move_mode_radio.value == 'keep'
                assert '3' in view.move_count_label.text
                assert str(low_space_parent / STORAGE_FOLDER) in view.move_dest_label.text
                assert view.move_size_label.text

                # Select move and confirm -> must fail due to insufficient space, keeping old_parent
                view.move_mode_radio.value = 'move'
                ok = await view.confirm_storage_move()
                assert ok is False
                assert binding.store.snapshot().save_parent == old_parent
                assert binding.launch_snapshot.save_parent == old_parent
                assert not (low_space_parent / STORAGE_FOLDER).exists()
                assert '容量' in view.move_dialog_status.text or '空き' in view.move_dialog_status.text
                view.cancel_storage_move()
            monkeypatch.setattr(nsm.shutil, 'disk_usage', real_du)

            # --- Case B: Mid-copy failure -> keeps old_parent, no partial copy at fail_parent ---
            real_copy = nsm._copy_regular_file
            copy_calls = []

            def fail_mid_copy(src, dst, *, cancel_event=None, **copy_options):
                copy_calls.append(src.name)
                if len(copy_calls) == 4:
                    raise OSError(errno.EIO, 'simulated mid-copy failure')
                return real_copy(src, dst, cancel_event=cancel_event, **copy_options)

            monkeypatch.setattr(nsm, '_copy_regular_file', fail_mid_copy)
            with client:
                shell = client.pixivvault_shell
                shell.open_preferences()
                view = shell.profile_view
                selected_folder['path'] = fail_parent
                await view.choose_folder()
                assert view.move_dialog.value is True
                view.move_mode_radio.value = 'move'
                ok = await view.confirm_storage_move()
                assert ok is False
                assert binding.store.snapshot().save_parent == old_parent
                assert binding.launch_snapshot.save_parent == old_parent
                assert not (fail_parent / STORAGE_FOLDER).exists()
                assert list(fail_parent.iterdir()) == []
                # Running services must have recovered on old_parent and still serve all 3 works
                current_after_fail = getattr(app.state, _APP_KEY)
                assert not current_after_fail.closed
                assert _catalog_signature(current_after_fail) == before_catalog
            monkeypatch.setattr(nsm, '_copy_regular_file', real_copy)

            # --- Case C: Successful move -> catalog matches, original preserved, notice shown ---
            with client:
                shell = client.pixivvault_shell
                shell.open_preferences()
                view = shell.profile_view
                selected_folder['path'] = new_parent
                await view.choose_folder()
                assert view.move_dialog.value is True
                assert view.move_mode_radio.value == 'keep'
                view.move_mode_radio.value = 'move'
                ok = await view.confirm_storage_move()
                assert ok is True

            moved_services = getattr(app.state, _APP_KEY)
            assert binding.store.snapshot().save_parent == new_parent
            assert binding.launch_snapshot.save_parent == new_parent
            assert moved_services.managed_downloads is not None
            assert moved_services.managed_downloads.root == (new_parent / STORAGE_FOLDER / 'artwork-originals').resolve()
            assert _catalog_signature(moved_services) == before_catalog
            assert {w.work_id for w in moved_services.library.works} == {'901', '902', '903'}

            # Original folder must still exist and remain readable (no auto-delete)
            assert (old_parent / STORAGE_FOLDER / STORAGE_MARKER).is_file()
            old_owner = ManagedPixivDownloads(
                old_parent / STORAGE_FOLDER / 'artwork-originals',
                None,
                resolve_record=lambda _: None,
            )
            try:
                old_snap, old_cat, _ = build_managed_library(old_owner)
                try:
                    assert {w.work_id for w in old_snap.works} == {'901', '902', '903'}
                finally:
                    old_cat.close()
            finally:
                old_owner.close()

            # Notice must inform user that original folder was kept
            refreshed_view = client.pixivvault_shell.profile_view
            assert '元の保存先は残してあります。不要なら手動で削除してください' in refreshed_view.status.text

            # Library UI tab opens and displays all moved works
            with client:
                shell = client.pixivvault_shell
                if shell.preferences_view is not None and shell.preferences_view.opened:
                    await shell.preferences_view.finish_editing()
                shell.show('library')
                assert shell.active_tab == 'library'
                assert shell.library is not None
                assert {w.work_id for w in shell.services.library.works} == {'901', '902', '903'}
        finally:
            try:
                shell = getattr(client, 'pixivvault_shell', None)
                if shell is not None and not shell.closed:
                    shell.close()
                client.delete()
            finally:
                await activation.shutdown()

    monkeypatch.setattr(ui, 'run', lambda **_: asyncio.run(exercise_first_session()))
    previous_capture = crash_evidence._active
    try:
        with isolated_test_workspace(tmp_path):
            assert bootstrap.main(['--native', '--profile-root', str(profile)]) == 0
    finally:
        capture = crash_evidence._active
        if capture is not None and capture is not previous_capture:
            capture.close()

    # --- Case D: Fresh restart reads receipts, index, catalog, and UI from new_parent ---
    _patch_native_bootstrap(monkeypatch, wire)

    async def exercise_restarted_session():
        monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
        monkeypatch.setattr(app, '_state', State.STARTED)
        restarted = getattr(app.state, _APP_KEY)
        binding = restarted.native_profile
        activation = binding.apply_profile_settings.__self__
        route = '/_uc101_restarted'
        client = Client(
            page(route, reconnect_timeout=1),
            request=Request({'type': 'http', 'path': route, 'headers': [], 'query_string': b''}),
        )
        try:
            assert binding.launch_snapshot.save_parent == new_parent
            assert restarted.managed_downloads is not None
            assert restarted.managed_downloads.root == (new_parent / STORAGE_FOLDER / 'artwork-originals').resolve()
            assert _catalog_signature(restarted) == captured['before_catalog']
            assert {w.work_id for w in restarted.library.works} == {'901', '902', '903'}
            with client:
                shell = client.pixivvault_shell = DemoShell(restarted)
                shell.show('library')
                assert shell.active_tab == 'library'
                assert {w.work_id for w in shell.services.library.works} == {'901', '902', '903'}
        finally:
            try:
                shell = getattr(client, 'pixivvault_shell', None)
                if shell is not None and not shell.closed:
                    shell.close()
                client.delete()
            finally:
                await activation.shutdown()

    monkeypatch.setattr(ui, 'run', lambda **_: asyncio.run(exercise_restarted_session()))
    previous_capture = crash_evidence._active
    try:
        with isolated_test_workspace(tmp_path):
            assert bootstrap.main(['--native', '--profile-root', str(profile)]) == 0
    finally:
        capture = crash_evidence._active
        if capture is not None and capture is not previous_capture:
            capture.close()


@pytest.mark.asyncio
async def test_uc101_default_choice_keeps_conventional_no_move_behavior(tmp_path):
    """When user leaves default 'keep' (移さない), save_parent updates without copying existing data."""
    from pixivvault_nicegui.ui.native_profile_view import NativeProfileView

    _setup_workspace(tmp_path)
    old_parent = tmp_path / 'old'
    new_parent = tmp_path / 'new'
    new_parent.mkdir()
    _seed_storage_tree(old_parent / STORAGE_FOLDER)

    with isolated_test_workspace(tmp_path):
        store = NativeProfileStore(tmp_path / 'profile')
        store.update(save_parent=old_parent, expected_revision=0)
        client = Client(ui.page('/_uc101_default_keep'))
        try:
            with client:
                view = NativeProfileView(store, pick_folder=lambda: new_parent)

                async def activate(persist):
                    return 'restart' if persist() is not None else 'save_failed'

                view.save_profile_settings = activate
                view.open()
                await view.choose_folder()
                assert view.move_dialog is not None and view.move_dialog.value is True
                # Default MUST be 'keep' (移さない)
                assert view.move_mode_radio.value == 'keep'
                ok = await view.confirm_storage_move()
                assert ok is True
                assert store.snapshot().save_parent == new_parent
                assert not (new_parent / STORAGE_FOLDER).exists()
                assert (old_parent / STORAGE_FOLDER / STORAGE_MARKER).is_file()
                assert '起動し直して' in view.status.text
        finally:
            client.delete()
            store.close()


def test_copy_and_verify_refuses_unmigrated_root_local_stop_file(tmp_path):
    from pixivvault_nicegui import native_storage_move as nsm

    _setup_workspace(tmp_path)
    src_parent = tmp_path / 'old_parent'
    dst_parent = tmp_path / 'new_parent'
    dst_parent.mkdir()
    _seed_storage_tree(src_parent / STORAGE_FOLDER)
    stop_file = src_parent / STORAGE_FOLDER / 'artwork-originals' / '.pixivvault-network-stop.sqlite3'
    stop_file.write_bytes(b'stop-sentinel')

    with isolated_test_workspace(tmp_path):
        with pytest.raises(nsm.StorageMoveOwnershipError):
            nsm.copy_and_verify_storage(src_parent, dst_parent)
    assert not (dst_parent / STORAGE_FOLDER).exists()


@pytest.mark.asyncio
async def test_uc101_profile_conflict_after_verified_copy_keeps_original_setting(tmp_path):
    """If profile store has a conflict after verified copy, setting stays on original and verified copy remains."""
    from pixivvault_nicegui.ui.native_profile_view import NativeProfileView

    _setup_workspace(tmp_path)
    old_parent = tmp_path / 'old'
    new_parent = tmp_path / 'new'
    new_parent.mkdir()
    seeded = _seed_storage_tree(old_parent / STORAGE_FOLDER)

    with isolated_test_workspace(tmp_path):
        store = NativeProfileStore(tmp_path / 'profile')
        store.update(save_parent=old_parent, expected_revision=0)
        client = Client(ui.page('/_uc101_conflict_after_copy'))
        try:
            with client:
                view = NativeProfileView(store, pick_folder=lambda: new_parent)
                view.open()
                await view.choose_folder()
                assert view.move_dialog is not None and view.move_dialog.value is True
                # Advance store revision behind the view's back to trigger conflict on persist
                store.update(similarity_provider='cpu', expected_revision=1)
                view.move_mode_radio.value = 'move'
                ok = await view.confirm_storage_move()
                assert ok is False
                # Original save_parent setting MUST remain unchanged
                assert store.snapshot().save_parent == old_parent
                # Verified complete copy exists at new_parent (never partial)
                for rel, content in seeded.items():
                    assert (new_parent / STORAGE_FOLDER / rel).read_bytes() == content
        finally:
            client.delete()
            store.close()

