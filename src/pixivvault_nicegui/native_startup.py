"""Owned desktop profile entry and explicit native picker/authentication actions."""

from __future__ import annotations

import asyncio
import json
from contextlib import ExitStack, contextmanager
import os
import sys
from tempfile import TemporaryDirectory
from pathlib import Path
from threading import Event, Lock, RLock


class NativeProfileLocationError(ValueError):
    pass


def native_entry_arguments(arguments):
    """Only an ordinary no-argument executable launch selects the user profile."""
    arguments = list(arguments)
    if arguments:
        return arguments
    settings = _launch_file_settings() if getattr(sys, 'frozen', False) else {}
    configured = os.environ.get('PIXIVVAULT_PROFILE_ROOT')
    if configured:
        root = Path(configured)
    elif settings:
        root = Path(settings['profile_root'])
    else:
        local = os.environ.get('LOCALAPPDATA')
        if not local:
            raise NativeProfileLocationError('起動設定の保存先を確認できません。')
        # LOCALAPPDATA already exists on Windows. Own one direct child rather
        # than requiring an uncreated, unmarked application parent directory.
        root = Path(local) / 'PixivVault-NiceGUI-Profile'
    if not root.is_absolute():
        raise NativeProfileLocationError('起動設定の保存先には絶対パスが必要です。')
    # Resolving or creating the directory belongs to the validated startup path.
    result = ['--native', '--profile-root', str(root)]
    if 'local_constants' in settings and 'PIXIVVAULT_LOCAL_CONSTANTS' not in os.environ:
        os.environ['PIXIVVAULT_LOCAL_CONSTANTS'] = settings['local_constants']
    if 'port' in settings:
        result.extend(['--port', str(settings['port'])])
    return result


def _launch_file_settings():
    path = _application_folder() / 'PixivVault.launch.json'
    try:
        with path.open(encoding='utf-8-sig') as stream:
            settings = json.load(stream)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, UnicodeError, RecursionError):
        raise NativeProfileLocationError('PixivVault.launch.json を読み取れません。JSON の形式を確認してください。') from None
    if (type(settings) is not dict or 'profile_root' not in settings
            or set(settings) - {'profile_root', 'local_constants', 'port'}):
        raise NativeProfileLocationError('PixivVault.launch.json の設定項目が正しくありません。')
    for key, directory in (('profile_root', True), ('local_constants', False)):
        if key not in settings:
            continue
        value = settings[key]
        if type(value) is not str or not value or not Path(value).is_absolute():
            raise NativeProfileLocationError(f'PixivVault.launch.json の {key} には絶対パスが必要です。')
        target = Path(value)
        if not (target.is_dir() if directory else target.is_file()):
            raise NativeProfileLocationError(f'PixivVault.launch.json の {key} の指定先が見つかりません。')
    if 'port' in settings and (type(settings['port']) is not int or not 1 <= settings['port'] <= 65535):
        raise NativeProfileLocationError('PixivVault.launch.json の port は 1〜65535 の整数で指定してください。')
    return settings


def show_profile_location_error(error):
    if getattr(sys, 'frozen', False):
        from ctypes import windll

        windll.user32.MessageBoxW(None, str(error), 'PixivVault の起動設定', 0x10)
    else:
        print(str(error), file=sys.stderr)


def _application_folder():
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def prepare_uri_runtime(profile_root, *, private_session=False):
    """Restore the S: write boundary before a browser-launched process loads UI code."""
    from .managed_network_stop_shared_scope import open_existing_windows_user_stop, shared_owner_root
    from .native_profile import PROFILE_IDENTITY, PROFILE_MARKER, _owned_marker

    _owned_marker(profile_root, PROFILE_MARKER, PROFILE_IDENTITY)
    if shared_owner_root().drive.upper() != 'S:':
        open_existing_windows_user_stop()
    return _prepare_runtime(profile_root, private_session)


_SESSION_MARKER = '.pixivvault-temp-v1'
native_temp = None


def _prepare_runtime(profile_root, private_session):
    import tempfile
    from uuid import uuid4
    from .native_profile import _assert_chain

    runtime = profile_root / 'runtime'
    nicegui = runtime / 'nicegui'
    temp = runtime / f'pv-{os.getpid()}-{uuid4().hex}' if private_session else runtime
    webview = temp / 'webview2'
    for path in (runtime, nicegui, webview):
        _assert_chain(path)
    runtime.mkdir(exist_ok=True)
    _assert_chain(runtime)
    if private_session:
        temp.mkdir()
        _assert_chain(temp)
        with (temp / _SESSION_MARKER).open('xb') as stream:
            stream.write(temp.name.encode('ascii'))
    os.environ.update(TEMP=str(temp), TMP=str(temp), TMPDIR=str(temp),
                      NICEGUI_STORAGE_PATH=str(nicegui), WEBVIEW2_USER_DATA_FOLDER=str(webview))
    tempfile.tempdir = str(temp)
    return webview


@contextmanager
def native_runtime(profile_root, *, uri):
    """Keep the process and spawned children inside one owned launch directory."""
    global native_temp
    import tempfile
    from .native_profile import PROFILE_IDENTITY, PROFILE_MARKER, _owned_marker

    keys = ('TEMP', 'TMP', 'TMPDIR', 'NICEGUI_STORAGE_PATH', 'WEBVIEW2_USER_DATA_FOLDER',
            'CUDA_CACHE_PATH', 'OPENCV_OPENCL_CACHE_DIR')
    previous = {key: os.environ.get(key) for key in keys}
    cached = tempfile.tempdir
    prior_temp = native_temp
    try:
        if uri:
            webview = prepare_uri_runtime(profile_root, private_session=True)
        else:
            _owned_marker(profile_root, PROFILE_MARKER, PROFILE_IDENTITY)
            webview = _prepare_runtime(profile_root, True)
        for key, name in (('CUDA_CACHE_PATH', 'cuda'), ('OPENCV_OPENCL_CACHE_DIR', 'opencl')):
            folder = webview.parent / name
            folder.mkdir()
            os.environ[key] = str(folder)
        native_temp = webview.parent
        yield webview
    finally:
        native_temp = prior_temp
        tempfile.tempdir = cached
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def cleanup_native_runtime(profile_root):
    """Only the admitted Windows owner reclaims abandoned launch directories."""
    import re
    import shutil
    from .native_instance import _Windows
    from .native_profile import PROFILE_IDENTITY, PROFILE_MARKER, _assert_chain, _owned_marker

    runtime = profile_root / 'runtime'
    try:
        _owned_marker(profile_root, PROFILE_MARKER, PROFILE_IDENTITY)
        _assert_chain(runtime)
        candidates = list(runtime.iterdir())
        # Snapshot after enumeration so a concurrent launch cannot be mistaken
        # for an old session. Include parents of orphaned window/codec children.
        active = {pid for pair in _Windows().pairs() for pid in pair}
    except (OSError, ValueError):
        return
    for path in candidates:
        match = re.fullmatch(r'pv-([1-9][0-9]{0,9})-[0-9a-f]{32}', path.name)
        if not match or int(match[1]) in active:
            continue
        try:
            _assert_chain(path)
            _owned_marker(path, _SESSION_MARKER, path.name.encode('ascii'))
            _check_idle_tree(path)
            shutil.rmtree(path)
        except (OSError, ValueError, RecursionError):
            # Unknown ownership, reparse points and sharing violations defer cleanup.
            continue


def _check_idle_tree(folder):
    """Preflight the entire tree before deleting even a single file."""
    import _winapi
    import stat
    from .native_profile import _assert_chain

    _assert_chain(folder)
    for entry in folder.iterdir():
        info = entry.lstat()
        if stat.S_ISDIR(info.st_mode):
            _check_idle_tree(entry)
        else:
            _assert_chain(entry, kind='file')
            handle = _winapi.CreateFile(str(entry), _winapi.GENERIC_READ, 0, 0,
                                        _winapi.OPEN_EXISTING, 0, 0)
            _winapi.CloseHandle(handle)


def _probe_default_parent(path):
    from .native_profile import _assert_chain
    from .test_owner_runtime import require_inside

    require_inside(path)
    _assert_chain(path)
    if path.is_dir():
        # Managed storage requires permission to create a subdirectory.
        with TemporaryDirectory(dir=path):
            pass
    else:
        with TemporaryDirectory(dir=path.parent):
            pass


def native_default_save_parent(profile_root, app_folder=None):
    from .native_profile import default_save_parent, validate_new_save_parent_length

    preferred = (app_folder if app_folder is not None else _application_folder()) / 'Images'
    try:
        _probe_default_parent(preferred)
        # A deeply installed app must not offer a folder that setup then refuses.
        validate_new_save_parent_length(preferred)
    except (OSError, ValueError):
        return default_save_parent(profile_root)
    return preferred


