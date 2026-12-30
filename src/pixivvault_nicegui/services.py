"""アプリ単位の資源。画面の再接続では作り直したり閉じたりしない。"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import logging
from pathlib import Path
import re
import sqlite3
from threading import Event, Lock, RLock
from time import monotonic
from weakref import WeakSet

from .discovery_sidecars import DERIVED_TAGS, UNREAD
from .fixtures import generate_demo_artworks
from .image_concurrency import DisplayImageConcurrency
from .media import DemoImageCatalog
from .library_fixtures import build_library_fixture
from .library_models import LibrarySnapshot
from .saved_media_guard import require_verified_startup
from .library_media_registry import LibraryImageRegistry
from contextlib import asynccontextmanager, contextmanager

from .account_scope import AccountMismatch, AccountScope, require_current_account, require_same_account
from .request_policy import check_read_gate, job_request_runner, request_scope

_CURRENT_IMAGE_READER = object()
_FAILED_LEGACY_COPY_OWNERS = []
_LOG = logging.getLogger(__name__)
_SCHEDULER_CONFIRMATION_DRAIN_SECONDS = 5.0


def _managed_author_saved_works(downloads):
    for_diff = getattr(downloads, 'saved_receipts_with_dates_for_diff', None)
    if callable(for_diff):
        return {receipt['work_id']: (digest, date, relative, present)
                for relative, receipt, digest, date, present in for_diff()}
    with_dates = getattr(downloads, 'saved_receipts_with_dates', None)
    if callable(with_dates):
        return {receipt['work_id']: (digest, date, relative, True)
                for relative, receipt, digest, date in with_dates()}
    current_date = getattr(downloads, 'saved_update_date', None)
    return {receipt['work_id']: (digest, current_date(receipt['work_id'])
            if callable(current_date) else None, relative)
            for relative, receipt, digest in downloads.saved_receipts()}


@contextmanager
def _managed_admission_stage(stage):
    try:
        yield
    except Exception as error:
        _LOG.warning('managed admission failure stage=%s type=%s', stage, type(error).__name__)
        raise


def _scheduler_output_owner(ledger, services, account_id):
    """A missing display authority must never interrupt receipt reconciliation."""
    if not getattr(ledger, '_account_guard', False):
        return None
    try:
        return ledger.capture_owner(services, account_id=account_id)
    except (OSError, RuntimeError):
        return None


def _append_scheduler_output(log, ledger, message, *, owner, level='normal'):
    if owner is not None:
        log.append_owned(message, owner=owner, level=level)
    elif not getattr(ledger, '_account_guard', False):
        log.append(message, level=level)


def _frozen_library_stat(path):
    from .library_repository import require_frozen_library_copy
    path = require_frozen_library_copy(path)
    info = path.stat()
    return info.st_size, info.st_mtime_ns, getattr(info, 'st_ino', 0)


def _legacy_managed_capabilities(path):
    """Inspect optional legacy capabilities without changing its schema."""
    import sqlite3
    from .fs_paths import sqlite_readonly_uri
    from .failed_records_repository import immutable_copy_signature, MAX_IMMUTABLE_COPY_BYTES
    from .failed_records_state import CSV_COLUMNS
    before = _frozen_library_stat(path)
    signature = immutable_copy_signature(path) if before[0] <= MAX_IMMUTABLE_COPY_BYTES else None
    conn = sqlite3.connect(sqlite_readonly_uri(path, immutable=True), uri=True)
    try:
        conn.execute('PRAGMA query_only=ON')
        columns = {table: {row[1] for row in conn.execute('PRAGMA table_info(' + table + ')')}
                   for table in ('works', 'failed_queue', 'file_ledger', 'following_users')}
    finally:
        conn.close()
    if _frozen_library_stat(path) != before:
        raise ValueError('frozen legacy source changed during inspection')
    if signature is not None and immutable_copy_signature(path) != signature:
        raise ValueError('frozen legacy source changed during inspection')
    capable = set()
    warnings = []
    if signature is None:
        warnings.append('参照用データベースは閲覧できますが、旧失敗再試行・差分・未判定重複の検証サイズ上限を超えています。')
    else:
        if set(CSV_COLUMNS) <= columns['failed_queue']:
            capable.add('failed')
        else:
            warnings.append('参照用データベースに対応する失敗記録の表がないため、旧失敗の再試行は利用できません。')
        required = {'work_id', 'user_id', 'title', 'update_date', 'is_deleted',
                    'missing_streak', 'page_count', 'content_type'}
        if 'failed' in capable and required <= columns['works']:
            capable.add('author_diff')
        else:
            warnings.append('参照用データベースの差分情報を検証できないため、旧保存に対する差分は未確認として扱います。')
        ledger = {'work_id', 'page', 'store_path', 'entry_name', 'reason',
                  'ambiguous_group', 'status', 'resolved_by'}
        if (ledger <= columns['file_ledger'] and {'work_id', 'title', 'user_id'} <= columns['works']
                and {'user_id', 'name'} <= columns['following_users']):
            capable.add('undecidable')
        else:
            warnings.append('参照用データベースに対応するfile_ledgerがないため、旧未判定重複の参照は利用できません。')
    return frozenset(capable), signature, before, tuple(warnings)


class _SaveRefreshFailure(str):
    refresh_failed = True
    def __bool__(self):
        return True


def _automatic_requests_deferred(services):
    return getattr(getattr(services, 'native_profile', None), 'automatic_requests_deferred', False)


class ApplicationServices:
    def __init__(self, *args, **kwargs):
        self._legacy_copy_owner = None
        try:
            self._initialize(*args, **kwargs)
        except BaseException:
            owner = self._legacy_copy_owner
            if owner is not None and getattr(self, 'closing', False) and not getattr(self, 'closed', False):
                # A failed shutdown has not proved that workers released the snapshot.
                _FAILED_LEGACY_COPY_OWNERS.append(self)
            elif owner is not None and hasattr(self, '_close_lock'):
                try:
                    self.close()
                except Exception:
                    _FAILED_LEGACY_COPY_OWNERS.append(self)
            elif owner is not None:
                clean = True
                seen = set()
                for name in ('similarity_source', 'recommendations', 'discovery',
                             'legacy_author_bridge', 'duplicate_inspection',
                             'legacy_quarantine', 'library_repository'):
                    resource = getattr(self, name, None)
                    if resource is not None and id(resource) not in seen:
                        seen.add(id(resource))
                        try:
                            resource.close()
                        except Exception:
                            clean = False
                if clean:
                    owner.close()
                else:
                    _FAILED_LEGACY_COPY_OWNERS.append(owner)
            raise

    def _initialize(self, count: int = 120, *, learning_sandbox: Path | None = None,
                 library_readonly_db: Path | None = None,
                 library_image_root: Path | None = None,
                 live_client=None, download_sandbox: Path | None = None,
                 pixiv_download_root: Path | None = None,
                 failed_queue_readonly_db: Path | None = None,
                 legacy_zip_export_root: Path | None = None,
                 legacy_diff_image_root: Path | None = None,
                 novel_fixture_root: Path | None = None,
                 novel_fixture_source=None,
                 ugoira_root: Path | None = None, ugoira_source=None, ugoira_codec_python=None,
                 recommendation_preferences_root=None, preferences_root=None, discovery_root=None,
                 external_vault_root=None, image_cache_root=None, discovery_following=None,
                 external_vault_transport=None, external_vault_crypto=None, desktop=None, notification_backend=None,
                 following_sync_root=None, pixiv_actions_mode='readonly',
                 managed_network_stop_scope=None, shared_network_stop_scope=None, legacy_copy_root=None,
                 scheduler_wait_for_auth=False, startup_stop_deadline=None,
                 profile_root=None, _previous_services=None, _auth_retry_policy=None, _startup=None,
                 native_save_parent=None, previous_save_parents=(), _save_sidecars=None) -> None:
        failed_queue_source_db = failed_queue_readonly_db
        if (type(pixiv_actions_mode) is not str or
                pixiv_actions_mode not in ('readonly', 'enabled', 'preferences')):
            raise ValueError('invalid Pixiv action policy')
        if shared_network_stop_scope is None:
            # A profile-local gate is NOT the Windows-user shared STOP owner.
            # Direct ApplicationServices callers must not install *any* exact
            # authenticated LivePixivReadClient without the shared owner,
            # even if it is wrapped in a valid Native _ProfileBoundTransport.
            # An explicit synthetic transport is still the same reader type
            # and must not weaken this production admission boundary.
            from .pixiv_read_client import LivePixivReadClient
            from .managed_network_stop_gate import ManagedNetworkGateStorageError
            for reader in (live_client, getattr(novel_fixture_source, '_reader', None),
                           getattr(ugoira_source, 'reader', None)):
                if isinstance(reader, LivePixivReadClient):
                    raise ManagedNetworkGateStorageError(
                        'owned Pixiv reader requires shared STOP owner')
        if shared_network_stop_scope is not None:
            from .managed_network_stop_shared_scope import ManagedUserNetworkStopScope
            if type(shared_network_stop_scope) is not ManagedUserNetworkStopScope:
                raise ValueError('sealed shared network STOP owner required')
            shared_network_stop_scope._check_owner()
        if managed_network_stop_scope is not None:
            # An explicit native profile scope is not the same authority as
            # selecting one mutable media root for this startup. Only readers
            # constructed by the validated owned profile may enter its queue;
            # merely wrapping an arbitrary live reader would skip the persisted
            # credential reference check on every GET.
            from .managed_network_stop_profile_scope import (
                ManagedProfileNetworkStopScope, _ProfileBoundTransport,
            )
            from .pixiv_read_client import LivePixivReadClient
            if type(managed_network_stop_scope) is not ManagedProfileNetworkStopScope:
                raise ValueError('managed profile network stop scope required')
            if shared_network_stop_scope is not None:
                from .managed_network_stop_shared_transport import SharedProfileStopTransport
                if managed_network_stop_scope.shared_owner is not shared_network_stop_scope:
                    raise ValueError('native profile is not owned by the shared STOP scope')
            for reader in (live_client, getattr(novel_fixture_source, '_reader', None),
                           getattr(ugoira_source, 'reader', None)):
                if reader is None:
                    continue
                if (type(reader) is not LivePixivReadClient
                        or not isinstance(reader._transport, _ProfileBoundTransport)
                        or reader._transport.profile_root != managed_network_stop_scope.root
                        or reader._transport.gate.path != managed_network_stop_scope.gate.path):
                    raise ValueError('profile-owned live reader is required')
                if (shared_network_stop_scope is not None and
                        (not isinstance(reader._transport, SharedProfileStopTransport)
                         or reader._transport.shared_gate is not shared_network_stop_scope.gate
                         or getattr(reader._transport.shared_owner_check, '__self__', None)
                            is not shared_network_stop_scope)):
                    raise ValueError('profile reader missing shared STOP owner')
        elif shared_network_stop_scope is not None:
            from .managed_network_stop_shared_scope import _SealedOwnerTransport
            from .managed_network_stop_transport import ManagedNetworkStopTransport
            from .pixiv_read_client import LivePixivReadClient
            for reader in (live_client, getattr(novel_fixture_source, '_reader', None),
                           getattr(ugoira_source, 'reader', None)):
                if reader is not None and (
                    type(reader) is not LivePixivReadClient or
                    not isinstance(reader._transport, _SealedOwnerTransport) or
                    reader._transport.scope is not shared_network_stop_scope or
                    not isinstance(reader._transport.transport, ManagedNetworkStopTransport) or
                    reader._transport.transport.gate is not shared_network_stop_scope.gate
                ):
                    raise ValueError('CLI reader missing shared STOP owner')
        if (novel_fixture_root is None) != (novel_fixture_source is None):
            raise ValueError("novel fixture mode requires an explicit root and source")
        combined_managed = pixiv_download_root is not None and live_client is not None
        if novel_fixture_root is not None and not combined_managed and any(value is not None for value in (
                live_client, download_sandbox, pixiv_download_root, library_readonly_db,
                library_image_root, learning_sandbox, failed_queue_readonly_db,
                legacy_zip_export_root, legacy_diff_image_root)):
            raise ValueError("novel fixture mode requires an isolated configuration")
        self.legacy_capacity = None
        self._owned_legacy_capacity_cache = None
        self._bookmark_cache_store = None
        self._bookmark_restore_attempted = False
        self._bookmark_restored_identity = None
        self._bookmark_restored_reader = None
        self._bookmark_restored_scope = None
        self._bookmark_restored_token = None
        self._bookmark_early_miss_key = None
        self._bookmark_display_lock = RLock()
        self._bookmark_display_worker = None
        self._bookmark_display_scope = None
        self._bookmark_display_token = None
        self._bookmark_display_records = None
        self._bookmark_display_queued = set()
        self.bookmark_display_page_persist_failed = False
        self.bookmark_snapshot_is_partial = False
        self._viewer_bookmark_sync = None
        self.bookmark_cache_persist_failed = False
        self.preferences_root = preferences_root
        self.discovery_root = discovery_root
        self.following_sync_root = following_sync_root
        self._borrowed_save_sidecars = set(_save_sidecars or ())
        save_sidecars = _save_sidecars or {}
        self.following_sync = None
        self.pixiv_actions_mode = pixiv_actions_mode
        self.pixiv_actions = None
        self.pixiv_actions_revision = 0
        self._pixiv_actions_owner = None
        self._pixiv_actions_stop_scopes = (managed_network_stop_scope, shared_network_stop_scope)
        self._pixiv_actions_lock = RLock()
        self.external_vault_root = external_vault_root
        self.image_cache_root = image_cache_root
        self.preferences = None
        self.local_tagger = None
        self._saved_tag_lock = RLock()
        self._saved_tag_backfill = None
        self._saved_tag_store = None
        self._saved_tag_error = False
        self._saved_tag_revision = 0
        self._saved_tag_enabled_state = False
        self._saved_tag_manual_paused = False
        self._foreground_lock = RLock()
        self._foreground_viewers = WeakSet()
        self._foreground_ui_yield_until = 0.0
        self._unread_lock = RLock()
        self._unread_executor = None
        self._unread_init_future = None
        self._unread_ledger = None
        self._unread_coordinator = None
        self._unread_pending = {}
        self._unread_attempt = None
        self._unread_baseline_due = False
        self._unread_revision = 0
        self.local_tag_view = None
        self._failure_actions_lock = RLock()
        self._failure_record_actions = None
        self.discovery = None
        self.external_vault = None
        self.premium_authorization = None
        self.author_media = None
        self.shared_image_cache = None
        self.desktop = desktop
        self.notifications = None
        self.tray = None
        self.save_exports = None
        self.extension_commands = None
        self.extension_bridge = None
        self._extension_cookie_adoption = None
        self.extension_bridge_status = "disabled"
        self._startup_discovery_stop = Event()
        self.media_startup = _startup
        self._startup_discovery_task = None
        self._public_images = None
        self._vault_images = None
        self._discovery_following_source = discovery_following
        # None is unknown; a context holds (reader, account_id, rows). Publish
        # the account and rows together so concurrent readers cannot mix them.
        self._following_snapshot = None
        if discovery_root is not None and (live_client is None or learning_sandbox is not None):
            raise ValueError('discovery requires an explicit reader and its own managed root')
        if following_sync_root is not None and (live_client is None or learning_sandbox is not None):
            raise ValueError('following synchronization requires an explicit reader and its own managed root')
        if image_cache_root is not None and preferences_root is None:
            raise ValueError('persistent thumbnail cache requires explicit preferences')
        self.novel_fixture_root = novel_fixture_root
        self.novel_fixture_source = novel_fixture_source
        self.novel_jobs = None
        self._novel_writer_unavailable = False
        self.duplicate_inspection = None
        self.recommendations = None
        self.recommendation_preferences_root = recommendation_preferences_root
        self.ranking_source = None
        self.similarity_source = None
        self.similarity_index = None
        self._egara_model_path = None
        self._egara_provider = 'auto'
        self._egara_inference = None
        self.visual_preference_worker = None
        self._visual_retiring = None
        self._visual_lock = RLock()
        self._visual_settings = None
        self._visual_error = None
        self._visual_model = None
        self._visual_worker_account = None
        self._visual_user_paused_account = None
        self._visual_catalog_lock = Lock()
        self._similarity_legacy_inputs = None
        self._similarity_run_lock = RLock()
        self._similarity_stop = Event()
        self._similarity_worker = None
        # 元 gui.py:1816-2153 の embed_auto_on_download（既定 ON）。--similarity-auto は
        # 設定に関わらず自動を強制する従来の起動オプション。
        self.similarity_auto_flag = False
        self._similarity_auto_seen = None
        self._similarity_idle_seconds = 60
        self.ugoira = None
        self.ugoira_root, self.ugoira_source = ugoira_root, ugoira_source
        if (ugoira_root is None) != (ugoira_source is None):
            raise ValueError('ugoira root/source must be explicit')
        if ugoira_root is not None and not combined_managed and any(v is not None for v in (learning_sandbox, library_readonly_db, library_image_root,live_client,download_sandbox,pixiv_download_root,failed_queue_readonly_db,legacy_zip_export_root,legacy_diff_image_root)):
            raise ValueError('ugoira requires isolated storage')
        if (download_sandbox is not None and learning_sandbox is not None
                and Path(download_sandbox).resolve() == Path(learning_sandbox).resolve()):
            raise ValueError("learning and download sandboxes must be separate")
        # A configuration that mixes mutually exclusive source modes is invalid
        # even before source-path existence/overlap checks. Retain the stricter
        # read-only root fence below for legitimate combined managed/legacy mode.
        if download_sandbox is not None and (library_readonly_db is not None or live_client is not None):
            raise ValueError("synthetic downloads cannot be combined with a read-only or live library")
        from .media_jobs import validate_media_roots, validate_readonly_boundaries
        validate_readonly_boundaries(
            (novel_fixture_root, ugoira_root, pixiv_download_root, download_sandbox,
             learning_sandbox, legacy_zip_export_root, preferences_root, discovery_root,
             external_vault_root, image_cache_root, recommendation_preferences_root, following_sync_root),
            (library_image_root, legacy_diff_image_root,
             Path(library_readonly_db).parent if library_readonly_db else None,
             Path(failed_queue_readonly_db).parent if failed_queue_readonly_db else None))
        validate_media_roots(novel_fixture_root, ugoira_root, pixiv_download_root,
                             download_sandbox, learning_sandbox, legacy_zip_export_root,
                             preferences_root, discovery_root, external_vault_root, image_cache_root,
                             recommendation_preferences_root, following_sync_root)
        if managed_network_stop_scope is None:
            # A profile-less direct caller (including the CLI) cannot claim
            # one of the NativeProfileStore-owned media roots: a persistent
            # 401/403/429 stop may live in that profile, not this media root.
            # Detect owned ancestors without opening or modifying their data.
            from .native_profile import PROFILE_MARKER, STORAGE_MARKER
            from .managed_network_stop_storage_binding import OWNER_MARKER
            from .pixiv_read_client import LivePixivReadClient
            from .managed_network_stop_gate import ManagedNetworkGateStorageError
            authenticated = any(
                isinstance(reader, LivePixivReadClient)
                for reader in (live_client, getattr(novel_fixture_source, '_reader', None),
                               getattr(ugoira_source, 'reader', None))
            )
            if authenticated:
                for configured_root in (pixiv_download_root, novel_fixture_root, ugoira_root):
                    if configured_root is None:
                        continue
                    root = Path(configured_root).absolute()
                    for ancestor in (root, *root.parents):
                        for marker_name in (PROFILE_MARKER, STORAGE_MARKER, OWNER_MARKER):
                            marker = ancestor / marker_name
                            try:
                                marker.lstat()
                            except FileNotFoundError:
                                continue
                            except OSError:
                                raise ManagedNetworkGateStorageError(
                                    'native media ownership could not be verified') from None
                            raise ManagedNetworkGateStorageError(
                                'native profile-owned media requires its durable stop scope')
        else:
            from .managed_network_stop_storage_binding import require_native_storage_binding
            for configured_root in (pixiv_download_root, novel_fixture_root, ugoira_root):
                if configured_root is not None:
                    require_native_storage_binding(
                        managed_network_stop_scope, configured_root)
        for sidecar in (preferences_root,discovery_root,external_vault_root,image_cache_root,following_sync_root):
            if sidecar is not None:
                validate_readonly_boundaries((sidecar,),
                    (Path(library_readonly_db).parent if library_readonly_db else None,
                     library_image_root,
                     Path(failed_queue_readonly_db).parent if failed_queue_readonly_db else None,
                     legacy_diff_image_root))
        if recommendation_preferences_root is not None:
            if library_readonly_db is None and discovery_root is None and preferences_root is None:
                raise ValueError('recommendation preferences require a readonly library or managed discovery')
            from .media_jobs import validate_media_roots
            validate_readonly_boundaries((recommendation_preferences_root,),
                (Path(library_readonly_db).parent if library_readonly_db else None, library_image_root))
        if (library_readonly_db is None) != (library_image_root is None):
            raise ValueError("read-only library requires both explicit DB and image root")
        if library_readonly_db is not None:
            # A normal SQLite mode=ro handle may still create a WAL shared
            # memory file on Windows, even though all writes are query-only.
            # Reject an active/live WAL source before *any* service/cache can
            # open it, and use an immutable URI for this frozen snapshot.
            from .library_repository import require_frozen_library_copy
            source_db = require_frozen_library_copy(library_readonly_db)
            if legacy_copy_root is None:
                raise ValueError('legacy database snapshot destination is required')
            from .legacy_library_copies import LegacyLibraryCopies
            protected = (library_image_root, legacy_diff_image_root,
                         Path(failed_queue_readonly_db).parent if failed_queue_readonly_db else None,
                         pixiv_download_root, novel_fixture_root, ugoira_root,
                         preferences_root, discovery_root, external_vault_root, image_cache_root,
                         recommendation_preferences_root, following_sync_root, legacy_zip_export_root,
                         learning_sandbox, download_sandbox)
            self._legacy_copy_owner = LegacyLibraryCopies(
                legacy_copy_root, source=source_db, protected_roots=protected)
            library_readonly_db = self._legacy_copy_owner.snapshot()
            if failed_queue_readonly_db is not None:
                failure_path = Path(failed_queue_readonly_db)
                if failure_path.is_absolute():
                    failure_path = require_frozen_library_copy(failure_path)
                    if failure_path.samefile(source_db):
                        failed_queue_readonly_db = library_readonly_db
        else:
            source_db = None
        self.library_source_db = source_db
        if pixiv_download_root is not None and (
                live_client is None or download_sandbox is not None or
                learning_sandbox is not None):
            raise ValueError("managed Pixiv downloads require an explicit live client and separate storage")
        if legacy_zip_export_root is not None:
            if pixiv_download_root is None or live_client is None:
                raise ValueError('legacy ZIP export requires managed Pixiv mode')
            export = Path(legacy_zip_export_root).resolve()
            source = Path(pixiv_download_root).resolve()
            if export == source or export in source.parents or source in export.parents:
                raise ValueError('legacy ZIP export must not overlap managed originals')
        if failed_queue_readonly_db is not None:
            if pixiv_download_root is None or live_client is None:
                raise ValueError('legacy retry requires isolated managed Pixiv mode')
            candidate = Path(failed_queue_readonly_db)
            if (not candidate.is_absolute() or not candidate.is_file() or candidate.is_symlink()
                    or Path(pixiv_download_root).resolve() in candidate.resolve().parents
                    or Path(pixiv_download_root).resolve() == candidate.resolve().parent
                    or any(Path(str(candidate) + suffix).exists()
                           for suffix in ('-wal', '-shm', '-journal'))):
                raise ValueError('legacy retry requires a separate immutable SQLite copy')
            from .failed_records_repository import immutable_copy_signature
            failure_signature = immutable_copy_signature(candidate)
        else:
            failure_signature = None
        if legacy_diff_image_root is not None:
            if failed_queue_readonly_db is None or pixiv_download_root is None or live_client is None:
                raise ValueError('legacy author diff requires a frozen old DB copy and managed Pixiv mode')
            image = Path(legacy_diff_image_root)
            source = Path(failed_queue_readonly_db).resolve()
            managed = Path(pixiv_download_root).resolve()
            if (not image.is_absolute() or not image.is_dir() or image.is_symlink()
                    or image.resolve() == managed
                    or image.resolve() in managed.parents
                    or managed in image.resolve().parents
                    or image.resolve() == source.parent
                    or source in image.resolve().parents):
                raise ValueError('legacy image root must be an existing separate read-only folder')
        diff_db = failed_queue_readonly_db if legacy_diff_image_root is not None else None
        diff_signature = failure_signature if diff_db is not None else None
        undecidable_db = failed_queue_readonly_db
        self._legacy_copy_signature = None
        self._legacy_initial_stat = None
        self.legacy_source_warnings = ()
        if combined_managed and library_readonly_db is not None:
            capabilities, old_signature, old_stat, warnings = _legacy_managed_capabilities(library_readonly_db)
            self._legacy_copy_signature = old_signature
            self._legacy_initial_stat = old_stat
            self.legacy_source_warnings = warnings
            if failed_queue_readonly_db is None and 'failed' in capabilities:
                failed_queue_readonly_db = library_readonly_db
                failed_queue_source_db = source_db
                failure_signature = old_signature
            if legacy_diff_image_root is None and 'author_diff' in capabilities:
                legacy_diff_image_root = library_image_root
                diff_db = library_readonly_db
                diff_signature = old_signature
            if undecidable_db is None and 'undecidable' in capabilities:
                undecidable_db = library_readonly_db
        self.download_sandbox = download_sandbox
        self.pixiv_download_root = pixiv_download_root
        self.legacy_zip_export_root = legacy_zip_export_root
        self.legacy_zip_exporter = None
        self.legacy_diff_image_root = legacy_diff_image_root
        self.legacy_author_bridge = None
        self.managed_scheduler = None
        self.managed_schedule_runner = None
        self._automation_scheduler_completion = None
        self._automation_scheduler_owner = None
        self._automation_initial_schedule = None
        self._automation_metadata_result = None
        self._automation_serial = 0
        # The author batch run ("実行 1 回") engine and its ledger: provisioned by enable_batch_runs.
        self.batch_runs = None
        self.batch_run_ledger = None
        self._explicit_save_views = WeakSet()
        self._batch_listeners = []
        self._batch_listener_lock = Lock()
        self._favourite_book = None
        # The managed ledger is provisioned on demand. The automatic preference
        # is ON by default, but only the app's startup runner can schedule it.
        self.managed_metadata = None
        self._managed_metadata_lock = RLock()
        self._metadata_run_lock = Lock()
        self._metadata_stop_lock = Lock()
        self._metadata_cancel_event = Event()
        # 元 scheduler.py:104-123 相当の自動後埋め。スレッドは start_metadata_auto が
        # 明示的に立てるまで存在しない（Services の生成だけでは通信も起動もしない）。
        self._metadata_auto = None
        self._metadata_auto_lock = Lock()
        self._metadata_total_cache = None
        self._managed_scheduler_lock = Lock()
        self._scheduler_waiting_for_auth = scheduler_wait_for_auth
        self._scheduler_dispatch_lock = Lock()
        self._scheduler_confirmation_lock = Lock()
        self._scheduler_cancel_event = Event()
        self._scheduler_unfinished_count = None
        self.failed_queue_readonly_db = failed_queue_readonly_db
        self.failed_queue_source_db = failed_queue_source_db
        self._failed_copy_signature = failure_signature
        self.managed_downloads = None
        self._native_saved_artworks = None
        self._retained_novels = None
        self._retained_ugoira = None
        if profile_root is not None and (native_save_parent is not None or previous_save_parents):
            from .native_saved_artworks import NativeSavedArtworks
            self._native_saved_artworks = NativeSavedArtworks(
                native_save_parent, previous_save_parents, profile_scope=managed_network_stop_scope)
            from .native_saved_novels import RetainedNovelLibrary
            from .native_saved_ugoira import RetainedUgoiraLibrary
            self._retained_novels = RetainedNovelLibrary(self._native_saved_artworks, _startup)
            if _startup is not None and previous_save_parents:
                self._retained_ugoira = RetainedUgoiraLibrary(self._native_saved_artworks, _startup)
                _startup.background_steps.append(lambda: self._retained_ugoira.startup_steps(self.ugoira))
            else:
                self._retained_ugoira = RetainedUgoiraLibrary(self._native_saved_artworks)
        self.managed_network_stop = managed_network_stop_scope or shared_network_stop_scope
        self._managed_requests = None
        self._managed_job_records = {}
        self._active_managed_record = None
        self._managed_target_lock = RLock()
        self._managed_enqueue_lock = Lock()
        self._media_admission_lock = RLock()
        # A completed remote crawl must be committed in the same order it was
        # initiated. Parallel clients otherwise could commit an older Pixiv
        # listing after a newer scan and invent a fresh deletion streak.
        self._legacy_inventory_lock = Lock()
        self._direct_download_candidates: dict[str, OrderedDict] = {}
        self._author_download_candidates: dict[str, dict] = {}
        self._follow_account_by_owner = {}
        self._managed_receipts = ()
        self._managed_save_revision = 0
        self._managed_library_revision = 0
        self._managed_catalog_snapshot = None
        from .download_estimate import DownloadEstimator
        self.download_estimator = DownloadEstimator()
        self._estimate_minimum_gap = None
        self._managed_catalog_reader = None
        self._managed_unreadable_works = ()
        self._last_logged_unreadable_works = ()
        self._managed_library_snapshot = LibrarySnapshot(())
        self._backup_works = None
        self._managed_local_bookmarks = ()
        self._legacy_library_snapshot = None
        self._legacy_backup_snapshot = None
        self.legacy_quarantine = None
        self._legacy_local_bookmarks = ()
        self._library_composition = None
        self.jobs = None
        from .queue_log import QueueLog
        self.queue_log = QueueLog()
        self.shared_log = QueueLog()
        self.static_jobs = None
        self.download_writer = None
        self.profile_root = profile_root
        self.artworks = generate_demo_artworks(count) if profile_root is None else ()
        self.library = build_library_fixture(self.artworks)
        own_cdn = getattr(getattr(live_client, '_transport', None), 'cdn', None)
        # Reuse the already bound reader's capacity so in-flight exchanges
        # keep their accounting when the service attaches its public reader.
        self._display_image_concurrency = (
            own_cdn.concurrency if own_cdn is not None else DisplayImageConcurrency())
        self.images = LibraryImageRegistry(DemoImageCatalog(self.artworks),
                                           display_concurrency=self._display_image_concurrency)
        self.images._on_foreground_activity = self.note_foreground_ui_activity
        self.library_repository = None
        self.live_client = live_client
        self._remote_records = ()
        self._cached_remote_bookmarks = None if live_client is not None or profile_root is not None else self.artworks[:110]
        self._cached_local_bookmarks = () if live_client is not None else self.artworks[:40]
        self.bookmark_cache_failed = False
        self.bookmark_cache_fetched_at = None
        self.library_readonly_db = library_readonly_db
        self.library_image_root = library_image_root
        self._library_refresh_lock = asyncio.Lock()
        self._bookmark_refresh_sequence = 0
        self._bookmark_refresh_publication = None
        if library_readonly_db is not None:
            from .library_repository import ReadonlyLibraryRepository
            from .local_media_adapter import ReadonlyLocalMediaCatalog
            try:
                repository = ReadonlyLibraryRepository(library_readonly_db, immutable=True)
                self.bookmark_cache_fetched_at = repository.bookmark_cache_fetched_at()
                snapshot, preview_urls = repository.library_snapshot_with_previews()
                self._assert_legacy_library_source()
                self._validate_library_ids(snapshot)
                try:
                    records, cached_local = repository.bookmark_bundle()
                    cached_remote = (None if records is None else
                                     tuple(record.as_artwork() for record in records))
                except Exception:
                    # Bookmarks are optional: malformed cache data must not
                    # prevent a healthy downloaded library from opening.
                    records, cached_remote, cached_local = (), None, ()
                    self.bookmark_cache_failed = True
                if live_client is not None:
                    # The old cache has no verified account binding; its private
                    # rows and freshness cannot be attributed to this reader.
                    records, cached_remote = (), None
                    self.bookmark_cache_fetched_at = None
                catalog = ReadonlyLocalMediaCatalog(library_image_root, snapshot)
            except BaseException:
                if "repository" in locals():
                    repository.close()
                self.images.close()
                raise
            self.images.publish(catalog, self._remote_images(records or ()),
                                self._legacy_preview_images(preview_urls))
            self.library = snapshot
            self._legacy_library_snapshot = snapshot
            self._legacy_local_bookmarks = tuple(cached_local)
            self.library_repository = repository
            self._cached_remote_bookmarks = cached_remote
            self._cached_local_bookmarks = cached_local
            self._remote_records = records or ()
        elif live_client is not None:
            # In live mode the library contains no invented downloaded works.
            self.library = LibrarySnapshot(())
        self.learning_sandbox = learning_sandbox
        self.learning = None
        if learning_sandbox is not None:
            from .learning_service import LearningService
            try:
                self.learning = LearningService(learning_sandbox, self.artworks)
                self.learning._event_services = self
                self.learning.prepare_library_history = self._project_library_history
            except Exception:
                self.images.close()
                if self.library_repository is not None:
                    self.library_repository.close()
                raise
        if download_sandbox is not None:
            from .download_sandbox import DownloadSandbox
            from .job_service import JobService
            try:
                self.download_writer = DownloadSandbox(Path(download_sandbox), self.artworks,
                                                       catalog=self.images)
                self.jobs = JobService(self.download_writer.run, self.download_writer.storage_path)
            except BaseException:
                if self.download_writer is not None:
                    self.download_writer.close()
                if self.learning is not None:
                    self.learning.close()
                self.images.close()
                if self.library_repository is not None:
                    self.library_repository.close()
                raise
        self.closing = False
        self.closed = False
        self._close_lock = Lock()
        self._viewer_page_lock = Lock()
        self._legacy_export_lock = Lock()
        self._legacy_export_stop = Event()
        self._lightweight_backup_lock = Lock()
        def require_no_unmigrated_root_stop(root):
            # A new native profile is not allowed to adopt old media storage
            # while ignoring a stop already persisted there by a different
            # profile or a profile-less CLI session. Migrating the existing
            # state is a separate explicit, owner-reviewed operation.
            if managed_network_stop_scope is None and shared_network_stop_scope is None:
                return
            from .fs_paths import path_entry_exists
            from .managed_network_stop_gate import ManagedNetworkGateStorageError
            if managed_network_stop_scope is not None:
                from .managed_network_stop_startup import retry_startup_lock
                from .managed_stop_migration_binding import verified_media
                if retry_startup_lock(lambda: verified_media(managed_network_stop_scope, root),
                                      deadline=startup_stop_deadline):
                    return
            for suffix in ('', '.lock', '-journal', '-wal', '-shm'):
                path = Path(root) / ('.pixivvault-network-stop.sqlite3' + suffix)
                if path_entry_exists(path):
                    raise ManagedNetworkGateStorageError(
                        'existing managed media stop requires reviewed migration')
        if pixiv_download_root is not None:
            from .managed_downloads import ManagedPixivDownloads
            from .job_service import JobService
            from .managed_download_requests import ManagedDownloadRequests
            try:
                self.managed_downloads = ManagedPixivDownloads(
                    Path(pixiv_download_root), live_client, resolve_record=self._resolve_managed_record)
                from .saved_media_guard import MediaVerificationState
                startup_verification = getattr(_startup, 'media_verification', None) if _startup is not None else None
                self.managed_downloads._media_verification = (
                    startup_verification if startup_verification is not None
                    else MediaVerificationState(initializing=True))
                self.managed_downloads._before_save_unread_baseline = self._prepare_unread_baseline
                self.managed_downloads._unreadable_observer = self._observe_managed_unreadable
                if profile_root is not None:
                    from .author_storage import AuthorStorage
                    from .native_profile import ROOT_NAMES, STORAGE_FOLDER
                    root = self.managed_downloads.root
                    if root.name == ROOT_NAMES['pixiv_download_root'] and root.parent.name == STORAGE_FOLDER:
                        storage = AuthorStorage(self, self.managed_downloads)
                        self.managed_downloads.author_storage = storage
                        self.managed_downloads._generations.author_storage = storage
                        storage.enable_post_save_zip_check()
                if self._legacy_library_snapshot is not None:
                    from .legacy_quarantine import LegacyQuarantine
                    self.legacy_quarantine = LegacyQuarantine(
                        self.library_image_root, self._legacy_library_snapshot,
                        owner=self.managed_downloads, source_guard=self._assert_legacy_library_source)
                require_no_unmigrated_root_stop(self.managed_downloads.root)
                # The writer establishes the real owned-root marker first.
                # Attach the durable GET fence to each real, already-created
                # client before any worker, scheduler or UI can issue a GET.
                # Synthetic injected readers never silently acquire network
                # authority; they remain independently scoped fixtures.
                from .pixiv_read_client import LivePixivReadClient
                if isinstance(live_client, LivePixivReadClient):
                    from .managed_network_stop_integration import ManagedNetworkStopIntegration
                    from .managed_network_stop_transport import ManagedNetworkStopTransport
                    if self.managed_network_stop is None:
                        self.managed_network_stop = ManagedNetworkStopIntegration(
                            self.managed_downloads.root)
                    candidates = (live_client, getattr(novel_fixture_source, '_reader', None),
                                  getattr(ugoira_source, 'reader', None))
                    seen = set()
                    for candidate in candidates:
                        if candidate is None or id(candidate) in seen:
                            continue
                        seen.add(id(candidate))
                        if not isinstance(candidate, LivePixivReadClient):
                            raise ValueError('managed remote media requires a fenced live reader')
                        transport = candidate._transport
                        if isinstance(transport, ManagedNetworkStopTransport):
                            if transport.gate.path != self.managed_network_stop.gate.path:
                                raise ValueError('managed remote reader uses a different durable stop')
                        elif (shared_network_stop_scope is not None and
                              managed_network_stop_scope is None and
                              isinstance(transport, _SealedOwnerTransport)):
                            pass  # already bound by the verified shared CLI owner
                        else:
                            candidate._transport = ManagedNetworkStopTransport(
                                self.managed_network_stop.gate, transport)
                if legacy_diff_image_root is not None:
                    from .legacy_author_sync import LegacyAuthorBridge
                    self.legacy_author_bridge = LegacyAuthorBridge(
                        Path(diff_db), Path(legacy_diff_image_root),
                        self.managed_downloads.root, source_signature=diff_signature)
                if legacy_zip_export_root is not None:
                    from .legacy_zip_export import LegacyZipExporter
                    self.legacy_zip_exporter = LegacyZipExporter(
                        Path(legacy_zip_export_root), self.managed_downloads,
                        notify_corrupt=lambda title, body: (self.notifications.notify(title, body)
                                                             if self.notifications is not None else None))
                self.static_jobs = JobService(
                    job_request_runner(self._run_managed_job), self.managed_downloads.storage_path,
                    dispatch_admission=(self._admit_managed_job
                                        if self.managed_network_stop is not None else None),
                    terminal_callback=self._managed_job_finished)
                self.jobs = self.static_jobs
                self._managed_requests = ManagedDownloadRequests(self.managed_downloads.root)
                for job in self.jobs.snapshot():
                    if job.kind != "pixiv-illust":
                        raise ValueError("foreign job in managed download history")
                    identifiers = self.jobs.operation_ids(job.job_id)
                    if not identifiers:
                        raise ValueError("managed job has no durable accepted request")
                    recovered = [self._managed_requests.load(key) for key in identifiers]
                    first = recovered[0]
                    if (first.work_id != job.target_id or first.title != job.title or
                            any(not self._managed_requests.equivalent(first, item) for item in recovered)):
                        raise ValueError("managed job request identity mismatch")
                    self._managed_job_records[job.job_id] = first
                self._reconcile_interrupted_author_jobs()
                if _startup is None:
                    snapshot, catalog, local = self._build_managed_library()
                    self.managed_downloads._media_verification.finish_initialization()
                    self._publish_managed_library(snapshot, catalog, local,
                        legacy_snapshot=self._legacy_library_snapshot,
                        legacy_local=self._legacy_local_bookmarks, records=self._remote_records)
            except BaseException:
                if self.managed_downloads is not None and _startup is None:
                    state = getattr(self.managed_downloads, '_media_verification', None)
                    if state is not None:
                        state.fail()
                self.close()
                raise

        elif self._native_saved_artworks is not None and _startup is None:
            try:
                snapshot, catalog, local = self._build_managed_library()
                self._publish_managed_library(snapshot, catalog, local,
                    legacy_snapshot=self._legacy_library_snapshot,
                    legacy_local=self._legacy_local_bookmarks, records=self._remote_records)
            except BaseException:
                self.close()
                raise

        if self.managed_downloads is not None or self._legacy_library_snapshot is not None:
            from .duplicate_inspection import ManagedDuplicateInspection
            if self.legacy_quarantine is None and self._legacy_library_snapshot is not None:
                from .legacy_quarantine import LegacyQuarantine
                self.legacy_quarantine = LegacyQuarantine(
                    self.library_image_root, self._legacy_library_snapshot,
                    source_guard=self._assert_legacy_library_source)
            # The explicit, standalone legacy failed-queue copy is also the
            # only safe source for original file_ledger ambiguous groups.
            # Never infer unresolved legacy works from managed receipts.
            source_db_path_sha256 = None
            if undecidable_db is not None and undecidable_db == library_readonly_db and source_db is not None:
                from .legacy_ledger_rebuild import _path_digest
                source_db_path_sha256 = _path_digest(source_db.resolve(strict=True))
            self.duplicate_inspection = ManagedDuplicateInspection(
                self.managed_downloads, undecidable_db=undecidable_db, legacy=self.legacy_quarantine,
                source_db_path_sha256=source_db_path_sha256)
            self.duplicate_inspection.on_changed = self.refresh_library_snapshot

        if self.live_client is not None and all(callable(getattr(self.live_client, name, None)) for name in ('get_ranking','search_illusts','get_work_info')):
            from .ranking_source import RankingSource
            self.ranking_source = RankingSource(self.live_client)
        if library_readonly_db is not None:
            from .similar_saved import SavedSimilaritySource
            self.similarity_source = SavedSimilaritySource(library_readonly_db)
            from .recommendation_state import FrozenRecommendationSource, RecommendationPreferences, RecommendationController
            try:
                source = FrozenRecommendationSource(library_readonly_db)
                preferences = (save_sidecars.get('recommendations') or RecommendationPreferences(recommendation_preferences_root)
                               if recommendation_preferences_root is not None else None)
                from .recommendation_acquisition import PixivRecommendationAdapter
                acquisition = PixivRecommendationAdapter(self.live_client) if self.live_client is not None else None
                self.recommendations = RecommendationController(source, preferences,
                    acquisition=acquisition, trend_provider=source.trend_rows)
            except BaseException:
                self.close()
                raise

        if novel_fixture_root is not None:
            from .job_service import JobStorageError
            from .managed_novel_jobs import ManagedNovelError, ManagedNovelJobs
            from .novel_storage import NovelStorageError, _safe as check_novel_path
            root = Path(novel_fixture_root)
            try:
                try:
                    self.novel_jobs = ManagedNovelJobs(root, novel_fixture_source,
                        author_storage=getattr(self.managed_downloads, 'author_storage', None))
                except (ManagedNovelError, NovelStorageError, JobStorageError, OSError, sqlite3.Error):
                    from .native_profile import ROOT_NAMES, STORAGE_FOLDER
                    if (self._retained_novels is None or managed_network_stop_scope is None
                            or native_save_parent is None or _startup is None
                            or root != native_save_parent / STORAGE_FOLDER / ROOT_NAMES['novel_download_root']):
                        raise
                    # Keep the independent shared/profile STOP fence intact.
                    # Only the owner that cannot prove its queue is withheld.
                    check_novel_path(root)
                    require_no_unmigrated_root_stop(root)
                    self._novel_writer_unavailable = True
            except BaseException:
                self.close()
                raise
        if self.novel_jobs is not None:
            try:
                require_no_unmigrated_root_stop(self.novel_jobs.root)
                if self.managed_network_stop is None:
                    from .pixiv_read_client import LivePixivReadClient
                    novel_reader = getattr(novel_fixture_source, '_reader', None)
                    if isinstance(novel_reader, LivePixivReadClient):
                        from .managed_network_stop_integration import ManagedNetworkStopIntegration
                        from .managed_network_stop_transport import ManagedNetworkStopTransport
                        self.managed_network_stop = ManagedNetworkStopIntegration(
                            self.novel_jobs.root, owner_type="novel")
                        transport = novel_reader._transport
                        if isinstance(transport, ManagedNetworkStopTransport):
                            if transport.gate.path != self.managed_network_stop.gate.path:
                                raise ValueError('novel reader uses a different durable stop')
                        elif (shared_network_stop_scope is not None and
                              managed_network_stop_scope is None and
                              isinstance(transport, _SealedOwnerTransport)):
                            pass
                        else:
                            novel_reader._transport = ManagedNetworkStopTransport(
                                self.managed_network_stop.gate, transport)
                if self.managed_network_stop is not None:
                    # Worker has not started: no accepted requests can cross
                    # this queue before the same image-root stop is installed.
                    self.novel_jobs.jobs._dispatch_admission = self._admit_managed_job
                self.jobs = self.novel_jobs.jobs
            except BaseException:
                self.close()
                raise
        if (_startup is not None and self._retained_novels is not None
                and (self.novel_jobs is None or previous_save_parents)):
            _startup.background_steps.append(lambda: self._retained_novels.startup_steps(self.novel_jobs))

        if ugoira_root is not None:
            from .ugoira_practical import PracticalUgoiraJobs
            try:
                self.ugoira = PracticalUgoiraJobs(ugoira_root, ugoira_source, codec_python=ugoira_codec_python,
                    author_storage=getattr(self.managed_downloads, 'author_storage', None),
                    startup_checks=_startup if _startup is not None else None)
                from .retained_save import retained_save
                self.ugoira.retained_lookup = lambda wid, aid, fmt, **kw: retained_save(
                    self, 'ugoira', wid, aid, output_format=fmt, **kw)
                require_no_unmigrated_root_stop(self.ugoira.root)
                from .pixiv_read_client import LivePixivReadClient
                ugoira_reader = getattr(ugoira_source, 'reader', None)
                if isinstance(ugoira_reader, LivePixivReadClient):
                    if self.managed_network_stop is None:
                        from .managed_network_stop_integration import ManagedNetworkStopIntegration
                        self.managed_network_stop = ManagedNetworkStopIntegration(
                            self.ugoira.root, owner_type="ugoira")
                    from .managed_network_stop_transport import ManagedNetworkStopTransport
                    transport = ugoira_reader._transport
                    if isinstance(transport, ManagedNetworkStopTransport):
                        if transport.gate.path != self.managed_network_stop.gate.path:
                            raise ValueError('ugoira reader uses a different durable stop')
                    elif (shared_network_stop_scope is not None and
                          managed_network_stop_scope is None and
                          isinstance(transport, _SealedOwnerTransport)):
                        pass
                    else:
                        ugoira_reader._transport = ManagedNetworkStopTransport(
                            self.managed_network_stop.gate, transport)
                if self.managed_network_stop is not None:
                    self.ugoira.jobs._dispatch_admission = self._admit_managed_job
                self.jobs = self.ugoira.jobs
            except BaseException:
                self.close()
                raise

        owners = tuple(owner for owner in (
            self.static_jobs, self.novel_jobs.jobs if self.novel_jobs else None,
            self.ugoira.jobs if self.ugoira else None) if owner is not None)
        if len(owners) > 1:
            from .media_jobs import MediaJobs
            self.jobs = MediaJobs(*owners)
        try:
            if following_sync_root is not None:
                from .following_sync import FollowingSyncStore
                self.following_sync = save_sidecars.get('following_sync') or FollowingSyncStore(following_sync_root)
            if preferences_root is not None:
                from .preferences import LEGACY_GENERAL_PREFERENCE_KEYS, PreferencesStore
                legacy_settings = self._legacy_preference_values(LEGACY_GENERAL_PREFERENCE_KEYS)
                self.preferences = PreferencesStore(Path(preferences_root) / 'preferences.sqlite3',
                                                    legacy_settings=legacy_settings)
                self._bind_desktop_external_viewer()
                self._apply_display_image_concurrency(self.preferences.snapshot())
                from .local_tagger import TaggerManager
                self.local_tagger = TaggerManager(self.preferences, provider=lambda: self._egara_provider)
                if self.live_client is not None:
                    from .bookmark_cache_store import BookmarkCacheStore
                    try:
                        self._bookmark_cache_store = BookmarkCacheStore(Path(preferences_root))
                    except Exception:
                        self.bookmark_cache_persist_failed = True
                if library_image_root is not None:
                    from .capacity_cache import CapacityCache
                    from .legacy_capacity import LegacyCapacityReader
                    self._owned_legacy_capacity_cache = CapacityCache.open_owned(Path(preferences_root))
                    self.configure_legacy_capacity(LegacyCapacityReader(library_image_root), self._owned_legacy_capacity_cache)
                from .notifications import NotificationDispatcher
                self.notifications = NotificationDispatcher(self.preferences,backend=notification_backend)
                from .shared_image_cache import SharedImageCache, DiskThumbnailCache
                disk = None
                if image_cache_root is not None:
                    budget = int(self.preferences.get_setting('pixiv_disk_thumbnail_cache_size_gb','12'))*1024**3
                    if _startup is None:
                        disk = DiskThumbnailCache(image_cache_root, max_bytes=budget)
                    else:
                        def open_disk_cache():
                            self.shared_image_cache.disk = DiskThumbnailCache(image_cache_root, max_bytes=budget)
                        _startup.checks.append(open_disk_cache)
                self.shared_image_cache = SharedImageCache(
                    max_bytes=int(self.preferences.get_setting('pixiv_shared_image_cache_size_mb','1024'))*1024**2,
                    disk=disk)
                self.images.bind_shared_cache(self.shared_image_cache)
            self._configure_request_preferences(previous=_previous_services,
                                                auth_retry_policy=_auth_retry_policy)
            # The legacy Cookie CLI remains GET-only. Normal native startup
            # follows pixiv_actions_enabled without replacing an existing owner
            # that may hold pending/indeterminate operations.
            self._sync_pixiv_actions()
            if discovery_root is not None:
                from .discovery_learning import DiscoveryLearningService
                self.discovery = DiscoveryLearningService(discovery_root, self.live_client,
                    following=self.discovery_following_snapshot, saved_ids=self.saved_discovery_ids,
                    seed_readonly_db=library_readonly_db, tagger=self.local_tagger, local_image=self.images.local_bytes,
                    saved_works=lambda: self.library.works, image_token=self.images.local_image_token,
                    local_saved_ids=lambda: (work.work_id for work in self.library.works),
                    yield_when=self._viewer_foreground_active)
                self.discovery._event_services = self
                self.discovery.prepare_library_history = self._project_library_history
                self.local_tag_view = self.discovery.local_tag_view
            if self.discovery is not None and recommendation_preferences_root is not None:
                from .recommendation_state import (DiscoveryRecommendationSource, CombinedRecommendationSource,
                    RecommendationPreferences, RecommendationController)
                from .recommendation_acquisition import PixivRecommendationAdapter
                source = DiscoveryRecommendationSource(self.discovery)
                if self.recommendations is not None:
                    source = CombinedRecommendationSource(self.recommendations.source, source)
                    if 'recommendations' not in self._borrowed_save_sidecars:
                        self.recommendations.close()
                self.recommendations = RecommendationController(source,
                    save_sidecars.get('recommendations') or RecommendationPreferences(recommendation_preferences_root),
                    acquisition=PixivRecommendationAdapter(self.live_client),
                    trend_provider=self.discovery.trend_rows,
                    judged_provider=lambda: self.discovery.recommendation_snapshot()['judged_ids'])
            elif self.recommendations is None and recommendation_preferences_root is not None:
                from .recommendation_state import EmptyRecommendationSource, RecommendationController, RecommendationPreferences
                self.recommendations = RecommendationController(
                    EmptyRecommendationSource(),
                    save_sidecars.get('recommendations') or RecommendationPreferences(recommendation_preferences_root))
            if external_vault_root is not None or self.discovery is not None:
                from .pixiv_read_client import PublicImageReadClient
                from .managed_network_stop_public_cdn import bind_public_cdn_shared_stop
                self._public_images = PublicImageReadClient()
                bind_public_cdn_shared_stop(self._public_images, shared_network_stop_scope,
                                            concurrency=self._display_image_concurrency)
                if self.preferences is not None:
                    self._public_images.set_request_admission(self._request_admission)
                self._public_images.set_retry_policy(self._request_retry)
            if external_vault_root is not None:
                shared_vault = save_sidecars.get('external_vault')
                if shared_vault is not None:
                    self.external_vault, self.premium_authorization = shared_vault
                else:
                    from .external_vault import ExternalVaultService
                    from .external_vault_transport import default_transport
                    from .local_constants import LocalConstants
                    from .personal_ranking import LEGACY_RANKING_KEYS, legacy_ranking_preferences
                    local_constants = LocalConstants(profile_root)
                    ranking_settings = self._legacy_preference_values(LEGACY_RANKING_KEYS)
                    self.external_vault = ExternalVaultService(external_vault_root,
                        transport=external_vault_transport if external_vault_transport is not None else default_transport(local_constants),
                        crypto=external_vault_crypto, local_constants=local_constants,
                        ranking_defaults=legacy_ranking_preferences(ranking_settings),
                        # Permission restore takes ownership only when it actually unlocks.
                        defer_owner=True)
                    bind_stop=getattr(self.external_vault.transport,'bind_shared_pixiv_stop',None)
                    if callable(bind_stop):bind_stop(shared_network_stop_scope)
                    bind_process_send=getattr(self.external_vault.transport, 'bind_process_send_admission', None)
                    if callable(bind_process_send):bind_process_send(self._request_retry.require_new_send_open)
                    bind_app_stop=getattr(self.external_vault.transport, 'bind_borrowed_app_rate_stop', None)
                    if callable(bind_app_stop):bind_app_stop(self._request_retry.observe_borrowed_app_rate_stop)
                    from .premium_gate import PremiumAuthorization
                    self.premium_authorization=PremiumAuthorization(self.external_vault, local_constants=local_constants,
                                                                    diagnostic_root=profile_root)
                    self.external_vault.premium_authorization=self.premium_authorization
                    bind_permission=getattr(self.external_vault.transport,'bind_premium_authorization',None)
                    if callable(bind_permission):bind_permission(self.premium_authorization.require_borrow_authorized)
                    self.external_vault.enable_request_budget()
                    # 設定の「借用アカウント自動更新間隔」。値は更新のたびに読むので再起動は要らない。
                    self._configure_save_vault_preferences()
                from .pixiv_read_client import VaultImageReader
                self._vault_images = VaultImageReader(self.external_vault, self._public_images)
                if self.ranking_source is not None:
                    self.ranking_source.vault = self.external_vault
                if (shared_vault is None and _save_sidecars is None
                        and self.premium_authorization.status()['enabled'] and self.external_vault.status()['open']):
                    if _startup is None:
                        self.external_vault.start_keeper()
                    else:
                        _startup.starts.append(self.external_vault.start_keeper)
            if self.managed_downloads is not None and (self.novel_jobs is not None or self.ugoira is not None):
                from .author_media import AuthorMediaService
                self.author_media = AuthorMediaService(self)
        except BaseException:
            self.close()
            raise
        if self.managed_downloads is not None and self.live_client is not None and self.following_sync is not None:
            # Start after all configured media owners and histories recover.
            try:
                self.enable_managed_scheduler()
            except BaseException:
                self.close()
                raise
        if self.managed_downloads is not None and _startup is not None:
            verification = getattr(_startup, 'media_verification', None)
            if verification is not None:
                self.managed_downloads._media_verification = verification
        if self.live_client is not None and self.managed_downloads is not None:
            from .pixiv_read_client import LivePixivReadClient
            if isinstance(self.live_client, LivePixivReadClient):
                self.live_client._on_identity_verified = self.schedule_unread_initialization
        if _startup is None:
            self.sync_saved_tag_backfill()
        else:
            _startup.starts.append(self.sync_saved_tag_backfill)

    def saved_library_media(self):
        """Kinds that may be browsed; this never enables download authority."""
        retained = getattr(self, '_native_saved_artworks', None)
        values = []
        for kind, owner, historical in (
                ('illustration', self.managed_downloads or self.library_repository, retained),
                ('novel', self.novel_jobs, getattr(self, '_retained_novels', None)),
                ('ugoira', self.ugoira, getattr(self, '_retained_ugoira', None))):
            if owner is not None or (historical is not None and retained.has_saved_media(kind)):
                values.append(kind)
        return tuple(values)

    def saved_ugoira_library(self):
        require_verified_startup(self)
        retained = getattr(self, '_retained_ugoira', None)
        return (retained.library(self.ugoira) if retained is not None
                else self.ugoira.library() if self.ugoira is not None else ())

    def play_saved_ugoira(self, entry):
        require_verified_startup(self)
        retained = getattr(self, '_retained_ugoira', None)
        if retained is not None:
            return retained.playback(self.ugoira, entry)
        if self.ugoira is None:
            raise ValueError('saved ugoira owner unavailable')
        return self.ugoira.playback(entry)

    def saved_ugoira_unavailable_count(self):
        return getattr(getattr(self, '_retained_ugoira', None), 'unavailable_count', 0)

    def novel_catalog(self,author_id=None,rest='show'):
        from .managed_novel_jobs import PinnedNovelSource

        source = self.novel_fixture_source
        exports = self.save_exports
        if (exports is None or author_id is not None or rest not in ('show', 'hide')
                or not isinstance(source, PinnedNovelSource)):
            return source.catalog(author_id, rest)
        rows, account = source.catalog(author_id, rest, include_account=True)
        if account is not None and exports.account == account and not self.closing:
            for wid, aid, _title in rows:
                exports.remember_bookmark('novel', wid, aid)
        return rows

    def novel_catalog_page(self, author_id=None, rest='show', *, offset=0):
        rows, more, account = self.novel_fixture_source.catalog_page(author_id, rest, offset=offset)
        exports = self.save_exports
        if account is not None and exports is not None and exports.account == account and not self.closing:
            for wid, aid, _title in rows:
                exports.remember_bookmark('novel', wid, aid)
        return rows, more

    def configure_similarity_index(self, root, *, model_file=None, provider='auto'):
        """Explicit managed output. No model inference or API on configuration."""
        from .media_jobs import validate_media_roots, validate_readonly_boundaries
        from .managed_similarity import ManagedSimilarityIndex, CombinedSimilaritySource
        if self.closing or self.closed or self.similarity_index is not None:
            raise ValueError('similarity storage unavailable or already configured')
        if self.managed_downloads is None and self.library_readonly_db is None:
            raise ValueError('saved originals required for similarity indexing')
        if provider not in ('auto', 'cuda', 'cpu'):
            raise ValueError('invalid similarity inference provider')
        if model_file is not None:
            from .managed_downloads import _safe_path
            from .egara_inference import EGARA_BB_SHA256
            if not Path(model_file).is_absolute():
                raise ValueError('similarity model must be an absolute file')
            _safe_path(Path(model_file), file=True)
            if not Path(model_file).is_file():
                raise ValueError('similarity model unavailable')
        readonly = (self.library_image_root, self.legacy_diff_image_root,
                    Path(self.library_readonly_db).parent if self.library_readonly_db else None,
                    Path(self.library_source_db).parent if self.library_source_db else None,
                    Path(self.failed_queue_readonly_db).parent if self.failed_queue_readonly_db else None,
                    Path(model_file).parent if model_file is not None else None)
        validate_readonly_boundaries((root,), readonly)
        validate_media_roots(root, self.managed_downloads.root if self.managed_downloads else None, self.novel_fixture_root,
            self.ugoira_root, self.preferences_root, self.discovery_root,
            self.external_vault_root, self.image_cache_root,
            self.legacy_zip_export_root, self.recommendation_preferences_root,
            self.following_sync_root, self.save_exports.root if self.save_exports else None)
        with self._close_lock:
            if self.closing or self.closed:
                raise ValueError('similarity storage unavailable')
            index = ManagedSimilarityIndex(root)
            legacy = None
            try:
                if self.library_readonly_db is not None:
                    from .legacy_similarity_inputs import LegacySimilarityInputs
                    legacy = LegacySimilarityInputs(self.library_image_root,
                        self._legacy_library_snapshot, self.similarity_source)
                combined = CombinedSimilaritySource(self.similarity_source, index,
                                                    writer=self.managed_downloads, legacy=legacy)
            except BaseException:
                if legacy is not None:
                    legacy.close()
                index.close()
                raise
            self.similarity_index = index
            self.similarity_source = combined
            self._similarity_legacy_inputs = legacy
            self._egara_model_path = Path(model_file) if model_file is not None else None
            provider_changed = self._egara_provider != provider
            self._egara_provider = provider
            if self.local_tagger is not None and provider_changed:
                self.local_tagger.invalidate()
        self.sync_visual_preference(account_only=True)

    @property
    def similarity_analysis_enabled(self):
        return (self.similarity_index is not None and self._egara_model_path is not None
                and (self.managed_downloads is not None or self._similarity_legacy_inputs is not None)
                and not self.closing and not self.closed)

    def analyze_saved_for_similarity(self, work_id, page, *, is_current=None):
        """Explicit UI action; call off the event loop. page is Flet's 1-based ID."""
        from .egara_inference import EgaraInference, EGARA_BB_SHA256
        if type(page) is not int or page < 1:
            raise ValueError('invalid similarity page')
        def current():
            return (not self._similarity_stop.is_set() and self.similarity_analysis_enabled
                    and (is_current is None or is_current() is True))
        # This lock is independent of close/configuration: closing marks stop
        # first and then joins, without blocking the worker on _close_lock.
        with self._similarity_run_lock:
            if not current():
                raise ValueError('similarity analyzer is unavailable')
            owner = self
            class LazyInference:
                model_sha256 = EGARA_BB_SHA256
                def infer(self, data):
                    if not current():
                        raise ValueError('similarity operation cancelled')
                    if owner._egara_inference is None:
                        owner._egara_inference = EgaraInference(
                            owner._egara_model_path, provider=owner._egara_provider)
                    return owner._egara_inference.infer(data)
            writer = self.managed_downloads
            if writer is not None and writer.verified_saved_receipt(str(work_id), verify_pages=False) is not None:
                return self.similarity_index.analyze_saved_page(
                    writer, LazyInference(), str(work_id), page - 1, is_current=current)
            if self._similarity_legacy_inputs is not None:
                return self._similarity_legacy_inputs.analyze(
                    self.similarity_index, LazyInference(), str(work_id), page, is_current=current)
            raise ValueError('saved image unavailable for analysis')

    @staticmethod
    def _listing_catalog_snapshot(writer):
        try:
            return writer.catalog_snapshot_tolerant(verify_pages=False, list_external=True)
        except TypeError:
            return writer.catalog_snapshot_tolerant(verify_pages=False)

    def _similarity_pages(self):
        if not self.similarity_analysis_enabled:
            return ()
        pages, managed = [], set()
        if self.managed_downloads is not None:
            current = self._listing_catalog_snapshot(self.managed_downloads)
            managed = set(current.source_pages)
            pages.extend((wid, page + 1) for wid, numbers in current.source_pages.items() for page in numbers)
        legacy = self._similarity_legacy_inputs
        if legacy is None:
            return tuple(pages)
        # A mandatory Windows deny-write read handle protects the entire
        # finite scan; one cancellable admission SHA replaces N per-page
        # hashes without allowing same-size/mtime-preserving rewrites.
        def cancelled():
            worker = self._similarity_worker
            return (self._similarity_stop.is_set() or
                    (worker is not None and worker.status()['phase'] in
                     ('paused', 'failed', 'stopped')))
        def scanned_pages():
            with legacy.verified_scan(cancelled=cancelled):
                yield from pages
                yield from ((wid,page) for wid,page in legacy.pages()
                            if wid not in managed)
        return scanned_pages()

    def start_similarity_analysis(self):
        from .similarity_worker import SimilarityWorker
        with self._close_lock:
            if not self.similarity_analysis_enabled:
                raise ValueError('similarity analyzer unavailable')
            if self._similarity_worker is None:
                self._similarity_worker = SimilarityWorker(
                    self._similarity_pages, self.analyze_saved_for_similarity,
                    idle_seconds=self._similarity_idle_seconds, auto=self.similarity_auto_enabled,
                    yield_when=self._similarity_yield_needed)
                self._similarity_worker.start()
            else:
                self._similarity_worker.wake()

    def similarity_auto_enabled(self) -> bool:
        """設定 embed_auto_on_download（既定 ON）。保存先の無い起動では起動オプションだけが効く。"""
        if self.similarity_auto_flag:
            return True
        store = self.preferences
        if store is None:
            return False
        try:
            return store.get_setting('embed_auto_on_download', '1') == '1'
        except Exception:
            return False

    def start_similarity_auto(self) -> bool:
        """起動時の自動起動。モデルが無ければ何もしない（エラーにしない）。"""
        self._similarity_auto_seen = self.similarity_auto_enabled()
        if self.closing or self.closed or not self.similarity_analysis_enabled:
            return False
        if not self._similarity_auto_seen:
            return False
        self.start_similarity_analysis()
        return True

    def _sync_similarity_auto(self):
        """設定の入切を即座に反映する（元 _on_embed_auto_toggle）。変わっていなければ何もしない。"""
        current = self.similarity_auto_enabled()
        previous = True if self._similarity_auto_seen is None else self._similarity_auto_seen
        self._similarity_auto_seen = current
        if current == previous or not self.similarity_analysis_enabled:
            return
        if current:
            if self._similarity_worker is None:
                self.start_similarity_analysis()
            else:
                self._similarity_worker.resume()
                self._similarity_worker.wake()
        elif self._similarity_worker is not None:
            self._similarity_worker.pause()

    def rescan_similarity_analysis(self):
        """「数え直す」: 保存済みページを最初から数え直して解析する。"""
        worker = self._similarity_worker
        if worker is None:
            self.start_similarity_analysis()
        elif worker.status()['phase'] in ('paused', 'failed'):
            worker.resume()
        else:
            worker.wake()

    def reset_similarity_analysis(self) -> bool:
        """「諦めたぶんを対象へ戻す」: 止まっていたワーカーの失敗を忘れて続きから再開する。"""
        worker = self._similarity_worker
        if worker is None:
            self.start_similarity_analysis()
            return True
        if worker.status()['phase'] in ('paused', 'failed'):
            worker.resume()
            return True
        worker.wake()
        return False

    def pause_similarity_analysis(self):
        if self._similarity_worker is not None:
            self._similarity_worker.pause()

    def resume_similarity_analysis(self):
        if self._similarity_worker is None:
            self.start_similarity_analysis()
        elif not self.closing and not self.closed:
            self._similarity_worker.resume()

    def similarity_analysis_status(self):
        status = (self._similarity_worker.status() if self._similarity_worker is not None else
                  dict(phase='idle', indexed=0, resumed=0, errors=0, examined=0))
        engine = self._egara_inference
        return dict(status, auto=self.similarity_auto_enabled(),
                    provider=engine.provider_active if engine is not None else None,
                    started=self._similarity_worker is not None,
                    requested=self._egara_provider,
                    fallback_reason=engine.fallback_reason if engine is not None else None)

    def configure_save_exports(self,root,account_id=None):
        from .media_jobs import validate_media_roots, validate_readonly_boundaries, MediaJobs
        from .save_exports import SaveExports
        from .author_media import AuthorMediaService
        if self.closing or self.managed_downloads is None or self.preferences is None:
            raise ValueError('managed storage and preferences required for save exports')
        validate_readonly_boundaries((root,),
            (self.library_image_root, self.legacy_diff_image_root,
             Path(self.library_readonly_db).parent if self.library_readonly_db else None,
             Path(self.library_source_db).parent if self.library_source_db else None,
             Path(self.failed_queue_readonly_db).parent if self.failed_queue_readonly_db else None))
        validate_media_roots(root,self.managed_downloads.root,self.novel_fixture_root,self.ugoira_root,
            self.preferences_root,self.discovery_root,self.external_vault_root,self.image_cache_root,
            self.legacy_zip_export_root,self.recommendation_preferences_root,self.following_sync_root)
        if self.save_exports is not None:raise ValueError('save exports already configured')
        if self.author_media is None:self.author_media=AuthorMediaService(self)
        self.author_media.enable_zip_settings()
        self.save_exports=SaveExports(self,root,account_id)
        storage = self.managed_downloads.author_storage
        if storage is not None:
            for owner in (self.novel_jobs, self.ugoira, self.desktop):
                if owner is not None:
                    owner.author_storage = storage
        owners=self.jobs.owners if isinstance(self.jobs,MediaJobs) else (self.jobs,)
        self.jobs=MediaJobs(*owners,self.save_exports.jobs)

    def enable_extension_commands(self):
        """Provision only the managed command ledger; binding is separate opt-in."""
        from .extension_application import ExtensionApplication
        from .media_jobs import MediaJobs
        with self._close_lock:
            if self.closing or self.managed_downloads is None:
                raise RuntimeError('extension requires managed storage')
            if self.extension_commands is None:
                self.extension_commands = ExtensionApplication(self, self.managed_downloads.root / 'extension-commands')
                owners = self.jobs.owners if isinstance(self.jobs, MediaJobs) else (self.jobs,)
                self.jobs = MediaJobs(*owners, self.extension_commands)
            return self.extension_commands

    def _extension_cookie_received(self, receipt=None):
        # The bridge has already confirmed its offline write to the extension.
        profile = getattr(self, 'native_profile', None)
        if profile is None or self.closing:
            return
        if receipt is None or profile.launch_snapshot.cookie_file is None:
            profile.request_cookie_check(imported=True)
        elif self._extension_cookie_adoption is not None:
            self._extension_cookie_adoption.submit(getattr(receipt, 'commit', None))

    def _extension_cookie_sync(self, rows):
        """POST /api/cookie/sync（元 server.py:631-660）。Bridge thread で呼ばれる。

        受け取った Cookie を、プロファイルの資格情報保存先（ExtensionCookieStore）へ保存するだけ。
        通信はしない。保存後の認証チェックは on_cookie_received が、認証確認と同じ停止ゲート経由で行う。
        Cookie の値はログ・例外に出さない。
        """
        from types import SimpleNamespace
        profile = getattr(self, 'native_profile', None)
        if profile is None or self.closing:
            raise RuntimeError('cookie store unavailable')
        store = profile._open_cookie_store()
        candidate = store.prepare(rows, expected_revision=profile.store.snapshot().revision)
        if not candidate.changed:
            store.discard(candidate)
            return SimpleNamespace(state='unchanged', saved=True)
        committed = store.commit(candidate)
        log = getattr(self, 'queue_log', None)
        if log is not None:
            log.cookie_sync_notice(rows)
        # 保存と利用開始は別。受信通知で初回の接続または認証状態の確認を予約する。
        return SimpleNamespace(state='pending', saved=True, commit=committed)

    def start_extension_bridge(self):
        from .extension_bridge import ExtensionBridge
        cookie_capable = getattr(getattr(self, 'native_profile', None), 'cookie_store_factory', None) is not None
        commands = self.extension_commands
        if self.closing or (commands is None and not cookie_capable):return
        if commands is None:
            # 保存先がまだ無い profile 起動: Cookie だけ受ける。保存指示と保存済み状態は 503 で断る。
            def refuse(*args):
                raise RuntimeError('managed queue unavailable')
            enqueue = work_status = author_status = refuse
        else:
            enqueue, work_status, author_status = commands.enqueue, commands.work_status, commands.author_status
        if self.extension_bridge is None:
            if cookie_capable:
                from .extension_cookie_adoption import ExtensionCookieAdoption
                self._extension_cookie_adoption = ExtensionCookieAdoption(self, self.native_profile)
            self.extension_bridge = ExtensionBridge(enqueue=enqueue,
                work_status=work_status,author_status=author_status,
                cookie_sync=(self._extension_cookie_sync
                             if getattr(getattr(self, 'native_profile', None), 'cookie_store_factory', None) is not None
                             else None),
                on_cookie_receipt=self._extension_cookie_received)
        try:
            self.extension_bridge.start()
            self.extension_bridge_status = 'running'
        except Exception as error:
            from .extension_bridge import PortInUse
            self.extension_bridge_status = 'in_use' if isinstance(error, PortInUse) else 'unavailable'

    def _configure_save_vault_preferences(self):
        self.external_vault.set_refresh_interval_provider(
            lambda: self.preferences.get_setting('nana7mi_shaft_refresh_interval_hours', '24')
            if self.preferences is not None and not self.closing else None)

    def _start_save_generation_vault(self):
        if (self.external_vault is not None and self.premium_authorization is not None
                and self.premium_authorization.status()['enabled'] and self.external_vault.status()['open']):
            self.external_vault.start_keeper()

    def _configure_request_preferences(self, *, previous=None, auth_retry_policy=None):
        from .request_policy import RequestAdmission, RequestRetryPolicy, check_request_notice_gates
        from .preferences import RequestPreferences

        scope = self.managed_network_stop

        def interval():
            prefs = self.preferences
            return float(prefs.get_setting('download_interval', '0.6')) if prefs is not None else 0.6

        def settings():
            return (RequestPreferences.from_store(self.preferences) if self.preferences is not None
                    else RequestPreferences(0.6, 3, 5.0))

        check_gate = (lambda: check_request_notice_gates(scope)) if scope is not None else None
        if previous is None:
            admission = RequestAdmission(interval)
            self._request_retry = RequestRetryPolicy(
                settings, check_gate=check_gate, share_rate_stop_with=auth_retry_policy)
        else:
            # Profile activation has drained and closed the previous services.
            # Keep retry history, STOP and request spacing under their existing locks.
            admission = previous._request_admission
            admission.interval = interval
            self._request_retry = previous._request_retry
            self._request_retry.rebind(settings, check_gate=check_gate)
        self._request_admission = admission
        try:
            self._estimate_minimum_gap = admission.minimum_spacing(admission._interval_seconds())
        except (OSError, ValueError, RuntimeError):
            self._estimate_minimum_gap = None
        readers = (self.live_client, getattr(self.novel_fixture_source, '_reader', None),
                   getattr(self.ugoira_source, 'reader', None))
        for reader in readers:
            configure = getattr(reader, 'set_request_admission', None)
            if callable(configure) and self.preferences is not None:
                configure(admission)
            retry = getattr(reader, "set_retry_policy", None)
            if callable(retry):
                retry(self._request_retry)

    def extension_setting_available(self):
        # Started at launch from the managed download root, or (Cookie sync only) from a profile.
        return (getattr(self, 'managed_downloads', None) is not None
                or getattr(getattr(self, 'native_profile', None), 'cookie_store_factory', None) is not None)

    def preference_consumers(self):
        enabled = set()
        if self.preferences is not None:
            enabled.add('bookmark_auto_refresh')
            if getattr(self, 'native_profile', None) is not None:
                enabled.update(('auto_following_sync', 'meta_backfill_enabled'))
            if self.live_client is not None or self._public_images is not None:
                enabled.add('display_image_concurrency')
            if self.library_repository is not None and self.live_client is not None:
                enabled.add('legacy_novel_thumbnail_auto')
        if self.pixiv_actions_mode == 'preferences' and self.preferences is not None:
            enabled.add('pixiv_actions_enabled')
        if self.extension_setting_available():
            enabled.add('extension_bridge_enabled')
        if self.save_exports is not None:
            enabled.add("zip_all_after_download")
            # These are local choices. An unbound normal profile can save
            # them offline; bookmark projection waits for explicit verified
            # account binding after a complete bookmark refresh.
            enabled.update(('bookmark_download_mode','use_work_folder'))
        if self.novel_jobs is not None:enabled.add('novel_save_format')
        if self.ugoira is not None:enabled.add('ugoira_save_format')
        if any(callable(getattr(r,'set_request_admission',None)) for r in (
            self.live_client,getattr(self.novel_fixture_source,'_reader',None),
            getattr(self.ugoira_source,'reader',None),self._public_images)):
            enabled.add('download_interval')
        if any(callable(getattr(r, 'set_retry_policy', None)) for r in (
                self.live_client, getattr(self.novel_fixture_source, '_reader', None),
                getattr(self.ugoira_source, 'reader', None), self._public_images)):
            enabled.update(('api_retry_count', 'api_retry_wait'))
        if self.shared_image_cache is not None:
            enabled.add('pixiv_shared_image_cache_size_mb')
            if self.discovery is not None:
                enabled.update(('discovery_cache_limit_mode','discovery_cache_size_mb','discovery_cache_size_count'))
            if self.shared_image_cache.disk is not None:enabled.add('pixiv_disk_thumbnail_cache_size_gb')
        if (getattr(self,'external_vault',None) is not None
                and callable(getattr(self.external_vault,'set_refresh_interval_provider',None))):
            enabled.add('nana7mi_shaft_refresh_interval_hours')
        if (self.preferences is not None and self.managed_downloads is not None
                and self.live_client is not None):
            enabled.add('meta_backfill_enabled')
        if self.preferences is not None and (self.similarity_analysis_enabled
                or getattr(self, 'native_profile', None) is not None):
            enabled.add('embed_auto_on_download')
        if self.visual_preference_available:
            enabled.update(('visual_preference_enabled', 'visual_preference_mode',
                            'visual_preference_thumb_prefetch'))
        if self.notifications is not None and self.notifications.available:enabled.add('enable_notifications')
        if self.tray is not None and self.tray.available:enabled.add('minimize_to_tray')
        if (self.preferences is not None and self.desktop is not None
                and getattr(self.desktop, 'launcher', None) is not None):
            enabled.add('external_viewer_path')
        return enabled

    def _bind_desktop_external_viewer(self):
        desktop = getattr(self, 'desktop', None)
        if (desktop is not None and self.preferences is not None
                and callable(getattr(desktop, 'set_external_viewer', None))
                and getattr(desktop, 'external_viewer', None) is None):
            desktop.set_external_viewer(self._configured_external_viewer)

    def _configured_external_viewer(self):
        if self.closing or self.preferences is None:
            return ''
        return self.preferences.get_setting('external_viewer_path', '')

    def _ensure_pixiv_actions_owner(self):
        with self._pixiv_actions_lock:
            if self.closing or self.closed:
                return None
            if self._pixiv_actions_owner is not None:
                return self._pixiv_actions_owner
            from .pixiv_read_client import LivePixivReadClient
            if not isinstance(self.live_client, LivePixivReadClient):
                return None
            from .pixiv_actions import PixivActions
            from .managed_network_stop_write import write_admission
            from .comm_diagnostics import diagnostic_root
            log_root = diagnostic_root(self)
            managed_scope, shared_scope = self._pixiv_actions_stop_scopes
            owner = PixivActions(self.live_client, following_store=self.following_sync,
                                 response_log_root=log_root)
            owner._writer._post_admission = lambda: write_admission(
                self.live_client, managed_scope, shared_scope)
            self._pixiv_actions_owner = owner
            return owner

    def _sync_pixiv_actions(self, snapshot=None):
        with self._pixiv_actions_lock:
            if self.closing or self.closed:
                return
            mode = self.pixiv_actions_mode
            if mode == 'readonly':
                actions = None
            elif mode == 'enabled':
                actions = self._ensure_pixiv_actions_owner()
            elif mode == 'preferences' and self.preferences is not None:
                try:
                    prefs = snapshot if snapshot is not None else self.preferences
                    enabled = prefs.get_setting('pixiv_actions_enabled', '1') == '1'
                except Exception:
                    return
                actions = self._ensure_pixiv_actions_owner() if enabled else None
            else:
                return
            if self.pixiv_actions is not actions:
                # Re-enabling the same owner must not revive an older request.
                self.pixiv_actions_revision += 1
                self.pixiv_actions = actions

    def _apply_display_image_concurrency(self, snapshot):
        concurrency = self._display_image_concurrency
        limit = int(snapshot.get_setting('display_image_concurrency'))
        # Update both wire paths before waking the thumbnail producers.
        if limit != concurrency.limit:
            concurrency.resize(limit)
            self.images.refresh_thumbnail_prefetch_limit()

    def apply_preferences(self, snapshot=None):
        if self.closing or self.preferences is None:
            return
        snapshot = self.preferences.snapshot() if snapshot is None else snapshot
        from .request_policy import RequestAdmission
        interval = snapshot.values.get('download_interval')
        self._estimate_minimum_gap = RequestAdmission.minimum_spacing(float(interval)) if interval is not None else None
        self._apply_display_image_concurrency(snapshot)
        self._sync_pixiv_actions(snapshot)
        self._sync_metadata_auto()
        self._sync_similarity_auto()
        self.sync_saved_tag_backfill()
        self.sync_visual_preference(snapshot)
        if self.discovery is not None and self.local_tag_view is not None:
            self.discovery.refresh_saved_seeds()
        if self.shared_image_cache is not None:
            self.shared_image_cache.configure(int(self.preferences.get_setting('pixiv_shared_image_cache_size_mb','1024'))*1024**2)
            if self.shared_image_cache.disk is not None:
                self.shared_image_cache.disk.configure(int(self.preferences.get_setting('pixiv_disk_thumbnail_cache_size_gb','12'))*1024**3)

    def sync_saved_tag_backfill(self):
        """Start only the explicitly enabled, local saved-work tag worker."""
        if self.closing or self.preferences is None:
            return
        enabled = self.preferences.get_setting('local_saved_tag_backfill_enabled', '0') == '1'
        with self._saved_tag_lock:
            if self.closing:
                return
            if enabled != getattr(self, '_saved_tag_enabled_state', False):
                self._saved_tag_enabled_state = enabled
                self._saved_tag_revision = getattr(self, '_saved_tag_revision', 0) + 1
            if self.discovery_root is None or self.managed_downloads is None or self.local_tagger is None:
                return
            root = Path(self.discovery_root) / DERIVED_TAGS.directory
            if not enabled and self._saved_tag_backfill is None and not (root / DERIVED_TAGS.database).exists():
                return
            if self._saved_tag_backfill is None:
                from .derived_tags import DerivedTagStore, SavedTagBackfill
                store = None
                try:
                    store = DerivedTagStore(root)
                    backfill = SavedTagBackfill(store, self.managed_downloads, self.local_tagger,
                        self.library_snapshot,
                        lambda: (not self.closing and self.preferences is not None and
                                 self.preferences.get_setting('local_saved_tag_backfill_enabled', '0') == '1'),
                        idle=self._saved_tag_idle)
                except Exception:
                    if store is not None:
                        store.close()
                    self._saved_tag_error = True
                    return
                self._saved_tag_store, self._saved_tag_backfill = store, backfill
                self._saved_tag_error = False
            if not enabled:
                self._saved_tag_backfill.pause()
                return
            if getattr(self, '_saved_tag_manual_paused', False):
                return
            self._saved_tag_backfill.resume()
            future = self._saved_tag_backfill.start()
            if future is not None:
                future.add_done_callback(self._saved_tag_finished)

    def _saved_tag_finished(self, _future):
        with self._saved_tag_lock:
            if not self.closing:
                self._saved_tag_revision += 1

    def register_foreground_view(self, owner):
        with self._foreground_lock:
            self._foreground_viewers.add(owner)

    def unregister_foreground_view(self, owner):
        worker = None
        tag_view = None
        with self._foreground_lock:
            self._foreground_viewers.discard(owner)
            if not self._foreground_viewers:
                worker = self._similarity_worker
                tag_view = self.local_tag_view
        for target in (worker, tag_view):
            notify = getattr(target, 'notify_yield_changed', None)
            if notify is not None:
                notify()

    def note_foreground_ui_activity(self, duration: float = 1.0) -> None:
        if duration <= 0 or self.closing:
            return
        deadline = monotonic() + float(duration)
        with self._foreground_lock:
            if deadline > self._foreground_ui_yield_until:
                self._foreground_ui_yield_until = deadline

    def _viewer_foreground_active(self) -> bool:
        with self._foreground_lock:
            return bool(self._foreground_viewers)

    def _similarity_yield_needed(self) -> bool:
        with self._foreground_lock:
            return bool(self._foreground_viewers) or monotonic() < self._foreground_ui_yield_until

    def _saved_tag_idle(self):
        if self.closing or self.settled_managed_save_revision() is None:
            return False
        with self._foreground_lock:
            if self._foreground_viewers:
                return False
        worker = self._similarity_worker
        if worker is not None and worker.status().get('phase') in ('running', 'stopping'):
            return False
        if self.local_tag_view is not None and getattr(self.local_tag_view, '_running', False):
            return False
        return not getattr(self._display_image_concurrency, 'sending', 0)

    def pause_saved_tag_backfill(self):
        with self._saved_tag_lock:
            if self._saved_tag_backfill is not None:
                self._saved_tag_manual_paused = True
                self._saved_tag_backfill.pause()
                self._saved_tag_revision = getattr(self, '_saved_tag_revision', 0) + 1

    def resume_saved_tag_backfill(self):
        with self._saved_tag_lock:
            self._saved_tag_manual_paused = False
            self._saved_tag_revision = getattr(self, '_saved_tag_revision', 0) + 1
        self.sync_saved_tag_backfill()

    def saved_tag_snapshot(self):
        """Return only current verified derived tags; failure preserves base tags."""
        if self.closing:
            return {}
        with self._saved_tag_lock:
            if self._saved_tag_backfill is None:
                return {}
            try:
                return self._saved_tag_backfill.snapshot()
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                self._saved_tag_error = True
                return {}

    def saved_tag_epoch(self):
        from .saved_media_guard import verification_state
        state = verification_state(self.managed_downloads) if self.managed_downloads is not None else None
        try:
            media_revision = state.coverage('image')[0] if state is not None else None
            model_revision = ((self.local_tagger.published_epoch(), self.local_tagger.try_current_fingerprint())
                              if self.local_tagger is not None else None)
            return self._saved_tag_revision, media_revision, model_revision
        except RuntimeError:
            return None

    def saved_tag_snapshot_with_epoch(self):
        before = self.saved_tag_epoch()
        if before is None:
            return None, None
        values = self.saved_tag_snapshot()
        after = self.saved_tag_epoch()
        return (values, after) if before == after else (None, None)

    def saved_tag_status(self):
        if self.preferences is None or self.preferences.get_setting('local_saved_tag_backfill_enabled', '0') != '1':
            return ''
        if self._saved_tag_error:
            return '再確認が必要'
        if self.local_tagger is None or getattr(self.local_tagger, 'status', None) != '利用可能':
            return 'ローカルモデル未設定'
        with self._saved_tag_lock:
            if self._saved_tag_backfill is None:
                return '再確認が必要'
            completed, total, paused = self._saved_tag_backfill.progress()
            return 'AIタグ補完：一時停止中' if paused else f'AIタグ補完：{completed}／{total}件'

    def _unread_account(self):
        binding = self._verified_visual_account()
        return binding[1] if binding is not None else None

    def _schedule_unread_future(self, action, work_id=None, identity=None, *, force=False):
        if self.closing or self.discovery_root is None or self.managed_downloads is None:
            return None
        binding = self._verified_visual_account()
        if binding is None:
            return None
        from datetime import datetime, timezone
        stamp = datetime.now(timezone.utc).isoformat()
        from concurrent.futures import ThreadPoolExecutor
        with self._unread_lock:
            if self.closing:
                return None
            if self._unread_executor is None:
                self._unread_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='pv-d2-unread')
            pending = getattr(self, '_unread_init_future', None)
            if not force and action == 'initialize' and pending is not None and not pending.done():
                if not pending.running() or not (self._unread_pending or getattr(self, '_unread_baseline_due', False)):
                    return None
            future = self._unread_executor.submit(self._run_unread_action, binding, action, work_id, stamp, identity)
            if action == 'initialize':
                self._unread_init_future = future
        return future

    def _schedule_unread(self, action, work_id=None, identity=None):
        return self._schedule_unread_future(action, work_id, identity) is not None

    def _prepare_unread_baseline(self, work_id, job_id, attempt, fresh):
        """Bind one ordinary publication attempt and try to commit its pre-save baseline."""
        try:
            future = self._schedule_unread_future('before_save', work_id, (job_id, attempt, fresh), force=True)
            if future is not None:
                future.result()
        except Exception:
            logging.getLogger(__name__).warning('New unread baseline could not be confirmed before save')

    def _run_unread_action(self, binding, action, work_id, stamp, identity):
        from .unread_ledger import UnreadCoordinator, UnreadLedger, UnreadPending

        def current():
            return not self.closing and self._verified_visual_account() == binding

        if not current():
            return
        pending = self._unread_pending
        writer = self.managed_downloads
        ticket = getattr(self, '_unread_attempt', None)
        if ticket is not None and (ticket[0] != binding or ticket[1] is not writer):
            self._unread_attempt = ticket = None
        if action == 'before_save':
            job_id, attempt, fresh = identity
            # Only this exact attempt may claim its absent target. A full-catalog
            # checkpoint would accidentally grant later, unrelated completions.
            self._unread_attempt = None
            if fresh is True:
                try:
                    if writer._generations.current(work_id, recover=False) is None:
                        self._unread_attempt = binding, writer, (job_id, attempt), work_id
                except (sqlite3.Error, OSError, RuntimeError, ValueError):
                    pass
        elif action == 'terminal':
            token, proof = identity
            eligible = ticket is not None and ticket[2:] == (token, work_id)
            if eligible:
                self._unread_attempt = None
            if proof is not None:
                action = 'completion'
                identity = (*proof[:2], eligible and proof[2] is True)
        if action in ('completion', 'display'):
            key = work_id, action, identity
            queued = pending.get(key)
            if queued is None or queued[0] != binding:
                pending[key] = binding, stamp
        try:
            if self._unread_coordinator is None:
                ledger = UnreadLedger(Path(self.discovery_root) / UNREAD.directory)
                self._unread_ledger = ledger
                self._unread_coordinator = UnreadCoordinator(ledger, self.managed_downloads, self._unread_account)
            coordinator = self._unread_coordinator
            initialized = False
            if not self._unread_ledger.initialized(binding[1]):
                self._unread_baseline_due = True
                for (wid, event, proof), (bind, when) in tuple(pending.items()):
                    if bind == binding and event == 'completion' and current():
                        generation = proof[:2] if proof[2] is True and proof[1] is not None else None
                        if self._unread_ledger.remember_before_baseline(binding[1], wid, generation, when):
                            # No repeated O(n) journal writes/replay after the atomic baseline.
                            pending.pop((wid, event, proof))
                # If the target already landed but its terminal callback has not
                # arrived, the full scan must not swallow it into ordinary seen.
                # The before-save call itself is synchronous, prior to any write.
                if getattr(self, '_unread_attempt', None) is None or action == 'before_save':
                    initialized = coordinator.initialize()
            if not current() or not self._unread_ledger.initialized(binding[1]):
                return
            self._unread_baseline_due = False
            changed = False
            waiting = set()
            for key, (owner, observed_at) in tuple(pending.items()):
                if not current():
                    break
                if owner != binding:
                    pending.pop(key)
                    continue
                work, event, proof = key
                if work in waiting:
                    continue
                try:
                    observed = (coordinator.saved_completion(work, observed_at, proof=proof, current=current)
                                if event == 'completion' else
                                coordinator.displayed(work, observed_at, identity=proof, current=current))
                except (UnreadPending, sqlite3.OperationalError):
                    waiting.add(work)
                else:
                    pending.pop(key)
                    changed |= observed
            if changed or initialized:
                with self._unread_lock:
                    self._unread_revision += 1
        except Exception:
            logging.getLogger(__name__).warning('New unread state could not be confirmed')

    def schedule_unread_initialization(self):
        return self._schedule_unread('initialize')

    def record_saved_display(self, identity):
        from .managed_downloads import ManagedPageIdentity
        if not isinstance(identity, ManagedPageIdentity):
            return False
        return self._schedule_unread('display', identity.work_id, identity)

    def new_unread_snapshot(self):
        if self.closing:
            return None
        with self._unread_lock:
            coordinator, ledger = self._unread_coordinator, self._unread_ledger
            account = self._unread_account()
            if coordinator is None or ledger is None or account is None:
                return None
            try:
                if not ledger.initialized(account):
                    return None
                return coordinator.unread()
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                return None

    def verified_saved_first_page(self, work_id):
        """Return a currently verified, visible saved page, or None."""
        from .saved_media_guard import verification_state
        writer = self.managed_downloads
        state = verification_state(writer) if writer is not None else None
        if state is None or self.closing:
            return None
        try:
            catalog = writer.catalog_snapshot_tolerant(verify_pages=False, verified_only=True)
            for relative, receipt, digest in catalog.receipts:
                if receipt['work_id'] != str(work_id):
                    continue
                pages = catalog.source_pages.get(str(work_id), ())
                if pages and state.is_verified_generation('image', str(work_id), (relative, digest)):
                    writer.assert_page_visible(str(work_id), pages[0])
                    if state.is_verified_generation('image', str(work_id), (relative, digest)):
                        return 0  # The viewer uses visible-page indices.
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            return None
        return None

    @property
    def visual_preference_available(self):
        return self.preferences is not None and self.discovery is not None

    def _verified_visual_account(self):
        reader = self.live_client
        account = getattr(reader, '_verified_identity', None)
        if type(account) is str and re.fullmatch(r'[1-9][0-9]{0,19}', account):
            return reader, account
        return None

    def _visual_identity_is_current(self, identity):
        reader, account = identity
        return self.live_client is reader and getattr(reader, '_verified_identity', None) == account

    def _visual_store_scope(self, account):
        from hashlib import sha256

        profile = str(Path(self.preferences_root).resolve()).casefold()
        discovery = str(self.discovery.sandbox_root.resolve()).casefold()
        scope = sha256(f'{profile}\0{discovery}\0{account}'.encode('utf-8')).hexdigest()
        root = Path(self.preferences_root) / f'visual-preference-{scope}'
        protected = (
            self.preferences.path, self.discovery.sandbox_root, self.learning_sandbox,
            self.library_readonly_db, self.library_source_db, self.library_image_root,
            self.legacy_diff_image_root, self.failed_queue_readonly_db,
            self.novel_fixture_root, self.ugoira_root, self.legacy_zip_export_root,
            self.image_cache_root, self.external_vault_root, self.following_sync_root,
            self.recommendation_preferences_root, getattr(self.similarity_index, 'root', None),
            getattr(self.managed_downloads, 'root', None), getattr(self.save_exports, 'root', None),
        )
        return root, dict(profile=f'{profile}\0{discovery}', account=account,
                          protected_paths=tuple(path for path in protected if path is not None))

    def _open_visual_worker(self, reader, account):
        from .visual_preference_store import VisualPreferenceStore
        from .visual_preference_worker import VisualPreferenceWorker

        root, scope = self._visual_store_scope(account)
        model_path, requested = self._egara_model_path, self._egara_provider
        provider = 'cpu' if requested == 'cpu' else 'cuda'
        worker = VisualPreferenceWorker(
            VisualPreferenceStore(root, **scope), model_path,
            provider=provider,
            scope_current=lambda: self._visual_identity_is_current((reader, account)),
            saved_ids=self._visual_saved_library_ids,
        )
        if not worker.scope_is_current():
            return None
        self._visual_model = (model_path, requested)
        self._visual_worker_account = account
        self.visual_preference_worker = self.discovery.shadow_observer = worker
        return worker

    def _detach_visual_worker(self):
        worker = self.visual_preference_worker
        if worker is not None:
            self._visual_retiring = worker
            self.visual_preference_worker = None
            self._visual_settings = None
            worker.retire()
            self._visual_model = None
            self._visual_worker_account = None
            if self.discovery is not None and self.discovery.shadow_observer is worker:
                self.discovery.shadow_observer = None

    def _retire_visual_worker(self, *, require_complete=True, reason='off'):
        self._detach_visual_worker()
        worker = self._visual_retiring
        if worker is None:
            return
        errors = []
        try:
            worker.stop(pause=True, invalidate_reason=reason)
        except Exception as error:
            errors.append(error)
        try:
            worker.flush_events(require_complete=require_complete)
        except Exception as error:
            errors.append(error)
        if not any(isinstance(error, TimeoutError) for error in errors):
            self._visual_retiring = None
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise ExceptionGroup('visual preference shutdown unverified', errors)

    def sync_visual_preference(self, snapshot=None, *, account_only=False):
        """Bind the passive observer to a verified local account and apply the execution mode."""
        if self.closing or not self.visual_preference_available:
            return
        with self._visual_lock:
            if self.closing:
                return
            identity = self._verified_visual_account()
            worker = self.visual_preference_worker
            try:
                if self._visual_retiring is not None:
                    self._retire_visual_worker(require_complete=False)
                if worker is not None and not worker.scope_is_current():
                    self._retire_visual_worker(require_complete=False, reason='account_change')
                    worker = None
                if identity is None:
                    self._visual_error = None
                    return
                reader, account = identity
                if self._visual_user_paused_account != account:
                    self._visual_user_paused_account = None
                user_paused = self._visual_user_paused_account is not None
                if worker is not None and self._visual_model != (self._egara_model_path, self._egara_provider):
                    self._retire_visual_worker(require_complete=False, reason='model_change')
                    worker = None
                if (worker is not None and account_only and self._visual_settings is not None
                        and self._visual_error is None):
                    return
                snapshot = snapshot if snapshot is not None else self.preferences.snapshot()
                selected = (snapshot.values['visual_preference_enabled'], snapshot.values['visual_preference_mode'])
                previous = self._visual_settings
                if worker is None:
                    worker = self._open_visual_worker(reader, account)
                    if worker is None:
                        return
                if previous is None and selected[0] == '0':
                    worker.store.invalidate('off')
                if previous is None and user_paused:
                    worker.request_pause()
                elif previous is not None and previous[0] == '1' and selected[0] == '0':
                    worker.close_exposures()
                    try:
                        worker.stop(pause=True, pause_reason='disabled')
                    finally:
                        worker.flush_events(require_complete=False)
                    worker.open_exposures()
                elif previous is not None and previous[1] == 'idle' and selected[1] == 'manual':
                    worker.request_pause(reason='manual')
                elif (not user_paused and selected[1] == 'idle' and previous != selected
                      and self._egara_model_path is not None):
                    worker.start(idle_seconds=5)
                self._visual_settings = selected
                self._visual_error = None
            except Exception as error:
                if self._visual_error is None:
                    _LOG.warning('visual preference configuration failed (%s)', type(error).__name__)
                self._visual_error = 'scope_failure'

    def visual_preference_enabled(self):
        """Gate correction before the caller computes or applies a score."""
        worker = self.visual_preference_worker
        if (self.closing or self._visual_error or worker is None or not worker.scope_is_current()
                or self._visual_model != (self._egara_model_path, self._egara_provider)):
            return False
        state = worker.status()
        if state['phase'] in ('paused', 'pausing', 'stopping', 'stopped', 'failed') or state['waiting_for_lease']:
            return False
        try:
            return (self.preferences.get_setting('visual_preference_enabled') == '1'
                    and worker.scope_is_current() and not self.closing)
        except Exception:
            return False

    def visual_preference_status(self):
        worker = self.visual_preference_worker
        state = dict(phase='disabled', error=self._visual_error, indexed=0, pending=0, generation=0,
                     worker_available=False, can_clear=False, clear_target=None, waiting_for_lease=False,
                     provider='cpu' if self._egara_provider == 'cpu' else 'cuda')
        if self.closing:
            return state
        if worker is not None and worker.scope_is_current():
            status = worker.status()
            try:
                indexed, generation = worker.store.progress()
            except Exception:
                indexed, generation = 0, 0
                status['error'] = 'scope_failure'
            if self.visual_preference_worker is worker and worker.scope_is_current():
                status['error'] = status['error'] or self._visual_error
                state.update(status, indexed=indexed, generation=generation,
                             worker_available=self._egara_model_path is not None,
                             can_clear=True, clear_target=worker, provider=worker.provider)
        elif self._visual_error and self._visual_retiring is None:
            from .visual_preference_store import OWNER_MARKER

            identity = self._verified_visual_account()
            if identity is not None:
                root, _scope = self._visual_store_scope(identity[1])
                if (root / OWNER_MARKER).is_file() and self._visual_identity_is_current(identity):
                    state.update(can_clear=True, clear_target=identity)
        return state

    def _active_visual_worker(self):
        worker = self.visual_preference_worker
        if self.closing or worker is None or not worker.scope_is_current():
            raise RuntimeError('visual preference scope unavailable')
        return worker

    def start_visual_preference(self):
        self.sync_visual_preference()
        with self._visual_lock:
            self._active_visual_worker().start()
            self._visual_user_paused_account = None

    def pause_visual_preference(self):
        with self._visual_lock:
            worker = self._active_visual_worker()
            self._visual_user_paused_account = self._visual_worker_account
            worker.request_pause()

    def clear_visual_preference(self, expected):
        from .fs_paths import logical_path
        from .visual_preference_store import VisualPreferenceStore, VisualPreferenceStoreError

        with self._visual_lock:
            identity = self._verified_visual_account()
            if self.closing or identity is None or self._visual_retiring is not None:
                raise RuntimeError('visual preference scope changed')
            reader, account = identity
            worker = self.visual_preference_worker
            root, scope = self._visual_store_scope(account)
            if worker is not None:
                if (worker is not expected or not worker.scope_is_current()
                        or logical_path(worker.store.root) != root.absolute()):
                    raise RuntimeError('visual preference scope changed')
            elif (not self._visual_error or type(expected) is not tuple or len(expected) != 2
                  or not self._visual_identity_is_current(expected)):
                raise RuntimeError('visual preference scope changed')
            snapshot = self.preferences.snapshot()
            selected = (snapshot.values['visual_preference_enabled'], snapshot.values['visual_preference_mode'])
            try:
                self._retire_visual_worker(require_complete=False)
            except VisualPreferenceStoreError:
                # The dedicated purge checks marker and inode ownership even
                # when the obsolete worker cannot reopen its store.
                if self._visual_retiring is not None:
                    raise
            if self.closing or not self._visual_identity_is_current(identity):
                raise RuntimeError('visual preference scope changed')
            try:
                VisualPreferenceStore.purge_owned(root, **scope)
            finally:
                replacement = None
                if not self.closing and self._visual_identity_is_current(identity):
                    replacement = self._open_visual_worker(reader, account)
                if replacement is not None:
                    replacement.request_pause(reason='cleared')
                    self._visual_settings = selected
                    self._visual_error = None

    def discovery_following_snapshot(self):
        """Read the latest local account snapshot without an identity/list GET."""
        if self.closing:
            raise RuntimeError('managed discovery unavailable')
        source = self._discovery_following_source
        if source is not None:
            value = source() if callable(source) else source
            return None if value is None else tuple(value)
        reader = self.live_client
        cached = self._following_snapshot
        account = getattr(reader, '_verified_identity', None)
        if type(account) is not str or re.fullmatch(r'[1-9][0-9]{0,19}', account) is None:
            return None
        value = None
        if self.following_sync is not None:
            synced = self.following_sync.snapshot(account)
            require_same_account(account, getattr(synced, 'account_id', account))
            if synced.last_synced_at is not None:
                # () is verified zero, including a sync committed by another
                # client. It must not revive the one-time legacy seed.
                value = tuple(dict(user_id=row.user_id, name=row.name) for row in synced.following)
        if value is None and cached is not None and cached[0] is reader and cached[1] == account:
            value = cached[2]
        require_current_account(self, reader, account)
        return value

    def start_discovery_initial_load(self):
        """Start once on the application loop, without delaying HTTP startup."""
        if (self.closing or self.discovery is None or self._startup_discovery_task is not None
                or _automatic_requests_deferred(self)):
            return
        async def initialize():
            try:
                await asyncio.to_thread(self.sync_visual_preference)
                await self.discovery.initialize_once(self.refresh_discovery_context,
                    is_current=lambda: not self.closing and not self._startup_discovery_stop.is_set()
                    and not _automatic_requests_deferred(self))
            except Exception:
                # Discovery retains its typed failure/status for the existing UI.
                return
        self._startup_discovery_task = asyncio.create_task(initialize())

    async def drain_startup_discovery(self):
        self.closing = True
        self._startup_discovery_stop.set()
        if self.media_startup is not None:
            cancel_bg = getattr(self.media_startup, 'cancel_background', None)
            if callable(cancel_bg):
                cancel_bg()
            try:
                await self.media_startup.drain(include_background=True)
            except TypeError:
                await self.media_startup.drain()
        if self._startup_discovery_task is not None:
            await asyncio.shield(self._startup_discovery_task)

    async def refresh_discovery_context(self):
        if self.closing or self.discovery is None:
            raise RuntimeError('managed discovery unavailable')
        if self._discovery_following_source is not None:
            return
        reader = self.live_client
        def checkpoint():
            if self.closing or self._startup_discovery_stop.is_set() or self.live_client is not reader:
                raise RuntimeError("discovery context stopped")
        def fetch_scoped():
            with request_scope(checkpoint=checkpoint, wait_for_local_read_gate=True):
                return fetch()
        def fetch():
            checkpoint()
            uid = reader.require_identity()
            checkpoint()
            if self.following_sync is not None:
                synced = self.following_sync.snapshot(uid)
                checkpoint()
                require_same_account(uid, getattr(synced, 'account_id', uid))
                if synced.last_synced_at is not None:
                    return uid, tuple(dict(user_id=row.user_id, name=row.name) for row in synced.following)
            from .pixiv_read_client import _reuse_list_identity
            found = {}
            with _reuse_list_identity(reader, self, uid, 'following'):
                for rest in ('show', 'hide'):
                    checkpoint()
                    for row in reader.get_following_users(uid, rest):
                        found[row['user_id']] = dict(user_id=row['user_id'], name=row['name'])
            return uid, tuple(found.values())
        account, value = await asyncio.to_thread(fetch_scoped)
        from .request_policy import request_checkpoint
        request_checkpoint()
        checkpoint()
        require_current_account(self, reader, account)
        request_checkpoint()
        self._following_snapshot = (reader, account, value)
        await asyncio.to_thread(self.sync_visual_preference)

    def saved_discovery_ids(self):
        """Use the published visible generation for candidate exclusions only."""
        if self.closing:
            return frozenset()
        # A listing is not proof of a readable page. Verified reads, destructive
        # actions and download decisions continue to use their own checks.
        published = self.library
        saved = {work.work_id for work in published.works}
        if self.ugoira is not None:
            metadata_keys = getattr(self.ugoira, 'saved_work_keys_metadata', self.ugoira.saved_work_keys)
            saved.update(work_id for _author_id, work_id in metadata_keys())
        return frozenset(saved)

    def _visual_saved_library_ids(self):
        if self.closing:
            return frozenset()
        with self._visual_catalog_lock:
            return frozenset() if self.closing else self._saved_library_ids()

    def _saved_library_ids(self):
        source = self._legacy_library_snapshot or self.library
        saved={work.work_id for work in source.works}
        if self.managed_downloads is not None:
            current = self.managed_downloads.catalog_snapshot_tolerant()
            saved.difference_update(current.source_pages)
            saved.difference_update(item.work_id for item in current.unreadable)
            saved.update(key for key, pages in current.source_pages.items() if pages)
        if self.ugoira is not None:
            saved.update(entry['spec']['work_id'] for entry in self.ugoira.library())
        return frozenset(saved)

    def saved_folder_choices(self):
        from .saved_folders import saved_folder_choices
        return saved_folder_choices(self)

    async def open_saved_folder(self, choice, *, is_current=None):
        from .saved_folders import open_saved_folder
        return await open_saved_folder(self, choice, is_current=is_current)

    async def open_duplicate_quarantine(self, *, parent_if_uncreated=False, original=False):
        """Open the selected managed or original quarantine location."""
        source = self.duplicate_inspection
        desktop = self.desktop
        if self.closing or source is None or desktop is None:
            raise RuntimeError('quarantine location unavailable')

        def open_target():
            if original:
                target = source.original_quarantine_location()
            else:
                target = (source.quarantine_parent_if_uncreated() if parent_if_uncreated
                          else source.quarantine_location())
            if (target is None or self.closing
                    or self.duplicate_inspection is not source
                    or self.desktop is not desktop):
                raise RuntimeError('quarantine location unavailable')
            if original:
                return desktop.open_saved(target, original_quarantine=True)
            return desktop.open_saved(target)

        return await asyncio.to_thread(open_target)

    async def open_external_saved(self, work_id, page=1, *, catalog_token=None,
                                  author_id=None, is_current=None, containing_folder=False):
        desktop = self.desktop
        if self.closing or desktop is None or type(page) is not int or page<1 or not catalog_token:
            raise RuntimeError('external viewer unavailable')

        def open_target():
            from .fs_paths import logical_path
            from .local_media_adapter import MediaAmbiguous, MediaMissing, MediaUnavailable
            from .saved_folders import legacy_author_destination

            legacy_root = self.library_image_root
            legacy_quarantine = getattr(self, 'legacy_quarantine', None)
            external_archive = getattr(legacy_quarantine, 'external_archive', None)

            def checked_legacy_archive(candidate):
                if candidate is None or not callable(external_archive) or candidate.suffix.lower() != '.zip':
                    return candidate
                return external_archive(candidate)

            selection = None
            try:
                target = self.images.external_target(catalog_token, work_id, page-1)
            except (MediaAmbiguous, MediaMissing) as error:
                candidate = legacy_author_destination(legacy_root, author_id,
                    archive_only=isinstance(error, MediaAmbiguous))
                if candidate is None:
                    raise
                target = checked_legacy_archive(candidate)
            else:
                source = getattr(self, '_managed_catalog_reader', None)
                if getattr(source, 'can_open_retained', None) and source.can_open_retained(target, work_id):
                    selection = source, work_id
                if legacy_root is not None and logical_path(target).is_relative_to(logical_path(legacy_root)):
                    preferred = legacy_author_destination(legacy_root, author_id, archive_only=True)
                    try:
                        preferred = checked_legacy_archive(preferred)
                    except MediaUnavailable:
                        preferred = None
                    # An indexed ZIP can also have become unsettled since lookup.
                    target = preferred or checked_legacy_archive(target)
                elif containing_folder and selection is None and target.suffix.lower() != '.zip':
                    # Retained roots authorize only the selected file. Ordinary
                    # saves can open their containing folder through the desktop guard.
                    target = target.parent
            if self.closing or self.desktop is not desktop or (is_current is not None and not is_current()):
                raise RuntimeError('saved selection changed')
            return (desktop.open_saved(target, retained_selection=selection) if selection is not None
                    else desktop.open_saved(target))

        return await asyncio.to_thread(open_target)

    def _save_read_checkpoint(self):
        if self.closing:
            from .pixiv_read_client import ClientClosed
            raise ClientClosed()

    @asynccontextmanager
    async def _save_read_scope(self, reader, *, is_current=None, allow_retry=True):
        from .job_service import JobCancelled

        cancelled = Event()

        def checkpoint():
            ApplicationServices._save_read_checkpoint(self)
            if (cancelled.is_set() or self.live_client is not reader
                    or (is_current is not None and not is_current())):
                raise JobCancelled('save selection changed')

        with request_scope(checkpoint=checkpoint, allow_retry=allow_retry, wait_for_save_gate=True):
            try:
                yield
            except asyncio.CancelledError:
                cancelled.set()
                raise

    async def _run_save_read(self, reader, read, /, *args, is_current=None, allow_retry=True, **kwargs):
        """Set save admission at the loop-to-reader boundary."""
        async with ApplicationServices._save_read_scope(
                self, reader, is_current=is_current, allow_retry=allow_retry):
            return await asyncio.to_thread(read, *args, **kwargs)

    async def save_viewer_page(self, work_id, page_no, page_count, author_id=None, *, is_current=None,
                               source_identity=None):
        """Explicit current-page save; never enqueue a complete-work job.

        Admit this selection after the worker acquires the I/O barrier. Once
        admitted, the save drains even if the viewer leaves.
        Shutdown joins the barrier before closing the owner/HTTP client.
        """
        require_verified_startup(self)
        from .managed_viewer_page import selection
        selection(work_id, page_no, page_count, author_id)
        if source_identity is not None:
            from .managed_downloads import ManagedPageIdentity
            if (not isinstance(source_identity, ManagedPageIdentity) or
                    (source_identity.work_id, source_identity.source_page_no,
                     source_identity.source_page_count, source_identity.author_id) !=
                    (work_id, page_no, page_count, author_id)):
                raise ValueError('pinned page identity does not match selected source page')
        if self.closing or self.managed_downloads is None or self.live_client is None:
            raise RuntimeError('managed downloads unavailable')
        if is_current is not None and not is_current():return None
        reader, owner = self.live_client, self.managed_downloads

        def save():
            with self._viewer_page_lock:
                require_verified_startup(self)
                if self.closing:raise RuntimeError('application closing')
                if (self.live_client is not reader or self.managed_downloads is not owner
                        or (is_current is not None and not is_current())):
                    return None
                def record():
                    return reader.get_artwork_download_record(work_id)
                saved=(owner.save_pinned_page(source_identity)
                       if source_identity is not None else
                       owner.save_viewer_page(
                           work_id, page_no, page_count, author_id, record))
                result = self._export_viewer_saved(saved)
                if not saved.reused:
                    self._partial_page_revision = getattr(self, '_partial_page_revision', 0) + 1
                return result
        accepted = asyncio.create_task(self._run_save_read(reader, save))
        try:return await asyncio.shield(accepted)
        except asyncio.CancelledError:
            await accepted
            raise

    def _export_viewer_saved(self,saved):
        if self.save_exports is None:return saved
        from dataclasses import replace
        from .viewer_exports import publish
        def original():
            from urllib.parse import urlsplit
            urls=self.live_client.get_artwork_original_pages(saved.work_id)
            if len(urls)!=saved.source_page_count:raise ValueError('original page metadata changed')
            return urlsplit(urls[saved.page_no]).path.rsplit('/',1)[-1]
        try:
            require_verified_startup(self)
            name=publish(self.save_exports,saved,
                use_work_folder=self.preferences.get_setting('use_work_folder','0')=='1',original_loader=original)
            return replace(saved,export_manifest=name)
        except Exception:
            # Source proof is already durable. Expose the separate projection /
            # history failure; explicit retry reuses the proof, never the GET.
            return replace(saved,export_error=True)

    async def save_viewer_gif(self,display,*,is_current=None):
        require_verified_startup(self)
        from .viewer_gif import save_gif,DisplayedGif
        if type(display) is not DisplayedGif or self.closing or self.managed_downloads is None:
            raise RuntimeError('displayed GIF unavailable')
        if is_current is not None and not is_current():return None
        reader, owner = self.live_client, self.managed_downloads

        def save():
            with self._viewer_page_lock:
                require_verified_startup(self)
                if self.closing:raise RuntimeError('application closing')
                if (self.live_client is not reader or self.managed_downloads is not owner
                        or (is_current is not None and not is_current())):
                    return None
                return self._export_viewer_saved(save_gif(owner,display))
        accepted=asyncio.create_task(self._run_save_read(reader, save))
        try:return await asyncio.shield(accepted)
        except asyncio.CancelledError:
            await accepted
            raise

    @property
    def managed_backup_history_available(self):
        return not self.closing and self._managed_catalog_reader is not None

    async def recent_backup_tiles(self, pins):
        """Keep both selected catalogs alive until the view replaces the grid."""
        rows, errors = await self.recent_viewer_backups(pins=pins)
        if not self.legacy_backup_history_available:
            return rows, len(errors)
        from .legacy_backup_history import merge_legacy_rows
        legacy, _, images, snapshot = await self._read_legacy_backup_authors()
        pins.callback(images.close)
        rows, missing = merge_legacy_rows(rows, snapshot, legacy, images)
        return rows, len(errors) + missing

    async def recent_viewer_backups(self, *, pins=None):
        """Group full-work saves and individual publications before the UI limit."""
        if self.closing:
            return (), ()
        from .legacy_backup_history import managed_backup_rows, recent_managed_works, recent_rows
        from .viewer_exports import recent
        if self._managed_save_revision != self._managed_library_revision:
            await self.refresh_library_snapshot(pending_only=True)
        individual, errors = (), ()
        if self.save_exports is not None:
            individual, errors = await asyncio.to_thread(recent, self.save_exports)
        if not self.managed_backup_history_available:
            return individual, errors

        # Pin the exact publication paired with these receipt timestamps. Keep
        # only the latest 60 representatives, never an extra copy of the catalog.
        snapshot = self._managed_library_snapshot
        images = self.acquire_library_images()
        if pins is not None:
            pins.callback(images.close)
        try:
            works = self._backup_works
            if works is None:
                works = await asyncio.to_thread(recent_managed_works, snapshot)
                if snapshot is self._managed_library_snapshot:
                    self._backup_works = works
            managed, missing = await asyncio.to_thread(managed_backup_rows, works, images)
            return recent_rows(individual, managed), errors + missing
        finally:
            if pins is None:
                images.close()

    async def open_viewer_backup(self,manifest):
        if self.closing or self.save_exports is None or self.desktop is None:
            raise RuntimeError('saved destination unavailable')
        from .viewer_exports import saved_folder
        def open_target():
            target=saved_folder(self.save_exports,manifest)
            if self.closing:raise RuntimeError('application closing')
            return self.desktop.open_saved(target)
        return await asyncio.to_thread(open_target)

    @property
    def legacy_backup_history_available(self):
        return (not self.closing and self.library_repository is not None
                and self.library_image_root is not None)

    def legacy_metadata_export_available(self) -> bool:
        """E01 is meaningful only with an explicit old DB and owned settings."""
        return (not self.closing and self.library_readonly_db is not None
                and self.library_image_root is not None
                and self.preferences is not None and self.preferences_root is not None)

    def export_legacy_metadata_only(self):
        return self.export_legacy_metadata(include_images=False)

    def export_legacy_metadata(self, *, include_images=True):
        """Explicit E01 action, with output inside the dedicated settings root."""
        with self._legacy_export_lock:
            if self._legacy_export_stop.is_set() or not self.legacy_metadata_export_available():
                raise RuntimeError('参照用データベースのエクスポート元と専用設定先が必要です。')
            from .legacy_metadata_export import export_frozen_legacy_metadata
            return export_frozen_legacy_metadata(
                Path(self.library_readonly_db), Path(self.preferences_root) / 'exports',
                image_root=self.library_image_root if include_images else None,
                cancelled=self._legacy_export_stop.is_set)

    def lightweight_backup_available(self) -> bool:
        """Lightweight data backup is available whenever at least one owned data store exists."""
        if self.closing or self.closed:
            return False
        from .lightweight_backup import collect_service_backup_targets
        targets, _ = collect_service_backup_targets(self)
        return bool(targets)

    def novel_startup_notice(self):
        library = getattr(self, '_retained_novels', None)
        if library is None:
            return ''
        writer_unavailable = getattr(self, '_novel_writer_unavailable', False)
        issues = {reason for parent in library.startup_results for reason in library.startup_issues(parent)}
        if not issues and not writer_unavailable:
            return ''
        labels = (
            ({'legacy_layout', 'receipt_unsupported'}, '旧形式'),
            ({'ledger_missing', 'ledger_mismatch', 'ledger_changed', 'queue_unconfirmed',
              'receipt_mismatch', 'receipt_missing', 'completion_missing'}, '台帳・領収書'),
            ({'body_missing', 'damaged'}, '本文・付属ファイル'),
            ({'permission', 'timeout', 'owner_unverified', 'io_unconfirmed'}, '読み取り・所有確認'),
        )
        reasons = '、'.join(label for keys, label in labels if keys & issues) or '小説の保存キュー'
        message = f'小説の確認に保留があります（{reasons}）。確認できた小説だけを表示します。'
        if writer_unavailable:
            message += ' 現在の小説保存・書き出しを保留し、小説のジョブ台帳をバックアップから除外します。'
        return message

    def create_lightweight_backup(self, destination, *, _before_publish=None):
        """Create a verified read-only backup of lightweight data in the chosen folder."""
        from . import lightweight_backup
        from .shared_events import emit_shared
        with self._lightweight_backup_lock:
            if self.closing or self.closed:
                raise lightweight_backup.LightweightBackupError(
                    'io_error', 'アプリ終了処理中のためバックアップを作成できません。')
            targets, protected = lightweight_backup.collect_service_backup_targets(self)
            try:
                result = lightweight_backup.create_lightweight_backup(
                    targets, destination, protected_roots=protected,
                    _before_publish=_before_publish)
            except lightweight_backup.LightweightBackupError as exc:
                emit_shared(self, f'データバックアップに失敗しました: {exc}', level='error')
                raise
            emit_shared(
                self,
                f'データバックアップを作成しました: {result.path}（{result.file_count}件 / '
                f'{lightweight_backup.format_bytes(result.total_bytes)}）',
                level='success',
            )
            return result

    async def recent_legacy_backup_authors(self):
        """Read the original H01 author history without touching its DB or files.

        Own the matching image snapshot until the caller closes the returned
        pin; old tabs keep their own URLs through any later library refresh.
        """
        rows, missing, images, _ = await self._read_legacy_backup_authors()
        return rows, missing, images

    async def _read_legacy_backup_authors(self):
        if not self.legacy_backup_history_available:
            raise RuntimeError('legacy backup history unavailable')
        from .legacy_backup_history import backup_history_snapshot, legacy_backup_authors

        def read_history_snapshot():
            if self._legacy_initial_stat is None:
                return backup_history_snapshot(self._read_legacy_source('library_snapshot'))
            self._assert_legacy_library_source()
            if self._legacy_backup_snapshot is None:
                self._legacy_backup_snapshot = backup_history_snapshot(self._legacy_library_snapshot)
            self._assert_legacy_library_source()
            return self._legacy_backup_snapshot

        async with self._library_refresh_lock:
            if not self.legacy_backup_history_available:
                raise RuntimeError('legacy backup history unavailable')
            snapshot = await asyncio.to_thread(read_history_snapshot)
            from .local_media_adapter import ReadonlyLocalMediaCatalog
            catalog = ReadonlyLocalMediaCatalog(self.library_image_root, snapshot, capture_file_mtimes=True)
            try:
                if self.closing:
                    raise RuntimeError('application closing')
                images = self.images.acquire_catalog(catalog)
            except BaseException:
                catalog.close()
                raise
        try:
            rows, missing = await asyncio.to_thread(
                legacy_backup_authors, snapshot, images, self.library_image_root, catalog)
            if self.closing:
                raise RuntimeError('application closing')
            return rows, missing, images, snapshot
        except BaseException:
            images.close()
            raise

    async def open_legacy_backup_author(self, row, images):
        """Recheck the selected author's actual saved target before launching."""
        if not self.legacy_backup_history_available or self.desktop is None:
            raise RuntimeError('saved destination unavailable')
        from .legacy_backup_history import LegacyBackupAuthor, author_storage_target
        if not isinstance(row, LegacyBackupAuthor):
            raise ValueError('invalid backup selection')
        def open_target():
            source = images.external_target(row.work_id, row.page_no)
            target = author_storage_target(self.library_image_root, row.author_id, source)
            if target is None or target != row.target or self.closing:
                raise RuntimeError('backup selection changed')
            return self.desktop.open_saved(target)
        return await asyncio.to_thread(open_target)

    async def queue_explicit_work(self, work_id, operation_id, *, is_current=None, explicit_retry_id=None):
        """Return the original admission and the atomic new/reused distinction."""
        return await self.save_explicit_work(
            work_id, operation_id, is_current=is_current, _queue_receipt=True,
            _explicit_retry_id=explicit_retry_id)

    async def save_explicit_work(self, work_id, operation_id=None, *, is_current=None,
                                 _queue_receipt=False, _explicit_retry_id=None):
        """Dispatch one explicit artwork save, retaining durable operation identity.

        Discovery IDs share the illustration/ugoira namespace. Novel IDs are
        deliberately handled by the separate novel form. No image or ZIP is
        fetched until the selected owner accepts its job.
        """
        from uuid import uuid4
        from .pixiv_read_client import _identifier
        from .explicit_queue import QueueAdmission
        wid = _identifier(work_id)
        operation = operation_id or uuid4().hex
        if self.closing or self.live_client is None:
            raise RuntimeError('managed downloads unavailable')
        if type(operation) is not str or not 1 <= len(operation) <= 128 or any(ord(c)<32 for c in operation):
            raise ValueError('invalid operation ID')
        reader = self.live_client

        def current():
            return (not self.closing and self.live_client is reader
                    and (is_current is None or is_current()))

        def enqueue(callback, *args, **kwargs):
            if current():
                return callback(*args, **kwargs)
        # Repeated acceptance (including after restart) returns the original job
        # before a changed default format or receipt predecessor can alter it.
        def replay():
            for owner, animated in ((self.static_jobs,False),(self.ugoira.jobs if self.ugoira else None,True)):
                if owner is None:continue
                for job in owner.snapshot():
                    if operation in owner.operation_ids(job.job_id):
                        saved_id = self.ugoira._spec(job.target_id)['work_id'] if animated else job.target_id
                        if saved_id != wid:raise ValueError('operation belongs to another work')
                        return job
            return None
        existing = await asyncio.to_thread(replay)
        if _queue_receipt and not current():return None
        if existing is not None:
            if not (_queue_receipt and _explicit_retry_id and existing.state in ('error', 'stopped')):
                return QueueAdmission(existing, False, operation) if _queue_receipt else existing
            # This ID belongs to the current explicit click, not an automatic
            # retry of an operation that failed during this call.
            if (type(_explicit_retry_id) is not str or not 1 <= len(_explicit_retry_id) <= 128
                    or any(ord(c)<32 for c in _explicit_retry_id)):
                raise ValueError('invalid operation ID')
            operation = _explicit_retry_id
        if not current():return None

        def receipt(result):
            if result is None or not _queue_receipt:
                return result
            job, created = result
            return QueueAdmission(job, created, operation)

        if self.ugoira is not None:
            info = await self._run_save_read(reader, reader.get_discovery_work, wid, is_current=current)
            if not current():return None
            if str(info.get('id')) != wid:raise ValueError('work identity changed')
            kind=info.get('illust_type')
            if type(kind) is not int or kind not in (0,1,2):raise ValueError('unknown artwork type')
            if kind == 2:
                output=self.preferences.get_setting('ugoira_save_format','gif') if self.preferences else 'gif'
                output='frames' if output=='folder' else output
                selection = await self.preview_ugoira_save(
                    wid, _identifier(info.get('user_id')), output, is_current=current)
                if not current():return None
                options = {'return_created': True} if _queue_receipt else {}
                accepted=asyncio.create_task(asyncio.to_thread(
                    enqueue,self.enqueue_ugoira_selection,selection,operation,**options))
                try:return receipt(await asyncio.shield(accepted))
                except asyncio.CancelledError:
                    await accepted
                    raise
        owner = uuid4().hex
        try:
            async with self._save_read_scope(reader, is_current=current):
                record = await self.lookup_managed_work_id(wid, owner=owner, publish=False)
            if not current():return None
            # Pin the explicit selection for this operation, as for an author
            # batch. A shared bookmark DTO for the same ID may have different
            # metadata and must not shadow the freshly verified candidate.
            self.remember_managed_author_batch(owner, (record,))
            options = {'return_created': True} if _queue_receipt else {}
            accepted = asyncio.create_task(asyncio.to_thread(
                enqueue, self.enqueue_managed_download, record, operation, owner=owner, **options))
            try:
                return receipt(await asyncio.shield(accepted))
            except asyncio.CancelledError:
                await accepted
                raise
        finally:
            self.release_managed_owner(owner)

    async def preview_ugoira_save(self, work_id, author_id, output, *, is_current=None):
        return await ApplicationServices._run_save_read(
            self, self.live_client, self.ugoira.preview, work_id, author_id, output,
            is_current=is_current)

    async def wait_for_explicit_save(self, accepted):
        """A successful queue receipt is published after files and ledger commit."""
        owner = (self.ugoira.jobs if accepted.kind.startswith('ugoira-') and self.ugoira is not None
                 else self.static_jobs if accepted.kind == 'pixiv-illust' else None)
        if owner is None:
            return False
        while not self.closing:
            job = await asyncio.to_thread(owner.retained_job, accepted.job_id)
            if job is None or job.attempt != accepted.attempt:
                return False
            if job.state not in ('queued', 'running'):
                if job.state != 'done' or not job.result:
                    return False
                refresh_failed = False
                try:
                    await self.refresh_library_snapshot()
                except Exception:
                    _LOG.exception('Could not refresh library after explicit save')
                    refresh_failed = True
                for view in tuple(getattr(self, '_explicit_save_views', ())):
                    prefix = getattr(view, 'explicit_save_kind_prefix', None)
                    if prefix is not None and not accepted.kind.startswith(prefix):
                        continue
                    try:
                        view.explicit_save_refreshed()
                    except Exception:
                        _LOG.exception('Could not notify view after explicit save')
                storage = (self.ugoira if accepted.kind.startswith('ugoira-')
                           else getattr(self, 'managed_downloads', None))
                root = getattr(storage, 'root', None)
                from .fs_paths import logical_path
                destination = str(logical_path((Path(root) / job.result).parent)) if root is not None else None
                if getattr(storage, 'author_storage', None):
                    destination = str(logical_path(storage.author_storage.parent))
                if refresh_failed:
                    return _SaveRefreshFailure(destination or "")
                return destination if destination is not None else True
            await asyncio.sleep(.25)
        return False

    def author_media_preview(self, author_id, target_type=None, *, novel_format=None, ugoira_format=None,
                             new_only=False, expected_account=None):
        return self.author_media_preview_owned(author_id, target_type, novel_format=novel_format,
                                              ugoira_format=ugoira_format, new_only=new_only,
                                              expected_account=expected_account).rows

    def author_media_preview_owned(self, author_id, target_type=None, *, novel_format=None, ugoira_format=None,
                                   new_only=False, expected_account=None):
        if self.closing or self.author_media is None:
            raise RuntimeError('all-media author download unavailable')
        novel = self.preferences.get_setting('novel_save_format', 'epub') if self.preferences else 'epub'
        ugoira = self.preferences.get_setting('ugoira_save_format', 'gif') if self.preferences else 'gif'
        return self.author_media.preview_owned(author_id, target_type,
            novel_format=novel_format or novel.upper(),
            ugoira_format=ugoira_format or ('frames' if ugoira == 'folder' else ugoira),
            new_only=new_only, expected_account=expected_account)

    def _require_save_admission(self):
        admission = getattr(self, '_save_drain_admission', None)
        if admission is not None:
            admission.check_new()

    def retire_save_admissions(self):
        """Quiesce automatic producers while accepted media jobs drain."""
        self._metadata_cancel_event.set()
        self._startup_discovery_stop.set()

    @property
    def visible_save_jobs(self):
        old = getattr(self, '_draining_save_queues', ())
        if not old:
            return self.jobs
        from .media_jobs import MediaJobs
        current = getattr(self.jobs, 'owners', (self.jobs,))
        return MediaJobs(*current, *old)

    def enqueue_author_media(self, candidate, operation_id, *, origin='follow', max_items=50):
        self._require_save_admission()
        if self.closing or self.author_media is None:
            raise RuntimeError('all-media author download unavailable')
        with request_scope(checkpoint=self._save_read_checkpoint, wait_for_save_gate=True):
            return self.author_media.enqueue(candidate, operation_id, origin=origin, max_items=max_items)

    def retire_settled_author_jobs(self, refs, *, settle_timeout=10.0):
        """Free the capped job/intent ledgers after a bulk author run (JobService caps at 10,000).

        Only finished (`done`) static jobs the caller recorded elsewhere are retired, and only at
        full quiescence: no unfinished job anywhere, and the export scanner has since completed
        two full passes with nothing new queued. The scanner only zips / projects works that still
        have a done job in the ledger, so retiring earlier would silently skip them.
        Returns the number retired (0 when there was nothing to do), or None when it is not yet
        safe to retire: ask again at the next boundary.
        """
        import time
        from .job_service import UNFINISHED
        if self.closing or self.static_jobs is None or self.managed_downloads is None:
            return None
        ids = {ref.job_id for ref in refs if ref.kind == 'illustration'}
        if not ids:
            return 0

        def quiet():
            return not any(job.state in UNFINISHED for job in self.jobs.snapshot())
        exports = self.save_exports
        if not quiet():
            self._retire_baseline = None
            return None
        if exports is not None and getattr(self.managed_downloads, 'author_storage', None) is None:
            # Two scanner passes must complete after the world went quiet and the exporter
            # accepted nothing new. A pass can take seconds on a big library, so the baseline
            # is kept across calls instead of restarting the count on every ask.
            marker = getattr(getattr(exports, 'jobs', None), 'operation_count', 0)
            baseline = getattr(self, '_retire_baseline', None)
            if baseline is None or baseline[1] != marker:
                baseline = self._retire_baseline = (exports.scans_completed, marker)
            deadline = time.monotonic() + settle_timeout
            while exports.scans_completed < baseline[0] + 2:
                if self.closing or time.monotonic() > deadline:
                    return None
                time.sleep(0.05)
            if not quiet() or getattr(getattr(exports, 'jobs', None), 'operation_count', 0) != baseline[1]:
                self._retire_baseline = None
                return None  # the scan queued ZIP / projection work: let it finish first
        with self._media_admission_lock:
            if not quiet():
                return None
            done = [job_id for job_id in ids
                    if getattr(self.static_jobs.retained_job(job_id), 'state', None) == 'done']
            if not done:
                return 0
            wanted = set(done)
            operations = {}
            for operation, job_id, _kind, _target, _title in self.static_jobs.accepted_operations():
                if job_id in wanted:
                    operations.setdefault(job_id, []).append(operation)
            schedule = getattr(self, 'managed_scheduler', None)
            accepted_ops = {operation for batch in operations.values() for operation in batch}
            if schedule is not None and schedule._unreconciled_operations(accepted_ops):
                self.reconcile_managed_scheduler()
                outstanding = schedule._unreconciled_operations(accepted_ops)
                done = [job_id for job_id in done if outstanding.isdisjoint(operations.get(job_id, ()))]
                if not done:
                    return None
            retired = self.static_jobs.retire_jobs(done)
            freed = [op for job_id in retired for op in operations.get(job_id, ())]
            # Intents go only after JobService forgot them: startup reloads the intent of every
            # job it still lists and refuses to start when one is missing.
            self._managed_requests.release(freed)
            if self.author_media is not None:
                self.author_media.forget_admissions(freed)
            for job_id in retired:
                self._managed_job_records.pop(job_id, None)
            self._retire_baseline = None
            return len(retired)

    async def queue_explicit_novel(self, work_id, operation_id, *, author_id, is_current,
                                   explicit_retry_id=None):
        """Queue one author-pinned novel without resolving an artwork of the same ID."""
        from .bookmark_run import media_format
        from .explicit_queue import QueueAdmission
        from .managed_novel_jobs import NovelJobIntent

        owner = self.novel_jobs

        def enqueue():
            if owner is None or self.closing or self.novel_jobs is not owner or not is_current():
                return None
            intent = NovelJobIntent(work_id, author_id, media_format(self, 'novel'))
            operation = operation_id
            for previous, job_id, _, target, _ in owner.jobs.accepted_operations():
                if previous != operation_id:
                    continue
                job = owner.jobs.retained_job(job_id)
                if job is None or target.split(':', 1)[0] != work_id:
                    raise ValueError('novel operation changed')
                if job.state in ('error', 'stopped') and explicit_retry_id:
                    operation = explicit_retry_id
                break
            result = self.enqueue_novel_export(
                intent, operation, queue_current=lambda: self.novel_jobs is owner and is_current())
            if result is None:
                return None
            job, created = result
            if not created:
                # A pending publication can veto a fresh retry. Only remember
                # an ID actually accepted for the returned job, even if retired.
                operation = next(op for op, jid, *_ in owner.jobs.accepted_operations()
                                 if jid == job.job_id)
            return QueueAdmission(job, created, operation)

        return await asyncio.to_thread(enqueue)

    def _check_novel_admission_outside_lock(self, operation_id):
        """A save gate can wait or pause; this must never own an admission lock."""
        from .retained_save import has_accepted_operation
        self._require_save_admission()
        if self.closing or self.novel_jobs is None:
            raise RuntimeError("managed novel fixture mode is unavailable")
        if has_accepted_operation(self.novel_jobs.jobs, operation_id):
            return False
        gate = getattr(self, 'managed_network_stop', None)
        if gate is not None:
            check_read_gate(gate.require_allowed, ensure_open=self._save_read_checkpoint)
        return True

    def enqueue_novel_export(self, intent, operation_id, *, queue_current=None):
        """Queue clicks reuse existing jobs. Preview exports retain their exact intent."""
        checked = ApplicationServices._check_novel_admission_outside_lock(self, operation_id)
        with self._media_admission_lock:
            return ApplicationServices._enqueue_novel_export_locked(self, intent, operation_id, checked, queue_current=queue_current)

    def _enqueue_novel_export_locked(self, intent, operation_id, checked, *, queue_current=None):
        from .retained_save import RetainedAlreadySaved, has_accepted_operation, retained_save
        self._require_save_admission()
        if self.closing or self.novel_jobs is None:
            raise RuntimeError("managed novel fixture mode is unavailable")
        accepted = has_accepted_operation(self.novel_jobs.jobs, operation_id)
        if not accepted:
            if not checked:
                raise RuntimeError("novel operation retired during admission")
            if getattr(self, 'process_rate_stopped', False):
                from .acquisition_stop import RemoteRateStopped
                raise RemoteRateStopped()
            if (intent.expected_relative_receipt is None and retained_save(
                    self, 'novel', intent.work_id, intent.author_id,
                    output_format=intent.output_format, chapter_ids=intent.chapter_ids) is not None):
                raise RetainedAlreadySaved()
        self._assert_media_capacity(self.novel_jobs.jobs, operation_id, 'novel-export', intent.target)
        # Wire dispatch checks STOP and request ownership independently.
        if queue_current is not None:
            if not queue_current():
                return None
            return self.novel_jobs.enqueue_if_needed(intent, operation_id)
        return self.novel_jobs.enqueue(intent, operation_id)

    MAX_ACTIVE_MEDIA_JOBS = 50

    def _media_capacity_available(self, kind, target):
        from .job_service import UNFINISHED
        from .media_jobs import MediaJobs
        if not isinstance(self.jobs, MediaJobs):
            return True
        snapshot = self.jobs.snapshot()
        return (any(job.kind == kind and job.target_id == target and job.state in UNFINISHED
                    for job in snapshot)
                or sum(job.state in UNFINISHED for job in snapshot) < self.MAX_ACTIVE_MEDIA_JOBS)

    def _assert_media_capacity(self, owner, operation_id, kind, target):
        for job in owner.snapshot():
            if operation_id in owner.operation_ids(job.job_id):
                return
        if not self._media_capacity_available(kind, target):
            from .legacy_retry_errors import DownloadQueueCapacityReached
            raise DownloadQueueCapacityReached('download queue capacity reached')

    def enqueue_ugoira_selection(self, selection, operation_id, *, reuse_saved=False, return_created=False):
        self._require_save_admission()
        if self.closing or self.ugoira is None:
            raise RuntimeError('ugoira download unavailable')
        from .managed_ugoira import _json
        from .ugoira_practical import digest
        from .retained_save import RetainedAlreadySaved, has_accepted_operation, retained_save
        with self._media_admission_lock:
            if (selection.spec.get('predecessor') is None
                    and not has_accepted_operation(self.ugoira.jobs, operation_id) and retained_save(
                    self, 'ugoira', selection.spec['work_id'], selection.spec['author_id'],
                    output_format=selection.spec['output'], update_date=selection.spec.get('update_date')) is not None):
                raise RetainedAlreadySaved()
            self._assert_media_capacity(self.ugoira.jobs, operation_id,
                'ugoira-'+selection.spec['output'], digest(_json(selection.spec)))
            options = {'return_created': True} if return_created else {}
            return self.ugoira.enqueue_selection(selection, operation_id, reuse_saved=reuse_saved, **options)

    def preferred_ranking_tags_base(self):
        if self.discovery is not None:
            return self.discovery.base_preferred_tags()
        return self.preferred_ranking_tags()

    def preferred_ranking_tags(self):
        """世間ランキングの好みタグ印の集合（正規化タグ）。worker スレッドから呼ぶ。無ければ空。"""
        if self.discovery is not None:
            return self.discovery.preferred_tags()
        source = getattr(self.recommendations, 'source', None)
        provider = getattr(source, 'preferred_tags', None)
        return provider() if callable(provider) else frozenset()

    def personal_ranking_context_base(self):
        return self.personal_ranking_context(include_local=False)

    def personal_ranking_contexts(self):
        """Build both views of the same exclusion snapshot."""
        context = self.personal_ranking_context()
        base = dict(context)
        if self.discovery is not None:
            base.pop('trend_rows', None)
            try:
                base['trend_rows'] = self.discovery.trend_rows_base()
            except Exception:
                _LOG.exception('自分のランキング: よく効くタグを読めませんでした。')
        return base, context

    def personal_ranking_context(self, *, include_local=True):
        # 元 ranking_tab.py:1436-1456: 読めなかった集合だけ欠かし（「除外しない」側へ倒す）、読めた分は使う。
        # 欠けた集合は画面が「⚠️一部の除外条件を適用できませんでした」と出す（FL-Y04）。
        import logging
        log = logging.getLogger(__name__)
        context = {}
        try:
            context['downloaded_ids'] = self.saved_discovery_ids()
        except Exception:
            log.exception('自分のランキング: 保存済みの除外集合を読めませんでした。')
        if self.recommendations is not None:
            from .recommendation_state import RecommendationError
            try:
                snapshot = self.recommendations.refresh()
            except RecommendationError:
                # An unavailable read-only projection does not authorize empty
                # exclusion sets. The personal UI disables these filters.
                pass
            except Exception:
                log.exception('自分のランキング: 出さない集合を読めませんでした。')
            else:
                context.update(hidden_work_ids=set(snapshot['hidden_works']),
                               hidden_author_ids=set(snapshot['hidden_authors']))
        if self.discovery is not None:
            try:
                snapshot = self.discovery.recommendation_snapshot()
            except Exception:
                log.exception('自分のランキング: 学習の除外集合を読めませんでした。')
            else:
                if 'hated_ids' in snapshot:context['hated_ids']=snapshot['hated_ids']
                if 'author_seed_bookmarked' in snapshot:context['author_counts']=snapshot['author_seed_bookmarked']
            try:
                context['trend_rows']=(self.discovery.trend_rows() if include_local else self.discovery.trend_rows_base())
            except Exception:
                log.exception('自分のランキング: よく効くタグを読めませんでした。')
        elif self.recommendations is not None:
            source=self.recommendations.source
            provider=getattr(source,'trend_rows',None)
            if callable(provider):
                from .recommendation_state import RecommendationError
                try:context['trend_rows']=provider()
                except RecommendationError:pass
        return context

    def current_novel_export(self, work_id, output_format="TXT"):
        if self.closing or self.novel_jobs is None:
            raise RuntimeError("managed novel fixture mode is unavailable")
        return self.novel_jobs.current(work_id, output_format)

    @property
    def library_refresh_available(self) -> bool:
        return (self.library_repository is not None or self.managed_downloads is not None
                or getattr(self, '_native_saved_artworks', None) is not None)

    @property
    def legacy_zip_export_available(self) -> bool:
        return not self.closing and self.legacy_zip_exporter is not None

    async def export_managed_author_zip(self, author_id: str) -> str:
        """Export only a verified local snapshot; never call a Pixiv API."""
        if not self.legacy_zip_export_available:
            raise RuntimeError('legacy ZIP export is not configured')
        storage = getattr(self.managed_downloads, 'author_storage', None)
        if storage:
            def convert():
                from zipfile import BadZipFile, ZipFile
                from .legacy_zip_export import LegacyZipCorruptError
                from .managed_downloads import _safe_path
                from .fs_paths import native_io_path

                def verify(archive):
                    path = native_io_path(archive)
                    _safe_path(path, file=True)
                    try:
                        with ZipFile(path, 'r') as existing:
                            if not any(not info.is_dir() for info in existing.infolist()):
                                raise LegacyZipCorruptError()
                    except BadZipFile:
                        raise LegacyZipCorruptError('BadZipFile') from None

                archive = storage.owned_archive(author_id)
                if archive is not None:
                    verify(archive)
                storage.convert(only_author=author_id)
                archive = storage.owned_archive(author_id)
                if archive is None:
                    raise ValueError('no publishable works')
                verify(archive)
                return archive.name
            return await asyncio.to_thread(convert)
        archive = await asyncio.to_thread(self.legacy_zip_exporter.export_author, author_id)
        return archive.name

    def complete_bookmark_records(self):
        """Rows eligible as a complete selection source, atomically with its proof."""
        with self._managed_target_lock:
            return () if self.bookmark_snapshot_is_partial else self._remote_records

    def bookmark_download_candidates(self):
        """Only account bookmark results: a manual lookup never alters a client list."""
        if self.closing or self.managed_downloads is None:
            return ()
        return tuple(record for record in self.complete_bookmark_records()
            if record.kind == "illustration" and record.illustration_type in (0, 1)
            and record.page_count_known)

    def download_estimate_sources(self):
        from .download_estimate import EstimateSources

        startup = self.media_startup
        retained = self._native_saved_artworks
        catalog = self._managed_catalog_snapshot
        revision = self._managed_save_revision
        if revision != self._managed_library_revision or (startup is not None and startup.failed):
            catalog = None
        complete = (catalog is not None and (startup is None or startup.background_done)
                    and (retained is None or retained.unavailable_count == 0))
        return EstimateSources(catalog, self.library, self._remote_records, revision, complete,
                               self._estimate_minimum_gap)

    @staticmethod
    def _direct_owner(owner):
        if type(owner) is not str or re.fullmatch(r"[a-f0-9]{32}", owner) is None:
            raise ValueError("invalid download view owner")
        return owner

    def download_candidates(self, *, owner=None):
        """Bookmarked records shared; manually looked-up IDs only for their view."""
        if self.closing or self.managed_downloads is None:
            return ()
        with self._managed_target_lock:
            candidates = {record.work_id: record for record in self.bookmark_download_candidates()}
            if owner is not None:
                token = self._direct_owner(owner)
                for wid, record in self._direct_download_candidates.get(token, {}).items():
                    candidates.setdefault(wid, record)
                candidates.update(self._author_download_candidates.get(token, {}))
            return tuple(candidates.values())

    def _check_download_owner_capacity(self, token):
        owners = self._direct_download_candidates.keys() | self._author_download_candidates.keys()
        if token not in owners and len(owners) >= 256:
            raise RuntimeError('too many managed download views')

    def remember_managed_work_id(self, owner, record):
        """Register the looked-up DTO only after its owning UI accepts it."""
        from .bookmark_remote_adapter import RemoteBookmark
        token = self._direct_owner(owner)
        if (not isinstance(record, RemoteBookmark) or record.kind != "illustration"
                or type(record.illustration_type) is not int or record.illustration_type not in (0, 1)
                or record.page_count_known is not True):
            raise ValueError("artwork cannot be saved")
        with self._managed_target_lock:
            if self.closing or self.managed_downloads is None:
                raise RuntimeError("managed downloads unavailable")
            self._check_download_owner_capacity(token)
            records = self._direct_download_candidates.setdefault(token, OrderedDict())
            author_works = self._author_download_candidates.get(token, {})
            records[record.work_id] = record
            records.move_to_end(record.work_id)
            if len(records.keys() | author_works.keys()) > 128:
                del records[next(wid for wid in records if wid not in author_works)]

    def remember_managed_author_batch(self, owner, records):
        """Atomically authorize a bounded preview batch for this client.

        Unlike one-off manual lookup, author batches must never evict earlier
        selections. Existing bookmark DTOs retain their original metadata.
        """
        from .bookmark_remote_adapter import RemoteBookmark
        token = self._direct_owner(owner)
        if type(records) not in (tuple, list) or len(records) > 128:
            raise ValueError('author batch too large')
        with self._managed_target_lock:
            if self.closing or self.managed_downloads is None:
                raise RuntimeError('managed downloads unavailable')
            proposed = dict(self._author_download_candidates.get(token, {}))
            selected = []
            for record in records:
                if (not isinstance(record, RemoteBookmark) or record.kind != 'illustration'
                        or type(record.illustration_type) is not int
                        or record.illustration_type not in (0, 1)
                        or record.page_count_known is not True):
                    raise ValueError('author selection rejected')
                # Author-derived saves must retain the freshly resolved
                # artwork metadata. A shared bookmark snapshot may be older;
                # preserving it would write stale title/tags into the new
                # generation even when original bytes are current.
                proposed[record.work_id] = record
                selected.append(record)
            direct = self._direct_download_candidates.get(token, {})
            if len(proposed.keys() | direct.keys()) > 128:
                raise ValueError('author selections exceed client capacity')
            if selected:
                self._check_download_owner_capacity(token)
                self._author_download_candidates[token] = proposed
            return tuple(selected)

    def retain_managed_download_authors(self, owner, author_ids):
        """Revoke preview candidates for authors removed from this view."""
        token = self._direct_owner(owner)
        with self._managed_target_lock:
            records = self._author_download_candidates.get(token, {})
            dropped = tuple(wid for wid, record in records.items() if record.author_id not in author_ids)
            self._forget_managed_author_works(token, dropped)

    def release_managed_owner(self, owner):
        token = self._direct_owner(owner)
        with self._managed_target_lock:
            self._direct_download_candidates.pop(token, None)
            self._author_download_candidates.pop(token, None)
            self._follow_account_by_owner.pop(token, None)

    def forget_accepted_managed_author_batch(self, owner, work_ids):
        """Release staged author records after acceptance or deselection.

        Frozen job intents and independent lookup records retain their ownership.
        """
        token = self._direct_owner(owner)
        if type(work_ids) not in (tuple, list):
            raise ValueError('invalid accepted author batch')
        with self._managed_target_lock:
            self._forget_managed_author_works(token, work_ids)

    def _forget_managed_author_works(self, token, work_ids):
        records = self._author_download_candidates.get(token)
        if records is None:
            return
        for work_id in work_ids:
            records.pop(work_id, None)
        if not records:
            self._author_download_candidates.pop(token, None)

    async def lookup_managed_work_id(self, work_id: str, *, owner: str, publish=True,
                                     include_ugoira=False):
        """Verify an explicit artwork ID off the UI thread, then cache a DTO.

        A lookup does not enqueue a job, fetch images or change a bookmark.
        A bounded cache only authorizes the later explicit Save button; the
        accepted job pins its own immutable metadata in managed intent storage.
        Legacy failure lookup can classify ugoira without publishing it as a
        candidate for the static download queue.
        """
        from .pixiv_read_client import _identifier, InvalidPayload, LivePixivReadClient
        token = self._direct_owner(owner)
        if type(work_id) is not str:
            raise ValueError("invalid work ID")
        try:
            wid = _identifier(work_id)
        except InvalidPayload:
            raise ValueError("invalid work ID") from None
        if self.closing or self.managed_downloads is None or self.live_client is None:
            raise RuntimeError("managed downloads unavailable")
        include_ugoira = include_ugoira and not publish
        reader = self.live_client

        def fetch():
            require = getattr(reader, "require_identity", None)
            if callable(require):
                require()
            else:
                reader.verify_identity()
            options = ({'include_ugoira': True} if include_ugoira and
                       isinstance(reader, LivePixivReadClient) else {})
            return reader.get_artwork_download_record(wid, **options)

        record = await self._run_save_read(reader, fetch)
        if self.closing or self.managed_downloads is None:
            raise RuntimeError("managed downloads unavailable")
        from .bookmark_remote_adapter import RemoteBookmark
        if (not isinstance(record, RemoteBookmark) or record.work_id != wid
                or record.kind != "illustration"
                or record.illustration_type not in ((0, 1, 2) if include_ugoira else (0, 1))
                or record.page_count_known is not True):
            raise ValueError("artwork cannot be saved")
        if publish:
            self.remember_managed_work_id(token, record)
        return record

    async def snapshot_author_saved_works(self):
        """Verify all active receipts once per author batch, off the UI loop."""
        if self.closing or self.managed_downloads is None:
            raise RuntimeError('managed downloads unavailable')

        result = await asyncio.to_thread(_managed_author_saved_works, self.managed_downloads)
        if self.closing:
            raise RuntimeError('managed downloads unavailable')
        return result

    def pending_managed_author_work_ids(self):
        """Return accepted unfinished IDs without claiming their files are saved."""
        if self.jobs is None or self.closing:
            return frozenset()
        from .job_service import UNFINISHED
        return frozenset(job.target_id for job in self.jobs.snapshot()
                         if job.kind == 'pixiv-illust' and job.state in UNFINISHED)

    async def lookup_managed_author(self, user_id: str, *, owner: str,
                                    publish=False, saved_snapshot=None):
        """Preview verified author works and an optional frozen legacy snapshot.

        Existing v1 receipts have no update_date; they remain UNKNOWN rather
        than being silently treated as current or forcibly overwritten. The
        legacy SQLite and images are never written; deletion observations are
        durable only in a separate managed-root ledger after a complete GET.
        """
        from .author_download import Difference, decide_difference
        from .pixiv_read_client import _identifier
        self._direct_owner(owner)
        uid = _identifier(user_id)
        if self.closing or self.managed_downloads is None or self.live_client is None:
            raise RuntimeError('managed downloads unavailable')

        reader = self.live_client

        def fetch():
            require = getattr(reader, 'require_identity', None)
            account = require() if callable(require) else reader.verify_identity()
            require_current_account(self, reader, account)
            bridge = getattr(self, 'legacy_author_bridge', None)
            complete = True
            if bridge is not None:
                full_reader = getattr(reader, 'get_author_artworks_complete', None)
                if not callable(full_reader):
                    raise RuntimeError('full author inventory proof is unavailable')
                from .pixiv_read_client import InvalidPayload
                try:
                    works = full_reader(uid)
                except InvalidPayload:
                    # A masked work or a partially visible bucket must NEVER
                    # advance remote deletion streaks. Retain the preexisting
                    # managed-only preview, with legacy-only works UNKNOWN.
                    require_current_account(self, reader, account)
                    works = reader.get_author_artworks(uid)
                    complete = False
                require_current_account(self, reader, account)
                if complete:
                    # Merely opening a preview does not increment old missing
                    # streaks. Only an explicit complete-crawl action may do so.
                    legacy_scan = bridge.observe_author(uid, works)
                else:
                    legacy_scan = None
            else:
                works = reader.get_author_artworks(uid)
                legacy_scan = None
            saved = saved_snapshot
            if saved is None:
                saved = _managed_author_saved_works(self.managed_downloads)
            output = []
            for work in works:
                if work['type'] not in (0, 1):
                    continue
                prior = saved.get(work['id'])
                legacy = legacy_scan.saved.get(work['id']) if legacy_scan is not None else None
                if prior is not None and len(prior) > 3 and prior[3] is False and work['update_date']:
                    difference = Difference.MISSING
                else:
                    difference = decide_difference(
                        saved=prior is not None or legacy is not None,
                        remote_update_date=work['update_date'],
                        saved_update_date=(prior[1] if prior is not None else
                                           legacy.update_date if legacy is not None else None),
                        deleted=legacy.deleted if legacy is not None and prior is None else False,
                        files_present=(True if prior is not None else
                                       legacy.files_present if legacy is not None else None))
                from .retained_save import retained_save
                storage = getattr(self.managed_downloads, 'author_storage', None)
                retained = prior is None and legacy is None and retained_save(
                    self, 'illustration', work['id'], uid, page_count=work['page_count'],
                    illustration_type=work['type'], update_date=work['update_date'])
                if retained:
                    difference = Difference.SKIPPED
                elif storage and prior is None and legacy is None:
                    difference = storage.existing(uid, work['id'], work.get('title'), work['page_count'])
                if not retained and bridge is not None and not complete and prior is None:
                    difference = Difference.UNKNOWN
                if not retained and bridge is None and self.library_repository is not None and prior is None:
                    # Without legacy comparison data, deleted old rows cannot
                    # be distinguished from new work. Explicit saves remain.
                    difference = Difference.UNKNOWN
                output.append(({**work, 'expected_receipt_sha256': prior[0] if prior else None,
                                'expected_relative_receipt': prior[2] if prior else None,
                                'legacy_failed': bool(legacy is not None and legacy.failed),
                                'legacy_diff_source': bool(legacy is not None and prior is None)},
                               difference))
            return tuple(output), legacy_scan, complete, account

        items, scan, complete, account = await ApplicationServices._run_save_read(self, reader, fetch)
        require_current_account(self, reader, account)
        if self.closing:
            raise RuntimeError('managed downloads unavailable')
        from .author_download import AuthorPreview
        return AuthorPreview(items,
            remote_missing_pending=scan.remote_missing_pending if scan is not None else 0,
            remote_missing_confirmed=scan.remote_missing_confirmed if scan is not None else 0,
            remote_absent=getattr(scan, 'remote_absent', ()) if scan is not None else (),
            inventory_complete=complete)

    async def confirm_legacy_author_inventory(self, user_id: str, *, owner: str,
                                              scan_id: str):
        """Record one explicitly requested complete GET in the managed ledger."""
        from .pixiv_read_client import _identifier
        self._direct_owner(owner)
        uid = _identifier(user_id)
        if type(scan_id) is not str or re.fullmatch(r'[a-f0-9]{32}', scan_id) is None:
            raise ValueError('invalid author inventory operation')
        bridge = getattr(self, 'legacy_author_bridge', None)
        if self.closing or bridge is None or self.live_client is None:
            raise RuntimeError('legacy diff observation is not configured')

        reader = self.live_client

        def confirm():
            with self._legacy_inventory_lock:
                if self.closing:
                    raise RuntimeError('managed downloads unavailable')
                full_reader = getattr(reader, 'get_author_artworks_complete', None)
                if not callable(full_reader):
                    raise RuntimeError('complete author inventory proof unavailable')
                account = reader.verify_identity()
                require_current_account(self, reader, account)
                works = full_reader(uid)
                require_current_account(self, reader, account)
                if self.closing:
                    raise RuntimeError('managed downloads unavailable')
                return bridge.observe_author(uid, works, scan_id=scan_id)

        result = await asyncio.to_thread(confirm)
        if self.closing:
            raise RuntimeError('managed downloads unavailable')
        return result

    async def followed_download_authors(self, *, owner: str):
        """Use a completed account-scoped sync, or explicitly GET an unsynced list."""
        from .author_download import AuthorTarget
        from .request_policy import request_checkpoint
        owner = self._direct_owner(owner)
        if self.closing or self.managed_downloads is None or self.live_client is None:
            raise RuntimeError('managed downloads unavailable')
        reader = self.live_client

        def checkpoint(account=None):
            if self.closing or self.live_client is not reader:
                raise RuntimeError('managed author source changed')
            if account is not None:
                require_current_account(self, reader, account)

        def fetch():
            request_checkpoint()
            uid = reader.verify_identity()
            request_checkpoint()
            checkpoint(uid)
            if self.following_sync is not None:
                synced = self.following_sync.snapshot(uid)
                checkpoint(uid)
                require_same_account(uid, getattr(synced, 'account_id', uid))
                if synced.last_synced_at is not None:
                    return uid, tuple(AuthorTarget(row.user_id, row.name, 'follow',
                                      is_favorite=row.is_favorite, follow_order=row.follow_order, account_id=uid)
                                      for row in synced.following), True
            # Favorites are local application choices, not inferred from a
            # public Pixiv following response. With no configured local ledger
            # retain None (unknown), rather than falsely reporting known zero.
            from .pixiv_read_client import _reuse_list_identity
            seen = {}
            with _reuse_list_identity(reader, self, uid, 'following'):
                for visibility in ('show', 'hide'):
                    request_checkpoint()
                    checkpoint(uid)
                    for entry in reader.get_following_users(uid, visibility):
                        request_checkpoint()
                        checkpoint(uid)
                        if entry['user_id'] not in seen:
                            seen[entry['user_id']] = AuthorTarget(
                                entry['user_id'], entry['name'], 'follow',
                                is_favorite=None,
                                follow_order=len(seen))
            return uid, tuple(seen.values()), False

        def fetch_scoped():
            with request_scope(checkpoint=checkpoint, wait_for_local_read_gate=True):
                return fetch()

        account, result, owned = await asyncio.to_thread(fetch_scoped)
        request_checkpoint()
        checkpoint(account)
        with self._managed_target_lock:
            if owned:
                self._follow_account_by_owner[owner] = account
            else:
                self._follow_account_by_owner.pop(owner, None)
        return result

    async def set_followed_author_favorite(self, user_id, *, owner, account_id, expected, favorite):
        """Change only the verified account and author list shown to this view."""
        token = self._direct_owner(owner)
        if type(expected) is not bool or type(favorite) is not bool or favorite == expected:
            raise ValueError('invalid favorite transition')
        def update():
            with self._managed_target_lock:
                if self.closing or account_id is None:
                    raise AccountMismatch()
                require_same_account(account_id, self._follow_account_by_owner.get(token))
                require_same_account(account_id, getattr(self.live_client, '_verified_identity', None))
                return self.set_favourite(user_id, favorite, account_id=account_id, expected=expected)
        return await asyncio.to_thread(update)

    def _resolve_managed_record(self, work_id):
        # The serial runner installs exactly one accepted job's frozen record.
        # Another job or candidate refresh cannot substitute its metadata.
        with self._managed_target_lock:
            pinned = self._active_managed_record
        return pinned if pinned is not None and pinned.work_id == work_id else None

    @property
    def process_rate_stopped(self):
        """The process latch supplements, never clears, the durable network stop."""
        policy = getattr(self, '_request_retry', None)
        return policy is not None and policy._rate_stopped

    def capture_native_folder_queue(self, jobs):
        from .managed_download_requests import ManagedAuthorIntent
        from .managed_network_stop_storage_binding import require_native_storage_binding
        queue = self.static_jobs
        if queue is None or self.managed_downloads is None or self.managed_network_stop is None:
            raise ValueError('managed folder queue owner unavailable')
        native = self.native_profile
        require_native_storage_binding(native.managed_network_stop_scope, self.managed_downloads.root)
        with self._managed_enqueue_lock:
            rows = queue.folder_handoff_snapshot(jobs)
            records = []
            for job, operations in rows:
                selected = [self._managed_requests.load(identifier) for identifier, _ in operations]
                if (not selected or isinstance(selected[0], ManagedAuthorIntent)
                        or selected[0].work_id != job.target_id or selected[0].title != job.title
                        or any(not self._managed_requests.equivalent(selected[0], item) for item in selected)):
                    raise ValueError('managed folder handoff has a location-bound or divergent request')
                records.append(selected[0])
            return rows, tuple(records)

    def restore_native_folder_queue(self, manifest, *, account, on_restored):
        from .native_queue_handoff import _fingerprint
        from .managed_network_stop_storage_binding import require_native_storage_binding
        if self.static_jobs is None or self.managed_downloads is None:
            raise ValueError('old queue owner unavailable')
        require_native_storage_binding(self.native_profile.managed_network_stop_scope, self.managed_downloads.root)
        with self._managed_enqueue_lock:
            for row in manifest:
                saved = [self._managed_requests.load(operation) for operation in row['operations']]
                if not saved or any(_fingerprint(record) != row['request'] for record in saved):
                    raise ValueError('old accepted operation contents changed')
            self.static_jobs.restore_verified_forwarded_as_paused(manifest, account=account)
            on_restored()

    def install_native_folder_queue(self, rows, records, *, on_installed):
        from .managed_network_stop_storage_binding import require_native_storage_binding
        queue = self.static_jobs
        if queue is None or self.managed_downloads is None or self.managed_network_stop is None:
            raise ValueError('managed folder queue owner unavailable')
        require_native_storage_binding(self.native_profile.managed_network_stop_scope, self.managed_downloads.root)
        with self._managed_enqueue_lock:
            if any(not self._check_managed_admission_gate(job) for job, _ in rows):
                raise ValueError('managed folder handoff admission denied')
            for (job, operations), accepted in zip(rows, records, strict=True):
                for identifier, _ in operations:
                    self._managed_requests.store(identifier, accepted)
            with queue._condition:
                if queue._native_exit_freeze:
                    raise ValueError('destination queue is already reserved')
                queue._native_exit_freeze = True
                installed = False
                try:
                    queue.install_forwarded_jobs(rows, start=False)
                    installed = True
                    for (job, _), accepted in zip(rows, records, strict=True):
                        self._managed_job_records[job.job_id] = accepted
                    # No worker, including one doing unrelated work, may claim
                    # a destination row before the durable handoff receipt.
                    on_installed()
                    self._native_handoff_targets = frozenset()
                except BaseException:
                    if installed:
                        queue.withhold_unconfirmed_forwarded_jobs(rows)
                    raise
                finally:
                    queue._native_exit_freeze = False
                    queue._condition.notify_all()
                queue.start_forwarded_jobs()

    def _admit_managed_job(self, job):
        # Admission must enforce the restart barrier as well as enqueue.
        # Resuming or retrying an already-published row cannot bypass an
        # unresolved folder handoff receipt after a process restart.
        if (getattr(self, '_native_handoff_hold_all', False)
                or getattr(job, 'target_id', None) in getattr(self, '_native_handoff_targets', ())):
            return False
        if not ApplicationServices._restored_job_account_matches(self, job):
            return False
        return self._check_managed_admission_gate(job)

    def _restored_job_account_matches(self, job):
        account = getattr(job, 'recovery_account', None)
        if account is None and getattr(job, 'error_code', None) != 'folder_restored_paused':
            return True
        binding = getattr(self, 'native_profile', None)
        status = binding.auth_status.status if binding is not None else None
        return (account is not None and status is not None and status.ok and status.user_id == account
                and getattr(getattr(self, 'live_client', None), '_verified_identity', None) == account)

    def _check_managed_admission_gate(self, job):
        if self.media_startup is not None and not self.media_startup.ready:
            return False
        return self.managed_network_stop.admit_job(job) and not self.process_rate_stopped

    def _managed_job_finished(self, job):
        # This callback runs on the single static queue worker after commit.
        if (getattr(job, 'kind', None) == 'pixiv-illust' and self.discovery_root is not None
                and self.managed_downloads is not None and not self.closing):
            from .unread_ledger import saved_completion_proof
            wid = str(job.target_id)
            proof = (saved_completion_proof(self.managed_downloads, wid, getattr(job, 'result', None))
                     if job.state == 'done' else None)
            token = (getattr(job, 'job_id', None), getattr(job, 'attempt', None))
            self._schedule_unread('terminal', wid, (token, proof))
        if job.state == 'done':
            self._managed_save_revision += 1
            self.sync_saved_tag_backfill()

    def settled_managed_save_revision(self):
        """Return a revision ready for local reads after queue/batch activity settles."""
        jobs = self.static_jobs
        if self.closing or jobs is None:
            return None
        revision = self._managed_save_revision
        if getattr(self.batch_runs, 'state', None) in ('running', 'stopping'):
            return None
        if not jobs.faulted and any(job.state in ('queued', 'running', 'stopping') for job in jobs.snapshot()):
            return None
        return revision

    @property
    def managed_library_revision(self):
        return self._managed_library_revision

    def _run_managed_job(self, job, context):
        # enqueue starts its worker before returning. Wait until the accepting
        # thread has the durable job ID, then bind the record to that ID only.
        with self._managed_enqueue_lock:
            if not self._restored_job_account_matches(job):
                raise AccountMismatch()
            accepted = self._managed_job_records.get(job.job_id)
            if accepted is None:
                raise RuntimeError("refresh and explicitly select the artwork again")
            from .managed_download_requests import ManagedAuthorIntent
            record = accepted.record if isinstance(accepted, ManagedAuthorIntent) else accepted
            with self._managed_target_lock:
                self._active_managed_record = record
        try:
            from .retained_save import retained_save
            retained = getattr(self, '_native_saved_artworks', None)
            if (retained is not None and retained.previous_parents
                    and getattr(record, 'page_count_known', True)
                    and not (isinstance(accepted, ManagedAuthorIntent)
                             and accepted.expected_receipt_sha256 is not None)):
                context.checkpoint()
                if self.managed_downloads._generations.current(record.work_id) is None:
                    existing = retained_save(self, 'illustration', record.work_id, record.author_id,
                        page_count=record.page_count, illustration_type=record.illustration_type,
                        update_date=accepted.update_date if isinstance(accepted, ManagedAuthorIntent) else None)
                    if existing is not None:
                        context.progress(record.page_count, record.page_count)
                        context.checkpoint()
                        return existing
            if isinstance(accepted, ManagedAuthorIntent):
                return self.managed_downloads.run(job, context, intent=accepted)
            return self.managed_downloads.run(job, context)
        finally:
            with self._managed_target_lock:
                self._active_managed_record = None
            if (self._similarity_worker is not None and not self.closing
                    and self.similarity_auto_enabled()):
                self._similarity_worker.wake()

    def _reconcile_interrupted_author_jobs(self):
        """Reconcile interrupted managed jobs after restart.

        Only a verified active receipt and job-specific accepted fingerprint
        can complete a v2 job. A v1 request has no job-bound receipt proof,
        so an interrupted v1 job becomes retryable without claiming Done.
        """
        from .bookmark_remote_adapter import RemoteBookmark
        from .managed_download_requests import (ManagedAuthorIntent,
                                                accepted_author_fingerprint)
        interrupted = [(job, self._managed_job_records.get(job.job_id))
                       for job in self.static_jobs.snapshot()
                       if job.state == 'stopped' and job.error_code == 'interrupted']
        if not interrupted:
            return
        verified = {}
        if any(isinstance(intent, ManagedAuthorIntent) for _, intent in interrupted):
            verified = {receipt['work_id']: (relative, receipt, digest, date)
                        for relative, receipt, digest, date
                        in self._managed_read_dates()}
        for job, intent in interrupted:
            if isinstance(intent, RemoteBookmark):
                self.static_jobs.reconcile_interrupted(job.job_id)
                continue
            if not isinstance(intent, ManagedAuthorIntent):
                raise ValueError("managed job has no durable accepted request")
            if any(item.work_id == intent.work_id for item in self.managed_unreadable_works()):
                continue
            match = verified.get(intent.work_id)
            active = self.managed_downloads._generations.current(intent.work_id)
            fingerprint = accepted_author_fingerprint(intent, job.job_id)
            if (match is not None and active is not None
                    and active.get('accepted_fingerprint') == fingerprint
                    and match[0] == active['relative_receipt']
                    and match[2] == active['sha256']
                    and match[1]['author_id'] == intent.record.author_id
                    and match[1]['illustration_type'] == intent.record.illustration_type
                    and match[1]['page_count'] == intent.record.page_count
                    and active['update_date'] == intent.update_date):
                self.static_jobs.reconcile_interrupted(
                    job.job_id, receipt=match[0], page_count=match[1]['page_count'])
            else:
                self.static_jobs.reconcile_interrupted(job.job_id)

    def managed_job_author_names(self, jobs):
        """UI-only metadata from accepted immutable intents; no I/O or GET.

        Pin the published mapping reference; each DTO is immutable. A job
        published just before its accepted metadata is installed is retried
        by the existing UI refresh, rather than waiting for the enqueue lock.
        Restart reconstructs the same records from the accepted ledger.
        """
        from .managed_download_requests import ManagedAuthorIntent
        from .bookmark_remote_adapter import RemoteBookmark
        records = self._managed_job_records
        names = {}
        for job in jobs:
            accepted = records.get(job.job_id)
            record = accepted.record if isinstance(accepted, ManagedAuthorIntent) else accepted
            if (isinstance(record, RemoteBookmark) and job.kind == 'pixiv-illust'
                    and record.work_id == job.target_id):
                names[job.job_id] = record.author_name
        return names

    def enqueue_managed_download(self, record, operation_id, *, owner=None, return_created=False):
        self._require_save_admission()
        selection = record.record if hasattr(record, 'record') else record
        if self.managed_downloads is None or not isinstance(getattr(selection, 'work_id', None), str):
            raise ValueError('invalid managed selection')
        stage = 'work_lock'
        try:
            with self._media_admission_lock, self.managed_downloads.work_lock(selection.work_id):
                stage = 'capacity'
                self._assert_media_capacity(self.static_jobs, operation_id, 'pixiv-illust', selection.work_id)
                stage = None
                result = self._enqueue_managed_download_locked(
                    record, operation_id, owner=owner, return_created=return_created)
                stage = 'work_lock'
                return result
        except Exception as error:
            if stage is not None:
                _LOG.warning('managed admission failure stage=%s type=%s', stage, type(error).__name__)
            raise

    def _enqueue_managed_download_locked(self, record, operation_id, *, owner=None, return_created=False):
        """Accept one frozen selection off-loop, then let the app own its job.

        Do not hold the short candidate lock over SQLite I/O. A later refresh
        cannot replace metadata already pinned for an unfinished job.
        """
        from .bookmark_remote_adapter import RemoteBookmark
        from .managed_download_requests import ManagedAuthorIntent
        from .job_service import UNFINISHED
        selection = record.record if isinstance(record, ManagedAuthorIntent) else record
        if not isinstance(selection, RemoteBookmark) or not isinstance(operation_id, str):
            raise ValueError("invalid managed selection")
        with self._managed_enqueue_lock:
            if self.closing or self.managed_downloads is None or self.static_jobs is None:
                raise RuntimeError("managed downloads unavailable")
            if (getattr(self, '_native_handoff_hold_all', False)
                    or selection.work_id in getattr(self, '_native_handoff_targets', ())):
                raise RuntimeError("保存先の切替中に引継ぎを確認できていない作品です。")
            if self.legacy_author_bridge is not None:
                # A source DB replacement between preview and acceptance must
                # never authorize a job under a stale tombstone/ZIP verdict.
                with _managed_admission_stage('source'):
                    self.legacy_author_bridge.assert_source_unchanged()
            with self._managed_target_lock:
                with _managed_admission_stage('candidate'):
                    token = self._direct_owner(owner) if owner is not None else None
                    author = self._author_download_candidates.get(token, {}).get(selection.work_id)
                    direct = self._direct_download_candidates.get(token, {}).get(selection.work_id)
                    authorized = (selection == author if isinstance(record, ManagedAuthorIntent) else
                                  selection in (author, direct) or selection in self.bookmark_download_candidates())
                    if not authorized:
                        raise ValueError("download selection changed; refresh the candidates")
                existing = next((job for job in self.static_jobs.snapshot()
                                 if job.kind == "pixiv-illust" and job.target_id == selection.work_id
                                 and job.state in UNFINISHED), None)
                previous = self._managed_job_records.get(existing.job_id) if existing is not None else None
                with _managed_admission_stage('conflict'):
                    if (existing is not None and previous is not None and
                            not self._managed_requests.equivalent(previous, record)):
                        raise ValueError("an earlier selection is still being processed")
            # A durable intent alone is not an accepted job. Only the committed
            # operations ledger above authorizes recovery of this exact input.
            stage = 'store_intent'
            try:
                self._managed_requests.store(operation_id, record)
                stage = 'enqueue'
                submit = self.static_jobs.enqueue_with_status if return_created else self.static_jobs.enqueue
                result = submit("pixiv-illust", selection.work_id,
                                title=selection.title, operation_id=operation_id)
                accepted, created = result if return_created else (result, False)
            except Exception as error:
                import logging
                logging.getLogger(__name__).warning('managed admission failure stage=%s type=%s',
                                                   stage, type(error).__name__)
                raise
            self._managed_job_records.setdefault(accepted.job_id, record)
            live_ids = {job.job_id for job in self.static_jobs.snapshot()}
            self._managed_job_records = {key: value for key, value in self._managed_job_records.items()
                                         if key in live_ids}
            return (accepted, created) if return_created else accepted

    def configure_legacy_capacity(self, reader, cache):
        """Attach explicit capacity dependencies; caller owns their lifecycle."""
        if self.closing:raise RuntimeError('application services are closed')
        from .legacy_capacity import LegacyCapacityService
        self.legacy_capacity=LegacyCapacityService(reader,cache)

    def viewed_work_ids(self):
        """Current discovery_view_history work IDs without SQLite reads on the UI loop."""
        history = getattr(self, 'discovery', None) or getattr(self, 'learning', None)
        state = getattr(history, 'library_history_state', None)
        counts = getattr(history, 'view_history_counts', None) if state is None else state[0]
        if counts is None:
            return None, False
        mode = bool(getattr(history, 'view_history_includes_legacy', False))
        cached = getattr(self, '_viewed_work_ids_cache', None)
        if cached is not None and cached[0] is counts and cached[1] == mode:
            return cached[2], mode
        ids = frozenset(work_id for work_id, count in counts.items() if count)
        self._viewed_work_ids_cache = (counts, mode, ids)
        return ids, mode

    def library_snapshot(self, *, base=None, history_cache=None) -> LibrarySnapshot:
        """Return the last successful immutable snapshot; never read SQLite on the UI loop."""
        require_verified_startup(self)
        if self.closing:
            raise RuntimeError("application services are closed")
        base = self.library if base is None else base
        history = getattr(self, 'discovery', None) or getattr(self, 'learning', None)
        state = getattr(history, 'library_history_state', None)
        if state is None:
            counts, prepared = getattr(history, 'view_history_counts', None), None
        else:
            counts, prepared = state
        if counts is None:
            return base
        mode = history.view_history_includes_legacy
        saved = (history_cache[0] if history_cache else None) if history_cache is not None else getattr(self, '_library_with_history', None)
        for cached in (prepared, saved):
            if (cached is not None and cached[0] is base and cached[1] is counts
                    and cached[2] == mode):
                return cached[3]
        projection = self._project_library_history(history, counts, base=base, previous_projection=saved)
        if history_cache is not None:
            history_cache[:] = [projection]
        elif base is self.library:
            self._library_with_history = projection
        return projection[3]

    def _project_library_history(self, history, counts, changed_work=None, *, base=None, previous_projection=None):
        from dataclasses import replace

        base = self.library if base is None else base
        mode = history.view_history_includes_legacy
        previous, cached = getattr(history, 'library_history_state', (None, None))
        if cached is None or cached[0] is not base:
            cached = previous_projection if previous_projection is not None else getattr(self, '_library_with_history', None)
        if cached is None or cached[0] is not base or cached[2] != mode:
            projected = base
            changed_ids = counts.keys()
            if mode:
                changed_ids = changed_ids | {work.work_id for work in base.works
                                             if work.view_count or work.artwork.viewed}
        else:
            _, old_counts, _, projected = cached
            if changed_work is not None and old_counts is previous:
                changed_ids = (changed_work,)
            else:
                changed_ids = old_counts.keys() | counts.keys()

        updates = {}
        for work_id in changed_ids:
            source = base.work_for_id(work_id)
            if source is None:
                continue
            count = counts.get(work_id, 0)
            if mode or count:
                count += 0 if mode else source.view_count
                viewed = bool(count)
            else:
                count, viewed = source.view_count, source.artwork.viewed
            work = projected.work_for_id(work_id)
            if work.view_count != count or work.artwork.viewed != viewed:
                updates[work_id] = replace(source, view_count=count,
                                           artwork=replace(source.artwork, viewed=viewed))
        return base, counts, mode, projected.with_history_updates(updates)

    def _validate_library_ids(self, snapshot):
        demo_ids = {art.work_id for art in self.artworks}
        if any(work.work_id in demo_ids for work in snapshot.works):
            raise ValueError("library IDs collide with synthetic demo IDs")

    def _assert_legacy_library_source(self):
        if self.library_readonly_db is None:
            return
        current = _frozen_library_stat(self.library_readonly_db)
        if self._legacy_initial_stat is not None and current != self._legacy_initial_stat:
            raise ValueError('frozen legacy source changed; select a new snapshot')
        if self._legacy_copy_signature is not None:
            from .failed_records_repository import immutable_copy_signature
            if immutable_copy_signature(self.library_readonly_db) != self._legacy_copy_signature:
                raise ValueError('frozen legacy source changed; select a new snapshot')

    def _legacy_preference_values(self, keys):
        if getattr(self, 'library_repository', None) is None:
            return {}
        try:
            return self._read_legacy_source('settings_values', keys)
        except sqlite3.Error:
            self._assert_legacy_library_source()
            _LOG.warning('legacy_preferences_read_deferred')
            return {}

    def _read_legacy_source(self, method, *args):
        if self.library_repository is None:
            raise RuntimeError('legacy library unavailable')
        self._assert_legacy_library_source()
        result = getattr(self.library_repository, method)(*args)
        self._assert_legacy_library_source()
        if method in ('library_snapshot', 'library_snapshot_with_previews'):
            self._validate_library_ids(result[0] if method == 'library_snapshot_with_previews' else result)
        return result

    def _prepare_managed_library(self, snapshot, catalog, local, legacy_snapshot, legacy_local):
        if legacy_snapshot is None:
            return catalog, None
        from .composite_library import compose_library, CompositeLocalCatalog
        from .local_media_adapter import ReadonlyLocalMediaCatalog

        legacy_catalog = None
        try:
            projected_legacy = legacy_snapshot
            projected_local = legacy_local
            if self.legacy_quarantine is not None:
                projected_legacy, legacy_catalog = self.legacy_quarantine.project(legacy_snapshot)
                by_id = {work.work_id: work.artwork for work in projected_legacy.works}
                projected_local = tuple(by_id[item.work_id] for item in legacy_local if item.work_id in by_id)
            else:
                legacy_catalog = ReadonlyLocalMediaCatalog(self.library_image_root, legacy_snapshot)
            composition = compose_library(
                projected_legacy, snapshot, projected_local, local,
                managed_source_pages=catalog.source_pages,
                managed_original_page_counts={receipt['work_id']: receipt['page_count']
                                              for _, receipt, _ in catalog.receipts})
            provider = CompositeLocalCatalog(composition, legacy_catalog=legacy_catalog, managed_catalog=catalog)
            return provider, composition
        except BaseException:
            if legacy_catalog is not None:
                legacy_catalog.close()
            raise

    def _build_managed_library(self, *, refresh_retained=True):
        from .managed_download_catalog import build_managed_library

        retained = getattr(self, '_native_saved_artworks', None)
        if retained is not None:
            return retained.build(self.managed_downloads, refresh_retained=refresh_retained)
        return build_managed_library(self.managed_downloads)

    def _build_managed_library_startup(self, *, priority_work_ids=None, priority_limit: int = 24):
        from .managed_download_catalog import build_managed_library

        retained = getattr(self, '_native_saved_artworks', None)
        if retained is not None:
            return retained.build_startup(
                self.managed_downloads, priority_work_ids=priority_work_ids,
                priority_limit=priority_limit)
        snap, priority_ids, deferred_ids = self.managed_downloads.catalog_snapshot_priority(
            priority_work_ids=priority_work_ids, priority_limit=priority_limit)
        lib, catalog, local = build_managed_library(self.managed_downloads, snapshot=snap)
        return lib, catalog, local, priority_ids, deferred_ids

    def _read_managed_library(self, legacy_snapshot, legacy_local, *, refresh_retained=True):
        snapshot, catalog, local = self._build_managed_library(refresh_retained=refresh_retained)
        try:
            prepared = self._prepare_managed_library(snapshot, catalog, local, legacy_snapshot, legacy_local)
        except BaseException:
            catalog.close()
            raise
        return snapshot, catalog, local, prepared

    def _read_managed_library_startup(self, legacy_snapshot, legacy_local, *,
                                      priority_work_ids=None, priority_limit: int = 24):
        snapshot, catalog, local, priority_ids, deferred_ids = self._build_managed_library_startup(
            priority_work_ids=priority_work_ids, priority_limit=priority_limit)
        try:
            prepared = self._prepare_managed_library(snapshot, catalog, local, legacy_snapshot, legacy_local)
        except BaseException:
            catalog.close()
            raise
        return snapshot, catalog, local, prepared, priority_ids, deferred_ids

    def verify_managed_works_chunk(self, work_ids, *, stop_check=None, flush: bool = False):
        if self.closing:
            return 0, (), True
        retained = getattr(self, '_native_saved_artworks', None)
        if retained is not None and retained.has_startup_snapshot:
            result = retained.verify_startup_chunk(work_ids, stop_check=stop_check, flush=flush)
        elif self.managed_downloads is None or self.managed_downloads.closed:
            return 0, (), True
        else:
            result = self.managed_downloads.verify_works_batch(work_ids, stop_check=stop_check, flush=flush)
        if not result[2] and (getattr(self, '_unread_pending', None) or getattr(self, '_unread_baseline_due', False)):
            self.schedule_unread_initialization()
        return result

    def finish_retained_artwork_startup(self):
        retained = getattr(self, '_native_saved_artworks', None)
        return retained is not None and retained.finish_startup()

    def _publish_managed_library(self, snapshot, catalog, local, *,
                                 legacy_snapshot, legacy_local, records,
                                 reader=_CURRENT_IMAGE_READER, preview_urls=_CURRENT_IMAGE_READER,
                                 prepared=None):
        """Publish one matching source selection, DTO snapshot and image owner."""
        provider = catalog
        remote = preview = None
        try:
            if prepared is None:
                prepared = self._prepare_managed_library(snapshot, catalog, local, legacy_snapshot, legacy_local)
            provider, composition = prepared
            receipts = catalog.receipts
            managed_version = catalog.snapshot
            visible_snapshot = composition.snapshot if composition is not None else snapshot
            visible_local = composition.local_bookmarks if composition is not None else tuple(local)
            remote = self._remote_images(records, reader=reader)
            preview = self._legacy_preview_images(preview_urls, reader=reader)
            self.images.publish(provider, remote, preview)
        except BaseException:
            try:
                provider.close()
            finally:
                if remote is not None:
                    remote.close()
                if preview is not None:
                    preview.close()
            raise
        self.library = visible_snapshot
        self._library_composition = composition
        self._legacy_library_snapshot = legacy_snapshot
        self._legacy_local_bookmarks = tuple(legacy_local)
        if snapshot is not self._managed_library_snapshot:
            self._backup_works = None
        self._managed_library_snapshot = snapshot
        self._managed_local_bookmarks = tuple(local)
        self._managed_receipts = receipts
        self._managed_catalog_snapshot = managed_version
        self._managed_catalog_reader = catalog._writer
        self._cached_local_bookmarks = visible_local
        unreadable = tuple(getattr(catalog, 'unreadable_works', ()))
        self._managed_unreadable_works = unreadable
        startup = getattr(self, 'media_startup', None)
        if startup is None or getattr(startup, 'background_done', True):
            self._log_managed_unreadable()
        discovery = getattr(self, 'discovery', None)
        if discovery is not None and self.local_tag_view is not None and not self.closing:
            discovery.refresh_saved_seeds()
        if getattr(self, 'preferences', None) is not None and not self.closing:
            self.sync_saved_tag_backfill()
        if not self.closing:
            self.schedule_unread_initialization()

    def _log_managed_unreadable(self):
        unreadable = self._managed_unreadable_works
        if unreadable:
            if unreadable != self._last_logged_unreadable_works:
                from .shared_events import emit_shared
                emit_shared(self, self.managed_unreadable_notice(), level='error')
                self._last_logged_unreadable_works = unreadable
        else:
            self._last_logged_unreadable_works = ()

    def _observe_managed_unreadable(self, unreadable, verify_pages):
        if not verify_pages:
            current = {item.work_id: item for item in unreadable}
            for item in self._managed_unreadable_works:
                if item.work_id not in current:
                    current[item.work_id] = item
            unreadable = tuple(sorted(current.values(), key=lambda item: item.work_id))
        self._managed_unreadable_works = tuple(unreadable)

    def _managed_read_dates(self, *, verify_pages=True):
        reader = getattr(self.managed_downloads, 'saved_receipts_with_dates_tolerant', None)
        if reader is None:
            reader = self.managed_downloads.saved_receipts_with_dates
        return reader() if verify_pages else reader(verify_pages=False)

    def managed_unreadable_works(self) -> tuple:
        """Read-only tuple of managed works excluded during library construction."""
        return self._managed_unreadable_works

    def managed_unreadable_notice(self) -> str:
        """Fixed-format status text for managed works excluded from the library list."""
        startup = getattr(self, 'media_startup', None)
        if startup is not None and not getattr(startup, 'background_done', True):
            return ('保存データを確認できませんでした。保存先を確認して再起動してください。'
                    if getattr(startup, 'failed', False) else '保存作品を確認中です。')
        from .managed_downloads import format_unreadable_managed_works_notice
        return format_unreadable_managed_works_notice(self._managed_unreadable_works)

    def _remote_images(self, records, *, reader=_CURRENT_IMAGE_READER):
        if reader is _CURRENT_IMAGE_READER:
            reader = self.live_client
        if reader is None or not records:
            return None
        from .remote_media import RemoteBookmarkImages
        return RemoteBookmarkImages(reader, tuple(records), display_concurrency=self._display_image_concurrency)

    def _legacy_preview_images(self, urls, *, reader=_CURRENT_IMAGE_READER):
        if reader is _CURRENT_IMAGE_READER:
            reader = self.live_client
        if urls is _CURRENT_IMAGE_READER:
            return self.images.clone_legacy_preview(reader)
        if not urls:
            return None
        from .remote_media import LegacyNovelPreviewImages
        def enabled():
            if self.closing:
                return False
            try:
                return self.preferences is not None and self.preferences.get_setting('legacy_novel_thumbnail_auto', '1') == '1'
            except Exception:
                return False
        return LegacyNovelPreviewImages(reader, urls, enabled)

    @staticmethod
    def saved_page_metadata_rows(rows, cancelled):
        from .saved_ai_metadata import partial_display_ai
        return partial_display_ai(rows, cancelled)

    def _publish_images(self, snapshot, records, *, reader=_CURRENT_IMAGE_READER, preview_urls=_CURRENT_IMAGE_READER) -> None:
        from .local_media_adapter import ReadonlyLocalMediaCatalog
        if getattr(self, '_managed_catalog_reader', self.managed_downloads) is not None:
            # The immutable publication cache was prepared off-loop. Reusing
            # its receipt data must not rescan files in this UI-thread method.
            from .managed_download_catalog import ManagedDownloadCatalog
            works = {w.work_id: w.artwork.ai_type for w in getattr(self._managed_library_snapshot, 'works', ())}
            flags = {(r['work_id'], sha): works[r['work_id']] for _, r, sha in self._managed_receipts
                     if works.get(r['work_id']) is not None}
            local = ManagedDownloadCatalog(getattr(self, '_managed_catalog_reader', self.managed_downloads),
                                           self._managed_receipts,
                                           snapshot=self._managed_catalog_snapshot, ai_types=flags)
            self._publish_managed_library(self._managed_library_snapshot, local,
                self._managed_local_bookmarks, legacy_snapshot=self._legacy_library_snapshot,
                legacy_local=self._legacy_local_bookmarks, records=records, reader=reader, preview_urls=preview_urls)
            return
        else:
            local = (ReadonlyLocalMediaCatalog(self.library_image_root, snapshot)
                     if self.library_image_root is not None else None)
        remote = preview = None
        try:
            remote = self._remote_images(records, reader=reader)
            preview = self._legacy_preview_images(preview_urls, reader=reader)
            self.images.publish(local, remote, preview)
        except BaseException:
            if local is not None:
                local.close()
            if remote is not None:
                remote.close()
            if preview is not None:
                preview.close()
            raise

    def acquire_viewer_images(self, artwork, read, pages, *, view_observer=None):
        from .bookmark_remote_adapter import RemoteBookmark
        from .remote_media import RemoteBookmarkImages
        if self.closing or self._public_images is None:
            raise RuntimeError('viewer image source unavailable')
        read.images = self._public_images
        record = RemoteBookmark(artwork.work_id, 'illustration', 'show', artwork.title,
            artwork.author_id or '', artwork.author, artwork.tags, pages[0] if pages else '',
            artwork.create_date or '', artwork.page_count, read.kind or 0, artwork.x_restrict or 0)
        remote = RemoteBookmarkImages(read, (record,),
            display_concurrency=self._display_image_concurrency,
            verified_pages={artwork.work_id: pages} if pages else None)
        if view_observer is not None:
            from .recommendation_media import RecommendationRemoteImages
            remote = RecommendationRemoteImages(remote, self.images)
            remote.view_observer = view_observer
        try:
            return self.images.acquire_catalog(remote)
        except BaseException:
            remote.close()
            raise

    def acquire_history_thumbnails(self, rows):
        """Publish only listed thumbnails through the shared, Cookie-free CDN reader."""
        from .bookmark_remote_adapter import RemoteBookmark, thumbnail_url
        from .remote_media import RemoteBookmarkImages

        if self.closing or self._public_images is None:
            return None
        records = []
        for row in rows:
            url = thumbnail_url(row['thumbnail_url'])
            work_id = row['work_id']
            novel = work_id.startswith('novel:')
            records.append(RemoteBookmark(work_id.removeprefix('novel:'),
                'novel' if novel else 'illustration', 'show', row.get('title') or '',
                row.get('author_id') or '', row.get('author_name') or '', (), url, '', 1, None, None))
        remote = RemoteBookmarkImages(self._public_images, tuple(records),
                                     display_concurrency=self._display_image_concurrency)
        try:
            return self.images.acquire_catalog(remote)
        except BaseException:
            remote.close()
            raise

    def acquire_ranking_images(self, records, *, is_current=None):
        if self.closing or (self.live_client is None and self._vault_images is None):
            raise RuntimeError("ranking image source unavailable")
        from .remote_media import RemoteBookmarkImages
        remote = RemoteBookmarkImages(self.live_client or self._vault_images, tuple(records),
                                      display_concurrency=self._display_image_concurrency,
                                      is_current=is_current)
        try:
            return self.images.acquire_catalog(remote)
        except BaseException:
            remote.close()
            raise

    def acquire_recommendation_images(self, records):
        """Keep local adoption/exclusion checks on every issued remote URL."""
        if self.closing or (self.live_client is None and self._vault_images is None):
            raise RuntimeError("recommendation image source unavailable")
        from .remote_media import RemoteBookmarkImages
        from .recommendation_media import RecommendationRemoteImages
        remote = RecommendationRemoteImages(
            RemoteBookmarkImages(self.live_client or self._vault_images, tuple(records),
                                 display_concurrency=self._display_image_concurrency),
            self.images)
        try:
            return self.images.acquire_catalog(remote)
        except BaseException:
            remote.close()
            raise

    def read_partial_library(self, snapshot, base_pin, index, cancelled):
        """Worker-only local projection: never publish into the shared registry."""
        from .viewer_page_catalog import apply_overlay, discover
        from .local_media_adapter import MediaUnavailable
        registry = self.images
        base = registry.projection_base(base_pin)
        if base is None or self.closing or cancelled():
            return None
        retained = getattr(self, '_native_saved_artworks', None)
        owners = (self.managed_downloads,)
        if retained is not None:
            owners += retained.viewer_page_readers(has_writer=self.managed_downloads is not None)
        reserved = set(getattr(base, 'source_pages', ())) | set(getattr(base, 'works', ()))
        managed = getattr(self, '_managed_catalog_snapshot', None)
        reserved.update(x.work_id for x in getattr(managed, 'unreadable', ()))
        startup = getattr(self, 'media_startup', None)
        if startup is not None and not startup.background_done:
            reserved.update(startup.deferred_work_ids)
        rows = discover(owners, reserved, index=index, cancelled=cancelled)
        if cancelled() or self.closing:
            raise MediaUnavailable('saved listing retired')
        decorate = getattr(self, 'saved_page_metadata_rows', None)
        if callable(decorate):
            rows = decorate(rows, cancelled)
        view, projected, _ = apply_overlay(rows, base, snapshot, (), reserved)
        if view is base:
            return None
        from .ui.view_lifetime import save_generation_retired
        writer = owners[0]
        view.source_active = lambda: (not save_generation_retired(self) and self.managed_downloads is writer and
                                      getattr(self, '_native_saved_artworks', None) is retained)
        try:
            return projected, registry.acquire_local_projection(base_pin, view)
        except BaseException:
            view.close()
            raise

    def acquire_library_images(self):
        return self.images.acquire()

    def library_sparse_snapshot(self, visible, base_pin):
        """Only a downloaded-library view may borrow a read-only sparse overlay."""
        owner = self.managed_downloads
        storage = getattr(owner, "author_storage", None)
        sparse = getattr(storage, "sparse_display", {})
        from .library_media_registry import PinnedLibraryImages
        if not sparse or not isinstance(base_pin, PinnedLibraryImages):
            return visible, base_pin
        from .sparse_display import augment
        registry = self.images
        standard = registry.display_overlay_base(base_pin)
        if standard is None:
            return visible, base_pin
        projected, overlay = augment(visible, standard,
                                      tuple((wid, owner, work) for wid, work in sparse.items()))
        if overlay is standard:
            return visible, base_pin
        try:
            result = registry.acquire_display_overlay(base_pin, overlay)
        except (OSError, ValueError, RuntimeError):
            overlay.close()
            return visible, base_pin
        base_pin.close()
        return projected, result

    @property
    def failed_records_available(self) -> bool:
        return (self.data_mode == "synthetic" or self.library_readonly_db is not None
                or self.failed_queue_readonly_db is not None)

    @property
    def legacy_failed_retry_available(self) -> bool:
        """Explicit opt-in only; never silently mutate the original database."""
        return (not self.closing and self.failed_queue_readonly_db is not None
                and self.managed_downloads is not None and self.jobs is not None)

    @property
    def failed_record_removal_available(self):
        return (not self.closing and self.failed_records_available and
                (self.preferences is not None or self.managed_downloads is not None))

    def _failure_actions(self):
        with self._failure_actions_lock:
            if not self.failed_record_removal_available:
                raise ValueError('failure list local removal unavailable')
            if self._failure_record_actions is None:
                from .failure_record_actions import FailureRecordActions
                parent = (Path(self.preferences_root) if self.preferences is not None
                          else self.managed_downloads.root)
                self._failure_record_actions = FailureRecordActions(self, parent/'failure-dismissals')
            return self._failure_record_actions

    async def read_failed_records_view(self):
        """Visible snapshot is separate from the immutable raw retry source."""
        actions = self._failure_actions()
        result = await asyncio.to_thread(actions.snapshot)
        if self.closing:
            raise RuntimeError('application services are closed')
        return result

    def dismiss_failed_records(self, snapshot, selected):
        return self._failure_actions().dismiss(snapshot, selected)

    async def read_failed_records(self):
        """Read the legacy failure table off-loop, without changing any job or DB."""
        if self.closing:
            raise RuntimeError("application services are closed")
        if self.failed_queue_readonly_db is not None:
            records = await asyncio.to_thread(self._read_immutable_failure_snapshot)
            if self.closing:
                raise RuntimeError('application services are closed')
            return records
        if self.data_mode == "synthetic":
            from .failed_records_fixtures import build_failed_records_fixture
            return build_failed_records_fixture()
        if self.library_readonly_db is None:
            raise RuntimeError("failure record database is not configured")
        from .failed_records_repository import read_failed_records
        # This service's legacy source was admitted as a standalone immutable
        # copy. Do not reopen it in mode=ro, which can create a -shm sidecar
        # for old WAL-header databases even when every SQL statement is SELECT.
        records = await asyncio.to_thread(
            read_failed_records, self.library_readonly_db, immutable=True)
        if self.closing:
            raise RuntimeError("application services are closed")
        return records

    def _check_immutable_failure_source(self) -> None:
        from .failed_records_repository import immutable_copy_signature
        from .legacy_retry_errors import LegacyRetrySourceChanged
        if (self._failed_copy_signature is None or
                immutable_copy_signature(self.failed_queue_readonly_db) != self._failed_copy_signature):
            raise LegacyRetrySourceChanged('legacy failure copy changed; stop and prepare a new snapshot')

    def _read_immutable_failure_snapshot(self):
        from .failed_records_repository import read_failed_records
        self._check_immutable_failure_source()
        records = read_failed_records(self.failed_queue_readonly_db, immutable=True)
        self._check_immutable_failure_source()
        return records

    @staticmethod
    def _supported_failed_original(failure) -> bool:
        """Flet chooses the route by work ID and whether the row is a novel."""
        from .failed_records_state import FailureRecord
        from .managed_download_requests import ID
        return isinstance(failure, FailureRecord) and ID.fullmatch(failure.work_id) is not None

    @staticmethod
    def _legacy_retry_author_pin(failure):
        from .managed_download_requests import ID
        return failure.user_id if ID.fullmatch(failure.user_id) else None

    def _legacy_retry_author_matches(self, failure, author_id):
        from .managed_download_requests import ID
        pin = self._legacy_retry_author_pin(failure)
        return type(author_id) is str and ID.fullmatch(author_id) is not None and pin in (None, author_id)

    def supports_legacy_failed_retry(self, failure):
        return (self._supported_failed_original(failure)
                and (failure.work_type != 'novel' or self.novel_jobs is not None))

    def _legacy_novel_retry_intent(self, failure, *, author_id=None):
        from .managed_novel_jobs import NovelJobIntent
        output = (self.preferences.snapshot().get_setting('novel_save_format', 'epub').upper()
                  if self.preferences is not None else 'EPUB')
        return NovelJobIntent(failure.work_id, failure.user_id if author_id is None else author_id, output)

    def _assert_legacy_retry_row(self, failure):
        """Re-read the immutable source on worker thread before acceptance."""
        from .legacy_retry_errors import LegacyRetrySourceChanged
        if not self.legacy_failed_retry_available or not self.supports_legacy_failed_retry(failure):
            raise ValueError('legacy failure is not supported by managed downloads')
        from .legacy_retry_batch import CURRENT_RETRY_BATCH
        batch = CURRENT_RETRY_BATCH.get()
        if batch is not None:
            batch.check_row(self, failure)
            return
        rows = self._read_immutable_failure_snapshot()
        if not any(item == failure for item in rows):
            raise LegacyRetrySourceChanged('legacy failure selection changed; refresh the list')

    def prepare_legacy_retry_batch(self, rows, *, owner, is_current=None):
        from .legacy_retry_batch import LegacyRetryBatch
        self._direct_owner(owner)
        return LegacyRetryBatch.prepare(self, rows, owner, is_current=is_current)

    async def wait_legacy_retry_capacity(self, failure, *, is_current, deadline=None, candidate=None):
        """Wait before the metadata GET; never bypass the atomic 50-job gate."""
        from .legacy_retry_batch import RETRY_CAPACITY_WAIT_SECONDS
        from .legacy_retry_errors import LegacyRetryCancelled, DownloadQueueCapacityReached
        from .managed_ugoira import _json
        from .ugoira_practical import UgoiraSelection, digest
        if deadline is None:
            deadline = asyncio.get_running_loop().time() + RETRY_CAPACITY_WAIT_SECONDS
        kind, target = 'pixiv-illust', failure.work_id
        if failure.work_type == 'novel':
            intent = candidate
            if intent is None and self._legacy_retry_author_pin(failure) is not None:
                intent = self._legacy_novel_retry_intent(failure)
            kind, target = 'novel-export', None if intent is None else intent.target
        elif isinstance(candidate, UgoiraSelection):
            kind, target = 'ugoira-'+candidate.spec['output'], digest(_json(candidate.spec))
        while True:
            if (not is_current() or not self.legacy_failed_retry_available
                    or getattr(self.jobs, 'faulted', False)):
                raise LegacyRetryCancelled('legacy retry cancelled or unavailable')
            if self._media_capacity_available(kind, target):
                return
            if asyncio.get_running_loop().time() >= deadline:
                raise DownloadQueueCapacityReached('download queue capacity reached')
            await asyncio.sleep(0.2)

    async def lookup_legacy_failed_original(self, failure, *, owner):
        from .legacy_retry_batch import legacy_retry_lease
        with legacy_retry_lease(self, owner):
            return await self._lookup_legacy_failed_original(failure, owner=owner)

    async def _lookup_legacy_failed_original(self, failure, *, owner):
        """No mutation: verify source row and remote work ID off the UI loop."""
        self._direct_owner(owner)
        await asyncio.to_thread(self._assert_legacy_retry_row, failure)
        from .legacy_retry_errors import LegacyRetryRowUnavailable
        if failure.work_type == 'novel':
            author_id = self._legacy_retry_author_pin(failure)
            if author_id is None:
                # Find the missing pin on the same novel route Flet uses.
                # The worker still verifies the pin before any publication.
                def resolve():
                    self.live_client.require_identity()
                    return self.live_client.resolve_novel_author(failure.work_id)
                author_id = await self._run_save_read(self.live_client, resolve, allow_retry=False)
                if not self._legacy_retry_author_matches(failure, author_id):
                    raise LegacyRetryRowUnavailable('legacy novel author unavailable')
            return self._legacy_novel_retry_intent(failure, author_id=author_id)
        from .pixiv_read_client import ArtworkUnavailable
        try:
            record = await self.lookup_managed_work_id(
                failure.work_id, owner=owner, publish=False, include_ugoira=True)
        except ArtworkUnavailable:
            raise LegacyRetryRowUnavailable('artwork cannot be saved') from None
        except ValueError as error:
            if str(error) == 'artwork cannot be saved':
                raise LegacyRetryRowUnavailable('artwork cannot be saved') from None
            raise
        if not self._legacy_retry_author_matches(failure, record.author_id):
            raise LegacyRetryRowUnavailable('legacy failure artwork identity changed')
        if record.illustration_type == 2:
            if self.ugoira is None:
                raise LegacyRetryRowUnavailable('ugoira download unavailable')
            output = (self.preferences.snapshot().get_setting('ugoira_save_format', 'gif')
                      if self.preferences is not None else 'gif')
            return await self._run_save_read(self.live_client, self.ugoira.preview,
                                             record.work_id, record.author_id,
                                             'frames' if output == 'folder' else output, allow_retry=False)
        return record

    def enqueue_legacy_failed_original(self, failure, record, operation_id, *, owner):
        self._require_save_admission()
        from .legacy_retry_batch import legacy_retry_lease
        with legacy_retry_lease(self, owner):
            return self._enqueue_legacy_failed_original(failure, record, operation_id, owner=owner)

    def _enqueue_legacy_failed_original(self, failure, record, operation_id, *, owner):
        """Explicitly accept into new SQLite jobs; the old failed_queue stays intact."""
        from .bookmark_remote_adapter import RemoteBookmark
        self._direct_owner(owner)
        self._assert_legacy_retry_row(failure)
        from .legacy_retry_errors import LegacyRetryRowUnavailable
        if failure.work_type == 'novel':
            from .managed_novel_jobs import NovelJobIntent
            if (type(record) is not NovelJobIntent or record.work_id != failure.work_id
                    or not self._legacy_retry_author_matches(failure, record.author_id) or record.chapter_ids
                    or record.expected_relative_receipt is not None
                    or record.expected_receipt_sha256 is not None
                    or record.expected_source_sha256 is not None):
                raise LegacyRetryRowUnavailable('legacy failure novel identity changed')
            record.spec()
            with self._media_admission_lock:
                self._assert_media_capacity(self.novel_jobs.jobs, operation_id,
                                            'novel-export', record.target)
                return self.novel_jobs.enqueue_failed_retry(record, operation_id)
        from .ugoira_practical import UgoiraSelection
        if type(record) is UgoiraSelection:
            if (record.spec['work_id'] != failure.work_id or
                    not self._legacy_retry_author_matches(failure, record.spec['author_id'])):
                raise LegacyRetryRowUnavailable('legacy failure ugoira identity changed')
            return self.enqueue_ugoira_selection(record, operation_id, reuse_saved=True)
        if (not isinstance(record, RemoteBookmark) or record.remote_id != failure.work_id
                or not self._legacy_retry_author_matches(failure, record.author_id)
                or record.illustration_type not in (0, 1)):
            raise LegacyRetryRowUnavailable('legacy failure artwork identity changed')
        # Author-batch pins protect UI preview selections until accepted. A
        # legacy failed-list retry, however, has no multi-item preview: its
        # frozen DTO lives in the accepted SQLite intent immediately after
        # enqueue. Drop this *view-exclusive* temporary owner on both success
        # and failure; otherwise 3 filtered batches can strand >128 pins.
        try:
            (authorized,) = self.remember_managed_author_batch(owner, (record,))
            return self.enqueue_managed_download(authorized, operation_id, owner=owner)
        except ValueError as error:
            if str(error) == 'an earlier selection is still being processed':
                raise LegacyRetryRowUnavailable('earlier artwork selection still being processed') from None
            raise
        finally:
            self.release_managed_owner(owner)

    @property
    def data_mode(self):
        from .managed_novel_jobs import PinnedNovelSource
        if type(self.novel_fixture_source) is PinnedNovelSource:
            return "pixiv-readonly"
        if self.live_client is not None:
            return "pixiv-readonly"
        if self.library_repository is not None:
            return "library-readonly"
        return "profile" if self.profile_root is not None else "synthetic"

    async def refresh_library_snapshot_startup(
        self, *, priority_work_ids=None, priority_limit: int = 24
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Fast startup library publish: verify priority works now, return deferred work IDs."""
        if not self.library_refresh_available:
            return (), ()
        async with self._library_refresh_lock:
            if self.closing:
                raise RuntimeError("application services are closed")
            if self.managed_downloads is not None or getattr(self, '_native_saved_artworks', None) is not None:
                revision = self._managed_save_revision
                legacy_snapshot = self._legacy_library_snapshot
                if self.library_repository is not None:
                    legacy_snapshot, preview_urls = await asyncio.to_thread(
                        self._read_legacy_source, 'library_snapshot_with_previews')
                else:
                    preview_urls = _CURRENT_IMAGE_READER
                legacy_local = self._legacy_local_bookmarks
                snapshot, catalog, local, prepared, priority_ids, deferred_ids = await asyncio.to_thread(
                    self._read_managed_library_startup, legacy_snapshot, legacy_local,
                    priority_work_ids=priority_work_ids, priority_limit=priority_limit)
                if self.closing:
                    prepared[0].close()
                    raise RuntimeError("application services are closed")
                self._publish_managed_library(snapshot, catalog, local,
                    legacy_snapshot=legacy_snapshot, legacy_local=legacy_local,
                    records=self._remote_records, preview_urls=preview_urls, prepared=prepared)
                self._managed_library_revision = revision
                return tuple(priority_ids), tuple(deferred_ids)
        await self.refresh_library_snapshot()
        return (), ()

    async def refresh_library_snapshot(self, *, pending_only=False) -> LibrarySnapshot:
        if not self.library_refresh_available:
            return self.library_snapshot()
        async with self._library_refresh_lock:
            if self.closing:
                raise RuntimeError("application services are closed")
            if self.managed_downloads is not None or getattr(self, '_native_saved_artworks', None) is not None:
                if pending_only:
                    revision = self.settled_managed_save_revision()
                    if revision is None or revision == self._managed_library_revision:
                        return self.library
                else:
                    revision = self._managed_save_revision
                legacy_snapshot = self._legacy_library_snapshot
                if self.library_repository is not None:
                    legacy_snapshot, preview_urls = await asyncio.to_thread(self._read_legacy_source, 'library_snapshot_with_previews')
                else:
                    preview_urls = _CURRENT_IMAGE_READER
                legacy_local = self._legacy_local_bookmarks
                snapshot, catalog, local, prepared = await asyncio.to_thread(
                    self._read_managed_library, legacy_snapshot, legacy_local,
                    refresh_retained=not pending_only)
                if self.closing:
                    prepared[0].close()
                    raise RuntimeError("application services are closed")
                self._publish_managed_library(snapshot, catalog, local,
                    legacy_snapshot=legacy_snapshot, legacy_local=legacy_local,
                    records=self._remote_records, preview_urls=preview_urls, prepared=prepared)
                # A completion during the disk read still needs a later refresh.
                self._managed_library_revision = revision
                return self.library
            snapshot, preview_urls = await asyncio.to_thread(self._read_legacy_source, 'library_snapshot_with_previews')
            if self.closing:
                raise RuntimeError("application services are closed")
            self._validate_library_ids(snapshot)
            self._publish_images(snapshot, self._remote_records, preview_urls=preview_urls)
            self.library = snapshot
            self._legacy_library_snapshot = snapshot
            return snapshot

    def viewer_bookmark_state(self, account, kind, target):
        from .account_followup import sync_is_due
        snapshot = self._viewer_bookmark_sync
        if snapshot is None or self.bookmark_cache_failed:
            return None
        reader, owner, stamp, ids = snapshot
        if (reader is not self.live_client or account != owner or
                getattr(reader, '_verified_identity', None) != owner or sync_is_due(stamp)):
            return None
        return (kind, target) in ids

    def bookmark_remote_snapshot(self):
        """Return the published bookmark list, without initiating a refresh."""
        if self.closing:
            raise RuntimeError("application services are closed")
        return self._cached_remote_bookmarks

    def bookmark_snapshot_token(self):
        """Identify the published snapshot without exposing an account identifier."""
        return getattr(self, '_bookmark_snapshot_token', None)

    def bookmark_persistence_confirmed(self, token):
        """Confirm that this snapshot still has the recorded cache revision."""
        store = self._bookmark_cache_store
        if (token is None or token is not getattr(self, '_bookmark_persisted_token', None) or store is None
                or store is not getattr(self, '_bookmark_persisted_store', None)):
            return False
        try:
            return store.revision() == getattr(self, '_bookmark_persisted_revision', None)
        except Exception:
            return False

    def _set_bookmark_display_scope(self, scope):
        with self._bookmark_display_lock:
            self._bookmark_display_scope = scope
            self._bookmark_display_token = self._bookmark_snapshot_token
            self._bookmark_display_records = None
            self._bookmark_display_queued.clear()
            self.bookmark_display_page_persist_failed = False

    def persist_displayed_bookmark_rows(self, token, work_ids):
        """Schedule the normal active page's metadata once, not unseen rows or images."""
        if self.closing or not work_ids:
            return
        from concurrent.futures import ThreadPoolExecutor
        with self._bookmark_display_lock:
            scope = self._bookmark_display_scope
            store = self._bookmark_cache_store
            stamp = self.bookmark_cache_fetched_at
            if (self.closing or token is None or scope is None or store is None
                    or token is not self._bookmark_display_token or token is not self._bookmark_snapshot_token
                    or stamp is None or self.bookmark_snapshot_is_partial):
                return

            def current():
                if (self._bookmark_cache_store is not store or token is not self._bookmark_snapshot_token
                        or scope is not self._bookmark_display_scope or self.bookmark_cache_fetched_at != stamp):
                    return False
                try:
                    scope.verify_current(self)
                except AccountMismatch:
                    return False
                return True

            if not current():
                return
            if self._bookmark_display_records is None:
                self._bookmark_display_records = {
                    record.work_id: (index, record) for index, record in enumerate(self._remote_records)
                }
            records = self._bookmark_display_records
            eligible = tuple(wid for wid in dict.fromkeys(work_ids)
                             if wid in records and wid not in self._bookmark_display_queued)
            if not eligible:
                return
            rows = tuple(records[wid] for wid in eligible)

            def write_page():
                try:
                    ok = store.write_displayed(scope.account_id, stamp, rows, current=current)
                except Exception:
                    ok = False
                    _LOG.warning('displayed bookmark page persistence unverified')
                with self._bookmark_display_lock:
                    if token is self._bookmark_display_token and not ok:
                        self._bookmark_display_queued.difference_update(eligible)
                        self.bookmark_display_page_persist_failed = True

            if self._bookmark_display_worker is None:
                self._bookmark_display_worker = ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix='pv-bookmark-list-pages')
            self._bookmark_display_queued.update(eligible)
            self._bookmark_display_worker.submit(write_page)

    def bookmark_auto_refresh_enabled(self):
        if self.preferences is None or _automatic_requests_deferred(self):
            return False
        try:
            return self.preferences.get_setting('bookmark_auto_refresh', '1') == '1'
        except Exception:
            return False

    def bookmark_local_snapshot(self):
        """Downloaded badge fixtures are separate from remote bookmarks."""
        if self.closing:
            raise RuntimeError("application services are closed")
        return self._cached_local_bookmarks

    async def restore_bookmark_cache(self, *, verified_only=False):
        """Restore same-owner disk data; startup may only use an existing verified account."""
        from .bookmark_state import report_bookmark_refresh
        from .request_policy import request_checkpoint

        store = self._bookmark_cache_store
        reader = self.live_client
        if store is None or reader is None or self.closing:
            return False
        scope = None
        if verified_only:
            try:
                scope = AccountScope(getattr(reader, '_verified_identity', None), reader)
                scope.verify_current(self)
            except AccountMismatch:
                return False

        def current():
            if (self.closing or self.live_client is not reader
                    or self._bookmark_cache_store is not store or not self.bookmark_auto_refresh_enabled()):
                return False
            if scope is not None:
                try:
                    scope.verify_current(self)
                except AccountMismatch:
                    return False
                if self.save_exports is not None and self.save_exports.account not in (None, scope.account_id):
                    return False
            return True

        def already_restored():
            if (self._bookmark_restored_reader is not reader or self._bookmark_restored_identity is None
                    or getattr(reader, '_verified_identity', None) != self._bookmark_restored_identity):
                return False
            if not verified_only:
                return True
            prior = self._bookmark_restored_scope
            return (prior is not None and prior.epoch == scope.epoch
                    and self._bookmark_restored_token is self._bookmark_snapshot_token)

        def retire_failed_store():
            self.bookmark_cache_persist_failed = True
            self._bookmark_restore_attempted = True
            store.close()
            self._bookmark_cache_store = None
            return False

        if not current():
            return False
        if already_restored():
            return True
        async with self._library_refresh_lock:
            if not current():
                return False
            if already_restored():
                return True
            if verified_only:
                early_key = (id(store), id(reader), scope.account_id, scope.epoch)
                if self._bookmark_early_miss_key == early_key or self._bookmark_refresh_publication is not None:
                    return False
            elif self._bookmark_restore_attempted:
                return False

            if not verified_only:
                account = getattr(reader, '_verified_identity', None)
                identity_known = (isinstance(account, str)
                                  and re.fullmatch(r'[1-9][0-9]{0,19}', account) is not None)
                try:
                    has_snapshot = (store.has_snapshot() or (
                        store.has_displayed(account) if identity_known else store.has_displayed_snapshot()))
                except Exception:
                    return retire_failed_store()
                if not has_snapshot:
                    self._bookmark_restore_attempted = True
                    return False

                def checkpoint():
                    if not current():
                        raise RuntimeError('bookmark reader changed or cache restore disabled')

                def verify():
                    with request_scope(checkpoint=checkpoint, wait_for_local_read_gate=True):
                        checkpoint()
                        if self.managed_network_stop is not None:
                            check_read_gate(self.managed_network_stop.require_allowed, ensure_open=checkpoint)
                        if getattr(reader, '_launch_identity_lock', None) is not None:
                            return reader.require_identity()
                        return reader.verify_identity()

                if not identity_known:
                    # The ordinary ready path keeps its existing protected
                    # identity check when only a displayed snapshot survives.
                    # Presence alone never authorizes reading its private rows.
                    report_bookmark_refresh('identity')
                    account = await asyncio.to_thread(verify)
                scope = AccountScope(account, reader)
            account = scope.account_id
            request_checkpoint()
            if not current():
                if verified_only:
                    return False
                if self.save_exports is not None and self.save_exports.account not in (None, account):
                    raise RuntimeError('bookmark export account differs')
                raise RuntimeError('bookmark reader changed')
            try:
                def read_with_revision():
                    try:
                        before = store.revision()
                    except Exception:
                        before = None
                    try:
                        value = store.read(account)
                    except (ValueError, sqlite3.DatabaseError):
                        partial = store.read_displayed(account)
                        if partial is None:
                            raise
                        rows, stamp = partial
                        return (tuple(record for _, record in rows), stamp), None, True
                    try:
                        after = store.revision()
                    except Exception:
                        after = None
                    if value is None:
                        partial = store.read_displayed(account)
                        if partial is not None:
                            rows, stamp = partial
                            return (tuple(record for _, record in rows), stamp), None, True
                    return value, after if before is not None and before == after else None, False
                report_bookmark_refresh('saved')
                stored, stored_revision, partial = await asyncio.to_thread(read_with_revision)
            except Exception:
                if not current():
                    return False
                if verified_only:
                    self._bookmark_early_miss_key = early_key
                    return False
                return retire_failed_store()
            request_checkpoint()
            if not current():
                if verified_only:
                    return False
                raise RuntimeError('bookmark reader changed')
            if verified_only and stored is not None and stored_revision is None and not partial:
                # Startup may only publish a stable durable snapshot.
                return False
            if stored is None and verified_only:
                # Do not consume a ready-path restore or a future verified
                # identity/epoch merely because this startup cache did not match.
                self._bookmark_early_miss_key = early_key
                return False
            self._bookmark_restore_attempted = True
            if stored is None:
                return False
            records, stamp = stored
            self._publish_images(self.library, records, reader=reader)
            # Background projections read completeness and records together.
            with self._managed_target_lock:
                self.bookmark_snapshot_is_partial = partial
                self._remote_records = records
            self._cached_remote_bookmarks = tuple(record.as_artwork() for record in records)
            self._bookmark_snapshot_token = object()
            if stored_revision is not None:
                self._bookmark_persisted_token = self._bookmark_snapshot_token
                self._bookmark_persisted_revision = stored_revision
                self._bookmark_persisted_store = store
            self.bookmark_cache_fetched_at = stamp
            self.bookmark_cache_failed = False
            self._bookmark_restored_reader = reader
            self._bookmark_restored_identity = account
            self._bookmark_restored_scope = scope
            self._bookmark_restored_token = self._bookmark_snapshot_token
            self._set_bookmark_display_scope(scope)
            return True

    async def refresh_bookmark_cache(self, *, automatic=False, expected_account=None, return_account=False,
                                     return_batch_input=False, _verified_scope=None, _checkpoint=None, _progress=None,
                                     _batch_routes=None):
        """Restore the saved list on open, or fetch complete routes on request."""
        if _batch_routes and not return_batch_input:
            raise ValueError('scoped bookmark read requires a batch')
        if automatic:
            if (expected_account is not None or return_account or return_batch_input
                    or _verified_scope is not None or _checkpoint is not None or _progress is not None):
                raise ValueError('automatic bookmark restore only accepts a view snapshot')
            # A stale or missing list is not permission to enumerate every
            # remote route. Restoring durable data still checks its owner.
            if self.bookmark_remote_snapshot() is None:
                await self.restore_bookmark_cache()
            return self.bookmark_remote_snapshot(), self.bookmark_local_snapshot()
        return await self._refresh_bookmark_cache(
            expected_account=expected_account, return_account=return_account,
            return_batch_input=return_batch_input, _verified_scope=_verified_scope, _checkpoint=_checkpoint,
            _progress=_progress, _batch_routes=_batch_routes)

    async def _refresh_bookmark_cache(self, *, expected_account=None, return_account=False,
                                      return_batch_input=False, _verified_scope=None, _checkpoint=None, _progress=None,
                                      _batch_routes=None, _explicit_progress=False):
        from .batch_engine import BookmarkRunInput
        from .bookmark_state import report_bookmark_refresh
        def progress(stage):
            report_bookmark_refresh(stage)
            if _progress is not None:
                _LOG.warning('bookmark refresh stage=%s', stage)
                _progress(stage)
        def lock_waiting(waiting):
            callback = getattr(_checkpoint, 'lock_waiting', None)
            if callback is not None:
                callback(waiting)
        progress('lock')
        if expected_account is not None and self.live_client is None:
            from .batch_engine import RunNeedsConfirmation
            raise RunNeedsConfirmation()
        if self.library_repository is None and self.live_client is None:
            if return_batch_input:
                return BookmarkRunInput(None, self.bookmark_download_candidates())
            snapshots = self.bookmark_remote_snapshot(), self.bookmark_local_snapshot()
            return (*snapshots, None) if return_account else snapshots
        lock_waiting(True)
        async with self._library_refresh_lock:
            lock_waiting(False)
            if self.closing:
                raise RuntimeError("application services are closed")
            cache_store = self._bookmark_cache_store
            try:
                cache_revision = await asyncio.to_thread(cache_store.revision) if cache_store is not None else None
            except Exception:
                self.bookmark_cache_persist_failed = True
                cache_store.close()
                self._bookmark_cache_store = cache_store = None
                cache_revision = None
            if _checkpoint is not None:
                _checkpoint()
            if self.closing:
                raise RuntimeError('application services are closed')
            self._bookmark_refresh_sequence += 1
            sequence = self._bookmark_refresh_sequence
            reader = self.live_client
            exports = self.save_exports
            repository = self.library_repository
        account = None
        read_scope = None
        list_lease = None
        mismatch = AccountMismatch() if expected_account is not None else None

        from .request_policy import request_checkpoint

        def check_current_read():
            request_checkpoint()
            if _checkpoint is not None:
                _checkpoint()
            if self.closing or self.live_client is not reader:
                raise RuntimeError('bookmark reader changed')
            if self.library_repository is not repository:
                raise RuntimeError('bookmark repository changed')
            if reader is None:
                return
            if getattr(reader, '_closed', False):
                raise RuntimeError('bookmark reader closed')
            if exports is not self.save_exports:
                raise RuntimeError('bookmark export owner changed')
            if account is not None:
                if type(account) is not str or re.fullmatch(r'[1-9][0-9]{0,19}', account) is None:
                    raise RuntimeError('bookmark account verification changed')
                read_scope.verify_current(self, error=mismatch)
                if list_lease is not None:
                    list_lease.check()
            if exports is not None:
                # Real LivePixivReadClient always has this cache scalar.
                # Injected read clients may express the same verified
                # contract only through verify_identity's return value.
                if (type(account) is not str or
                        re.fullmatch(r'[1-9][0-9]{0,19}', account) is None):
                    raise RuntimeError('bookmark account verification changed')
                if exports.account is not None:
                    require_same_account(exports.account, account)

        if reader is not None:
            from .bookmark_remote_adapter import fetch_all_bookmarks

            verified_account = None
            if _verified_scope is not None:
                require_same_account(expected_account, _verified_scope.verify_current(self))
                verified_account = _verified_scope.account_id

            def read_all():
                from .request_policy import request_scope, explicit_gate_wait, bookmark_page_scope
                from .pixiv_read_client import read_deadline_scope
                from contextlib import nullcontext
                def refresh_checkpoint():
                    if self.closing or self.live_client is not reader or getattr(reader, '_closed', False):
                        raise RuntimeError('bookmark reader changed')
                    if _checkpoint is not None:
                        _checkpoint()
                deadline = getattr(_checkpoint, 'deadline', None)
                page_progress = getattr(_checkpoint, 'page_progress', None)
                with (request_scope(checkpoint=refresh_checkpoint, wait_for_local_read_gate=True),
                      read_deadline_scope(deadline) if deadline is not None else nullcontext(),
                      explicit_gate_wait() if _checkpoint is not None and not return_batch_input else nullcontext(),
                      bookmark_page_scope(page_progress) if page_progress is not None else nullcontext()):
                    refresh_checkpoint()
                    return read_bookmarks(refresh_checkpoint)

            def read_bookmarks(refresh_checkpoint):
                progress('identity')
                if self.managed_network_stop is not None:
                    check_read_gate(self.managed_network_stop.require_allowed, ensure_open=refresh_checkpoint,
                                    explicit=_checkpoint is not None)
                identity = verified_account or reader.verify_identity()
                if expected_account is not None:
                    require_same_account(expected_account, identity, error=mismatch)
                read_scope = _verified_scope or AccountScope(identity, reader)
                read_scope.verify_current(self, error=mismatch)
                from contextlib import nullcontext
                from .pixiv_read_client import _reuse_list_identity

                capture = getattr(reader, 'capture_bookmark_ids', None)
                # Both explicit refresh UIs keep their fresh outer proof.
                # Scoped batches/resume still use their independent route checks.
                listing = (_reuse_list_identity(reader, self, identity, 'bookmark')
                           if expected_account is None and _verified_scope is None and
                           not return_batch_input and (_explicit_progress or
                                                        (_checkpoint is None and _progress is None))
                           else nullcontext())
                with listing as verify, (capture() if callable(capture) else nullcontext()) as ids:
                    progress('network')
                    result = fetch_all_bookmarks(reader, identity, **(_batch_routes or {}))
                if not result.ok:
                    for failure in result.failures:
                        _LOG.warning('bookmark refresh stage=network type=%s', failure.error_type)
                    raise RuntimeError("bookmark routes incomplete")
                return result.records, read_scope, frozenset(ids) if ids is not None else None, verify

            if not _batch_routes:
                self._viewer_bookmark_sync = None
            # Initial and resumed saves both arrive here, including loop
            # handoffs whose submitting thread has no request context.
            if return_batch_input:
                records, read_scope, bookmark_ids, list_lease = await self._run_save_read(reader, read_all)
            else:
                records, read_scope, bookmark_ids, list_lease = await asyncio.to_thread(read_all)
            account = read_scope.account_id
            check_current_read()
            if _batch_routes:
                # A selected subset is complete for this run only. Do not
                # publish it over the full library, disk cache or bookmark IDs.
                if exports is not None:
                    with exports.verified_account_binding(account):
                        check_current_read()
                return BookmarkRunInput(read_scope, records, scoped=True)
            remote = tuple(record.as_artwork() for record in records)
        else:
            records, local = await asyncio.to_thread(self._read_legacy_source, 'bookmark_bundle')
            remote = None if records is None else tuple(record.as_artwork() for record in records)
        check_current_read()
        if remote is None:
            raise RuntimeError("bookmark cache unavailable")

        prepared = None
        catalog = None
        adopted = False
        try:
            lock_waiting(True)
            async with self._library_refresh_lock:
                lock_waiting(False)
                check_current_read()
                previous = self._bookmark_refresh_publication
                if previous is not None:
                    previous_sequence, previous_scope, previous_token = previous
                    same_owner = (read_scope is previous_scope or
                                  (read_scope is not None and previous_scope is not None
                                   and read_scope.reader is previous_scope.reader
                                   and read_scope.account_id == previous_scope.account_id
                                   and read_scope.epoch == previous_scope.epoch))
                    if same_owner and previous_token is self._bookmark_snapshot_token:
                        if previous_sequence > sequence:
                            if return_batch_input:
                                return BookmarkRunInput(read_scope, self._remote_records)
                            snapshots = self.bookmark_remote_snapshot(), self.bookmark_local_snapshot()
                            return (*snapshots, account) if return_account else snapshots
                        if (cache_store is getattr(self, '_bookmark_persisted_store', None)
                                and previous_token is getattr(self, '_bookmark_persisted_token', None)):
                            cache_revision = self._bookmark_persisted_revision

                # Read the current local inputs after any concurrent library
                # reload. The Pixiv GETs have already completed outside this lock.
                if reader is not None:
                    progress('local')
                    local = self._cached_local_bookmarks
                    if repository is not None:
                        local = await asyncio.to_thread(self._read_legacy_source, 'local_bookmark_snapshot')
                if self.managed_downloads is not None:
                    progress('catalog')
                    managed_revision = self._managed_save_revision
                    prepared = await asyncio.to_thread(self._build_managed_library, refresh_retained=False)
                    catalog = prepared[1]
                if list_lease is not None:
                    await asyncio.to_thread(list_lease.verify_selection)
                check_current_read()
                from contextlib import nullcontext
                # The final guarded entry is the admission point for this
                # complete read. No network or await runs under this fence.
                # Later independent authentication/close cannot retrospectively
                # reject a registry version that was already published/pruned.
                # Publication failure still leaves the account unbound.
                binding = (exports.verified_account_binding(account)
                           if exports is not None and reader is not None
                           else nullcontext())
                with binding:
                    progress('publish')
                    check_current_read()
                    if prepared is not None:
                        managed_snapshot, catalog, managed_local = prepared
                        self._publish_managed_library(managed_snapshot, catalog, managed_local,
                            legacy_snapshot=self._legacy_library_snapshot,
                            legacy_local=local if self.library_repository is not None else (),
                            records=records or (), reader=reader)
                        self._managed_library_revision = managed_revision
                        adopted = True
                        local = self._cached_local_bookmarks
                    else:
                        self._publish_images(self.library, records or (), reader=reader)
                        if self.library_repository is not None:
                            self._legacy_local_bookmarks = tuple(local)
                    self._cached_remote_bookmarks = remote
                    self._bookmark_snapshot_token = object()
                    self._bookmark_refresh_publication = (sequence, read_scope, self._bookmark_snapshot_token)
                    self._cached_local_bookmarks = local
                    with self._managed_target_lock:
                        self.bookmark_snapshot_is_partial = False
                        self._remote_records = records or ()
                    self.bookmark_cache_failed = False
                    if reader is not None:
                        self._bookmark_restore_attempted = True
                        from datetime import datetime
                        stamp = datetime.now().isoformat()
                        if cache_store is not None and cache_store is self._bookmark_cache_store:
                            try:
                                progress('cache')
                                written = cache_store.write(account, stamp, records,
                                    expected_revision=cache_revision)
                                self.bookmark_cache_persist_failed = not written
                                if written and type(cache_revision) is int:
                                    self._bookmark_persisted_token = self._bookmark_snapshot_token
                                    self._bookmark_persisted_revision = cache_revision + 1
                                    self._bookmark_persisted_store = self._bookmark_cache_store
                            except Exception:
                                self.bookmark_cache_persist_failed = True
                        self.bookmark_cache_fetched_at = stamp
                        self._set_bookmark_display_scope(read_scope)
                        if bookmark_ids is not None:
                            self._viewer_bookmark_sync = (reader, account, stamp, bookmark_ids)
        except BaseException:
            if catalog is not None and not adopted:
                catalog.close()
            raise
        if return_batch_input:
            return BookmarkRunInput(read_scope, tuple(records or ()))
        return (remote, local, account) if return_account else (remote, local)

    async def refresh_bookmark_cache_with_progress(self, *, checkpoint, progress):
        return await self._refresh_bookmark_cache(_checkpoint=checkpoint, _progress=progress,
                                                  _explicit_progress=True)

    def begin_vault_shutdown(self):
        if 'external_vault' in self._borrowed_save_sidecars:
            return
        begin=getattr(self.external_vault,'begin_shutdown',None)
        if callable(begin):begin()

    def close(self) -> None:
        self.begin_vault_shutdown()
        with self._close_lock:
            if self.closed and self._visual_retiring is not None:
                with self._visual_lock:
                    self._retire_visual_worker(require_complete=False)
            if not self.closed:
                # The same lifecycle lock guards enable-vs-close. Once close
                # marks `closing`, no new runner can be published.
                with self._managed_scheduler_lock:
                    self.closing = True
                # Publish every cooperative cancellation signal before
                # joining any one worker. If CUDA/model shutdown times out,
                # leave owned resources open, but do not strand the unrelated
                # scheduler, discovery, export or metadata workers running.
                self._similarity_stop.set()
                # Discovery's prediction can hold the tagger lock needed by backfill.
                tag_worker = getattr(self.discovery, 'local_tag_view', None)
                if tag_worker is not None:
                    tag_worker.request_stop()
                self._startup_discovery_stop.set()
                self._legacy_export_stop.set()
                self._scheduler_cancel_event.set()
                self._metadata_cancel_event.set()
                author_storage = getattr(self.managed_downloads, 'author_storage', None)
                if author_storage is not None:
                    author_storage.begin_post_save_zip_shutdown()
                with self._visual_lock:
                    self._detach_visual_worker()
                runtime_error = None
                try:
                    # Retire thumbnails before their readers, catalog, and STOP
                    # owners can be closed or reused by a replacement service.
                    self.images.close_thumbnail_prefetch()
                    if self._similarity_worker is not None:
                        self._similarity_worker.stop(timeout=150.0)
                    # 自動後埋めの待機スレッドも、台帳・通信路を閉じる前に畳む。
                    if self._metadata_auto is not None:
                        self._metadata_auto.stop(timeout=150.0)
                    # A synchronous close waits for action workers (including
                    # local follow commits) without depending on the UI loop.
                    self._close_pixiv_actions()
                    if self.managed_schedule_runner is not None:
                        # No provider/SQLite resource may close while its GET
                        # dispatch worker still uses it. A bounded network read
                        # may legally outlive the runner's short stop timeout.
                        self.managed_schedule_runner.stop(timeout=150.0)
                except Exception as error:
                    runtime_error = error

                visual_error = None
                try:
                    with self._visual_lock:
                        self._retire_visual_worker(require_complete=False)
                except Exception as error:
                    visual_error = error

                if runtime_error is None:
                    if self._visual_catalog_lock.acquire(blocking=False):
                        self._visual_catalog_lock.release()
                    else:
                        runtime_error = RuntimeError('visual saved catalog shutdown unverified')
                if runtime_error is None:
                    try:
                        # Manual dispatch and the timer share this barrier. Do not
                        # close JobService/CAS/HTTP while either still uses them.
                        from .managed_scheduler import reserve_scheduler_dispatch
                        with reserve_scheduler_dispatch(self, shutdown=True):
                            # Metadata GET is bounded by the explicit Pixiv transport;
                            # never close its client/ledger while a request is active.
                            with self._metadata_run_lock:
                                with self._viewer_page_lock:
                                    with self._legacy_export_lock:
                                        self._close_resources()
                    except Exception as error:
                        runtime_error = error

                if visual_error is not None and runtime_error is not None:
                    raise ExceptionGroup('application shutdown unverified', [visual_error, runtime_error])
                if runtime_error is not None:
                    raise runtime_error
                if visual_error is not None:
                    raise visual_error

    def _drain_scheduler_confirmation(self):
        lock = self._scheduler_confirmation_lock
        if not lock.acquire(timeout=_SCHEDULER_CONFIRMATION_DRAIN_SECONDS):
            _LOG.error('scheduler confirmation shutdown unverified')
            return False
        lock.release()
        return True

    def _close_pixiv_actions(self):
        with self._pixiv_actions_lock:
            actions = self._pixiv_actions_owner or self.pixiv_actions
        if actions is None:
            return
        try:
            stopped = actions.close()
            if stopped is not True or actions.shutdown_unverified:
                raise RuntimeError()
        except Exception:
            # Retain the shared reader/store and action ledger so a later
            # close can finish draining. Never close borrowed owners first.
            self.closed = False
            raise RuntimeError('Pixiv action shutdown unverified') from None
        with self._pixiv_actions_lock:
            self.pixiv_actions = None
            self._pixiv_actions_owner = None

    def _close_resources(self):
        if self.batch_runs is not None and not self.batch_runs._shutdown(60.0):
            # The batch worker borrows the following store and job queues.
            raise RuntimeError('batch run shutdown unverified')
        with self._failure_actions_lock:
            if self._failure_record_actions is not None:
                self._failure_record_actions.close()
                self._failure_record_actions = None
        if self._owned_legacy_capacity_cache is not None:
            self._owned_legacy_capacity_cache.close()
            self._owned_legacy_capacity_cache = None
        with self._bookmark_display_lock:
            display_page_writer = self._bookmark_display_worker
            self._bookmark_display_worker = None
        if display_page_writer is not None:
            display_page_writer.shutdown(wait=True)
        if self._bookmark_cache_store is not None:
            self._bookmark_cache_store.close()
            self._bookmark_cache_store = None
        if self.save_exports is not None:self.save_exports.close()
        if self._unread_executor is not None:
            self._unread_executor.shutdown(wait=True, cancel_futures=False)
            self._unread_executor = None
        if self._unread_ledger is not None:
            self._unread_ledger.close()
            self._unread_ledger = self._unread_coordinator = None
        with self._saved_tag_lock:
            backfill = self._saved_tag_backfill
        # Executor shutdown joins the thread running _saved_tag_finished,
        # which needs _saved_tag_lock. Keep its store open through the join.
        if backfill is not None:
            backfill.close()
        with self._saved_tag_lock:
            self._saved_tag_backfill = None
            if self._saved_tag_store is not None:
                self._saved_tag_store.close()
                self._saved_tag_store = None
        if self.extension_bridge is not None:self.extension_bridge.close()
        if self.extension_commands is not None:self.extension_commands.close(timeout=150.0)
        # Fence concurrent metadata configuration before the storage provider
        # or shared Pixiv client is closed.
        with self._managed_metadata_lock:
            if self.managed_metadata is not None:
                self.managed_metadata.close()
                self.managed_metadata = None
        # Accepted jobs outlive views; join the worker before closing the
        # image provider it may still be using.
        if self.similarity_source is not None:
            self.similarity_source.close()
        with self._similarity_run_lock:
            if self._egara_inference is not None:
                self._egara_inference.close()
                self._egara_inference = None
            if self._similarity_legacy_inputs is not None:
                self._similarity_legacy_inputs.close()
                self._similarity_legacy_inputs = None
            if self.similarity_index is not None:
                self.similarity_index.close()
                self.similarity_index = None
        if self.duplicate_inspection is not None:
            self.duplicate_inspection.close()
        elif self.legacy_quarantine is not None:
            self.legacy_quarantine.close()
        if self.recommendations is not None and 'recommendations' not in self._borrowed_save_sidecars:
            self.recommendations.close()
        if self.discovery is not None:
            self.discovery.close()
        if self.batch_run_ledger is not None:
            self.batch_run_ledger.close()
        if self.local_tagger is not None:
            self.local_tagger.close()
        vault_shutdown_error = None
        if self.external_vault is not None and 'external_vault' not in self._borrowed_save_sidecars:
            try:
                self.external_vault.close()
            except Exception as error:
                # The Vault owns an independent transport and writer lease.
                # Never report its unverified shutdown as success, but do not
                # strand the managed jobs, media, SQLite and Pixiv reader that
                # are owned independently by the application either.
                vault_shutdown_error = error
        if self.premium_authorization is not None and 'external_vault' not in self._borrowed_save_sidecars:
            self.premium_authorization.close()
        if self.novel_jobs is not None:
            self.novel_jobs.close(timeout=150.0)
        if self.ugoira is not None:
            self.ugoira.close(timeout=150.0)
        if self.static_jobs is not None:
            self.static_jobs.close(timeout=150.0)
        elif self.novel_jobs is None and self.ugoira is None and self.jobs is not None:
            self.jobs.close(timeout=150.0)
        if self.author_media is not None:
            self.author_media.close()
        if self.download_writer is not None:
            self.download_writer.close()
        if self.managed_downloads is not None:
            if self.legacy_zip_exporter is not None:
                self.legacy_zip_exporter.close()
            author_storage = getattr(self.managed_downloads, 'author_storage', None)
            if author_storage is not None:
                author_storage.close_post_save_zip_check()
            self.managed_downloads.close()
        if self.legacy_author_bridge is not None:
            self.legacy_author_bridge.close()
        try:
            if self.learning is not None:
                self.learning.close()
        finally:
            self.images.close()
            if self.library_repository is not None:
                self.library_repository.close()
            # The action, scheduler and download workers have stopped. Only
            # now can we revoke their shared reader and drain confirmation.
            if self.live_client is not None:
                self.live_client.close()
            confirmation_stopped = self._drain_scheduler_confirmation()
            # A late confirmation cannot touch these ledgers: its final
            # lifecycle check rejects it while closing.
            if self.following_sync is not None and 'following_sync' not in self._borrowed_save_sidecars:
                self.following_sync.close()
            if self._public_images is not None:
                self._public_images.close()
            if self.managed_scheduler is not None:
                self.managed_scheduler.close()
            if self.tray is not None:
                self.tray.close()
            if self.notifications is not None:
                self.notifications.close()
            if self.preferences is not None:
                self.preferences.close()
            if self.shared_image_cache is not None:
                self.shared_image_cache.close()
            if self._legacy_copy_owner is not None:
                self._legacy_copy_owner.close()
                self._legacy_copy_owner = None
            lease = getattr(self, '_native_save_lease', None)
            if lease is not None:
                lease.close()
            self.closed = True
        if vault_shutdown_error is not None:
            raise vault_shutdown_error
        if not confirmation_stopped:
            raise RuntimeError('scheduler confirmation shutdown unverified')
        # Native shutdown can exit before the next lease maintenance tick.
        # Never evict a session or interrupt another owner's active work.
        from .gpu_arbiter import DEFAULT_GPU_ARBITER
        DEFAULT_GPU_ARBITER.return_unused_shared_lease()

    def clear_shared_image_cache(self):
        """Clear the owned cache and record only the confirmed outcome."""
        from .shared_events import emit_shared
        try:
            count = self.shared_image_cache.clear()
        except Exception:
            emit_shared(self, '画像キャッシュを削除できませんでした。', level='error')
            raise
        emit_shared(self, f'画像のキャッシュを削除しました ({count}件)', level='success')
        return count

    def scheduler_favourite_authors(self, *, ledger=None, displayed_owner=None, include_owner=False):
        """Read all local stars for the currently verified account."""
        from .managed_scheduler import ScheduleAccountError, _require_managed_network_allowed
        store = self.following_sync
        reader = self.live_client
        if self.closing or store is None or reader is None:
            raise RuntimeError('favourite author source unavailable')
        if displayed_owner is not None:
            displayed_owner.verify_current()
        _require_managed_network_allowed(self)
        account = reader.verify_identity()
        if displayed_owner is not None:
            require_same_account(displayed_owner.account_id, account)
        ledger = ledger if ledger is not None else getattr(self, 'managed_scheduler', None)
        bound = getattr(ledger, '_bound_account', lambda: None)()
        mismatch = ScheduleAccountError('mismatch')
        if bound is not None:
            require_same_account(bound, account, error=mismatch)
        require_current_account(self, reader, account, error=mismatch)
        guarded = getattr(ledger, '_account_guard', False)
        owner = displayed_owner
        if guarded and owner is None:
            if bound is None:
                owner = ledger.capture_owner(self, account_id=account)
            elif include_owner:
                owner = _scheduler_output_owner(ledger, self, account)
        snapshot = store.snapshot(account)
        require_same_account(account, snapshot.account_id, error=mismatch)
        require_current_account(self, reader, account, error=mismatch)
        if self.closing or self.following_sync is not store:
            raise RuntimeError('favourite author source unavailable')
        if ledger is not None and bound is None:
            scope = owner if guarded else AccountScope(account, reader)
            ledger.bind_account(account, scope=scope)
        authors = tuple(row.user_id for row in snapshot.authors if row.is_favorite)
        return (authors, owner) if include_owner else authors

    def enable_managed_scheduler(self):
        """Explicit opt-in, after managed-only application resources exist."""
        with self._close_lock, self._managed_scheduler_lock:
            if self.closing or self.managed_downloads is None or self.live_client is None:
                raise RuntimeError('isolated managed Pixiv mode is required')
            if self.managed_scheduler is None:
                from .managed_scheduler import (
                    ManagedScheduler, ManagedScheduleRunner, ScheduleAccountError, ScheduleRestartRequired,
                    legacy_schedule_preferences, reserve_scheduler_dispatch, submit_author_batch)
                from .managed_network_stop_gate import ManagedNetworkGateBusy, ManagedNetworkStopped
                settings = ApplicationServices._legacy_preference_values(
                    self, ('auto_check_interval_hours', 'check_on_startup'))
                if getattr(self, 'profile_root', None) is not None and self.preferences is not None:
                    local = self.preferences.snapshot().values
                    settings.update({key: local[key] for key in ('auto_check_interval_hours', 'check_on_startup')
                                     if key in local})
                defaults = legacy_schedule_preferences(settings)
                options = {'legacy_defaults': defaults} if defaults is not None else {}
                ledger = ManagedScheduler(self.managed_downloads.root, **options)
                attach = getattr(ledger, 'attach_favourites', None)
                book_factory = getattr(self, 'favourite_book', None)
                if attach is not None and book_factory is not None:
                    attach(book_factory(scheduler=ledger))
                if getattr(self, 'author_media', None) is not None and getattr(self, 'batch_runs', None) is None:
                    try:
                        # The timer and 「今すぐチェック」 run on the same engine as the screen.
                        self._provision_batch_runs()
                    except Exception:
                        pass  # keep the queue handoff below rather than refuse the schedule

                def dispatch(slot, cancellation):
                    phase = '取得停止ゲートと☆一覧の確認'
                    guarded = getattr(ledger, '_account_guard', False)
                    first_busy = None
                    try:
                        for attempt in range(2):
                            if cancellation.is_set() or self.closing:
                                if first_busy is not None:
                                    raise first_busy
                                return
                            with reserve_scheduler_dispatch(self):
                                if cancellation.is_set() or self.closing:
                                    if first_busy is not None:
                                        raise first_busy
                                    return
                                if (_automatic_requests_deferred(self)
                                        or ApplicationServices.scheduler_cookie_restart_required(self)):
                                    raise ScheduleRestartRequired()
                                owner = None
                                try:
                                    if guarded:
                                        authors, owner = self.scheduler_favourite_authors(ledger=ledger, include_owner=True)
                                    elif book_factory is not None:
                                        authors = self.scheduler_favourite_authors(ledger=ledger)
                                    else:
                                        authors = self.scheduler_favourite_authors()
                                except ManagedNetworkGateBusy as error:
                                    if attempt or not guarded:
                                        raise
                                    first_busy = error
                                else:
                                    phase = '☆一覧の反映'
                                    ledger._sync_favourites(authors)
                                    phase = 'チェック開始ログの記録'
                                    if authors and not cancellation.is_set() and not self.closing:
                                        _append_scheduler_output(self.shared_log, ledger,
                                            f'☆ お気に入り自動チェックを開始します ({len(authors)}人の作者)', owner=owner)
                                    phase = 'チェックの受付・実行'
                                    dispatch_check = getattr(self, 'dispatch_author_check', None)
                                    if dispatch_check is None:
                                        submit_author_batch(self, authors, cancellation=cancellation,
                                                            ledger=ledger, slot=slot)
                                    else:
                                        dispatch_check(ledger, slot, cancellation, authors=authors)
                                    phase = 'チェック終了ログの記録'
                                    if not cancellation.is_set() and not self.closing:
                                        message = ('定期チェックの受付処理を終了しました。保存完了は各ジョブで確認してください。'
                                                   if authors else '☆ お気に入り自動チェック: 対象の作者（☆お気に入り）が登録されていません。')
                                        _append_scheduler_output(self.shared_log, ledger, message, owner=owner)
                                    return
                            # Only a preflight failure can get here. Do not hold the
                            # dispatch lock while waiting or retry any admission.
                            if cancellation.wait(3.0):
                                raise first_busy
                    except ScheduleRestartRequired:
                        raise  # The saved credential takes effect on restart.
                    except ManagedNetworkStopped:
                        if not cancellation.is_set() and not self.closing:
                            self.shared_log.append('☆ お気に入り自動チェックは取得停止により中断しました。')
                        raise
                    except (ScheduleAccountError, AccountMismatch) as error:
                        if not cancellation.is_set() and not self.closing:
                            message = ('定期チェックの既存データの出所を確認できません。データを保持して停止しました。'
                                       if getattr(error, 'reason', None) == 'unknown' else
                                       '定期チェックの台帳は別のアカウントに紐付いています。既存データを保持して停止しました。')
                            self.shared_log.append(message, level='error')
                        raise
                    except Exception as error:
                        if not cancellation.is_set() and not self.closing:
                            reason = (f'{phase}で取得停止ゲートが使用中です' if isinstance(error, ManagedNetworkGateBusy)
                                      else f'{phase}に失敗しました')
                            # Exception messages and tracebacks can carry account data.
                            message = f'☆ お気に入り自動チェック中にエラーが発生しました。{reason}。取得の状態を確認してください。'
                            _LOG.error('%s (%s)', message, type(error).__name__)
                            self.shared_log.append(message, level='error')
                        raise

                waiting = getattr(self, '_scheduler_waiting_for_auth', False)
                native = waiting or getattr(self, 'native_profile', None) is not None
                if _automatic_requests_deferred(self) or ApplicationServices.scheduler_cookie_restart_required(self):
                    self._scheduler_waiting_for_auth = waiting = True
                admission = {'can_dispatch': lambda: not (
                    self.closing or getattr(self, '_save_drain_admission', None) is not None
                    or _automatic_requests_deferred(self) or self.scheduler_cookie_restart_required())} if native else {}
                runner = ManagedScheduleRunner(ledger, dispatch, reconcile=self.reconcile_managed_scheduler, **admission)
                self.managed_scheduler = ledger
                try:
                    if not waiting:
                        runner.start()
                except BaseException:
                    self.managed_scheduler = None
                    ledger.close()
                    raise
                self.managed_schedule_runner = runner
            return self.managed_scheduler

    def scheduler_cookie_restart_required(self):
        profile = getattr(self, 'native_profile', None)
        replaced = getattr(profile, 'cookie_replaced_since_launch', None)
        return replaced is not None and replaced()

    def start_managed_scheduler_after_auth(self, account, following, *, reader=None):
        """Release the native timer after authentication and a committed follow owner."""
        with self._managed_scheduler_lock:
            profile = getattr(self, 'native_profile', None)
            if (self.closing or _automatic_requests_deferred(self)
                    or not self._scheduler_waiting_for_auth or self.following_sync is not following
                    or getattr(profile, '_closed', False) or self.scheduler_cookie_restart_required()):
                return False
            with following._lock:
                try:
                    if account is None or account != following.last_synced_account():
                        return False
                except (OSError, RuntimeError):
                    return False
                if reader is not None and (self.live_client is not reader
                                           or getattr(reader, '_verified_identity', None) != account):
                    return False
                if self.managed_schedule_runner is not None:
                    self.managed_schedule_runner.start()
                self._scheduler_waiting_for_auth = False
                return True

    def _scheduler_account_confirmation_state(self):
        if self.closing or self._scheduler_cancel_event.is_set():
            return 'closing', None
        if self.scheduler_cookie_restart_required():
            return 'restart', None
        profile = getattr(self, 'native_profile', None)
        followup = getattr(profile, 'followup', None)
        if (getattr(profile, '_refresh_running', False) or getattr(followup, '_running', False)
                or getattr(followup, 'pending', None) is not None):
            return 'waiting', None
        if self.managed_scheduler is None or self.following_sync is None or self.live_client is None:
            return 'unavailable', None
        try:
            account = self.following_sync.last_synced_account()
        except (OSError, RuntimeError):
            return 'unavailable', None
        if account is None:
            return 'unsynced', None
        # Recovery leaves the timer parked. The editor's explicit check is
        # still available to a verified reader for this same following owner.
        if self._scheduler_waiting_for_auth and not (
                _automatic_requests_deferred(self) and self.live_client._verified_identity == account):
            return 'waiting', None
        return None, account

    def scheduler_account_confirmation_blocker(self):
        blocker, _ = self._scheduler_account_confirmation_state()
        return blocker or ('busy' if self._scheduler_confirmation_lock.locked() else None)

    def confirm_scheduler_account(self):
        """Confirm the editor's live reader without starting the timer."""
        from .managed_scheduler import ScheduleConfirmationUnavailable, _require_managed_network_allowed
        from .pixiv_read_client import ClientClosed

        def checkpoint():
            if self.closing or self._scheduler_cancel_event.is_set():
                # This may unwind inside the expiry update's shared gate.
                raise ClientClosed()

        if self.closing or self._scheduler_cancel_event.is_set():
            raise ScheduleConfirmationUnavailable('closing')
        if not self._scheduler_confirmation_lock.acquire(blocking=False):
            raise ScheduleConfirmationUnavailable('busy')
        try:
            with self._managed_scheduler_lock:
                blocker, account = self._scheduler_account_confirmation_state()
                if blocker is not None:
                    raise ScheduleConfirmationUnavailable(blocker)
                ledger, following, reader = self.managed_scheduler, self.following_sync, self.live_client
            # The GET must not hold a lock needed to close the live reader.
            with request_scope(checkpoint=checkpoint):
                checkpoint()
                _require_managed_network_allowed(self)
                actual = reader.require_identity()
            with self._managed_scheduler_lock:
                blocker, current = self._scheduler_account_confirmation_state()
                if blocker is not None:
                    raise ScheduleConfirmationUnavailable(blocker)
                if self.managed_scheduler is not ledger or self.following_sync is not following or self.live_client is not reader:
                    raise AccountMismatch()
                require_same_account(account, current)
                require_same_account(account, actual)
                ledger.capture_owner(self, account_id=account)
        except ClientClosed:
            if self.closing or self._scheduler_cancel_event.is_set():
                raise ScheduleConfirmationUnavailable('closing') from None
            raise
        finally:
            self._scheduler_confirmation_lock.release()

    # -- author batch runs ---------------------------------------------------------------
    def batch_run_active(self) -> bool:
        """True while an author run is running, paused or stopping.

        The job queue can be empty while a run lists an author or waits 4-6 seconds for the next
        one, so background work (metadata backfill) must ask this too, not only for unfinished jobs.
        """
        engine = self.batch_runs
        return bool(engine is not None and engine.active)

    def _download_busy(self) -> bool:
        from .job_service import UNFINISHED
        return bool(self.batch_run_active()
                    or (self.jobs is not None and any(j.state in UNFINISHED for j in self.jobs.snapshot())))

    def enable_batch_runs(self, root=None):
        """Provision the run ledger and engine (explicit; starts no run and makes no request).

        `root` defaults to a `batch-runs` folder next to the following ledger (or the managed root).
        A run still marked active from before a restart is closed as `interrupted`; it is only
        offered back by `batch_runs.resumable_run()`, never restarted on its own.
        """
        with self._close_lock:
            return self._provision_batch_runs(root)

    def _provision_batch_runs(self, root=None):
        """The body of enable_batch_runs; the caller holds `_close_lock` (it is not re-entrant)."""
        if self.closing or self.managed_downloads is None or self.author_media is None:
            raise RuntimeError('author batch runs need isolated managed mode')
        if self.batch_runs is None:
            self._require_save_admission()
            from .batch_engine import BatchRunEngine, ServicesPort
            from .batch_runs import BatchRunLedger
            if root is None:
                anchor = (Path(self.following_sync_root) if self.following_sync_root is not None
                          and not getattr(self, '_native_save_generation', 0)
                          else Path(self.managed_downloads.root))
                root = anchor.parent / 'batch-runs'
            ledger = BatchRunLedger(Path(root))
            try:
                engine = BatchRunEngine(ServicesPort(self), ledger, following=self.following_sync)
                engine._recover_on_startup()
            except BaseException:
                ledger.close()
                raise
            engine.on_progress = self._fan_out_batch_event
            self.batch_run_ledger, self.batch_runs = ledger, engine
        return self.batch_runs

    def _fan_out_batch_event(self, event):
        from .comm_diagnostics import diagnostic_root, record_batch_event
        record_batch_event(event, root=diagnostic_root(self))
        with self._batch_listener_lock:
            listeners = tuple(self._batch_listeners)
        for listener in listeners:
            try:
                listener(event)
            except Exception:
                pass

    def subscribe_batch_events(self, listener):
        """Receive the engine's progress events (`run_start`, `author_start`, ... `run_end`).

        `listener(event: dict)` is called on the engine's own thread: hand the event to the UI
        loop (a queue), never touch an element from it. Returns the function that unsubscribes.
        """
        with self._batch_listener_lock:
            self._batch_listeners.append(listener)

        def unsubscribe():
            with self._batch_listener_lock:
                if listener in self._batch_listeners:
                    self._batch_listeners.remove(listener)
        return unsubscribe

    def unified_download_authors(self):
        """The rows of the download screen's author table, from the local following ledger only.

        No network and no identity check: the newest completed follow sync's authors,
        with local completion dates for verified direct-ID runs. () until a sync has completed.
        """
        return ApplicationServices.unified_download_author_snapshot(self)[1]

    def unified_download_author_snapshot(self):
        """Return the displayed account together with its rows, including an empty list."""
        store = self.following_sync
        if store is None:
            return None, ()
        account = store.last_synced_account()
        if account is None:
            return None, ()
        snapshot = store.snapshot(account)
        require_same_account(account, snapshot.account_id)
        ledger = getattr(self, 'batch_run_ledger', None)
        lookup = getattr(ledger, 'completed_direct_author_dates', None)
        direct_dates = lookup(account) if snapshot.following and callable(lookup) else {}
        return account, tuple(dict(account_id=account, user_id=row.user_id, name=row.name, follow_order=row.follow_order,
                                   is_favorite=row.is_favorite, is_zipped=row.is_zipped,
                                   last_downloaded=max(row.last_downloaded or '',
                                                       direct_dates.get(row.user_id, '')) or None)
                              for row in snapshot.following)

    def saved_author_counts(self):
        """Count saved works from the active read-only DB and managed receipts."""
        from .batch_runs import saved_counts_by_author
        from .saved_media_guard import verification_state, MediaVerificationPending

        if self.closing:
            return {}
        verification = verification_state(self.ugoira)
        if verification is not None and verification.has_pending('ugoira'):
            raise MediaVerificationPending('保存データを確認中です。')
        repository = self.library_repository
        legacy_works = repository.saved_work_keys() if repository is not None else ()
        counts = (getattr(self.managed_downloads, 'saved_receipts_for_author_counts', None)
                  or getattr(self.managed_downloads, 'saved_receipts_with_dates_tolerant', None)
                  or getattr(self.managed_downloads, 'saved_receipts_with_dates', None))
        receipts = counts(verify_pages=False) if callable(counts) else ()
        other_works = set()
        if self.novel_jobs is not None:
            other_works.update(self.novel_jobs.saved_work_keys())
        if self.ugoira is not None:
            metadata_keys = getattr(self.ugoira, 'saved_work_keys_metadata', self.ugoira.saved_work_keys)
            other_works.update(metadata_keys())
        return saved_counts_by_author(receipts, legacy_works=legacy_works, other_managed_works=other_works)

    async def _confirm_bookmark_run_account(self):
        """Identify a reopened bookmark view when it has a durable resume offer."""
        engine, reader = self.batch_runs, self.live_client
        if (engine is None or reader is None or self.closing
                or getattr(reader, '_verified_identity', None) is not None):
            return
        if not await asyncio.to_thread(engine.ledger._has_verified_bookmark_resume):
            return

        def verify():
            if self.closing or self.live_client is not reader:
                raise AccountMismatch()
            engine.port.require_allowed()
            return reader.verify_identity()

        account = await asyncio.to_thread(verify)
        AccountScope(account, reader).verify_current(self)

    async def resume_batch_run(self, handle):
        """Verify the current reader before continuing the displayed execution."""
        from .batch_runs import RunHandle
        engine = self.batch_runs
        if engine is None or self.closing or type(handle) is not RunHandle:
            raise AccountMismatch()
        run = engine.ledger.run(handle.run_id)
        if run is None:
            raise AccountMismatch()
        require_same_account(run.account_id, handle.account_id)
        if run.kind != 'bookmarks':
            return await asyncio.to_thread(engine.start_unfinished, handle)
        if not engine.ledger.has_verified_bookmark_account(handle.run_id):
            from .batch_engine import RunNeedsConfirmation
            raise RunNeedsConfirmation('account_unknown')

        reader = self.live_client
        if reader is None:
            raise AccountMismatch()
        scope = AccountScope(handle.account_id, reader)
        def verify():
            check_read_gate(engine.port.require_allowed, ensure_open=self._save_read_checkpoint)
            return reader.verify_identity()

        require_same_account(scope.account_id, await self._run_save_read(reader, verify))
        scope.verify_current(self)
        if self.closing:
            raise AccountMismatch()
        loop = asyncio.get_running_loop()

        def refresh_bookmarks():
            from .batch_engine import RunNeedsConfirmation
            scope.verify_current(self, error=RunNeedsConfirmation())
            from concurrent.futures import TimeoutError
            from .job_service import JobCancelled

            routes = self._bookmark_routes(engine.ledger.unfinished_authors(handle.run_id), run.target_type)
            refresh = self.refresh_bookmark_cache(expected_account=scope.account_id, return_batch_input=True,
                                                  _batch_routes=routes,
                                                  _verified_scope=scope, _checkpoint=engine._request_stop_checkpoint)
            future = asyncio.run_coroutine_threadsafe(refresh, loop)
            # All publications on the loop call the same stop fence. Cancelling
            # the Future ends the wait even if an already-sent GET is draining.
            try:
                while True:
                    engine._request_stop_checkpoint()
                    try:
                        return future.result(timeout=0.05)
                    except TimeoutError:
                        if future.done():
                            raise
            except JobCancelled:
                future.cancel()
                raise

        return await asyncio.to_thread(engine.start_unfinished, handle, bookmark_refresh=refresh_bookmarks)

    def discard_batch_run(self, handle):
        engine = self.batch_runs
        if engine is None or self.closing:
            raise AccountMismatch()
        return engine.discard_resumable(handle)

    @contextmanager
    def _displayed_batch_account(self, account_id):
        from contextlib import nullcontext
        scope = AccountScope(account_id, self.live_client)
        store = self.following_sync
        with store._lock if store is not None else nullcontext():
            if store is not None:
                require_same_account(scope.account_id, store.last_synced_account())
            scope.verify_current(self)
            yield scope

    def dispatch_author_check(self, ledger, slot, cancellation, *, wait=True, authors=None, displayed_owner=None,
                              on_batch_started=None, on_manual_complete=None):
        """One periodic / manual ☆ check: on the engine when provisioned, else the old queue handoff.

        The caller owns the scheduler dispatch reservation."""
        self._require_save_admission()
        if authors is None:
            source = getattr(self, 'scheduler_favourite_authors', None)
            if source is None:
                authors = ledger.favourites()  # injected service without the live account source
            else:
                display = {} if displayed_owner is None else {'displayed_owner': displayed_owner}
                authors = source(ledger=ledger, **display)
                ledger._sync_favourites(authors)
        if (displayed_owner is not None and getattr(ledger, '_account_guard', False)
                and hasattr(self, '_automation_scheduler_owner')):
            try:
                if ledger._bound_account() == displayed_owner.account_id:
                    displayed_owner.verify_current()
                    self._automation_scheduler_owner = displayed_owner
                    self._automation_initial_schedule = None
            except (AccountMismatch, OSError, RuntimeError, sqlite3.Error):
                pass
        ownership = {} if displayed_owner is None else {'displayed_owner': displayed_owner}
        def checkpoint():
            from .job_service import JobCancelled
            if self.closing or cancellation.is_set():
                raise JobCancelled('scheduled save stopped')

        with request_scope(checkpoint=checkpoint, wait_for_save_gate=True):
            if self.batch_runs is not None:
                from .managed_scheduler import _dispatch_account, run_author_check
                account = _dispatch_account(ledger)
                return run_author_check(self, authors, cancellation=cancellation,
                                        ledger=ledger, slot=slot, wait=wait, account_id=account,
                                        on_batch_started=on_batch_started,
                                        on_manual_complete=on_manual_complete, **ownership)
            from .managed_scheduler import submit_author_batch
            return submit_author_batch(self, authors, cancellation=cancellation,
                                       ledger=ledger, slot=slot, **ownership)

    def start_batch_run(self, author_ids, *, account_id: str | None, kind='authors',
                        origin='manual', target_type=None, on_finish=None, dispatch=None):
        """Start a displayed-account, explicit ID-only, or verified automatic author run."""
        engine = self.batch_runs
        if engine is None or self.closing:
            raise RuntimeError('author batch runs are not enabled')
        if kind != 'authors':
            raise ValueError('invalid author batch kind')
        callbacks = {} if on_finish is None else {'on_finish': on_finish}
        if dispatch is not None:
            if origin != 'auto' or dispatch.ledger is not self.managed_scheduler:
                raise AccountMismatch()
            callbacks['dispatch'] = dispatch
        if origin == 'id':
            reader = self.live_client
            if reader is None:
                raise AccountMismatch()
            owner = getattr(reader, '_verified_identity', None)
            if owner is None:
                require_identity = getattr(reader, 'require_identity', None) or reader.verify_identity
                with request_scope(checkpoint=self._save_read_checkpoint, wait_for_save_gate=True):
                    check_read_gate(engine.port.require_allowed, ensure_open=self._save_read_checkpoint)
                    owner = require_identity()
            scope = AccountScope(owner, reader)
            if account_id is not None:
                require_same_account(scope.account_id, account_id)
            scope.verify_current(self)
            return engine.start(tuple(author_ids), kind=kind, origin='manual', target_type=target_type,
                                account_id=scope.account_id, stamp_following=False, **callbacks)
        if origin == 'auto':
            scope = AccountScope(account_id, self.live_client)
            ledger = getattr(self, 'managed_scheduler', None)
            if ledger is None:
                raise AccountMismatch()
            require_same_account(ledger._bound_account(), scope.account_id)
            scope.verify_current(self)
            return engine.start(tuple(author_ids), kind=kind, origin=origin, target_type=target_type,
                                account_id=scope.account_id, **callbacks)
        with ApplicationServices._displayed_batch_account(self, account_id) as scope:
            return engine.start(tuple(author_ids), kind=kind, origin=origin, target_type=target_type,
                                account_id=scope.account_id, **callbacks)

    @staticmethod
    def _bookmark_routes(visibilities, target_type):
        from .bookmark_remote_adapter import KINDS, VISIBILITIES
        from .bookmark_run import ROW_VISIBILITY
        chosen = {ROW_VISIBILITY.get(value, value) for value in visibilities}
        if (not chosen or not chosen <= set(VISIBILITIES)
                or target_type not in (None, '', 'both', 'illust', 'novel')):
            raise ValueError('invalid bookmark selection')
        kinds = {'illust': ('illustration',), 'novel': ('novel',)}.get(target_type, KINDS)
        return dict(for_save=True, kinds=kinds, visibilities=tuple(v for v in VISIBILITIES if v in chosen))

    async def start_bookmark_run(self, visibilities, *, origin='manual', target_type=None, expected_account=None):
        """Read all selected bookmark routes behind the stop gate, then run.

        The refresh is the same one the bookmark screen uses; a run is never started on a partial list.
        """
        if self.batch_runs is None or self.closing:
            raise RuntimeError('author batch runs are not enabled')
        if self.batch_run_active():
            raise RuntimeError('a batch run is already active')
        if self.live_client is None:
            raise AccountMismatch()
        visibilities = tuple(visibilities)
        routes = self._bookmark_routes(visibilities, target_type)
        bookmarks = await self.refresh_bookmark_cache(expected_account=expected_account, return_batch_input=True,
                                                       _batch_routes=routes)
        scope = bookmarks.scope
        if scope is None:
            raise AccountMismatch()
        account = scope.verify_current(self)
        engine = self.batch_runs
        if engine is None or self.closing:
            raise RuntimeError('author batch runs are not enabled')
        return await asyncio.to_thread(engine.start, tuple(visibilities), kind='bookmarks', origin=origin,
                                       target_type=target_type, account_id=account,
                                       verified_bookmark_account=True, bookmarks=bookmarks)

    def bookmark_layout(self):
        """The bookmark projection layout and optional per-work folders."""
        prefs = self.preferences
        if prefs is None:
            return dict(hierarchical=False, work_folder=False, editable=False)
        return dict(hierarchical=prefs.get_setting('bookmark_download_mode', 'direct') == 'link',
                    work_folder=prefs.get_setting('use_work_folder', '0') == '1', editable=True)

    def set_bookmark_layout(self, *, hierarchical=None, work_folder=None):
        prefs = self.preferences
        if prefs is None:
            raise RuntimeError('preferences are not configured')
        if hierarchical is not None:
            prefs.set_setting('bookmark_download_mode', 'link' if hierarchical else 'direct')
        if work_folder is not None:
            prefs.set_setting('use_work_folder', '1' if work_folder else '0')

    def favourite_book(self, scheduler=None):
        """The single home of the ☆ authors (the following ledger), see favourites.py."""
        from .favourites import FavouriteBook
        book = self._favourite_book
        scheduler = scheduler or self.managed_scheduler
        if book is None or book.scheduler is not scheduler or book.following is not self.following_sync:
            book = self._favourite_book = FavouriteBook(self.following_sync, scheduler=scheduler)
        return book

    def favourite_author_ids(self, account_id):
        return self.favourite_book().ids(account_id)

    def set_favourite(self, author_id, favourite, *, account_id, expected=None) -> bool:
        return self.favourite_book().set(author_id, favourite, account_id=account_id, expected=expected)

    def enable_managed_metadata(self):
        """Explicit provisioning only; never opens Pixiv, starts a timer or GET.

        A managed root is required. This intentionally does not restore an ON
        preference as an automatic network worker after application restart.
        """
        with self._close_lock, self._managed_metadata_lock:
            return self._provision_metadata_locked()

    def _provision_metadata_for_run(self):
        """実行（手動・自動）用の台帳を開く。終了処理と鍵を取り合っても詰まらない。"""
        ledger = self.managed_metadata
        if ledger is not None:
            return ledger
        while not self._close_lock.acquire(timeout=0.25):
            if self.closing or self._metadata_cancel_event.is_set():
                raise RuntimeError('application services are closing')
        try:
            with self._managed_metadata_lock:
                return self._provision_metadata_locked()
        finally:
            self._close_lock.release()

    def _provision_metadata_locked(self):
        if self.closing:
            raise RuntimeError('application services are closing')
        if self.managed_downloads is None:
            raise RuntimeError('isolated managed Pixiv mode is required')
        if self.managed_metadata is None:
            from .metadata_ledger import ManagedMetadataLedger

            def active_receipt(work_id):
                if self.closing or self.managed_downloads is None:
                    raise RuntimeError('managed receipt provider closed')
                receipt = self.managed_downloads.verified_saved_receipt(work_id)
                # receipt[2] is SHA256 of immutable receipt bytes. The
                # optional receipt[4] is *job acceptance* fingerprint,
                # which is a different concept and may be absent for v1.
                return receipt[2] if receipt is not None else None

            self.managed_metadata = ManagedMetadataLedger(
                self.managed_downloads.root,
                active_receipt_sha256=active_receipt)
        # 台帳の enabled は「実行してよい」内部の門。自動実行の入切は設定
        # (meta_backfill_enabled) が持ち、手動の「いま埋める」は設定が OFF でも
        # 動かせる（元と同じ）。台帳が既定 OFF のまま残ると手動も止まるので揃える。
        current = self.managed_metadata.settings()
        if not current.enabled:
            self.managed_metadata.configure(enabled=True, expected_revision=current.revision)
        return self.managed_metadata

    def managed_metadata_settings(self):
        """Read an already-open side-ledger only; no auto-provisioning or GET."""
        with self._managed_metadata_lock:
            if self.closing:
                raise RuntimeError('application services are closing')
            return (None if self.managed_metadata is None
                    else self.managed_metadata.settings())

    def managed_metadata_progress(self):
        """Local side-ledger state counts only; no Pixiv request or file scan."""
        with self._managed_metadata_lock:
            if self.closing:
                raise RuntimeError('application services are closing')
            return (None if self.managed_metadata is None
                    else self.managed_metadata.progress())

    def managed_metadata_entry(self, work_id: str):
        """Inspect one local side-ledger row without verifying or fetching Pixiv."""
        with self._managed_metadata_lock:
            if self.closing or self.managed_metadata is None:
                raise RuntimeError('managed metadata ledger is not open')
            return self.managed_metadata.entry(work_id)

    def acknowledge_managed_metadata_interrupted(self, work_id: str):
        """Explicitly retire only an older epoch's interrupted lease."""
        with self._managed_metadata_lock:
            if self.closing or self.managed_metadata is None:
                raise RuntimeError('managed metadata ledger is not open')
            self.managed_metadata.acknowledge_interrupted(work_id)

    def resume_managed_metadata_interrupted(self, work_id: str, *, expected_revision: int):
        """Explicit CAS reset to pending; does not schedule a request."""
        with self._managed_metadata_lock:
            if self.closing or self.managed_metadata is None:
                raise RuntimeError('managed metadata ledger is not open')
            self.managed_metadata.resume_interrupted(
                work_id, expected_revision=expected_revision)

    def resume_managed_metadata_blocked(self, work_id: str, *, expected_revision: int):
        """Explicit CAS reset after an outage; never hot-retries itself."""
        with self._managed_metadata_lock:
            if self.closing or self.managed_metadata is None:
                raise RuntimeError('managed metadata ledger is not open')
            self.managed_metadata.resume_blocked(
                work_id, expected_revision=expected_revision)

    def configure_managed_metadata(self, *, enabled: bool, expected_revision: int):
        """CAS settings change; never triggers metadata retrieval."""
        with self._managed_metadata_lock:
            if self.closing or self.managed_metadata is None:
                raise RuntimeError('managed metadata ledger is not open')
            return self.managed_metadata.configure(
                enabled=enabled, expected_revision=expected_revision)

    def _record_metadata_automation(self, summary, owner):
        from datetime import datetime
        reader = self.live_client
        if self.closing or owner != (reader, getattr(reader, '_verified_identity', None)):
            return
        reason = summary.stopped
        current = self._automation_metadata_result
        failure = current[2] if current and current[0] == owner else None
        if summary.work_error or reason in {
                'global_failure', 'authentication_unverified', 'authentication_or_state_unavailable',
                'five_consecutive_unknown_failures', 'managed_state_changed'}:
            failure = object()
        elif reason is None and summary.target and not summary.work_error:
            failure = None
        self._automation_metadata_result = (owner, reason, failure, datetime.now().isoformat(timespec='minutes', sep=' '))

    def stop_managed_metadata(self) -> bool:
        """Cancel the currently requested run; a bounded in-flight GET drains."""
        with self._metadata_stop_lock:
            if self.closing or not self._metadata_run_lock.locked():
                return False
            self._metadata_cancel_event.set()
            return True

    def _release_managed_metadata_run(self):
        # Stop and the end of its target run share this boundary.
        with self._metadata_stop_lock:
            if not self.closing:
                self._metadata_cancel_event.clear()
            self._metadata_run_lock.release()

    def run_managed_metadata_one(self, work_id: str, *, transport=None,
                                 expected_revision: int | None = None):
        """Explicit one-work bounded GET; downloads win admission.

        The already-open, user-enabled managed-only side-ledger is mandatory.
        A snapshot is derived solely from a fully verified saved receipt, not
        from a user-supplied author ID. No background task, scan or retry is
        scheduled here; a second caller receives already_running immediately.
        """
        from .metadata_runner import ManagedMetadataBackfillRunner, MetadataRunSummary
        from .metadata_policy import MetadataCandidate
        from .metadata_transport import LivePixivMetadataTransport
        from .job_service import UNFINISHED

        if type(work_id) is not str or re.fullmatch(r'[1-9][0-9]{0,19}\Z', work_id) is None:
            raise ValueError('invalid metadata work identity')
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 1):
            raise ValueError('invalid metadata settings revision')
        if not self._metadata_run_lock.acquire(blocking=False):
            return MetadataRunSummary(stopped='already_running')
        reader = self.live_client
        owner = (reader, getattr(reader, '_verified_identity', None))
        try:
            if self.closing or self.managed_metadata is None or self.managed_downloads is None:
                raise RuntimeError('managed metadata mode is unavailable')
            if not self.managed_metadata.settings().enabled:
                return MetadataRunSummary(stopped='disabled')
            # The ordinary enqueue path also takes this same lock; while this
            # single bounded GET is in flight, no direct/scheduled enqueue can
            # be accepted behind our idle probe. Existing queued/running/paused
            # downloads always win and make us return without any auth GET.
            with self._managed_enqueue_lock:
                if self.closing:
                    return MetadataRunSummary(stopped='cancelled')
                if (expected_revision is not None and
                        self.managed_metadata.settings().revision != expected_revision):
                    return MetadataRunSummary(stopped='settings_changed')
                if self.jobs is None or self._download_busy():
                    return MetadataRunSummary(stopped='download_busy')
                receipt = self.managed_downloads.verified_saved_receipt(work_id)
                if receipt is None:
                    return MetadataRunSummary(stopped='no_saved_receipt')
                author_id = receipt[1]['author_id']
                prior = self.managed_metadata.entry(work_id)
                candidate = MetadataCandidate(
                    work_id, author_id, 'illust', False, None,
                    prior.attempts if prior is not None else 0)

                def active(wid):
                    if self.closing:
                        raise RuntimeError('metadata source is closing')
                    current = self.managed_downloads.verified_saved_receipt(wid)
                    return current[2] if current is not None else None

                runner = ManagedMetadataBackfillRunner(
                    self.managed_metadata,
                    transport if transport is not None else LivePixivMetadataTransport(self.live_client),
                    active_receipt_sha256=active,
                    is_download_busy=lambda: self.closing or self.jobs is None or self._download_busy(),
                )
                # Phase10 blocks on the first global failure, including identity GET.
                with request_scope(allow_retry=False):
                    summary = runner.run_once((candidate,),
                                              stop_event=self._metadata_cancel_event,
                                              wait_for_idle=False)
                self._record_metadata_automation(summary, owner)
                return summary
        finally:
            # Never erase a Stop received after run admission but before its
            # first auth GET. Reset only once this particular run has drained.
            self._release_managed_metadata_run()

    # --- 作品メタデータの自動後埋め（元 gui.py:1700-1814, scheduler.py:104-123） ---
    METADATA_PASS_LIMIT = 300

    def metadata_auto_enabled(self) -> bool:
        """設定 meta_backfill_enabled（既定 ON）。設定の保存先が無い起動では自動で動かさない。"""
        store = self.preferences
        if store is None or _automatic_requests_deferred(self):
            return False
        try:
            return store.get_setting('meta_backfill_enabled', '1') == '1'
        except Exception:
            return False

    def _metadata_network_blocked(self) -> bool:
        """「取得・更新」と同じ取得停止ゲート。読めないときは止まっている側に倒す。"""
        from .managed_network_stop_gate import ManagedNetworkStopped
        from .request_policy import observe_metadata_auto_rate_stop
        from .home_verification import pending

        if pending():
            return True

        integration = getattr(self, 'managed_network_stop', None)
        if integration is None:
            return False
        try:
            integration.require_allowed()
            return False
        except ManagedNetworkStopped as exc:
            observe_metadata_auto_rate_stop(exc.status_code)
            return True
        except Exception:
            return True

    def _metadata_candidates(self, ledger, limit):
        from .metadata_policy import MetadataCandidate, select_candidates
        receipts = self._listing_catalog_snapshot(self.managed_downloads).receipts
        rows = []
        for _relative, receipt, digest in receipts:
            try:
                work_id, author_id = receipt['work_id'], receipt['author_id']
                prior = ledger.entry(work_id)
                same = prior is not None and prior.base_receipt_sha256 == digest
                if same and prior.state != 'pending':
                    continue  # 済・諦め・保留・中断は触らない
                rows.append(MetadataCandidate(work_id, author_id, 'illust', False, None,
                                              prior.attempts if same else 0))
            except (KeyError, TypeError, ValueError):
                continue
        return select_candidates(tuple(rows))[:limit]

    def run_managed_metadata_all(self, *, transport=None, limit: int | None = None, automatic=False):
        """保存済み作品を一巡で後埋めする（「いま埋める」と自動実行の共通の口）。

        取得停止ゲートが閉じているとき、ダウンロードが走っているときは、通信どころか
        認証確認も送らない。1 周の件数は上限つきで、全体障害・5 連続の不明失敗で止まる。
        """
        from dataclasses import replace
        from .metadata_auto import AUTO_DETAIL_LIMIT, FencedTransport
        from .metadata_runner import ManagedMetadataBackfillRunner, MetadataAutoInterrupted, MetadataRunSummary
        from .metadata_transport import LivePixivMetadataTransport
        from .request_policy import metadata_auto_rate_stopped

        limit = self.METADATA_PASS_LIMIT if limit is None else limit
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError('invalid metadata pass limit')
        if automatic:
            limit = min(limit, AUTO_DETAIL_LIMIT)
        if not self._metadata_run_lock.acquire(blocking=False):
            return MetadataRunSummary(stopped='already_running')
        reader = self.live_client
        owner = (reader, getattr(reader, '_verified_identity', None))
        try:
            if self.closing or self.managed_downloads is None or self.jobs is None:
                return MetadataRunSummary(stopped='unavailable')
            if self._metadata_cancel_event.is_set():
                return MetadataRunSummary(stopped='cancelled')
            if automatic and not self.metadata_auto_enabled():
                return MetadataRunSummary(stopped='disabled')
            if automatic and metadata_auto_rate_stopped():
                return MetadataRunSummary(stopped='network_stopped')
            ledger = self._provision_metadata_for_run()
            current = ledger.settings()
            if not current.enabled:
                ledger.configure(enabled=True, expected_revision=current.revision)

            def busy():
                return (self.closing or self.jobs is None
                        or (automatic and (not self.metadata_auto_enabled() or metadata_auto_rate_stopped()
                                           or self._similarity_yield_needed()))
                        or self._download_busy()
                        or self._metadata_network_blocked())
            if busy():
                if automatic and not self.metadata_auto_enabled():
                    return MetadataRunSummary(stopped='disabled')
                return MetadataRunSummary(
                    stopped='network_stopped' if self._metadata_network_blocked()
                    or (automatic and metadata_auto_rate_stopped()) else 'download_busy')
            ledger.resume_all_blocked()
            candidates = self._metadata_candidates(ledger, limit)
            if not candidates:
                summary = MetadataRunSummary()  # 対象が無ければ認証確認も送らない
                self._record_metadata_automation(summary, owner)
                return summary
            inner = transport if transport is not None else LivePixivMetadataTransport(self.live_client)

            def active(work_id):
                if self.closing:
                    raise RuntimeError('metadata source is closing')
                current_receipt = self.managed_downloads.verified_saved_receipt(work_id)
                return current_receipt[2] if current_receipt is not None else None

            def automatic_checkpoint():
                if metadata_auto_rate_stopped():
                    raise MetadataAutoInterrupted('network_stopped')

            def automatic_send_checkpoint():
                automatic_checkpoint()
                if not self.metadata_auto_enabled():
                    raise MetadataAutoInterrupted('disabled')

            runner = ManagedMetadataBackfillRunner(
                ledger, FencedTransport(inner, self._managed_enqueue_lock),
                active_receipt_sha256=active, is_download_busy=busy)
            with request_scope(
                    allow_retry=False, checkpoint=automatic_checkpoint if automatic else None,
                    before_send=automatic_send_checkpoint if automatic else None):
                summary = runner.run_once(candidates, stop_event=self._metadata_cancel_event,
                                          wait_for_idle=False)
            if automatic and metadata_auto_rate_stopped():
                summary = replace(summary, stopped='network_stopped')
            elif summary.stopped == 'download_busy':
                if self._metadata_network_blocked():
                    summary = replace(summary, stopped='network_stopped')
                elif automatic and not self.metadata_auto_enabled():
                    summary = replace(summary, stopped='disabled')
            self._record_metadata_automation(summary, owner)
            return summary
        except Exception:
            self._record_metadata_automation(MetadataRunSummary(stopped="global_failure"), owner)
            raise
        finally:
            self._metadata_total_cache = None
            self._release_managed_metadata_run()

    def managed_metadata_status(self):
        """局所の台帳と保存済み一覧だけを読む。通信しない。分母は保存済み作品数。"""
        import time
        from .metadata_auto import MetadataStatus
        if self.closing or self.managed_downloads is None:
            return MetadataStatus()
        cached = self._metadata_total_cache
        if cached is None or time.monotonic() - cached[0] > 60:
            total = len(self._listing_catalog_snapshot(self.managed_downloads).receipts)
            cached = self._metadata_total_cache = (time.monotonic(), total)
        total = cached[1]
        counts = self.managed_metadata_progress()
        if counts is None:
            return MetadataStatus(0, total, total, 0, 0)
        filled = min(counts.done, total)
        gave_up = min(counts.gave_up, max(0, total - filled))
        return MetadataStatus(filled, total, max(0, total - filled - gave_up), gave_up,
                              counts.blocked + counts.unknown)

    def reset_managed_metadata_gave_up(self) -> int:
        """「取れなかったものをもう一度」: 諦めた作品を待機へ戻す（通信しない）。"""
        ledger = self._provision_metadata_for_run()
        count = ledger.reset_gave_up()
        self._metadata_total_cache = None
        wake = self._metadata_auto
        if count and wake is not None:
            wake.wake()
        return count

    def _run_metadata_auto_logged(self, *, transport):
        from .managed_network_stop_gate import ManagedNetworkStopped
        from .shared_events import emit_shared
        def shutting_down():
            event = getattr(self, '_metadata_cancel_event', None)
            return bool(getattr(self, 'closing', False) or (event is not None and event.is_set()))
        try:
            summary = self.run_managed_metadata_all(transport=transport, automatic=True)
        except ManagedNetworkStopped:
            if not shutting_down():
                emit_shared(self, 'メタデータ自動処理は取得停止により中断しました。')
            raise
        except Exception:
            if not shutting_down():
                emit_shared(self, 'メタデータ自動処理に失敗しました。', level='error')
            raise
        if shutting_down():
            return summary
        if summary.stopped == 'network_stopped':
            emit_shared(self, 'メタデータ自動処理は取得停止により中断しました。')
        elif summary.stopped in ('global_failure', 'authentication_unverified',
                                 'authentication_or_state_unavailable',
                                 'five_consecutive_unknown_failures', 'managed_state_changed'):
            emit_shared(self, 'メタデータ自動処理を完了できませんでした。', level='error')
        return summary

    def start_metadata_auto(self, *, transport=None, initial_delay: float | None = None,
                            intervals=None, clock=None):
        """起動時の 1 回。設定が OFF でもスレッドだけは待機で持ち、ON にしたとき起こす。"""
        from time import monotonic

        from .metadata_auto import MIN_AUTO_SPACING_SECONDS, MetadataAutoRunner
        from .request_policy import metadata_auto_rate_stopped

        with self._metadata_auto_lock:
            if (self.closing or self.managed_downloads is None or self.preferences is None
                    or self._metadata_auto is not None):
                return False
            if transport is None and self.live_client is None:
                return False
            runner = MetadataAutoRunner(
                lambda: self._run_metadata_auto_logged(transport=transport),
                self.metadata_auto_enabled, intervals=intervals,
                initial_delay=MIN_AUTO_SPACING_SECONDS if initial_delay is None else initial_delay,
                clock=monotonic if clock is None else clock, halted=metadata_auto_rate_stopped)
            self._metadata_auto_seen = self.metadata_auto_enabled()
            runner.start()
            self._metadata_auto = runner
            return True

    def _sync_metadata_auto(self):
        """設定の保存を受けて、ON なら起こし、OFF なら一巡の途中でも次の通信の前に止める。"""
        runner = self._metadata_auto
        if runner is None:
            return
        current = self.metadata_auto_enabled()
        previous = getattr(self, '_metadata_auto_seen', None)
        self._metadata_auto_seen = current
        if previous and not current:
            self.stop_managed_metadata()
        # 入切が変わったときだけ起こす。関係のない設定の保存で、失敗後の待ち時間を飛ばさない。
        if current != previous:
            runner.wake()

    def reconcile_managed_scheduler(self):
        """Join JobService operation history to verified managed CAS receipts."""
        if (self.closing or self.managed_scheduler is None or self.jobs is None
                or self.managed_downloads is None):
            return False
        ledger = self.managed_scheduler
        try:
            scope = None
            if getattr(ledger, '_account_guard', False):
                bound = ledger._bound_account()
                if bound is None:
                    # Before the first dispatch there is no history owner.
                    # Allow only this pristine schedule to be displayed. Do not
                    # bind the ledger or authorize receipts or notifications.
                    state = ledger.snapshot()
                    owner = None
                    if (not ledger._unbound_unknown_schedule and state.last_status == 'never'
                            and state.last_due_utc is None):
                        account = getattr(self.live_client, '_verified_identity', None)
                        owner = _scheduler_output_owner(ledger, self, account)
                    self._automation_initial_schedule = (state, owner) if owner is not None else None
                    return False
                self._automation_initial_schedule = None
                scope = AccountScope(bound, self.live_client)
                scope.verify_current(self)
        except AccountMismatch:
            return False
        owner = _scheduler_output_owner(ledger, self, scope.account_id) if scope is not None else None
        from .job_service import UNFINISHED
        jobs = self.jobs.snapshot()
        operation_to_job = {}
        operation_to_fingerprint = {}
        from .managed_download_requests import ManagedAuthorIntent, accepted_author_fingerprint
        for job in jobs:
            accepted = self._managed_job_records.get(job.job_id)
            fingerprint = (accepted_author_fingerprint(accepted, job.job_id)
                           if isinstance(accepted, ManagedAuthorIntent) else None)
            for operation_id in self.jobs.operation_ids(job.job_id):
                operation_to_job[operation_id] = job.job_id
                if fingerprint is not None:
                    operation_to_fingerprint[operation_id] = fingerprint
        receipt_fingerprints = {}
        for work_id, expected in ledger.reconcile_expected_fingerprints(
                operation_to_fingerprint).items():
            if not expected or not work_id.isdecimal():
                continue
            # Matching only by work ID would repeatedly hash/decode a valid
            # *old* generation for an unresolved newer operation every 5s.
            # The header/index-only check is bounded; only the exact
            # job-specific fingerprint warrants full page verification.
            cheap = self.managed_downloads.verified_saved_receipt(work_id, verify_pages=False)
            if cheap is None or cheap[4] not in expected:
                continue
            receipt = self.managed_downloads.verified_saved_receipt(work_id)
            if receipt is not None and receipt[4] in expected:
                receipt_fingerprints[receipt[1]['work_id']] = receipt[4]
        if getattr(self, 'author_media', None) is not None:
            ownership = {'include_retained': True}
            if scope is not None:
                ownership['scope'] = scope
            try:
                _, extra_jobs, extra_fingerprints = self.author_media.reconcile(**ownership)
                operation_to_job.update(extra_jobs)
                operation_to_fingerprint.update(extra_fingerprints)
                expected = ledger.reconcile_expected_fingerprints(operation_to_fingerprint)
                extra_receipts, _, _ = self.author_media.reconcile(expected, **ownership)
            except AccountMismatch:
                return False
            receipt_fingerprints.update(extra_receipts)
        try:
            if scope is not None:
                scope.verify_current(self)
        except AccountMismatch:
            return False
        if self.managed_scheduler is not ledger or self.closing:
            return False
        newly_saved = ledger.reconcile_jobs(
            jobs, receipt_fingerprints, operation_to_job, operation_to_fingerprint,
            account_id=scope.account_id if scope is not None else None)
        confirmed_count = len(set(newly_saved))
        if confirmed_count:
            _append_scheduler_output(self.shared_log, ledger,
                f'☆ お気に入り自動チェック: {confirmed_count}件の作品の保存を確認しました。',
                owner=owner, level='success')
        notifier = getattr(self, 'notifications', None)
        prefs = getattr(self, 'preferences', None)
        if (notifier is not None and getattr(notifier, 'available', True)
                and (scope is None or (owner is not None and getattr(notifier, 'supports_authorized_delivery', False)))
                and (prefs is None or prefs.get_setting('enable_notifications', '1') == '1')):
            # The desktop and in-app consumers use the same typed, atomic claim.
            from .managed_scheduler import ScheduleAccountError
            try:
                pending = ledger.claim_pending_notifications(owner=owner)
                if owner is not None:
                    owner.verify_current()
            except (AccountMismatch, ScheduleAccountError):
                pending = ()
            if pending:
                delivery = {} if owner is None else {'authorize': owner.verify_current}
                notifier.notify('PixivVault', f'作者更新チェック: {len(pending)}件の保存が完了しました。', **delivery)
        if isinstance(self, ApplicationServices):
            prior = self._automation_scheduler_completion
            self._automation_scheduler_owner = owner
            if confirmed_count or prior is None or prior[1] is not ledger or prior[2] != owner:
                self._automation_serial += 1
                self._automation_scheduler_completion = (self._automation_serial, ledger, owner)
        unfinished_count = sum(1 for job in jobs if job.state in UNFINISHED)
        previous_count = self._scheduler_unfinished_count
        self._scheduler_unfinished_count = unfinished_count
        if (previous_count is not None and unfinished_count < previous_count
                and self.managed_scheduler.has_deferred()
                and self.managed_schedule_runner is not None):
            self.managed_schedule_runner.settings_changed()
        return unfinished_count < 50


