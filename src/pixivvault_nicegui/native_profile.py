"""Explicit native launch profile; never reads Cookie bytes or launches a client.

The settings file lives only under a newly created/marked profile directory.
A selected save parent is a *plan* until the native application calls
``provision_storage``. Existing CLI and synthetic fixtures do not use this
module unless their launcher explicitly opts in.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
import os
import re
from pathlib import Path

from .gate_refusal_state import record_gate_refusal
import sqlite3
import stat
from threading import RLock
from typing import Any

from .fs_paths import native_io_path, sqlite_readonly_uri
from .media_jobs import validate_media_roots, validate_readonly_boundaries


PROFILE_MARKER = '.pixivvault-native-profile.json'
STORAGE_MARKER = '.pixivvault-native-storage.json'
PROFILE_IDENTITY = b'{"application":"pixivvault-nicegui","purpose":"native-profile","version":1}\n'
STORAGE_IDENTITY = b'{"application":"pixivvault-nicegui","purpose":"native-storage-parent","version":1}\n'
PROFILE_DB = 'profile.sqlite3'
STORAGE_FOLDER = 'PixivVault-NiceGUI'
JOBS_BUSY = '処理中または待機中のジョブがあります。完了するか、ジョブ一覧で停止してからもう一度お試しください。'
FOLDER_ERRORS = {
    'folder_held': 'この保存先には結果不明の旧ジョブが保留されています。設定の「旧保存先の保留ジョブ」で対象を確認し、'
                   '「確認して手動再試行を準備」を押してから、保存先を選び直してください。自動では再実行しません。',
    'folder_stopped': '保存先を変更できませんでした。元の保存先を使います（取得停止中）',
    'folder_cookie': 'Cookieを読み込めないため保存先を変更できません。Cookieファイルを選び直してください。',
    'folder_storage': '取得停止履歴または保存先の所有を確認できません。元の設定を維持しました。別のフォルダを選んでください。',
    'folder_failed': '新しい保存先を開けないため元の設定に戻しました。フォルダの場所と書き込み権限を確認してください。',
    'folder_restore_failed': '保存先の復旧を確認できません。設定を再読込し、元の保存先の状態を確認してください。',
}
ROOT_NAMES = {
    'preferences_root': 'preferences',
    'recommendation_preferences_root': 'recommendation-preferences',
    'pixiv_download_root': 'artwork-originals',
    'novel_download_root': 'novels',
    'ugoira_root': 'ugoira',
    'legacy_zip_export_root': 'legacy-zip-exports',
    'discovery_root': 'discovery',
    'following_sync_root': 'following-sync',
    'image_cache_root': 'image-cache',
    'external_vault_root': 'external-vault',
    'save_export_root': 'export-staging',
    'similarity_index_root': 'similarity-index',
}
_UNSET = object()
_MAX_PREVIOUS_SAVE_PARENTS = 64
# Fixed product-owned children needed by native storage, including SQLite
# sidecars on ordinary Win32 paths. User/media-specific names are not part of
# this fixed save-folder budget.
_WINDOWS_MAX_STORAGE_CHILD_UNITS = 259  # MAX_PATH includes the trailing NUL.
_WINDOWS_STORAGE_CHILDREN = (
    (STORAGE_FOLDER, STORAGE_MARKER),
    (STORAGE_FOLDER, ROOT_NAMES['preferences_root'], 'preferences.sqlite3-journal'),
    (STORAGE_FOLDER, ROOT_NAMES['recommendation_preferences_root'], 'preferences.sqlite3-journal'),
    (STORAGE_FOLDER, ROOT_NAMES['pixiv_download_root'], '.pixivvault-managed-metadata.sqlite3-journal'),
    (STORAGE_FOLDER, ROOT_NAMES['pixiv_download_root'], '.pixivvault-managed-scheduler.sqlite3-journal'),
    (STORAGE_FOLDER, ROOT_NAMES['pixiv_download_root'], '.pixivvault-legacy-author-sync.sqlite3-journal'),
    # The two longest fixed names: a thumbnail cache entry and a vault file.
    (STORAGE_FOLDER, ROOT_NAMES['image_cache_root'], 'f' * 64 + '.cache'),
    (STORAGE_FOLDER, ROOT_NAMES['external_vault_root'], 'generations', 'f' * 32, 'known-result-origin.enc'),
)


@dataclass(frozen=True, slots=True)
class FolderRejection:
    """A selection-specific reason shared by settings and the reloaded shell."""

    message: str


def folder_error_message(result: str | FolderRejection) -> str:
    return result.message if isinstance(result, FolderRejection) else FOLDER_ERRORS.get(result, JOBS_BUSY)


def plain_storage_message(message: str) -> str:
    for detail, label in (
        ('ハッシュ検証', 'ファイル内容の照合'),
        ('reparse point', '特殊なファイルやフォルダー'),
        ('ハードリンク', '別の場所と共有されているファイル'),
        ('所有バインディング', '保存先の管理記録'),
    ):
        message = message.replace(detail, label)
    return message


class NativeProfileError(ValueError):
    """User-safe fixed diagnostic; never includes a filesystem path or secret."""


def validate_new_save_parent_length(parent: Path | None) -> None:
    """Reject an unusable new Windows selection without touching its files."""
    if os.name != 'nt' or parent is None:
        return
    longest = max(len(str(parent.joinpath(*child)).encode('utf-16-le', errors='surrogatepass')) // 2
                  for child in _WINDOWS_STORAGE_CHILDREN)
    if longest > _WINDOWS_MAX_STORAGE_CHILD_UNITS:
        raise NativeProfileError('保存先のパスが長すぎます。元の保存先は変更していません。')


class NativeProfileConflict(NativeProfileError):
    """The same profile was changed by another window/process."""


class NativeSaveDestinationHeld(NativeProfileError):
    """An unresolved old save generation still owns this destination."""


class NativeProfileReferenceUnavailable(NativeProfileError):
    """A previously selected *reference* went missing; settings remain intact.

    The native launcher may offer an offline repair page for this category.
    Unknown ownership, reparse, invalid profile schema or overlap are different
    errors and must never be silently treated as a missing selection.
    """


class NativeProfileSourceUnavailable(NativeProfileError):
    """An existing legacy reference is not a standalone frozen copy."""


@dataclass(frozen=True, slots=True)
class NativeSaveWriter:
    """Identity of the sole old writer; retained as evidence after a crash."""

    parent: Path
    job_id: str
    attempt: int
    state: str = 'draining'


def _checked_save_writer(writer, previous, current):
    if writer is None:
        return None
    if (type(writer) is not NativeSaveWriter or not isinstance(writer.parent, Path)
            or writer.parent not in previous
            or not isinstance(writer.job_id, str) or re.fullmatch(r'[0-9a-f]{32}', writer.job_id) is None
            or type(writer.attempt) is not int or writer.attempt < 1
            or writer.state not in ('draining', 'interrupted')
            or (writer.state == 'draining' and writer.parent == current)):
        raise NativeProfileError('保存先切替の記録を確認できません。')
    return writer


@dataclass(frozen=True, slots=True)
class NativeProfileSnapshot:
    revision: int
    cookie_file: Path | None = None
    save_parent: Path | None = None
    library_readonly_db: Path | None = None
    library_image_root: Path | None = None
    similarity_model_file: Path | None = None
    similarity_provider: str = 'auto'
    similarity_auto: bool = False
    previous_save_parents: tuple[Path, ...] = ()
    previous_save_writer: NativeSaveWriter | None = None
    queued_save_handoff: str | None = None
    save_drain: str | None = None
    save_generation: int = 0


def _previous_save_parents(values, current):
    # A disconnected old location must not prevent launch or a settings update.
    # The read-only catalog checks each live path and its owner marker before use.
    if type(values) is not tuple or len(values) > _MAX_PREVIOUS_SAVE_PARENTS:
        raise NativeProfileError('Invalid previous save locations')
    result = []
    for raw in values:
        if (not isinstance(raw, (str, Path)) or not str(raw) or chr(0) in str(raw)):
            raise NativeProfileError('Invalid previous save location')
        value = Path(raw)
        if not value.is_absolute() or value == value.parent or '..' in value.parts:
            raise NativeProfileError('Invalid previous save location')
        if value != current and value not in result:
            result.append(value)
    return tuple(result)


def previous_save_parents_after_change(snapshot, destination, *, retain_source=True):
    """History for the same CAS that changes the active save destination."""
    history = snapshot.previous_save_parents
    if retain_source and snapshot.save_parent is not None:
        history = (snapshot.save_parent, *history)
    return _previous_save_parents(history, destination)


def _absolute(path: Any, *, kind: str) -> Path | None:
    if path is None:
        return None
    if not isinstance(path, (str, Path)) or not str(path) or '\x00' in str(path):
        raise NativeProfileError('選択したパスが不正です。')
    value = Path(path)
    from .test_owner_runtime import require_inside
    require_inside(value)
    if not value.is_absolute():
        raise NativeProfileError('絶対パスを選択してください。')
    if '..' in value.parts:
        raise NativeProfileError('親ディレクトリ参照は使用できません。')
    if value == value.parent:
        raise NativeProfileError('ドライブの直下は設定できません。')
    _assert_chain(value, kind=kind)
    return value


def _assert_chain(path: Path, *, kind: str = 'directory') -> None:
    """Reject every known symlink/junction, not just the final component."""
    for component in (path, *path.parents):
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            record_gate_refusal("local")
            raise NativeProfileError('選択先を確認できません。') from None
        if (stat.S_ISLNK(info.st_mode) or
                getattr(info, 'st_file_attributes', 0) & 0x400):
            raise NativeProfileError('リンクやreparse pointは使用できません。')
        if component == path and kind == 'file':
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise NativeProfileError('通常のファイルを選択してください。')
        elif not stat.S_ISDIR(info.st_mode):
            raise NativeProfileError('保存先はフォルダを選択してください。')


def _existing(path: Path | None, *, kind: str) -> None:
    if path is None:
        return
    _assert_chain(path, kind=kind)
    if not path.exists():
        raise NativeProfileReferenceUnavailable(
            '選択したファイルが見つかりません。' if kind == 'file'
            else '選択した保存先が見つかりません。')
    if kind == 'file' and not path.is_file():
        raise NativeProfileError('選択したファイルがありません。')
    if kind == 'directory' and not path.is_dir():
        raise NativeProfileError('選択した保存先がありません。')


def _owned_marker(root: Path, marker: str, identity: bytes) -> None:
    path = root / marker
    _assert_chain(path, kind='file')
    try:
        if (not path.is_file() or path.stat().st_size != len(identity) or
                path.read_bytes() != identity):
            raise NativeProfileError('このフォルダは新アプリ専用領域ではありません。')
    except OSError:
        record_gate_refusal("local")
        raise NativeProfileError('専用領域の所有情報を確認できません。') from None


def _create_marker(root: Path, marker: str, identity: bytes) -> None:
    """Never mark an existing unowned directory as if this app created it."""
    _assert_chain(root)
    if root.exists():
        _owned_marker(root, marker, identity)
        return
    if not root.parent.is_dir():
        raise NativeProfileError('専用領域の親フォルダがありません。')
    try:
        root.mkdir(exist_ok=False)
        _assert_chain(root)
        with (root / marker).open('xb') as stream:
            stream.write(identity)
            stream.flush()
            os.fsync(stream.fileno())
    except (OSError, ValueError):
        raise NativeProfileError('専用領域を作成できませんでした。') from None


def _check_config(snapshot: NativeProfileSnapshot, profile_root: Path,
                  *, live_paths: bool, legacy_live_paths: bool = True, defer_default_model=False) -> NativeProfileSnapshot:
    if not isinstance(snapshot, NativeProfileSnapshot) or type(snapshot.revision) is not int or snapshot.revision < 0:
        raise NativeProfileError('保存された設定の形式が不正です。')
    if (snapshot.similarity_provider not in ('auto', 'cuda', 'cpu')
            or type(snapshot.similarity_auto) is not bool):
        raise NativeProfileError('解析の実行方式が不正です。')
    paths = {
        'cookie_file': 'file', 'save_parent': 'directory',
        'library_readonly_db': 'file', 'library_image_root': 'directory',
        'similarity_model_file': 'file',
    }
    for name, kind in paths.items():
        value = getattr(snapshot, name)
        if value is not None:
            _absolute(value, kind=kind)
            if live_paths and (legacy_live_paths or name not in ('library_readonly_db', 'library_image_root')):
                _existing(value, kind=kind)
    if (snapshot.library_readonly_db is None) != (snapshot.library_image_root is None):
        raise NativeProfileError('参照するデータベースと画像フォルダーは両方を指定してください。')
    if live_paths and legacy_live_paths and snapshot.library_readonly_db is not None:
        from .library_repository import require_frozen_library_copy
        try:
            require_frozen_library_copy(snapshot.library_readonly_db)
        except (OSError, ValueError):
            raise NativeProfileSourceUnavailable('参照用のデータベースのコピーを確認してください。') from None
    if snapshot.cookie_file is not None:
        validate_media_roots(profile_root, snapshot.cookie_file.parent)
    # Resolve only for a usable image source. The returned launch settings
    # pass the same storage fences as a selection, but are never persisted.
    if (live_paths and snapshot.similarity_model_file is None and snapshot.save_parent is not None
            and (snapshot.cookie_file is not None or snapshot.library_readonly_db is not None)):
        from .egara_inference import default_model_candidate, default_model_path
        # Only the ordinary managed launch can defer the optional bundled
        # model. Preserve the same read-only boundary before creating storage.
        if defer_default_model and not snapshot.similarity_auto and snapshot.library_readonly_db is None:
            model = default_model_candidate()
        else:
            model = default_model_path()
        if model is not None:
            snapshot = replace(snapshot, similarity_model_file=model)
    if snapshot.similarity_model_file is not None:
        if snapshot.save_parent is None:
            raise NativeProfileError('解析には専用の保存先が必要です。')
        validate_media_roots(profile_root, snapshot.similarity_model_file.parent)
        # A saved parent alone has no image to analyze. Do not silently
        # provision a writeable inference ledger for an unbound source.
        # Existing externally-inconsistent profiles still need to be readable
        # by peek() so the native offline repair screen can be reached.
        if (live_paths and snapshot.cookie_file is None
                and snapshot.library_readonly_db is None):
            raise NativeProfileReferenceUnavailable(
                '解析する画像の参照元がありません。Cookieまたは作品の参照先を確認してください。')
    elif live_paths and snapshot.similarity_auto:
        # A stale stored profile uses the same repair path; a new update is
        # refused transactionally without changing its prior revision.
        raise NativeProfileReferenceUnavailable('自動解析にはモデルの選択が必要です。')
    if live_paths and snapshot.save_parent is not None:
        plan_storage(snapshot, profile_root)
    return snapshot


def default_save_parent(profile_root: Path) -> Path:
    return profile_root.with_name(f'{profile_root.name}-storage')


def plan_storage(snapshot: NativeProfileSnapshot, profile_root: Path) -> dict[str, Path]:
    """Compute non-overlapping launch roots without creating anything there."""
    if snapshot.save_parent is None:
        return {}
    parent = _absolute(snapshot.save_parent, kind='directory')
    _existing(parent, kind='directory')
    profile = _absolute(profile_root, kind='directory')
    base = parent / STORAGE_FOLDER
    _assert_chain(base)
    if base.exists():
        _owned_marker(base, STORAGE_MARKER, STORAGE_IDENTITY)
    paths = {name: base / suffix for name, suffix in ROOT_NAMES.items()}
    for path in paths.values():
        _assert_chain(path)
    readonly = tuple(value for value in (
        snapshot.library_image_root,
        snapshot.library_readonly_db.parent if snapshot.library_readonly_db else None,
        snapshot.cookie_file.parent if snapshot.cookie_file else None,
        snapshot.similarity_model_file.parent if snapshot.similarity_model_file else None,
    ) if value is not None)
    try:
        validate_media_roots(*paths.values())
        validate_readonly_boundaries((base, profile), readonly)
        validate_media_roots(base, profile)
    except ValueError:
        message = '設定領域、元データ、保存先が重なっています。'
        if snapshot.cookie_file is not None:
            message += 'Cookieファイルのあるフォルダとその中のフォルダも保存先には使えません。'
        raise NativeProfileError(message) from None
    return paths


def provision_storage(snapshot: NativeProfileSnapshot, profile_root: Path, *, defer_default_model=False) -> dict[str, Path]:
    """Own only the empty managed parent marker after profile validation.

    App service owners later create each separate output root with their own
    existing markers. Persisting a profile alone does not provision storage.
    """
    from .test_owner_runtime import require_inside
    require_inside(profile_root)
    for value in (snapshot.cookie_file, snapshot.save_parent, snapshot.library_readonly_db, snapshot.library_image_root, snapshot.similarity_model_file):
        if value is not None: require_inside(value)
    snapshot = _check_config(snapshot, _absolute(profile_root, kind='directory'), live_paths=True,
                             defer_default_model=defer_default_model)
    paths = plan_storage(snapshot, profile_root)
    if paths:
        base = next(iter(paths.values())).parent
        _create_marker(base, STORAGE_MARKER, STORAGE_IDENTITY)
        plan_storage(snapshot, profile_root)
    return paths


EARLY_STORES = {'preferences_root':'preferences',
                'recommendation_preferences_root':'recommendations',
                'following_sync_root':'following', 'external_vault_root':'vault'}

def effective_native_root(profile_root, key, configured):
    """The same cold-start decision used by launch, record inventory and restore advice."""
    suffix = EARLY_STORES.get(key)
    if suffix is None or profile_root is None:
        return configured
    profile = Path(profile_root)
    early = profile.with_name(f'{profile.name}-startup-{suffix}')
    return early if configured is None or early.exists() else configured

def native_kwargs(snapshot: NativeProfileSnapshot, profile_root: Path, *, defer_default_model=False) -> dict:
    """Pure, opt-in flat RunConfig kwargs for the native launcher/--check.

    Does not create roots, read Cookie bytes or override explicit CLI inputs.
    The caller performs next-start ``provision_storage`` only after approval
    and a fresh revision comparison.
    """
    if not isinstance(snapshot, NativeProfileSnapshot):
        raise NativeProfileError('profile設定値が不正です。')
    from .test_owner_runtime import require_inside
    require_inside(profile_root)
    for value in (snapshot.cookie_file, snapshot.save_parent, snapshot.library_readonly_db, snapshot.library_image_root, snapshot.similarity_model_file):
        if value is not None: require_inside(value)
    snapshot = _check_config(snapshot, _absolute(profile_root, kind='directory'), live_paths=True,
                             defer_default_model=defer_default_model)
    plan = plan_storage(snapshot, profile_root)
    values = {}
    if snapshot.cookie_file is not None:
        values['pixiv_cookie_file'] = snapshot.cookie_file
    if plan:
        values['preferences_root'] = plan['preferences_root']
        if snapshot.cookie_file is not None:
            for name in ('pixiv_download_root','novel_download_root','ugoira_root',
                         'legacy_zip_export_root','discovery_root','image_cache_root',
                         'external_vault_root','save_export_root',
                         'recommendation_preferences_root','following_sync_root'):
                values[name] = plan[name]
        elif snapshot.library_readonly_db is not None:
            values['recommendation_preferences_root'] = plan['recommendation_preferences_root']
    # These local settings can be used before configuring authenticated media.
    # Retain first-run stores after setup and preserve existing managed stores.
    for key in EARLY_STORES:
        if key == 'following_sync_root' and snapshot.cookie_file is None:
            continue
        configured = values.get(key)
        startup_root = effective_native_root(profile_root, key, configured)
        if configured is not None and startup_root == configured:
            continue
        require_inside(startup_root)
        _assert_chain(startup_root)
        try:
            validate_media_roots(startup_root, profile_root, *plan.values())
            validate_readonly_boundaries((startup_root,), tuple(v for v in (
                snapshot.cookie_file.parent if snapshot.cookie_file else None,
                snapshot.library_readonly_db.parent if snapshot.library_readonly_db else None,
                snapshot.library_image_root,
                snapshot.similarity_model_file.parent if snapshot.similarity_model_file else None,
            ) if v is not None))
        except ValueError:
            raise NativeProfileError('起動時設定領域が保存元・保存先と重なっています。') from None
        values[key] = startup_root
    if snapshot.library_readonly_db is not None:
        values['library_readonly_db'] = snapshot.library_readonly_db
        values['library_image_root'] = snapshot.library_image_root
    if plan and snapshot.similarity_model_file is not None:
        values.update(similarity_index_root=plan['similarity_index_root'],
                      similarity_model_file=snapshot.similarity_model_file,
                      similarity_provider=snapshot.similarity_provider,
                      similarity_auto=snapshot.similarity_auto)
    return values


class NativeProfileStore:
    """SQLite CAS transactions inside an explicitly owned profile directory."""

    def __init__(self, root: Path):
        self.root = _absolute(root, kind='directory')
        _create_marker(self.root, PROFILE_MARKER, PROFILE_IDENTITY)
        self.path = self.root / PROFILE_DB
        _assert_chain(self.path, kind='file')
        existed = self.path.exists()
        self._lock = RLock()
        self._closed = False
        self._connection = None
        try:
            self._connection = sqlite3.connect(str(self.path), timeout=4,
                                               isolation_level=None, check_same_thread=False)
            if not existed:
                self._connection.execute('BEGIN IMMEDIATE')
                try:
                    self._connection.execute('CREATE TABLE native_profile_identity (purpose TEXT NOT NULL)')
                    self._connection.execute('INSERT INTO native_profile_identity VALUES (?)', ('native-profile-v1',))
                    self._connection.execute('''CREATE TABLE native_profile_state
                        (id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL,
                         cookie_file TEXT, save_parent TEXT,
                         library_readonly_db TEXT, library_image_root TEXT)''')
                    self._connection.execute('INSERT INTO native_profile_state VALUES (1,0,NULL,NULL,NULL,NULL)')
                    self._connection.execute('COMMIT')
                except Exception:
                    self._connection.execute('ROLLBACK')
                    raise
            self.snapshot()
        except Exception:
            if self._connection is not None:
                self._connection.close()
            self._closed = True
            raise NativeProfileError('専用profileを読み込めませんでした。旧設定は変更していません。') from None

    @staticmethod
    def _read_row(connection, root: Path) -> NativeProfileSnapshot:
        identity = connection.execute('SELECT purpose FROM native_profile_identity').fetchall()
        rows = connection.execute('''SELECT revision,cookie_file,save_parent,
            library_readonly_db,library_image_root FROM native_profile_state WHERE id=1''').fetchall()
        if identity != [('native-profile-v1',)] or len(rows) != 1:
            raise NativeProfileError('profile所有情報が不正です。')
        revision, cookie, parent, old_db, old_image = rows[0]
        if type(revision) is not int or revision < 0 or any(
                value is not None and (type(value) is not str or not value)
                for value in (cookie, parent, old_db, old_image)):
            raise NativeProfileError('profile設定値が不正です。')
        model, provider, automatic = None, 'auto', 0
        exists = connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='native_inference_state'").fetchone()
        if exists:
            settings = connection.execute('SELECT model_file,provider,automatic FROM native_inference_state WHERE id=1').fetchall()
            if len(settings) != 1:
                raise NativeProfileError('解析設定が不正です。')
            model, provider, automatic = settings[0]
            if (model is not None and (type(model) is not str or not model)
                    or type(provider) is not str or automatic not in (0, 1)):
                raise NativeProfileError('解析設定が不正です。')
        previous = ()
        if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_previous_save_parents'").fetchone():
            rows = connection.execute('SELECT position, path FROM native_previous_save_parents ORDER BY position LIMIT ?',
                                      (_MAX_PREVIOUS_SAVE_PARENTS + 1,)).fetchall()
            if any(position != i or type(path) is not str
                   for i, (position, path) in enumerate(rows)):
                raise NativeProfileError('Invalid previous save locations')
            previous = _previous_save_parents(tuple(path for _, path in rows), Path(parent) if parent else None)
            if len(previous) != len(rows):
                raise NativeProfileError('Invalid previous save locations')
        old_writer = None
        if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_previous_save_writer'").fetchone():
            writers = connection.execute('SELECT parent,job_id,attempt,state FROM native_previous_save_writer WHERE id=1').fetchall()
            if writers:
                path, job_id, attempt, state = writers[0]
                old_writer = _checked_save_writer(NativeSaveWriter(Path(path), job_id, attempt, state),
                                                  previous, Path(parent) if parent else None)
        handoff = None
        if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_queued_save_handoff'").fetchone():
            handoff_row = connection.execute('SELECT token FROM native_queued_save_handoff WHERE id=1').fetchone()
            if handoff_row is not None:
                handoff = handoff_row[0]
                if type(handoff) is not str or re.fullmatch(r'[a-f0-9]{32}', handoff) is None or parent is None:
                    raise NativeProfileError('保存待ちの引継ぎ記録が不正です。')
        drain = None
        if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_save_drain'").fetchone():
            row = connection.execute('SELECT witness FROM native_save_drain WHERE id=1').fetchone()
            if row is not None:
                # A damaged witness must still fence its old writer. Recovery
                # can report this separately while the selected root opens.
                drain = row[0] if isinstance(row[0], str) and len(row[0]) <= 256_000 else ''
        generation = 0
        if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_save_generation'").fetchone():
            row = connection.execute('SELECT generation FROM native_save_generation WHERE id=1').fetchone()
            if row is not None:
                generation = row[0]
                if type(generation) is not int or not 0 <= generation <= revision:
                    raise NativeProfileError('保存先の世代が不正です。')
        snapshot = NativeProfileSnapshot(revision, *(Path(p) if p is not None else None
                                                       for p in (cookie,parent,old_db,old_image)),
                                         Path(model) if model is not None else None,
                                         provider, bool(automatic), previous, old_writer, handoff, drain, generation)
        _check_config(snapshot, root, live_paths=False)
        return snapshot

    def _row(self) -> NativeProfileSnapshot:
        return self._read_row(self._connection, self.root)

    @classmethod
    def peek(cls, root: Path) -> NativeProfileSnapshot:
        """Read-only native startup inspection; never creates a profile or DB.

        Returns an empty unconfigured snapshot if the explicit directory does
        not exist. Rejects unknown existing folders/files instead of adopting.
        """
        folder = _absolute(root, kind='directory')
        if not folder.exists():
            return NativeProfileSnapshot(0)
        _owned_marker(folder, PROFILE_MARKER, PROFILE_IDENTITY)
        path = folder / PROFILE_DB
        _assert_chain(path, kind='file')
        if not path.is_file():
            raise NativeProfileError('専用profileを読み込めませんでした。旧設定は変更していません。')
        # A copied/in-flight SQLite file with WAL/journal sidecars cannot be
        # treated as a complete immutable snapshot. --check never recovers it.
        from .fs_paths import path_entry_exists
        try:
            pending = any(path_entry_exists(Path(str(path) + suffix))
                          for suffix in ('-wal', '-shm', '-journal'))
        except OSError:
            record_gate_refusal("local")
            pending = True
        if pending:
            raise NativeProfileError('profileの読取専用状態を確認できませんでした。')
        from .managed_network_stop_gate import (
            ManagedNetworkGateStorageError, _attach_gate_cleanup, _carry_gate_cleanup, _gate_cleanup,
        )
        try:
            connection = sqlite3.connect(sqlite_readonly_uri(path, immutable=True), uri=True, timeout=4)
            with _gate_cleanup(connection.close, 'native profile database close failed', authority='local'):
                return cls._read_row(connection, folder)
        except Exception as error:
            record_gate_refusal("local")
            failure = NativeProfileError('専用profileを読み込めませんでした。旧設定は変更していません。')
            if isinstance(error, ManagedNetworkGateStorageError):
                _attach_gate_cleanup(failure, error)
            raise _carry_gate_cleanup(error, failure) from None

    @property
    def cookie_selection_configured(self) -> bool:
        # UI route eligibility only. Admission re-reads the owned profile.
        return self._cookie_selection_configured

    def snapshot(self) -> NativeProfileSnapshot:
        with self._lock:
            if self._closed:
                raise NativeProfileError('profileは閉じられています。')
            try:
                self._connection.execute('BEGIN')
                result = self._row()
                self._connection.execute('COMMIT')
                self._cookie_selection_configured = result.cookie_file is not None
                return result
            except Exception:
                record_gate_refusal('local')
                self._connection.execute('ROLLBACK')
                raise NativeProfileError('profileを読み込めませんでした。旧設定は保持しています。') from None

    def record_interrupted_save_writer(self, snapshot: NativeProfileSnapshot) -> NativeProfileSnapshot:
        # Caller must already hold the unique Native instance lease, so an
        # abandoned generation cannot be mistaken for a writer still alive.
        writer = snapshot.previous_save_writer
        if writer is None or writer.state != 'draining':
            return snapshot
        return self.update(expected_revision=snapshot.revision,
                           previous_save_writer=replace(writer, state='interrupted'))

    def update(self, *, cookie_file=_UNSET, save_parent=_UNSET, expected_revision: int,
               library_readonly_db=_UNSET, library_image_root=_UNSET,
               similarity_model_file=_UNSET, similarity_provider=_UNSET,
               similarity_auto=_UNSET, previous_save_parents=_UNSET, previous_save_writer=_UNSET,
               queued_save_handoff=_UNSET, save_drain=_UNSET,
               _restore_save_generation=_UNSET, _cookie_adoptions=(),
               _returning_to_source=False) -> NativeProfileSnapshot:
        if type(expected_revision) is not int or expected_revision < 0:
            raise NativeProfileError('profileの世代が不正です。')
        with self._lock:
            if self._closed:
                raise NativeProfileError('profileは閉じられています。')
            try:
                self._connection.execute('BEGIN IMMEDIATE')
                previous = self._row()
                if previous.revision != expected_revision:
                    raise NativeProfileConflict('別の画面で変更されています。再読込してください。')
                candidate = NativeProfileSnapshot(
                    expected_revision,
                    previous.cookie_file if cookie_file is _UNSET else _absolute(cookie_file, kind='file'),
                    previous.save_parent if save_parent is _UNSET else _absolute(save_parent, kind='directory'),
                    previous.library_readonly_db if library_readonly_db is _UNSET else _absolute(library_readonly_db, kind='file'),
                    previous.library_image_root if library_image_root is _UNSET else _absolute(library_image_root, kind='directory'),
                    previous.similarity_model_file if similarity_model_file is _UNSET else _absolute(similarity_model_file, kind='file'),
                    previous.similarity_provider if similarity_provider is _UNSET else similarity_provider,
                    previous.similarity_auto if similarity_auto is _UNSET else similarity_auto)
                candidate = replace(candidate, previous_save_parents=_previous_save_parents(
                    previous.previous_save_parents if previous_save_parents is _UNSET else previous_save_parents,
                    candidate.save_parent))
                if candidate.save_parent != previous.save_parent:
                    # Going back to the folder a switch started from must not be refused.
                    if _restore_save_generation is _UNSET and not _returning_to_source:
                        validate_new_save_parent_length(candidate.save_parent)
                    self.assert_save_destination_available(candidate.save_parent)
                writer = previous.previous_save_writer if previous_save_writer is _UNSET else previous_save_writer
                if (previous_save_writer is _UNSET and writer is not None
                        and writer.state == 'interrupted' and writer.parent not in candidate.previous_save_parents):
                    # Selecting the old folder again is an explicit branch, not
                    # permission to restart the unresolved previous job.
                    writer = None
                candidate = replace(candidate, previous_save_writer=_checked_save_writer(
                    writer, candidate.previous_save_parents, candidate.save_parent))
                token = previous.queued_save_handoff if queued_save_handoff is _UNSET else queued_save_handoff
                if token is not None and (type(token) is not str or re.fullmatch(r'[a-f0-9]{32}', token) is None
                                          or candidate.save_parent is None):
                    raise NativeProfileError('保存待ちの引継ぎ記録が不正です。')
                if (previous.queued_save_handoff is not None and candidate.save_parent != previous.save_parent
                        and queued_save_handoff is _UNSET):
                    raise NativeProfileError('保存待ちの引継ぎの確認が必要です。')
                if (previous.save_drain is not None and candidate.save_parent != previous.save_parent
                        and save_drain is _UNSET):
                    raise NativeProfileError('旧保存先の引継ぎの確認が必要です。')
                drain = previous.save_drain if save_drain is _UNSET else save_drain
                if _restore_save_generation is not _UNSET:
                    generation = _restore_save_generation
                    if type(generation) is not int or not 0 <= generation <= expected_revision:
                        raise NativeProfileError('保存先の世代が不正です。')
                else:
                    generation = (expected_revision + 1 if candidate.save_parent != previous.save_parent
                                  and candidate.save_parent is not None else previous.save_generation)
                candidate = replace(candidate, queued_save_handoff=token, save_drain=drain, save_generation=generation)
                if save_drain is not _UNSET and drain is not None:
                    from .native_save_drain import SaveDrain
                    if not isinstance(drain, str) or len(drain) > 256_000:
                        raise NativeProfileError('旧保存先の引継ぎ記録が不正です。')
                    SaveDrain.decode(drain, replace(candidate, revision=expected_revision + 1))
                cookie_only = (cookie_file is not _UNSET and all(value is _UNSET for value in
                    (save_parent, library_readonly_db, library_image_root, similarity_model_file,
                     similarity_provider, similarity_auto, previous_save_parents, previous_save_writer,
                     queued_save_handoff, save_drain)))
                if candidate.library_readonly_db is not None and candidate.library_image_root is None:
                    from .library_repository import legacy_library_image_root
                    try:
                        images = legacy_library_image_root(candidate.library_readonly_db)
                        validate_readonly_boundaries((self.root,), (images,))
                    except (OSError, ValueError, sqlite3.Error):
                        raise NativeProfileError('旧DBの保存先を確認できません。画像フォルダーを明示してください。') from None
                    candidate = replace(candidate, library_image_root=images)
                _check_config(candidate, self.root, live_paths=True, legacy_live_paths=not cookie_only)
                if candidate == previous:
                    self._connection.execute('COMMIT')
                    self._cookie_selection_configured = previous.cookie_file is not None
                    return previous
                self._connection.execute('''UPDATE native_profile_state SET revision=?,
                    cookie_file=?,save_parent=?,library_readonly_db=?,library_image_root=? WHERE id=1''',
                    (expected_revision+1, *(str(value) if value is not None else None
                                            for value in (candidate.cookie_file,candidate.save_parent,
                                                          candidate.library_readonly_db,candidate.library_image_root))))
                # Separate optional table keeps old profile rows readable. Peek
                # never creates/migrates it; both writes share this transaction.
                self._connection.execute('''CREATE TABLE IF NOT EXISTS native_inference_state
                    (id INTEGER PRIMARY KEY CHECK(id=1), model_file TEXT,
                     provider TEXT NOT NULL, automatic INTEGER NOT NULL)''')
                self._connection.execute('INSERT OR REPLACE INTO native_inference_state VALUES(1,?,?,?)',
                    (str(candidate.similarity_model_file) if candidate.similarity_model_file else None,
                     candidate.similarity_provider, int(candidate.similarity_auto)))
                if candidate.previous_save_parents != previous.previous_save_parents:
                    self._connection.execute('''CREATE TABLE IF NOT EXISTS native_previous_save_parents
                        (position INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE)''')
                    self._connection.execute('DELETE FROM native_previous_save_parents')
                    self._connection.executemany('INSERT INTO native_previous_save_parents VALUES(?,?)',
                        ((index, str(value)) for index, value in enumerate(candidate.previous_save_parents)))
                if candidate.previous_save_writer != previous.previous_save_writer:
                    self._connection.execute('''CREATE TABLE IF NOT EXISTS native_previous_save_writer
                        (id INTEGER PRIMARY KEY CHECK(id=1), parent TEXT NOT NULL, job_id TEXT NOT NULL,
                         attempt INTEGER NOT NULL, state TEXT NOT NULL)''')
                    if candidate.previous_save_writer is None:
                        self._connection.execute('DELETE FROM native_previous_save_writer WHERE id=1')
                    else:
                        value = candidate.previous_save_writer
                        self._connection.execute('INSERT OR REPLACE INTO native_previous_save_writer VALUES(1,?,?,?,?)',
                                                 (str(value.parent), value.job_id, value.attempt, value.state))
                if candidate.queued_save_handoff != previous.queued_save_handoff:
                    self._connection.execute('''CREATE TABLE IF NOT EXISTS native_queued_save_handoff
                        (id INTEGER PRIMARY KEY CHECK(id=1), token TEXT NOT NULL)''')
                    if token is None:
                        self._connection.execute('DELETE FROM native_queued_save_handoff WHERE id=1')
                    else:
                        self._connection.execute('INSERT OR REPLACE INTO native_queued_save_handoff VALUES(1,?)',
                                                 (token,))
                if candidate.save_drain != previous.save_drain:
                    self._connection.execute('''CREATE TABLE IF NOT EXISTS native_save_drain
                        (id INTEGER PRIMARY KEY CHECK(id=1), witness TEXT NOT NULL)''')
                    if drain is None:
                        self._connection.execute('DELETE FROM native_save_drain WHERE id=1')
                    else:
                        self._connection.execute('INSERT OR REPLACE INTO native_save_drain VALUES(1,?)', (drain,))
                if candidate.save_generation != previous.save_generation:
                    self._connection.execute('''CREATE TABLE IF NOT EXISTS native_save_generation
                        (id INTEGER PRIMARY KEY CHECK(id=1), generation INTEGER NOT NULL)''')
                    self._connection.execute('INSERT OR REPLACE INTO native_save_generation VALUES(1,?)', (generation,))
                adoption_table = self._connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_cookie_adoptions'").fetchone()
                if adoption_table and previous.cookie_file is not None and previous.cookie_file != candidate.cookie_file:
                    self._connection.execute(
                        'UPDATE native_cookie_adoptions SET selected_revision=? WHERE cookie_path=? AND selected_revision<?',
                        (expected_revision, str(previous.cookie_file), expected_revision))
                if _cookie_adoptions:
                    if type(_cookie_adoptions) is not tuple or len(_cookie_adoptions) > 2:
                        raise NativeProfileError('Cookie adoption rejected')
                    self._connection.execute('''CREATE TABLE IF NOT EXISTS native_cookie_adoptions
                        (cookie_path TEXT PRIMARY KEY, cookie_sha TEXT NOT NULL,
                         metadata_sha TEXT NOT NULL, revision INTEGER NOT NULL,
                         selected_revision INTEGER NOT NULL)''')
                    for item in _cookie_adoptions:
                        if (type(item) is not tuple or len(item) != 3 or
                                not isinstance(item[0], Path) or
                                item[0] not in (previous.cookie_file, candidate.cookie_file) or
                                any(type(value) is not str or re.fullmatch(r'[0-9a-f]{64}', value) is None
                                    for value in item[1:])):
                            raise NativeProfileError('Cookie adoption rejected')
                        existing = self._connection.execute(
                            'SELECT cookie_sha,metadata_sha FROM native_cookie_adoptions WHERE cookie_path=?',
                            (str(item[0]),)).fetchone()
                        if existing is not None and existing != item[1:]:
                            raise NativeProfileConflict('Cookie adoption rejected')
                        self._connection.execute('''INSERT INTO native_cookie_adoptions VALUES (?,?,?,?,?)
                            ON CONFLICT(cookie_path) DO NOTHING''',
                            (str(item[0]), item[1], item[2], expected_revision + (item[0] == candidate.cookie_file),
                             expected_revision + (item[0] == candidate.cookie_file)))
                    if self._connection.execute('SELECT COUNT(*) FROM native_cookie_adoptions').fetchone()[0] > 64:
                        raise NativeProfileError('Cookie adoption rejected')
                self._connection.execute('COMMIT')
                self._cookie_selection_configured = candidate.cookie_file is not None
                return replace(candidate, revision=expected_revision+1)
            except NativeProfileConflict:
                if self._connection.in_transaction:
                    self._connection.execute('ROLLBACK')
                raise
            except NativeProfileError:
                if self._connection.in_transaction:
                    self._connection.execute('ROLLBACK')
                raise  # This module's bounded diagnostics never include secrets.
            except Exception:
                if self._connection.in_transaction:
                    self._connection.execute('ROLLBACK')
                raise NativeProfileError('保存できませんでした。旧設定は変更していません。') from None

    def read_save_drain(self):
        with self._lock:
            try:
                self._connection.execute('BEGIN')
                snapshot = self._row()
                drain = self._save_drain_with_children(snapshot)
                self._connection.execute('COMMIT')
                return snapshot, drain
            except BaseException:
                if self._connection.in_transaction:
                    self._connection.execute('ROLLBACK')
                raise

    def _save_drain_with_children(self, snapshot):
        from .native_save_drain import SaveDrain

        drain = SaveDrain.decode(snapshot.save_drain, snapshot)
        if self._connection.execute("SELECT 1 FROM sqlite_master WHERE name='native_save_drain_jobs'").fetchone():
            children = self._connection.execute(
                'SELECT kind,job_id,attempt FROM native_save_drain_jobs WHERE generation=?', (drain.generation,))
            drain = replace(drain, jobs=SaveDrain.checked_jobs((*drain.jobs, *children)))
        return drain

    def append_save_drain_job(self, generation, item):
        """Extend a committed run's old-generation acceptance before job dispatch."""
        from .native_save_drain import SaveDrain

        with self._lock:
            try:
                self._connection.execute('BEGIN IMMEDIATE')
                snapshot = self._row()
                drain = SaveDrain.decode(snapshot.save_drain, snapshot)
                SaveDrain.checked_jobs((*drain.jobs, item))
                if drain.generation != generation:
                    raise NativeProfileConflict('旧保存先の引継ぎ記録が変わりました。')
                self._connection.execute('''CREATE TABLE IF NOT EXISTS native_save_drain_jobs
                    (generation INTEGER NOT NULL, kind TEXT NOT NULL, job_id TEXT NOT NULL, attempt INTEGER NOT NULL,
                     PRIMARY KEY (generation,kind,job_id))''')
                self._connection.execute('INSERT INTO native_save_drain_jobs VALUES(?,?,?,?)', (generation, *item))
                self._connection.execute('COMMIT')
            except BaseException:
                if self._connection.in_transaction:
                    self._connection.execute('ROLLBACK')
                raise

    def finish_save_drain(self, generation):
        """Retire the witness without invalidating unrelated settings drafts."""
        return self._settle_save_drain(generation)

    def isolate_save_drain(self, expected, *, jobs=None, keep_batch=True):
        """Keep the unresolved source proof and release the active handoff slot atomically."""
        return self._settle_save_drain(expected.generation, expected=expected, jobs=jobs, keep_batch=keep_batch)

    def _settle_save_drain(self, generation, *, expected=None, jobs=None, keep_batch=True):
        from .native_save_drain import SaveDrain

        with self._lock:
            try:
                self._connection.execute('BEGIN IMMEDIATE')
                snapshot = self._row()
                drain = self._save_drain_with_children(snapshot)
                if drain.generation != generation:
                    raise NativeProfileConflict('旧保存先の引継ぎ記録が変わりました。')
                if expected is not None:
                    if (replace(drain, jobs=()) != replace(expected, jobs=())
                            or not set(expected.jobs).issubset(drain.jobs)):
                        raise NativeProfileConflict('旧保存先の引継ぎ記録が変わりました。')
                    remaining = drain.jobs if jobs is None else SaveDrain.checked_jobs(jobs)
                    if not set(remaining).issubset(drain.jobs):
                        raise NativeProfileConflict('旧保存先のジョブ記録が変わりました。')
                    isolated = replace(drain, jobs=remaining, batch=drain.batch if keep_batch else None)
                    self._connection.execute('''CREATE TABLE IF NOT EXISTS native_isolated_save_drains
                        (generation INTEGER PRIMARY KEY, witness TEXT NOT NULL, decision TEXT)''')
                    self._connection.execute('INSERT INTO native_isolated_save_drains VALUES (?,?,NULL)',
                                             (generation, isolated.encode()))
                if self._connection.execute("SELECT 1 FROM sqlite_master WHERE name='native_save_drain_jobs'").fetchone():
                    self._connection.execute('DELETE FROM native_save_drain_jobs WHERE generation=?', (generation,))
                self._connection.execute('DELETE FROM native_save_drain WHERE id=1')
                self._connection.execute('COMMIT')
                return replace(snapshot, save_drain=None)
            except BaseException:
                if self._connection.in_transaction:
                    self._connection.execute('ROLLBACK')
                raise

    def isolated_save_drains(self):
        from .native_save_drain import SaveDrain

        with self._lock:
            if not self._connection.execute("SELECT 1 FROM sqlite_master WHERE name='native_isolated_save_drains'").fetchone():
                return ()
            return tuple(SaveDrain.decode_evidence(raw) for (raw,) in self._connection.execute(
                'SELECT witness FROM native_isolated_save_drains WHERE decision IS NULL ORDER BY generation'))

    def decide_isolated_save_drain(self, witness, *, expected_revision, decision):
        if decision not in ('manual-retry', 'discard'):
            raise NativeProfileError('旧保存先の処理を確認できません。')
        with self._lock:
            try:
                self._connection.execute('BEGIN IMMEDIATE')
                if self._row().revision != expected_revision:
                    raise NativeProfileConflict('設定が変わりました。開き直して確認してください。')
                changed = self._connection.execute('''UPDATE native_isolated_save_drains SET decision=?
                    WHERE generation=? AND witness=? AND decision IS NULL''',
                    (decision, witness.generation, witness.encode())).rowcount
                if changed != 1:
                    raise NativeProfileConflict('旧保存先の保留状態が変わりました。')
                self._connection.execute('COMMIT')
            except BaseException:
                if self._connection.in_transaction:
                    self._connection.execute('ROLLBACK')
                raise

    def assert_save_destination_available(self, destination):
        if destination is None:
            return
        isolated = self.isolated_save_drains()
        if not isolated:
            return
        try:
            info = native_io_path(destination / STORAGE_FOLDER).stat()
            identity = info.st_dev, info.st_ino
        except FileNotFoundError:
            identity = None
        if any(drain.parent == destination or drain.identity == identity for drain in isolated):
            raise NativeSaveDestinationHeld(FOLDER_ERRORS['folder_held'])

    @contextmanager
    def pinned_snapshot(self, *, include_adoptions=False):
        """Reserve the profile with an independent connection; allow reads."""
        with self._lock:
            if self._closed:
                raise NativeProfileError('profile unavailable')
        connection = None
        try:
            _assert_chain(self.path, kind='file')
            uri = sqlite_readonly_uri(self.path, immutable=False).replace('?mode=ro', '?mode=rw')
            connection = sqlite3.connect(uri, uri=True, timeout=4, isolation_level=None)
            connection.execute('BEGIN IMMEDIATE')
            snapshot = self._read_row(connection, self.root)
            adoptions = ()
            if include_adoptions and connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_cookie_adoptions'").fetchone():
                adoptions = tuple(connection.execute('SELECT cookie_path,cookie_sha,metadata_sha,revision,selected_revision FROM native_cookie_adoptions ORDER BY revision DESC'))
                if len(adoptions) > 64 or any(
                    type(row[0]) is not str or not row[0] or
                    any(type(value) is not str or re.fullmatch(r'[0-9a-f]{64}', value) is None for value in row[1:3]) or
                    any(type(value) is not int or value < 0 or value > snapshot.revision for value in row[3:])
                    for row in adoptions):
                    raise NativeProfileError('Cookie adoption rejected')
        except Exception:
            if connection is not None:
                connection.close()
            raise NativeProfileError('profile unavailable') from None
        try:
            yield (snapshot, adoptions, connection) if include_adoptions else snapshot
        finally:
            import sys
            from .pixiv_read_client import HTTPStatusRejected
            active = sys.exc_info()[1]
            cleanup_error = None
            for action in ((lambda: connection.execute('COMMIT' if include_adoptions and active is None else 'ROLLBACK')), connection.close):
                try:
                    action()
                except Exception as error:
                    if isinstance(active, HTTPStatusRejected):
                        active.cleanup_failed = True
                    elif cleanup_error is None:
                        cleanup_error = error
            if cleanup_error is not None:
                raise cleanup_error

    def native_kwargs(self, snapshot: NativeProfileSnapshot | None = None) -> dict:
        """Opt-in launcher input; no implicit config/CLI overrides or I/O."""
        return native_kwargs(snapshot if snapshot is not None else self.snapshot(), self.root)

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._connection.close()