def validate_profile_boundaries(profile_root, snapshot, values):
    """Validate the profile itself before any profile/storage file is created."""
    from .test_owner_runtime import require_inside
    require_inside(profile_root)
    for value in values.values():
        if isinstance(value, Path): require_inside(value)
    if snapshot.save_parent is not None: require_inside(Path(snapshot.save_parent))
    from .media_jobs import validate_media_roots

    readonly = ('pixiv_cookie_file', 'library_readonly_db', 'library_image_root', 'similarity_model_file')
    model = values.get('similarity_model_file', snapshot.similarity_model_file)
    sources = [value for value in (
        Path(snapshot.cookie_file).parent if snapshot.cookie_file else None,
        Path(snapshot.library_readonly_db).parent if snapshot.library_readonly_db else None,
        Path(snapshot.library_image_root) if snapshot.library_image_root else None,
        Path(model).parent if model else None,
    ) if value is not None]
    writable = [value for key, value in values.items()
                if key not in readonly and isinstance(value, Path)]
    validate_media_roots(profile_root, *writable)
    for source in sources:
        validate_media_roots(profile_root, source)
    if snapshot.save_parent is not None:
        # The whole marked application directory must stay outside its profile
        # and every read-only source, including unused future media subfolders.
        storage = Path(snapshot.save_parent) / 'PixivVault-NiceGUI'
        validate_media_roots(profile_root, storage)
        for source in sources:
            validate_media_roots(storage, source)


# Seconds between retries when the shared gate reports busy (transient contention).
BUSY_RETRY_DELAYS = (3.0, 8.0, 20.0, 45.0)


def _no_request_notice_send(*_):
    raise AssertionError('notice confirmation must not send a request')