_services: ApplicationServices | None = None
_lock = Lock()
_APP_KEY = "_pixivvault_application_services"


def get_services(app=None, *, learning_sandbox: Path | None = None,
                 library_readonly_db: Path | None = None,
                 library_image_root: Path | None = None,
                 live_client=None, download_sandbox: Path | None = None,
                 pixiv_download_root: Path | None = None,
                 failed_queue_readonly_db: Path | None = None,
                 legacy_zip_export_root: Path | None = None,
                 legacy_diff_image_root: Path | None = None,
                 novel_fixture_root: Path | None = None,
                 novel_fixture_source=None,
                 ugoira_root: Path | None = None, ugoira_source=None, ugoira_codec_python=None,
                 recommendation_preferences_root=None, preferences_root=None, discovery_root=None,
                 external_vault_root=None, image_cache_root=None, discovery_following=None,
                 external_vault_transport=None, external_vault_crypto=None, desktop=None, notification_backend=None,
                 following_sync_root=None, pixiv_actions_mode=None,
                 managed_network_stop_scope=None, shared_network_stop_scope=None,
                 legacy_copy_root=None, scheduler_wait_for_auth=False,
                 startup_stop_deadline=None, profile_root=None, _previous_services=None,
                 _auth_retry_policy=None, _startup=None,
                 native_save_parent=None, previous_save_parents=(), _save_sidecars=None) -> ApplicationServices:
    """Return resources scoped to the ASGI app; no-argument access is legacy."""
    global _services
    with _lock:
        if app is None:
            if _services is None:
                _services = ApplicationServices(learning_sandbox=learning_sandbox,
                    library_readonly_db=library_readonly_db, library_image_root=library_image_root,
                    live_client=live_client, download_sandbox=download_sandbox,
                    pixiv_download_root=pixiv_download_root,
                    failed_queue_readonly_db=failed_queue_readonly_db,
                    legacy_zip_export_root=legacy_zip_export_root,
                    legacy_diff_image_root=legacy_diff_image_root,
                    novel_fixture_root=novel_fixture_root,
                    novel_fixture_source=novel_fixture_source,
                    ugoira_root=ugoira_root,ugoira_source=ugoira_source,ugoira_codec_python=ugoira_codec_python,
                    recommendation_preferences_root=recommendation_preferences_root,
                    preferences_root=preferences_root, discovery_root=discovery_root,
                    external_vault_root=external_vault_root, image_cache_root=image_cache_root,
                    discovery_following=discovery_following, external_vault_transport=external_vault_transport,
                    external_vault_crypto=external_vault_crypto, desktop=desktop, notification_backend=notification_backend,
                    following_sync_root=following_sync_root,
                    pixiv_actions_mode='readonly' if pixiv_actions_mode is None else pixiv_actions_mode,
                    managed_network_stop_scope=managed_network_stop_scope,
                    shared_network_stop_scope=shared_network_stop_scope, legacy_copy_root=legacy_copy_root,
                    scheduler_wait_for_auth=scheduler_wait_for_auth,
                    startup_stop_deadline=startup_stop_deadline, profile_root=profile_root,
                    _previous_services=_previous_services, _auth_retry_policy=_auth_retry_policy, _startup=_startup,
                    native_save_parent=native_save_parent, previous_save_parents=previous_save_parents,
                    _save_sidecars=_save_sidecars)
            services = _services
        else:
            services = getattr(app.state, _APP_KEY, None)
            if services is None:
                services = ApplicationServices(learning_sandbox=learning_sandbox,
                    library_readonly_db=library_readonly_db, library_image_root=library_image_root,
                    live_client=live_client, download_sandbox=download_sandbox,
                    pixiv_download_root=pixiv_download_root,
                    failed_queue_readonly_db=failed_queue_readonly_db,
                    legacy_zip_export_root=legacy_zip_export_root,
                    legacy_diff_image_root=legacy_diff_image_root,
                    novel_fixture_root=novel_fixture_root,
                    novel_fixture_source=novel_fixture_source,
                    ugoira_root=ugoira_root,ugoira_source=ugoira_source,ugoira_codec_python=ugoira_codec_python,
                    recommendation_preferences_root=recommendation_preferences_root,
                    preferences_root=preferences_root, discovery_root=discovery_root,
                    external_vault_root=external_vault_root, image_cache_root=image_cache_root,
                    discovery_following=discovery_following, external_vault_transport=external_vault_transport,
                    external_vault_crypto=external_vault_crypto, desktop=desktop, notification_backend=notification_backend,
                    following_sync_root=following_sync_root,
                    pixiv_actions_mode='readonly' if pixiv_actions_mode is None else pixiv_actions_mode,
                    managed_network_stop_scope=managed_network_stop_scope,
                    shared_network_stop_scope=shared_network_stop_scope, legacy_copy_root=legacy_copy_root,
                    scheduler_wait_for_auth=scheduler_wait_for_auth,
                    startup_stop_deadline=startup_stop_deadline, profile_root=profile_root,
                    _previous_services=_previous_services, _auth_retry_policy=_auth_retry_policy, _startup=_startup,
                    native_save_parent=native_save_parent, previous_save_parents=previous_save_parents,
                    _save_sidecars=_save_sidecars)
                setattr(app.state, _APP_KEY, services)
        if services.closing:
            raise RuntimeError("application services are closed")
        if (managed_network_stop_scope is not None
                and services.managed_network_stop is not managed_network_stop_scope):
            raise RuntimeError('application already uses a different durable stop scope')
        if (shared_network_stop_scope is not None and
                services.managed_network_stop is not shared_network_stop_scope and
                getattr(services.managed_network_stop, 'shared_owner', None) is not shared_network_stop_scope):
            raise RuntimeError('application already uses a different shared STOP owner')
        if pixiv_actions_mode is not None and services.pixiv_actions_mode != pixiv_actions_mode:
            raise RuntimeError('application services already use a different Pixiv action policy')
        if learning_sandbox is not None and services.learning_sandbox != learning_sandbox:
            raise RuntimeError("application services already use a different learning storage")
        if library_readonly_db is not None and services.library_source_db != library_readonly_db:
            raise RuntimeError("application services already use a different library DB")
        if legacy_copy_root is not None:
            import os
            from .fs_paths import logical_path
            def comparable_root(path):
                return os.path.normcase(os.path.normpath(str(logical_path(path).absolute())))
            if (services._legacy_copy_owner is None or
                    comparable_root(services._legacy_copy_owner.root) != comparable_root(legacy_copy_root)):
                raise RuntimeError('application services already use a different legacy snapshot root')
        if library_image_root is not None and services.library_image_root != library_image_root:
            raise RuntimeError("application services already use a different image root")
        if live_client is not None and services.live_client is not live_client:
            raise RuntimeError("application services already use a different pixiv session")
        if download_sandbox is not None and services.download_sandbox != download_sandbox:
            raise RuntimeError("application services already use different download storage")
        if pixiv_download_root is not None and services.pixiv_download_root != pixiv_download_root:
            raise RuntimeError("application services already use different managed download storage")
        if failed_queue_readonly_db is not None and services.failed_queue_source_db != failed_queue_readonly_db:
            raise RuntimeError('application services already use a different failure source')
        if legacy_zip_export_root is not None and services.legacy_zip_export_root != legacy_zip_export_root:
            raise RuntimeError('application services already use a different ZIP export root')
        if legacy_diff_image_root is not None and services.legacy_diff_image_root != legacy_diff_image_root:
            raise RuntimeError('application services already use a different legacy image root')
        if novel_fixture_root is not None and services.novel_fixture_root != novel_fixture_root:
            raise RuntimeError("application services already use a different novel fixture root")
        if novel_fixture_source is not None and services.novel_fixture_source is not novel_fixture_source:
            raise RuntimeError("application services already use a different novel fixture source")
        if ugoira_root is not None and services.ugoira_root != ugoira_root:
            raise RuntimeError('different ugoira root')
        if ugoira_source is not None and services.ugoira_source is not ugoira_source:
            raise RuntimeError('different ugoira source')
        if recommendation_preferences_root is not None and services.recommendation_preferences_root != recommendation_preferences_root:
            raise RuntimeError('different recommendation preferences root')
        for name, value in (('preferences_root', preferences_root), ('discovery_root', discovery_root),
                            ('external_vault_root', external_vault_root), ('image_cache_root', image_cache_root),
                            ('following_sync_root', following_sync_root)):
            if value is not None and getattr(services, name) != value:
                raise RuntimeError('different application sidecar root')
        return services