class NativeProfileBinding:
    """One application-owned store; each client gets its own draft view."""

    def __init__(self, store, *, launch_snapshot=None, default_parent=None):
        self.store = store
        self.default_parent = default_parent
        # Keep the configuration actually checked/provisioned at startup.
        # A later preferences save must not redirect a queued folder action.
        self.launch_snapshot = (store.snapshot() if launch_snapshot is None
                                and callable(getattr(store, 'snapshot', None)) else launch_snapshot)
        self._auth_profile_revision = None if self.launch_snapshot is None else self.launch_snapshot.revision
        self._recovery_restart_required = False
        self.automatic_requests_deferred = False
        self._header_cookie_saved_not_applied = False
        self._closed = False
        self._closing = Event()
        self._picker_lock = asyncio.Lock()
        self._auth_lock = asyncio.Lock()
        self._reader_lock = RLock()
        self._requests = {}
        from .request_policy import RequestRetryPolicy
        from .preferences import RequestPreferences
        self.auth_retry_policy = RequestRetryPolicy(
            lambda: RequestPreferences(.6, 3, 5.0), check_gate=self._check_request_notice_gate,
            confirm_routes=self._request_notice_routes,
        )
        # Explicit native launch wires its stable durable network-stop scope
        # before this binding becomes interactive. Legacy unit fixtures do
        # not acquire network privileges by merely creating a binding.
        self.auth_stop_required = False
        self.managed_network_stop_scope = None
        self.auth_shared_stop_required = False
        self.shared_network_stop_scope = None
        self.auth_startup_result = None
        self.recheck_startup_stop = None
        self._stop_recheck_worker = None
        self._stop_recheck_result = (None, 'busy')
        # Header login status shared by every client of this process.
        from .auth_status import AuthStatusHolder, Recovery401Event
        self.auth_status = AuthStatusHolder()
        self.recovered_401 = Recovery401Event()
        self.startup_auth_task = None
        self._loop = None
        self._refresh_running = False
        self._refresh_again = None
        self._background_tasks = set()
        self.save_profile_settings = None
        self.change_save_folder = None
        self.recover_folder_queue = None
        self.decide_isolated_save_drain = None
        self.pending_save_snapshot = None
        self.move_profile_storage = None
        self.import_cookie = None
        self.apply_profile_settings = None
        self._pending_profile_notice = None
        self._applying_profile = False
        self._cookie_activation_task = None
        self._pending_cookie_profile = None
        # FL-A08: replaceable browser Cookie source and the factory of the
        # credential store that adopts what it finds. Both stay None for a bare
        # binding; only the explicit native launch supplies them, so a test or
        # tool never reads a real browser profile implicitly.
        self.browser_cookie_source = None
        self.cookie_store_factory = None
        self._cookie_store = None
        self._cookie_lock = Lock()
        self._expiry_lock = Lock()
        self._cookie_expiry_coordinator = None
        self._startup_extract_done = False
        self.last_cookie_adoption = None
        # FL-A09/A10: after a confirmed Cookie, account-switch confirmation and
        # the 24 hour automatic following sync (same stop gate as the check).
        from .account_followup import AccountFollowup
        self.followup = AccountFollowup(self)

    def _notice_admission_gates(self):
        local, shared = self.managed_network_stop_scope, self.shared_network_stop_scope
        return local.gate if local is not None else None, shared.gate if shared is not None else None

    def _request_notice_routes(self):
        # The banner calls this without doing file I/O or taking the reader
        # lock. The actual confirmation revalidates the captured scopes.
        scope = self.managed_network_stop_scope
        shared = self.shared_network_stop_scope
        if (self._closed or not self.auth_stop_required or scope is None
                or (self.auth_shared_stop_required and shared is None)):
            return ()
        gates = scope.gate, None if shared is None else shared.gate
        routes = [(gates, False, lambda: self._confirm_request_notice_reader(scope, shared, selected=False))]
        if getattr(self.store, 'cookie_selection_configured', False):
            routes.append((gates, True, lambda: self._confirm_request_notice_reader(scope, shared, selected=True)))
        return routes

    def _confirm_request_notice_reader(self, scope, shared, *, selected):
        from .managed_network_stop_profile_scope import _read_stop_profile, _require_native_stop_owner
        from .managed_network_stop_shared_transport import SharedProfileStopTransport, _DraftAuthSharedTransport
        from .managed_network_stop_transport import ManagedNetworkStopTransport
        from .gate_refusal_state import confirmation_io
        from .managed_network_stop_gate import _gate_storage_io

        gates = scope.gate, shared.gate if shared is not None else None
        with confirmation_io(gates), self._reader_lock:
            if (self._closed or not self.auth_stop_required
                    or scope is not self.managed_network_stop_scope
                    or shared is not self.shared_network_stop_scope
                    or (self.auth_shared_stop_required and shared is None)):
                return None
            if self.recheck_startup_stop is not None:
                with _gate_storage_io('native profile revision unavailable'):
                    if self.store.snapshot().revision != self._auth_profile_revision:
                        return None
            if not selected:
                # A local observation can report an unreadable profile.
                # Verify that state without requiring a saved Cookie file.
                _read_stop_profile(scope.root, scope.profile_identity)
                if shared is not None:
                    return _DraftAuthSharedTransport(scope, shared, None)._confirm_admission()
                _require_native_stop_owner(scope.root, scope.profile_identity)
                return ManagedNetworkStopTransport(scope.gate, _no_request_notice_send)._confirm_admission()

            saved = _read_stop_profile(scope.root, scope.profile_identity)
            if saved.cookie_file is None:
                return None
            with scope.create_reader(saved.cookie_file) as reader:
                if shared is not None:
                    # Only construct the adapter. The normal reader factory's
                    # startup STOP propagation is a write and belongs to GET.
                    reader._transport = SharedProfileStopTransport(
                        reader._transport, shared.gate, shared_owner_check=shared._check_owner)
                return reader._confirm_gate_admission()

    def _check_request_notice_gate(self):
        from .managed_network_stop_gate import ManagedNetworkGateStorageError
        from .request_notice_gates import GateNoticeState, GateObservationSnapshot, check_request_notice_gates

        with self._reader_lock:
            local = self.managed_network_stop_scope
            shared = self.shared_network_stop_scope
            required = self.auth_stop_required, self.auth_shared_stop_required
            if self._closed:
                raise ManagedNetworkGateStorageError()
        snapshot = (check_request_notice_gates(local, shared) if local is not None or shared is not None
                    else GateObservationSnapshot(()))
        states = snapshot.states
        if required[0] and local is None:
            states += (GateNoticeState('local', 'unverified'),)
        if required[1] and shared is None:
            states += (GateNoticeState('shared', 'unverified'),)
        with self._reader_lock:
            if (self._closed or self.managed_network_stop_scope is not local
                    or self.shared_network_stop_scope is not shared
                    or required != (self.auth_stop_required, self.auth_shared_stop_required)):
                raise ManagedNetworkGateStorageError()
        if not states and local is None and shared is None:
            states = (GateNoticeState('both', 'unverified'),)
        return GateObservationSnapshot(states, snapshot.consistent)

    def saved_folder_context(self):
        from .desktop_integration import DesktopActionRejected
        from .fs_paths import logical_path, native_io_path
        from .native_profile import STORAGE_FOLDER, STORAGE_MARKER, STORAGE_IDENTITY, _owned_marker

        with self._reader_lock:
            if self._closed or self.launch_snapshot is None:
                raise DesktopActionRejected('終了処理中は保存先を開けません。')
            try:
                current = self.store.snapshot()
            except Exception:
                raise DesktopActionRejected('保存先の設定を確認できません。') from None
            names = ('save_parent', 'library_readonly_db', 'library_image_root')
            if any(getattr(current, name) != getattr(self.launch_snapshot, name) for name in names):
                raise DesktopActionRejected('再起動後に新しい保存先を開けます。')
            parent = self.launch_snapshot.save_parent
            base = logical_path(parent / STORAGE_FOLDER) if parent is not None else None
            if base is not None:
                try:
                    _owned_marker(native_io_path(base), STORAGE_MARKER, STORAGE_IDENTITY)
                except Exception:
                    raise DesktopActionRejected('保存先の所有情報を確認できません。') from None
            return base, current.revision

    def inspect_stop_history(self):
        """Read only the configured roots; never authorize GET or create a seal."""
        from .managed_network_stop_history_readonly import read_existing_stop_history_readonly
        from .native_profile import plan_storage
        with self._reader_lock:
            if self._closed:
                return ({'owner':'native','state':'history_unverified','status_code':None,'authorizes_get':False},)
            roots = [('native', self.store.root)]
            incomplete = False
            try:
                paths = plan_storage(self.store.snapshot(), self.store.root)
                for key, kind in (('pixiv_download_root','images'), ('novel_download_root','novel'), ('ugoira_root','ugoira')):
                    if paths.get(key) is not None:
                        roots.append((kind, paths[key]))
            except Exception:
                incomplete = True
            result = []
            for kind, root in roots:
                observed = read_existing_stop_history_readonly(root, owner_kind=kind)
                result.append({'owner':kind, 'state':observed.state,
                               'status_code':observed.status_code, 'authorizes_get':False})
            if incomplete:
                result.append({'owner':'configured','state':'history_unverified','status_code':None,'authorizes_get':False})
            return tuple(result)

    def auth_recovery_observed(self):
        """A lock-free hint; the actual recovery still verifies both gates."""
        from . import home_verification
        local = self.managed_network_stop_scope
        shared = self.shared_network_stop_scope
        # The in-process home hold is released only by this settings check.
        return home_verification.pending() or any(
            getattr(getattr(scope, 'gate', None), '_observed_stop_status', None) is not None
            for scope in (local, shared))

    def can_check_auth_recovery(self):
        """Inspect both STOP authorities without authorizing a request."""
        local = self.managed_network_stop_scope
        shared = self.shared_network_stop_scope
        if (self._closed or not self.auth_stop_required or not self.auth_shared_stop_required
                or local is None or shared is None):
            return False
        from . import home_verification
        if home_verification.pending():
            return True
        try:
            local_state = local.gate.snapshot()
            return shared.auth_stop_available() or local_state.blocked
        except Exception:
            return False

    def set_profile_notice(self, message: str, *, tone: str = 'info') -> None:
        self._pending_profile_notice = (str(message), str(tone))

    def consume_profile_notice(self):
        notice = self._pending_profile_notice
        self._pending_profile_notice = None
        return notice

    def create_view(self, *, allow_auth=True):
        from .ui.native_profile_view import NativeProfileView

        view = NativeProfileView(self.store, pick_file=self.pick_file,
                                 pick_folder=self.pick_folder,
                                 pick_model=self.pick_model,
                                 verify_auth=self.check_selected_authentication if allow_auth else None)
        view.save_parent_wait = lambda: _save_folder_wait_pending(self)
        # Offline recovery saves the profile without scheduling authentication.
        if allow_auth:
            view.save_profile_settings = self.save_profile_settings
            view.change_save_folder = self.change_save_folder
            view.recover_folder_queue = self.recover_folder_queue
            view.decide_isolated_save_drain = self.decide_isolated_save_drain
            view.move_profile_storage = self.move_profile_storage
            view.convert_storage = getattr(self, 'convert_storage', None)
            view.import_cookie = self.import_cookie
            if view.import_cookie is not None:
                view.recovery_available = self.can_check_auth_recovery
                view.recovery_observed = self.auth_recovery_observed
            view.apply_profile_settings = self.apply_profile_settings
            if view.save_profile_settings is None:
                view.on_saved = self.request_cookie_check
        view.consume_profile_notice = self.consume_profile_notice
        view.request_retry_policy = self.auth_retry_policy
        view.default_parent = self.default_parent
        def selected_save_parent():
            selected = self.pending_save_snapshot or self.launch_snapshot
            return selected.save_parent if selected is not None else None
        view.active_save_parent = selected_save_parent
        view.folder_switch_pending = lambda: self.pending_save_snapshot is not None
        return view

    def create_migration_service(self):
        owner = getattr(self, 'legacy_migration_owner', None)
        if owner is not None:
            from .managed_stop_legacy import LegacyStopEnrollment
            return LegacyStopEnrollment(self.store, self.managed_network_stop_scope, owner)
        from .managed_stop_migration import StopMigrationService
        return StopMigrationService(self.store)

    def create_migration_view(self):
        from .ui.stop_migration_view import StopMigrationView
        return StopMigrationView(self.create_migration_service(), pick_folder=self.pick_folder)

    async def _pick(self, *, folder, model=False, executable=False):
        from nicegui import app
        from webview import FileDialog

        async with self._picker_lock:
            if self._closed or app.native.main_window is None:
                return None
            selected = await app.native.main_window.create_file_dialog(
                dialog_type=FileDialog.FOLDER if folder else FileDialog.OPEN,
                allow_multiple=False,
                file_types=() if folder else
                    ('ONNX model (*.onnx)', 'All files (*.*)') if model else
                    ('Executable files (*.exe;*.bat;*.cmd;*.com)', 'All files (*.*)') if executable else
                    ('Cookie files (*.txt)', 'All files (*.*)'),
            )
            if self._closed or not selected:
                return None
            if not isinstance(selected, (list, tuple)) or len(selected) != 1:
                raise ValueError('選択した項目を確認できません。')
            return Path(selected[0])

    async def pick_file(self):
        return await self._pick(folder=False)

    async def pick_folder(self):
        return await self._pick(folder=True)

    async def pick_model(self):
        return await self._pick(folder=False, model=True)

    async def pick_external_viewer(self):
        return await self._pick(folder=False, executable=True)

    async def verify_auth(self, cookie_file):
        return (await self.check_authentication(cookie_file)).ok

    async def check_selected_authentication(self, cookie_file, *, _publish=True):
        """Only this settings action can verify a selected Cookie under a durable stop."""
        from .home_verification import pending
        manual = (self.auth_stop_required and self.auth_shared_stop_required) or pending()
        # A draft verifies the selected file, not the application's reader.
        result, identity = await self._check_authentication_with_identity(
            cookie_file, manual=manual, publish=False)
        if _publish and (result.code in (
                'recovered', 'recovered_restart', 'stopped', 'uncertain', 'rate_limited',
                'process_rate_stopped', 'remote_denied')
                or (Path(cookie_file) == self._configured_cookie()
                    and not self._header_cookie_saved_not_applied
                    and not self.cookie_replaced_since_launch())):
            self._publish_auth(result, False, identity=identity)
        if self.automatic_requests_deferred:
            return result
        if result.code in ('recovered', 'recovered_restart'):
            if result.code == 'recovered' or self.apply_profile_settings is None:
                self._spawn(self.followup.after_confirmed(
                    str(identity[0]), sync=False, reader_ready=result.code == 'recovered'))
            return result
        services = getattr(self, '_shared_event_services', None)
        if (identity is not None and identity[0] is not None and not self._closed
                and getattr(services, '_scheduler_waiting_for_auth', False)
                and Path(cookie_file) == self._configured_cookie()
                and not self.cookie_replaced_since_launch()):
            # Keep the settings button's bounded authentication result separate
            # from the potentially long following fetch.
            self._spawn(self.followup.after_confirmed(str(identity[0])))
        return result

    async def check_authentication(self, cookie_file, *, _imported=False, _publish=True):
        """Bounded GET reader through the STOP fence.

        Startup, saved settings and extension receipts use this ordinary path.
        The settings button alone can confirm credentials while stopped.
        """
        result, _ = await self._check_authentication_with_identity(cookie_file, imported=_imported, publish=_publish)
        return result

    async def _check_authentication_with_identity(self, cookie_file, *, imported=False, publish=True, manual=False,
                                                   ordinary_startup=False, startup_followup=None):
        async with self._auth_lock:
            if (self._closed or self._applying_profile
                    or (startup_followup is not None and self.automatic_requests_deferred)):
                from .native_auth_result import NativeAuthResult
                return NativeAuthResult('closed'), None
            stopped = Event()
            with self._reader_lock:
                self._requests[stopped] = None
            committing = Event() if manual else None
            owner, witness = None, []
            try:
                if manual:
                    worker = asyncio.create_task(asyncio.to_thread(
                        self._verify_auth_result, Path(cookie_file), stopped, committing=committing))
                    result, identity = await asyncio.shield(worker)
                else:
                    launch = self.launch_snapshot
                    if ordinary_startup and not imported and launch and launch.cookie_file:
                        owner = self._ordinary_startup_owner(launch.cookie_file)
                        if owner is not None and owner[6].cookie_path != Path(cookie_file):
                            owner = None
                    options = ({'startup_owner': owner, 'startup_witness': witness}
                               if owner is not None else {})
                    result, identity = await asyncio.to_thread(
                        self._verify_auth_result, Path(cookie_file), stopped, **options)
            except asyncio.CancelledError:
                stopped.set()
                if manual:
                    # Before the shared commit the worker will see stopped.
                    # Once it has entered the commit, report the actual outcome.
                    if not committing.is_set():
                        raise
                    result, identity = await asyncio.shield(worker)
                    if not result.ok:
                        raise
                else:
                    with self._reader_lock:
                        reader = self._requests.get(stopped)
                        if reader is None:
                            self._requests.pop(stopped, None)
                    if reader is not None:
                        reader.close()
                    raise
            if owner is not None and result.ok and not self._startup_identity_still_current(owner, witness):
                from .native_auth_result import NativeAuthResult
                result, identity = NativeAuthResult('profile_changed'), None
            if owner is not None and result.ok and startup_followup is not None:
                # Pin before yielding to media recovery or a profile switch.
                startup_followup.append((owner, witness[0][3]))
            if publish:
                self._publish_auth(result, imported, identity=identity)
            return result, identity

    def _publish_auth(self, result, imported, *, identity, notice=None, restart_needed=False):
        from dataclasses import replace
        from .auth_status import status_from_result, NOTICE_UPDATED
        if self._closed or result.code == 'closed':
            return
        uid, days = identity or (None, None)
        status = replace(status_from_result(result, uid, days), result_code=result.code,
                         status_code=result.status_code, restart_needed=restart_needed,
                         response_origin=result.response_origin)
        if notice is None and imported and status.ok and result.code != 'recovered_restart':
            notice = NOTICE_UPDATED
        self.auth_status.publish(status, notice if status.ok else None)

    def presented_auth_status(self, services, status):
        from .auth_status import present_active_status
        from .pixiv_read_client import ClientClosed, LivePixivReadClient

        # Bare development views do not represent the owned Native runtime.
        if not self.auth_stop_required:
            return status
        process_stopped = bool(self.auth_retry_policy._rate_stopped or
                               getattr(services, 'process_rate_stopped', False))
        stops = tuple(getattr(gate, '_observed_stop_status', None)
                      for gate in self._notice_admission_gates() if gate is not None)
        runtime = 'unverified'
        identity = None
        if self._closed or getattr(services, 'closing', False):
            runtime = 'closing'
        elif getattr(services, 'offline_profile_recovery', False):
            # The recovery shell has no active service to apply settings to.
            # Preserve observed failures/stops, but do not leave a check pending.
            if status.level == 'checking':
                from .auth_status import UNCHECKED
                status = UNCHECKED
        elif (self._applying_profile or self._pending_cookie_profile is not None or
              getattr(self, '_shared_event_services', None) is not services):
            runtime = 'applying'
        elif self._header_cookie_saved_not_applied:
            runtime = 'stored'
        else:
            media = getattr(services, 'media_startup', None)
            if media is not None and not media.ready:
                runtime = 'failed' if media.failed else 'starting'
            else:
                reader = getattr(services, 'live_client', None)
                if type(reader) is LivePixivReadClient:
                    runtime = 'active'
                    try:
                        identity, _ = reader._identity_snapshot()
                    except ClientClosed:
                        pass
                    # Profile adoption closes and replaces the readers. A
                    # snapshot from the retired service cannot color this view.
                    if services.live_client is not reader or self._applying_profile:
                        identity, runtime = None, 'applying'
        return present_active_status(status, runtime=runtime, active_identity=identity,
                                     observed_stops=stops, process_rate_stopped=process_stopped,
                                     restart_required=self._recovery_restart_required)

    def _mark_extension_cookie_saved_pending(self):
        # Called after verification of the saved extension receipt, before
        # attempting adoption. It changes only the displayed readiness.
        if not self._closed:
            self._header_cookie_saved_not_applied = True

    def _mark_verified_active_cookie_snapshot(self, snapshot):
        # Only call after an existing same-owner in-place installation. A
        # stored or merely checked snapshot is not enough to promote the view.
        launch, coordinator = self.launch_snapshot, self._cookie_expiry_coordinator
        if self._closed or self._applying_profile or launch is None or coordinator is None:
            return False
        try:
            if not coordinator.recognizes_renewal(snapshot, launch.cookie_file):
                return False
        except Exception:
            return False
        if (self._closed or self._applying_profile or self.launch_snapshot is not launch
                or self._cookie_expiry_coordinator is not coordinator):
            return False
        self._header_cookie_saved_not_applied = False
        return True

    async def reconcile_busy_auth_status(self):
        """Reconcile a busy header through the fenced notice observation path."""
        from .auth_status import UNCHECKED
        from .managed_network_stop_gate import ManagedNetworkGateBusy
        from .native_auth_result import NativeAuthResult
        from .pixiv_read_client import HTTPStatusRejected
        from .request_policy import is_pinned_notice

        async with self._auth_lock:
            status = self.auth_status.status
            scope, shared = self.managed_network_stop_scope, self.shared_network_stop_scope
            if (status.stop_reason != 'busy' or self._closed or self._applying_profile
                    or not self.auth_stop_required or scope is None
                    or (self.auth_shared_stop_required and shared is None)):
                return
            policy = self.auth_retry_policy
            def check():
                try:
                    policy.require_rate_open()
                except HTTPStatusRejected:
                    return NativeAuthResult('rate_limited', 429, 'process')
                gates = scope.gate, shared.gate if shared is not None else None
                if not policy.has_gate_notices():
                    policy.report_preflight_refusal(ManagedNetworkGateBusy('busy'), gates, False)
                policy.recheck_gate_notices()
                try:
                    policy.require_rate_open()
                except HTTPStatusRejected:
                    return NativeAuthResult('rate_limited', 429, 'process')
                records = [record for record in policy.progress_snapshot() if is_pinned_notice(record)]
                if any(record.get('gate_problem') == 'uncertain' for record in records):
                    return NativeAuthResult('uncertain')
                if any(record.get('gate_problem') == 'storage' for record in records):
                    return NativeAuthResult('local_unavailable')
                stopped = next((record for record in records if record.get('stop_cause') == 'durable_gate'), None)
                if stopped:
                    code = stopped.get('status')
                    return NativeAuthResult('rate_limited', 429, 'persisted') if code == 429 else NativeAuthResult('stopped', code)
                return None if records else UNCHECKED
            result = await asyncio.to_thread(check)
            if (result is not None and self.auth_status.status is status and not self._closed
                    and not self._applying_profile and scope is self.managed_network_stop_scope
                    and shared is self.shared_network_stop_scope):
                if result is UNCHECKED:
                    # Commit the header while the same lock excludes a new rate
                    # stop or notice published after the confirmation completed.
                    with policy._status_lock:
                        if not policy._rate_stopped and not any(
                                is_pinned_notice(record) for record in policy._records.values()):
                            self.auth_status.publish(UNCHECKED)
                else:
                    self._publish_auth(result, False, identity=None)

    async def reconcile_shared_get_recovery(self, scope):
        from .auth_status import UNCHECKED

        async with self._auth_lock:
            if self._closed or self._applying_profile or scope is not self.shared_network_stop_scope:
                return
            status = self.auth_status.status
            cleared = await asyncio.to_thread(self.auth_retry_policy.confirm_gate_notices,
                                              recovered_shared_get=scope.gate)
            if (cleared and status.stop_reason == 'uncertain' and self.auth_status.status is status
                    and not self._closed and not self._applying_profile
                    and scope is self.shared_network_stop_scope
                    and not self.auth_retry_policy.has_gate_notices()):
                # The gate was checked locally. Authentication needs its own result.
                self.auth_status.publish(UNCHECKED)

    # -- FL-A08: automatic extraction from the browser -------------------------

    def _extraction_wanted(self, result, cookie, identity):
        """Original check_login_status: expired, or 1 week or less left.

        Never for a missing setting (original "missing"), a communication
        failure or any STOP/busy/uncertain state: no request outcome says the
        Cookie is stale there. A 401/403 is excluded too, because it latches the
        fence and the replacement could not be verified.
        """
        code = getattr(result, 'code', None)
        if code in ('cookie_unreadable', 'identity_unverified'):
            try:  # original "missing": an absent or empty file is not an expiry
                if cookie is not None and (not Path(cookie).is_file() or Path(cookie).stat().st_size == 0):
                    return False
            except OSError:
                return False
            return True
        if code == 'verified':
            days = identity[1] if identity is not None else None
            return days is not None and days <= 7
        return False

    def _open_cookie_store(self):
        with self._cookie_lock:
            if self._cookie_store is None:
                if self._closed or self.cookie_store_factory is None:
                    raise RuntimeError('credential store unavailable')
                self._cookie_store = self.cookie_store_factory()
            claim_notice = getattr(self._cookie_store, 'take_legacy_migration_notice', None)
            event_owner = getattr(self, '_shared_event_services', None)
            if claim_notice is not None and getattr(event_owner, 'shared_log', None) is not None:
                try:
                    if claim_notice():
                        from .shared_events import emit_shared
                        emit_shared(event_owner, '\u7531\u6765\u4e0d\u660e\u306e\u65e7 Cookie \u4e16\u4ee3\u306f\u524a\u9664\u305b\u305a\u4fdd\u6301\u3057\u307e\u3057\u305f\u3002', level='normal')
                except Exception:
                    pass  # Notification failure must not interrupt authentication.
            return self._cookie_store

    def cookie_expiry_coordinator(self):
        with self._expiry_lock:
            if self._closed or self.cookie_store_factory is None:
                raise RuntimeError('credential store unavailable')
            if self._cookie_expiry_coordinator is None:
                from .cookie_expiry_refresh import CookieExpiryCoordinator
                self._cookie_expiry_coordinator = CookieExpiryCoordinator(self.store, self._open_cookie_store)
            return self._cookie_expiry_coordinator

    async def adopt_browser_cookies(self):
        """Extract, verify through the gate, then adopt the browser Cookie.

        Returns adopted / unchanged / not_found / rejected / blocked /
        unavailable / error. The original manual helper
        (_run_auto_browser_cookie_picker) has no call site, so this has no
        button; the startup path is its only caller. The profile changes only
        after the candidate file passed the same gated authentication check.
        """
        outcome, _ = await self._adopt_browser_cookies()
        self.last_cookie_adoption = outcome
        return outcome

    async def _adopt_browser_cookies(self):
        source = self.browser_cookie_source
        if source is None or self.cookie_store_factory is None or self._closed:
            return 'unavailable', None
        try:
            found = await asyncio.to_thread(source.extract)
        except Exception:
            return 'error', None
        if found is None:
            return 'not_found', None
        candidate = store = None
        try:
            store = await asyncio.to_thread(self._open_cookie_store)
            revision = self.store.snapshot().revision
            candidate = await asyncio.to_thread(store.prepare, found.cookies, expected_revision=revision)
            if not candidate.changed:
                store.discard(candidate)
                return 'unchanged', None
            result, identity = await self._check_authentication_with_identity(candidate.cookie_file, publish=False)
            if result.code != 'verified' or self._closed:
                store.discard(candidate)
                outcome = ('rejected' if result.code in ('identity_unverified', 'cookie_unreadable',
                                                        'remote_denied') else 'blocked')
                return outcome, None
            await asyncio.to_thread(store.commit, candidate)
        except asyncio.CancelledError:
            if candidate is not None:
                store.discard(candidate)
            raise
        except Exception:
            if candidate is not None and store is not None:
                store.discard(candidate)
            return 'error', None
        self._header_cookie_saved_not_applied = True
        self._publish_auth(result, True, identity=identity, restart_needed=True,
                           notice=f'ブラウザ ({found.browser}) からの Cookie 自動抽出・更新に成功しました！'
                                  '取得・更新の通信は再起動後に新しい Cookie で行われます。')
        return 'adopted', identity

    def cookie_replaced_since_launch(self):
        """True when the saved Cookie differs from the one the readers were built with."""
        try:
            if self._recovery_restart_required:
                return True
            if self.launch_snapshot is None:
                return False
            current = self.store.snapshot()
            if current.cookie_file == self.launch_snapshot.cookie_file:
                return False
            coordinator = self._cookie_expiry_coordinator
            return not (coordinator is not None and coordinator.recognizes_renewal(
                current, self.launch_snapshot.cookie_file))
        except Exception:
            return True

    def _configured_cookie(self):
        try:
            return self.store.snapshot().cookie_file
        except Exception:
            return None

    async def refresh_auth_status(self, *, imported=False, startup=False):
        """Header check through the same gated reader as the settings button.

        Concurrent requests coalesce: one runs, and one more follows only if a
        request arrived meanwhile (a Cookie saved during a check is re-read).
        """
        if self._refresh_running:
            self._refresh_again = bool(self._refresh_again) or imported
            return
        self._refresh_running = True
        try:
            while True:
                if self._closed or self._applying_profile or self.automatic_requests_deferred:
                    return
                cookie = self._configured_cookie()
                if cookie is None:
                    from .auth_status import missing_status
                    self.auth_status.publish(missing_status())
                else:
                    launch = self.launch_snapshot
                    if launch is not None and cookie != launch.cookie_file:
                        self._header_cookie_saved_not_applied = self.cookie_replaced_since_launch()
                    startup_followup = []
                    result, identity = await self._check_authentication_with_identity(
                        cookie, imported=imported, ordinary_startup=startup and not imported,
                        startup_followup=startup_followup)
                    # The shared stop gate is briefly busy while another request holds it
                    # (seen on the real app at startup). It is transient, so retry a few
                    # times instead of leaving the header on the busy message.
                    for delay in BUSY_RETRY_DELAYS:
                        if result.code != 'busy' or self._closed:
                            break
                        await asyncio.sleep(delay)
                        result, identity = await self._check_authentication_with_identity(
                        cookie, imported=imported, ordinary_startup=startup and not imported,
                        startup_followup=startup_followup)
                    if self.automatic_requests_deferred:
                        return
                    if (startup and not imported and not self._applying_profile and not self._startup_extract_done
                            and self._extraction_wanted(result, cookie, identity)):
                        # Original: only the startup check tries the browser, once.
                        self._startup_extract_done = True
                        from .shared_events import emit_shared
                        event_owner = getattr(self, '_shared_event_services', None)
                        emit_shared(event_owner, 'Cookie 有効期限チェック: ブラウザから自動抽出を試行します。', level='info')
                        outcome, adopted_identity = await self._adopt_browser_cookies()
                        self.last_cookie_adoption = outcome
                        message, level = {
                            'adopted': ('ブラウザからの Cookie 自動抽出・更新に成功しました。', 'success'),
                            'unchanged': ('ブラウザの Cookie に変更はありません。', 'normal'),
                            'not_found': ('ブラウザに有効な Cookie が見つかりませんでした。', 'normal'),
                            'blocked': ('通信停止または状態未確認のため Cookie 自動抽出の確認を中断しました。', 'normal'),
                            'rejected': ('自動抽出した Cookie を確認できませんでした。', 'normal'),
                            'unavailable': ('Cookie 自動抽出を利用できません。', 'normal'),
                            'error': ('Cookie 自動抽出に失敗しました。', 'error'),
                        }.get(outcome, ('Cookie 自動抽出の結果を確認できません。', 'normal'))
                        emit_shared(event_owner, message, level=level)
                        if outcome == 'adopted':
                            startup_followup.clear()
                            identity = adopted_identity
                    if (identity is not None and identity[0] is not None
                            and not self._closed and not self._applying_profile):
                        # Publish the verified header immediately. Follow sync and its
                        # scheduler handoff require the fully recovered media owners.
                        media = getattr(getattr(self, '_shared_event_services', None), 'media_startup', None)
                        if media is not None:
                            await media.drain()
                            if not media.ready or self._closed or self._applying_profile:
                                return
                        event_services = getattr(self, '_shared_event_services', None)
                        schedule_unread = getattr(event_services, 'schedule_unread_initialization', None)
                        if callable(schedule_unread) and not getattr(event_services, 'closing', False):
                            schedule_unread()
                        if startup_followup:
                            await self.followup.after_confirmed(str(identity[0]), startup_pin=startup_followup[0])
                        else:
                            await self.followup.after_confirmed(str(identity[0]))
                if self._refresh_again is None:
                    return
                imported, self._refresh_again = self._refresh_again, None
        finally:
            self._refresh_running = False

    def _spawn(self, coroutine):
        task = asyncio.ensure_future(coroutine)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def bind_loop(self, loop):
        self._loop = loop

    def request_cookie_check(self, *, imported=True):
        """Schedule a header check from any thread; never blocks or connects inline."""
        if self._closed or self.automatic_requests_deferred:
            return

        def schedule():
            if self._closed or self.automatic_requests_deferred:
                return
            if (imported and self.apply_profile_settings is not None
                    and self.launch_snapshot.cookie_file is None):
                try:
                    snapshot = self.store.snapshot()
                except Exception:
                    snapshot = None
                if snapshot is not None and snapshot.cookie_file is not None:
                    self._pending_cookie_profile = snapshot
                    if self._cookie_activation_task is None or self._cookie_activation_task.done():
                        self._cookie_activation_task = asyncio.create_task(self._apply_received_cookie())
                    return
            if not self._applying_profile:
                self._spawn(self.refresh_auth_status(imported=imported))

        loop = self._loop
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None:
            self._loop = running
            schedule()
        elif loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(schedule)

    async def _apply_received_cookie(self):
        while self._pending_cookie_profile is not None and not self._closed:
            snapshot, self._pending_cookie_profile = self._pending_cookie_profile, None
            result = await self.apply_profile_settings(snapshot)
            if result not in ('applied', 'unchanged', 'closed') and self._pending_cookie_profile is None:
                await self.refresh_auth_status(imported=True)

    def start_startup_auth_check(self, *, startup=True, imported=False):
        """Once per process, only for a STOP-fenced native profile."""
        if self.startup_auth_task is not None:
            return self.startup_auth_task
        if (self._closed or self._applying_profile or self.automatic_requests_deferred or not self.auth_stop_required
                or self.auth_startup_result is not None):
            return None
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            return None  # no event loop yet (not a served page): retry at the next shell build
        async def check_after_discovery():
            # ASGI starts discovery warmup before the first page. Let its
            # gated reads complete before the header opens a second reader.
            services = getattr(self, '_shared_event_services', None)
            discovery = getattr(services, '_startup_discovery_task', None)
            if discovery is not None:
                await asyncio.shield(discovery)
                if services.closing:
                    return
            if imported:
                await self.refresh_auth_status(imported=True)
            else:
                await self.refresh_auth_status(startup=startup)

        self.startup_auth_task = self._spawn(check_after_discovery())
        return self.startup_auth_task

    async def drain_profile_checks(self):
        async with self._auth_lock:
            pass
        tasks = self._background_tasks - {asyncio.current_task()}
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def reset_profile_reader(self):
        with self._expiry_lock:
            expiry, self._cookie_expiry_coordinator = self._cookie_expiry_coordinator, None
        if expiry is not None:
            expiry.close()

    def _verify_auth(self, cookie_file, stopped):
        # Keep the historical bool interface for non-UI callers.
        from .test_owner_runtime import require_inside
        require_inside(cookie_file)
        result, _ = self._verify_auth_result(cookie_file, stopped)
        return result.ok

    def _recover_selected_auth(self, scope, shared_owner, cookie_file, stopped, committing):
        from .managed_network_stop_auth_recovery import RecoveryAccountMismatch, recover_draft_auth
        from .managed_network_stop_gate import ManagedNetworkGateBusy, ManagedNetworkGateStorageError
        from .native_auth_result import NativeAuthResult
        from .pixiv_read_client import ClientClosed
        from .auth_status import cookie_days_left

        previous = self.store.snapshot()
        coordinator = self._cookie_expiry_coordinator
        installed, days, cleared_shared_revision = False, None, None
        denial = False

        def mark_denial():
            nonlocal denial
            denial = True

        def checkpoint():
            if (self._closing.is_set() or stopped.is_set()
                    or self.managed_network_stop_scope is not scope
                    or self.shared_network_stop_scope is not shared_owner):
                raise ClientClosed()

        @contextmanager
        def save(uid, local_revision, shared_revision):
            nonlocal installed, days, cleared_shared_revision
            cleared_shared_revision = shared_revision
            days = cookie_days_left(cookie_file)
            if self.launch_snapshot is not None and previous.save_parent != self.launch_snapshot.save_parent:
                from .native_profile import NativeProfileConflict
                raise NativeProfileConflict('storage selection changed since launch')
            saved = self.store.update(cookie_file=cookie_file, expected_revision=previous.revision)
            if self.recheck_startup_stop is not None:
                self._auth_profile_revision = saved.revision
            self._recovery_restart_required = True
            with self.store.pinned_snapshot() as observed, ExitStack() as readers:
                if saved != observed or observed.cookie_file != cookie_file:
                    raise ManagedNetworkGateStorageError('verified credential selection changed')
                install = (readers.enter_context(coordinator.prepare_verified_recovery(
                    observed, uid, local_revision, shared_revision)) if coordinator is not None else None)
                if denial:
                    # Set this before opening either gate, including for timers
                    # already running when the denial was received.
                    self.automatic_requests_deferred = True
                yield
                if install is not None:
                    install()
                    installed = True
                    self._recovery_restart_required = False
                    self._header_cookie_saved_not_applied = False
                gates = scope.gate, shared_owner.gate
                self.auth_retry_policy.forget_recovered_stops(gates)
                services = getattr(self, '_shared_event_services', None)
                policy = getattr(services, '_request_retry', None)
                if policy is not None:
                    policy.forget_recovered_stops(gates)
                if installed:
                    schedule_unread = getattr(services, 'schedule_unread_initialization', None)
                    if callable(schedule_unread) and not getattr(services, 'closing', False):
                        schedule_unread()

        with ExitStack() as locks:
            if coordinator is not None:
                if not coordinator.lock.acquire(blocking=False):
                    raise ManagedNetworkGateBusy('credential readers busy')
                locks.callback(coordinator.lock.release)
            try:
                uid = recover_draft_auth(scope, shared_owner, cookie_file, save, checkpoint, committing,
                                         on_denial=mark_denial)
            except RecoveryAccountMismatch:
                return NativeAuthResult('recovery_account_mismatch'), None
        if uid is not None:
            try:
                self.recovered_401.publish(cleared_shared_revision)
            except Exception:
                pass
            return NativeAuthResult('recovered' if installed else 'recovered_restart',
                                    automatic_deferred=self.automatic_requests_deferred), (uid, days)
        return None

    def _ordinary_startup_owner(self, cookie):
        """Select only the exact active, sealed Native reader for this launch."""
        from .managed_network_stop_shared_transport import SharedProfileStopTransport
        from .pixiv_read_client import LivePixivReadClient

        launch = self.launch_snapshot
        services = getattr(self, '_shared_event_services', None)
        reader = getattr(services, 'live_client', None)
        scope, shared = self.managed_network_stop_scope, self.shared_network_stop_scope
        coordinator = self._cookie_expiry_coordinator
        if (self._closed or self._applying_profile or self._pending_cookie_profile is not None
                or self._header_cookie_saved_not_applied or self._recovery_restart_required
                or launch is None or launch.cookie_file != cookie
                or getattr(services, 'closing', True) or getattr(services, 'native_profile', None) is not self
                or not self.auth_stop_required or not self.auth_shared_stop_required or scope is None or shared is None
                or coordinator is None or type(reader) is not LivePixivReadClient
                or reader._expiry_coordinator is not coordinator):
            return None
        transport = reader._transport
        if (type(transport) is not SharedProfileStopTransport
                or transport.gate is not scope.gate or transport.shared_gate is not shared.gate
                or transport.profile_root != scope.root or transport.profile_identity != scope.profile_identity
                or transport.shared_owner_check != shared._check_owner):
            return None
        return services, reader, launch, scope, shared, coordinator, transport

    def prepare_startup_identity_reader(self):
        """Mark the primary borrowed reader before it is exposed to consumers."""
        launch = self.launch_snapshot
        owner = self._ordinary_startup_owner(launch.cookie_file) if launch and launch.cookie_file else None
        if owner is not None:
            reader = owner[1]
            if getattr(reader, '_launch_identity_lock', None) is None:
                reader._launch_identity_lock = Lock()

    def _startup_identity_still_current(self, owner, witness):
        if not witness:
            return False
        _services, reader, launch, _scope, _shared, coordinator, _transport = owner
        current = self._ordinary_startup_owner(launch.cookie_file)
        if current is None or any(pinned is not observed for pinned, observed in zip(owner, current)):
            return False
        generation, uid, epoch, _list_proof = witness[0]
        return (coordinator.matches_generation(generation) and not reader._closed
                and (reader._verified_identity, reader._auth_epoch) == (uid, epoch))

    def _verify_ordinary_startup_reader(self, owner, stopped, witness):
        from .auth_status import cookie_days_left
        from .native_auth_result import NativeAuthResult
        from .native_profile import NativeProfileConflict
        from .pixiv_read_client import AuthenticationMissing, ClientClosed, _startup_auth_owner
        from .request_policy import request_gate_preflight, request_scope

        services, reader, launch, scope, shared, coordinator, transport = owner
        gates = scope.gate, shared.gate

        def checkpoint():
            if self._closing.is_set() or stopped.is_set() or services.closing:
                raise ClientClosed()
            current = self._ordinary_startup_owner(launch.cookie_file)
            if current is None or any(pinned is not observed for pinned, observed in zip(owner, current)):
                raise NativeProfileConflict('startup reader changed')

        def selected_snapshot():
            with coordinator.lock:
                generation = coordinator.generation_token(reader)
                snapshot = generation[0]
                if ((snapshot != launch and not coordinator.recognizes_renewal(snapshot, launch.cookie_file))
                        or transport.cookie_path != snapshot.cookie_file):
                    raise NativeProfileConflict('startup credential changed')
                return generation

        checkpoint()
        with request_gate_preflight(self.auth_retry_policy, gates, checks_selection=True):
            reader._confirm_gate_admission()
        selected_snapshot()
        _old_identity, epoch = reader._identity_snapshot()
        # This context preserves the old header's retry policy and strict
        # STOP intent without changing the app reader for other workers.
        with _startup_auth_owner(reader, self.auth_retry_policy), request_scope(checkpoint=checkpoint):
            uid = reader.require_identity()
        checkpoint()
        self.auth_retry_policy.require_rate_open()
        with request_gate_preflight(self.auth_retry_policy, gates, checks_selection=True):
            reader._confirm_gate_admission()
        generation = selected_snapshot()
        days = cookie_days_left(generation[0].cookie_file)
        if (selected_snapshot() != generation or reader._identity_snapshot() != (uid, epoch)):
            raise AuthenticationMissing()
        checkpoint()
        witness.append((generation, uid, epoch, reader._list_identity_proof))
        return NativeAuthResult('verified'), (uid, days)

    def _verify_auth_result(self, cookie_file, stopped, *, committing=None,
                            startup_owner=None, startup_witness=None):
        from . import home_verification
        from .native_auth_result import NativeAuthResult
        from .pixiv_read_client import HomeVerificationPending
        from .retry_after import native_retry_floor

        prefs = getattr(getattr(self, '_shared_event_services', None), 'preferences', None)
        with native_retry_floor(prefs):
            if home_verification.pending():
                if committing is None:
                    return NativeAuthResult('verification_pending'), None
                try:
                    return home_verification.settings_confirmation(
                        lambda: self._verify_auth_attempt(cookie_file, stopped, committing=committing))
                except HomeVerificationPending:
                    return NativeAuthResult('verification_pending'), None
            return self._verify_auth_attempt(cookie_file, stopped, committing=committing,
                                             startup_owner=startup_owner, startup_witness=startup_witness)

    def _verify_auth_attempt(self, cookie_file, stopped, *, committing=None,
                             startup_owner=None, startup_witness=None):
        from . import home_verification
        from .test_owner_runtime import require_inside
        require_inside(cookie_file)
        from .pixiv_read_client import (LivePixivReadClient, CookieSourceRejected,
            HTTPStatusRejected, AuthenticationMissing, ApiRejected, ClientClosed, HomeVerificationPending)
        from .managed_network_stop_gate import (
            ManagedNetworkStopped, ManagedNetworkGateBusy, ManagedNetworkGateStorageError, RetryAfterPending,
            _gate_storage_io)
        from .managed_network_stop_shared_scope import SharedStopOwnerAbsent, SharedGetOutcomeUncertain
        from .native_auth_result import NativeAuthResult
        from .native_profile import NativeProfileConflict, NativeProfileError
        from .gate_refusal_state import record_gate_refusal
        from .request_policy import request_gate_preflight, request_scope

        reader = None
        try:
            self.auth_retry_policy.require_rate_open()
            if startup_owner is not None:
                # The active reader belongs only to ApplicationServices;
                # this request must not register it as a disposable draft.
                return self._verify_ordinary_startup_reader(startup_owner, stopped, startup_witness)
            with request_gate_preflight(self.auth_retry_policy, self._notice_admission_gates()):
                with self._reader_lock:
                    if self._closed or stopped.is_set():
                        return NativeAuthResult('closed'), None
                    if self.recheck_startup_stop is not None:
                        with _gate_storage_io('native profile revision unavailable'):
                            if self.store.snapshot().revision != self._auth_profile_revision:
                                record_gate_refusal('local')
                                return NativeAuthResult('profile_changed'), None
                    scope, shared = self.managed_network_stop_scope, self.shared_network_stop_scope
                if (committing is not None and self.auth_stop_required and self.auth_shared_stop_required
                        and scope is not None and shared is not None):
                    recovered = self._recover_selected_auth(scope, shared, cookie_file, stopped, committing)
                    if recovered is not None:
                        return recovered

            with self._reader_lock, request_gate_preflight(self.auth_retry_policy, self._notice_admission_gates()):
                if self._closed or stopped.is_set():
                    return NativeAuthResult('closed'), None
                scope = self.managed_network_stop_scope
                if self.auth_stop_required:
                    if scope is None:
                        # A configured historical profile with unknown root
                        # stop history must never send an authentication GET.
                        raise ManagedNetworkGateStorageError('native STOP owner required', authority='local')
                    # Reject revoked/replaced profile owners as well as an
                    # already-latched 401/403/429 before the candidate Cookie
                    # is parsed. The reader's actual HTTP transport below is
                    # guarded again so a race cannot skip persistence.
                    from .managed_network_stop_profile_scope import _require_native_stop_owner
                    _require_native_stop_owner(scope.root, scope.profile_identity)
                    scope.require_allowed()
                    if self.auth_shared_stop_required:
                        if self.shared_network_stop_scope is None:
                            raise SharedStopOwnerAbsent('shared STOP owner required', authority='shared')
                        self.shared_network_stop_scope.require_allowed()
                        from .managed_network_stop_shared_transport import create_shared_draft_auth_reader
                        reader = create_shared_draft_auth_reader(
                            scope, cookie_file, self.shared_network_stop_scope)
                    else:
                        from .managed_network_stop_reader import create_exact_managed_read_client
                        reader = create_exact_managed_read_client(cookie_file, scope.gate)
                else:
                    reader = LivePixivReadClient(cookie_file)
                reader.set_retry_policy(self.auth_retry_policy)
                # Native identity GETs share the configured pacing with the
                # application readers, without changing their STOP policy.
                self.followup._pace(reader)
                self._requests[stopped] = reader
                if stopped.is_set():
                    return NativeAuthResult('closed'), None
            def checkpoint():
                if self._closing.is_set() or stopped.is_set():
                    raise ClientClosed()

            with request_scope(checkpoint=checkpoint):
                uid = home_verification.verify_draft(reader)
            with self._reader_lock:
                if self._closed or stopped.is_set():
                    return NativeAuthResult('closed'), None
                from .auth_status import cookie_days_left
                # A previous recovery may have opened the shared gate but
                # failed its readback. Keep its restart guidance on recheck.
                needs_restart = (committing is not None and self._recovery_restart_required
                                 and self._configured_cookie() == cookie_file)
                code = 'recovered_restart' if needs_restart else 'verified'
                return NativeAuthResult(code, automatic_deferred=self.automatic_requests_deferred), (
                    uid, cookie_days_left(cookie_file))
        except ClientClosed:
            return NativeAuthResult('closed'), None
        except NativeProfileConflict:
            return NativeAuthResult('profile_changed'), None
        except NativeProfileError:
            return NativeAuthResult('local_unavailable'), None
        except CookieSourceRejected:
            return NativeAuthResult('cookie_unreadable'), None
        except SharedStopOwnerAbsent:
            return NativeAuthResult('owner_absent'), None
        except SharedGetOutcomeUncertain:
            return NativeAuthResult('uncertain'), None
        except HomeVerificationPending:
            return NativeAuthResult('verification_pending'), None
        except RetryAfterPending:
            return NativeAuthResult('rate_limited', 429, 'retry_after'), None
        except ManagedNetworkGateBusy:
            return NativeAuthResult('busy'), None
        except ManagedNetworkGateStorageError:
            return NativeAuthResult('local_unavailable'), None
        except ManagedNetworkStopped as error:
            if getattr(error, 'process_rate_stopped', False):
                return NativeAuthResult('process_rate_stopped', error.status_code), None
            observed = getattr(error, 'observed_response', False)
            code = ('rate_limited' if error.status_code == 429 else 'remote_denied') if observed else 'stopped'
            return NativeAuthResult(code, error.status_code, 'received' if observed else 'persisted'), None
        except HTTPStatusRejected as error:
            if getattr(error, 'verification_pending', False):
                return NativeAuthResult('verification_pending'), None
            if getattr(error, 'process_rate_stopped', False):
                return NativeAuthResult('process_rate_stopped', error.status_code), None
            return NativeAuthResult('rate_limited' if error.status_code == 429 else
                                    'remote_denied' if error.status_code in (401, 403) else
                                    'communication_failed', error.status_code, 'received'), None
        except (AuthenticationMissing, ApiRejected):
            return NativeAuthResult('identity_unverified'), None
        except Exception:
            return NativeAuthResult('communication_failed'), None
        finally:
            with self._reader_lock:
                self._requests.pop(stopped, None)
            if reader is not None:
                reader.close()

    def startup_stop_recheck_result(self):
        with self._reader_lock:
            return self._stop_recheck_result

    async def check_startup_stop(self, cancel):
        with self._reader_lock:
            if self._closed or cancel.is_set():
                return None, 'closed'
            if self._stop_recheck_worker is not None or self._stop_recheck_result[1] != 'busy':
                return self._stop_recheck_result
            finished = Event()
            self._stop_recheck_worker = (cancel, finished)
        worker = asyncio.create_task(asyncio.to_thread(self._probe_startup_stop, cancel, finished))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            cancel.set()
            raise

    def _probe_startup_stop(self, cancel, finished):
        from .managed_network_stop_gate import (
            ManagedNetworkGateBusy, ManagedNetworkGateStorageError, ManagedNetworkStopped,
        )
        from .managed_network_stop_shared_scope import SharedGetOutcomeUncertain, SharedStopOwnerAbsent
        from .managed_network_stop_startup import (
            StartupStopCancelled, StartupStopProfileChanged, retry_startup_lock, startup_lock_deadline,
        )
        from .native_profile import NativeProfileError

        scope = profile_scope = None
        try:
            try:
                deadline = startup_lock_deadline()
                if self.store.snapshot().revision != self._auth_profile_revision:
                    code = 'profile_changed'
                else:
                    profile_scope, scope = self.recheck_startup_stop(deadline=deadline, cancel=cancel)
                    def check_recovered_owner():
                        try:
                            return scope.preview_uncertain_get_recovery()
                        except ManagedNetworkStopped as stopped:
                            if getattr(stopped, 'gate_cleanup_errors', ()):
                                raise
                            if not scope.auth_stop_available():
                                raise
                            return None

                    plan = retry_startup_lock(check_recovered_owner, deadline=deadline, cancel=cancel)
                    code = 'uncertain' if plan is not None else 'stop_rechecked'
            except StartupStopCancelled:
                return None, 'closed'
            except StartupStopProfileChanged:
                code = 'profile_changed'
            except ManagedNetworkGateBusy:
                code = 'busy'
            except ManagedNetworkStopped:
                code = 'stopped'
            except SharedGetOutcomeUncertain:
                code = 'uncertain'
            except SharedStopOwnerAbsent:
                code = 'owner_absent'
            except (ManagedNetworkGateStorageError, NativeProfileError, OSError):
                code = 'local_unavailable'
            with self._reader_lock:
                if self._closing.is_set() or cancel.is_set():
                    return None, 'closed'
                # The profile can change on the attempt that exhausts the
                # lock deadline, before another attempt can check its revision.
                if code in ('busy', 'stop_rechecked'):
                    try:
                        if self.store.snapshot().revision != self._auth_profile_revision:
                            code = 'profile_changed'
                    except NativeProfileError:
                        code = 'local_unavailable'
                    if self._closing.is_set() or cancel.is_set():
                        return None, 'closed'
                if code == 'stop_rechecked':
                    old = self.managed_network_stop_scope, self.shared_network_stop_scope
                    profile_scope.shared_owner = scope
                    self.managed_network_stop_scope = profile_scope
                    self.shared_network_stop_scope = scope
                    self.auth_retry_policy.replace_notice_gates(
                        tuple(owner.gate if owner is not None else None for owner in old),
                        (profile_scope.gate, scope.gate),
                    )
                self._stop_recheck_result = (scope if code == 'uncertain' else None, code)
                return self._stop_recheck_result
        finally:
            with self._reader_lock:
                self._stop_recheck_worker = None
                finished.set()

    def close(self):
        self._closing.set()
        with self._reader_lock:
            if self._closed:
                return
            self._closed = True
            requests = tuple(self._requests.items())
            stop_recheck = self._stop_recheck_worker
        if stop_recheck is not None:
            cancel, finished = stop_recheck
            cancel.set()
            finished.wait()
        for stopped, reader in requests:
            stopped.set()
            if reader is not None:
                reader.close()
        self.followup.close()
        with self._expiry_lock:
            expiry, self._cookie_expiry_coordinator = self._cookie_expiry_coordinator, None
        if expiry is not None:
            expiry.close()
        with self._cookie_lock:
            cookie_store, self._cookie_store = self._cookie_store, None
        if cookie_store is not None:
            try:
                cookie_store.close()
            except Exception:
                pass
        self.store.close()


def _save_folder_wait_pending(binding):
    """An unblocked history can still hold a wait that has not expired."""
    from .fs_paths import path_entry_exists
    from .managed_network_stop_gate import ManagedNetworkGateStorageError, _retry_clocks
    from .managed_network_stop_startup import _LOCAL_GATE
    from .native_profile import NativeProfileError
    from .retry_after import retry_remaining
    try:
        return any(
            retry_remaining(root / _LOCAL_GATE, shaft, _retry_clocks(), readonly=True) > 0
            for kind, root in binding.create_migration_service().configured_sources()
            if kind != 'native' and path_entry_exists(root / _LOCAL_GATE)
            for shaft in (False, True))
    except NativeProfileError:
        return False  # A missing folder must stay replaceable.
    except (OSError, ManagedNetworkGateStorageError):
        return True


def _offline_folder_locked(binding):
    from .fs_paths import logical_path, path_entry_exists, stop_history_path_key
    from .managed_network_stop_shared_scope import _file_identity_directory
    owner = binding.shared_network_stop_scope
    histories = dict(getattr(owner, '_startup_histories', ()))
    if owner is not None and not histories:
        return False
    parent = getattr(binding.launch_snapshot, 'save_parent', None)
    if parent is None:
        return bool(histories)
    # A missing Cookie or reference can bring up offline settings before
    # either authority is opened. Do not detach an unexamined media STOP.
    from .managed_network_stop_history_readonly import read_existing_stop_history_readonly
    from .managed_network_stop_startup import _LOCAL_GATE, require_ungated_history
    from .managed_network_stop_gate import ManagedNetworkGateStorageError
    from .native_profile import NativeProfileError, NativeProfileReferenceUnavailable
    try:
        try:
            sources = binding.create_migration_service().configured_sources()
        except NativeProfileReferenceUnavailable:
            # Only the missing save parent is editable. A known history or
            # another inaccessible reference must not be silently detached.
            return bool(histories) or path_entry_exists(parent)
        for kind, root in sources:
            if kind == 'native':
                continue
            wanted = stop_history_path_key(root.absolute())
            name = next((key for key in histories if stop_history_path_key(key) == wanted), None)
            selected = histories.pop(name, None)
            if selected is None and not path_entry_exists(root / _LOCAL_GATE):
                require_ungated_history(root)
                continue
            observation = read_existing_stop_history_readonly(logical_path(root), owner_kind=kind)
            if observation.state != 'observed_unblocked':
                return True
            if selected and selected != (kind, _file_identity_directory(root),
                                         observation.database_identity, observation.lock_identity):
                return True
    except (OSError, NativeProfileError, ManagedNetworkGateStorageError):
        return True
    return bool(histories)


def register_profile_recovery(binding, *, cookie_rejected=False,
                              stop_migration_required=False, stop_gate_busy=False,
                              stop_get_uncertain=False, legacy_v5_uncertain=False,
                              legacy_copy_error=False):
    """Show the normal shell with an offline-only recovery profile."""
    from nicegui import app, ui
    from .services import ApplicationServices
    from .ui.shell import DemoShell

    # Do not pass any configured readers, storage roots or startup callbacks:
    # failure to establish a STOP owner must never produce network authority.
    services = ApplicationServices(count=0, profile_root=binding.store.root)
    services.native_profile = binding
    services.offline_profile_recovery = True

    @ui.page('/')
    def profile_recovery_page():
        shell = DemoShell(services)
        ui.context.client.pixivvault_shell = shell
        with shell.root:
            from .native_auth_result import NativeAuthResult
            startup_result = getattr(binding, 'auth_startup_result', None)
            recheck_stop = stop_gate_busy and getattr(binding, 'recheck_startup_stop', None)
            allow_manual_auth = bool(cookie_rejected and not (
                stop_gate_busy or stop_migration_required or stop_get_uncertain or legacy_v5_uncertain)
                and binding.managed_network_stop_scope is not None
                and binding.shared_network_stop_scope is not None)
            notice = ui.label('保管領域の状態を確認できません（旧形式の判別不能）。バックアップから復元してください。'
                     if legacy_v5_uncertain else
                     '参照用データベースを準備できませんでした。空き容量と参照先を確認して起動し直してください。'
                     if legacy_copy_error else
                     '通信記録が使用中です。ほかの処理が終わってから「再確認」を押してください。'
                     if recheck_stop else
                     startup_result.message if type(startup_result) is NativeAuthResult else
                     '前の取得結果が不確かなため通信を停止しています。取得停止の確認・回復を開いて手順を確認してください。'
                     if stop_get_uncertain else
                     '通信記録が使用中のため確認できません。ほかの処理が終わってからアプリを再起動してください。確認できるまで通信は停止しています。'
                     if stop_gate_busy else
                     '保存元を確認できるまで通信を停止しています。'
                     if stop_migration_required else
                     '選択したCookieファイルを読み込めません。ファイルを選び直して保存し、アプリを再起動してください。'
                     if cookie_rejected else
                     '設定した参照先を利用できません。保存元の接続を確認して起動し直してください。'
                     ).props('role=alert data-testid=native-profile-recovery')
            notice.classes('pv-warning-banner').move(shell.root, target_index=0)
            if stop_migration_required:
                from .ui.stop_recovery_view import StopRecoveryPanel
                recovery = StopRecoveryPanel(binding)
                ui.context.client.on_delete(recovery.close)
            if (binding.shared_network_stop_scope is not None
                    and (stop_get_uncertain or cookie_rejected and not stop_gate_busy)):
                from .ui.shared_get_recovery_view import SharedGetRecoveryView
                recovery = SharedGetRecoveryView(binding.shared_network_stop_scope,
                    getattr(binding, 'recovered_401', None),
                    can_check_auth=allow_manual_auth, can_browse=False)
                ui.context.client.on_delete(recovery.close)
            view = binding.create_view(allow_auth=allow_manual_auth)
            if stop_migration_required or stop_gate_busy or _offline_folder_locked(binding):
                view.lock_save_parent = True
            # Saving a Cookie here must not start an automatic authentication GET.
            view.on_saved = None
            for callback in ('save_profile_settings', 'change_save_folder', 'recover_folder_queue',
                             'move_profile_storage', 'convert_storage', 'import_cookie',
                             'apply_profile_settings'):
                setattr(view, callback, None)
            shell.profile_view = view
            if recheck_stop:
                from .ui.stop_recovery_view import build_startup_stop_recheck
                notice.classes('pv-warning-banner')
                view.reserve_auth_button = True
                build_startup_stop_recheck(binding, notice, view)

    @app.get('/healthz', include_in_schema=False)
    def profile_health():
        return {'status': 'configuration-required', 'mode': 'configuration', 'data': 'none'}

    @app.get('/readyz', include_in_schema=False)
    def profile_ready():
        from nicegui import Client
        return {'ui_connected': any(c.has_socket_connection for c in Client.instances.values())}

    app.on_shutdown(services.close)
    if stop_gate_busy and getattr(binding, 'recheck_startup_stop', None):
        async def close_busy_recovery():
            await asyncio.to_thread(binding.close)

        app.on_shutdown(close_busy_recovery)
    else:
        app.on_shutdown(binding.close)
    return services
