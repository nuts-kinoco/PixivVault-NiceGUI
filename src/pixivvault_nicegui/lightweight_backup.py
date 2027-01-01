"""Read-only lightweight data backup with staging, manifest verification, and atomic publish.

Targets only lightweight application data (storage ledgers/index/generations,
learning & view history, preferences, and job history). Image bodies, caches,
cookies, vaults, and export archives are strictly excluded.
"""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
from uuid import uuid4

from .fs_paths import logical_path, native_io_path, sqlite_readonly_uri


BACKUP_FORMAT = 'pixivvault-lightweight-backup-v1'
TEMP_PREFIX = '.pv-backup-tmp-'
FORMAL_PREFIX = 'PixivVault_Backup_'
_FORMAL_NAME_RE = re.compile(r'PixivVault_Backup_[0-9]{8}_[0-9]{6}_[0-9a-f]{8}\Z')
_JOURNAL_FILE_RE = re.compile(r'active-generations-[a-f0-9]{32}\.(journal|mark)\Z')
_AUTHOR_LEDGER_RE = re.compile(r'[1-9][0-9]{0,19}\.json\Z')
_OPERATION_DIR_RE = re.compile(r'[a-f0-9]{32}\Z')
_SHA256_RE = re.compile(r'[0-9a-f]{64}\Z')
from . import backup_registry, backup_unit_verify
_MANAGED_RECORDS = tuple((n, backup_registry.kind(n)) for n in backup_registry.MANAGED_FIXED)
_MAX_MANIFEST_BYTES = 32 * 1024 * 1024
_MAX_SINGLE_FILE_BYTES = 512 * 1024 * 1024
_DISK_MARGIN_BYTES = 64 * 1024

_ALLOWED_KINDS = frozenset({'sqlite', 'json', 'meta', 'journal', 'mark'})
_FORBIDDEN_EXTENSIONS = frozenset({
    '.png', '.jpg', '.jpeg', '.webp', '.gif', '.bmp', '.tif', '.tiff',
    '.mp4', '.webm', '.avi', '.mov', '.mkv',
    '.zip', '.7z', '.rar', '.epub', '.dpapi', '.enc', '.onnx',
})

CATEGORY_ORDER = ('storage', 'learning', 'preferences', 'jobs')
CATEGORY_LABELS = {
    'storage': '保存の台帳・索引・世代',
    'learning': '学習・閲覧履歴',
    'preferences': '設定',
    'jobs': 'ジョブ履歴',
}

# 復元の案内（画面表示用）。アプリに復元機能はないため、手作業の手順として事実だけを書く。
# 範囲は collect_service_backup_targets の許可リスト、除外は _FORBIDDEN_EXTENSIONS と上記 docstring に対応する。
_RESTORE_SCOPE_DETAILS = {
    'storage': '管理保存領域の台帳・索引（JSON / SQLite）、世代の索引と journal、各作品の receipt.json、'
               '隔離の記録（画像本体は除く）、フォロー同期の情報',
    'learning': '発見・学習の履歴（learning.sqlite3 と付随の JSON）、おすすめの好みの設定',
    'preferences': 'preferences.sqlite3（設定）',
    'jobs': '取得・小説・うごイラ・一括実行・拡張機能のジョブ履歴、管理保存領域の requests 内の JSON',
}
RESTORE_GUIDE_TITLE = '復元のしかた（手作業の手順。アプリに復元機能はありません）'
RESTORE_GUIDE_SECTIONS = (
    ('scope', '1. 復元できる範囲（バックアップに入っているもの）', (
        *(f'・{CATEGORY_LABELS[cat]}: {_RESTORE_SCOPE_DETAILS[cat]}' for cat in CATEGORY_ORDER),
        'バックアップ内では data/ 以下に、区分ごとのフォルダ（storage / learning / preferences / jobs）で入っています。',
        '実際の保存先に記録が存在する区分が入ります（作成完了の「保存した内容」で確認できます）。',
    )),
    ('excluded', '2. 対象外（バックアップに入らないもの）', (
        '・画像本体（静止画・うごイラ・動画。隔離中の画像本体も含む）。画像の保存領域は別に保全してください。',
        '・キャッシュ、Cookie・認証情報、保管庫（vault）、暗号化ファイル、書き出しの ZIP / EPUB。'
        '復元後に必要なら再ログイン・再設定が要ります。',
        '・旧ライブラリのデータベース（読み取り専用の参照元）。',
    )),
    ('manifest', '3. manifest の確認方法', (
        '・バックアップ先の PixivVault_Backup_日時_英数8桁 フォルダの直下にある manifest.json を、テキストで開きます。',
        f'・format が {BACKUP_FORMAT}、includes_images が false であることを確認します。',
        '・files の各項目の path / bytes / sha256 が、フォルダ内の実ファイルのサイズと SHA-256 に一致することを照合します'
        '（PowerShell: Get-FileHash -Algorithm SHA256 "ファイル"）。'
        'summary の file_count が files の件数と同じで、manifest に無いファイルがフォルダ内に無いことも確かめます。',
        '・entries_sha256 は files 全体の要約ハッシュで、アプリの検証が使います。手作業では項目ごとの照合で足ります。',
        '・アプリ内の検証は、バックアップ作成直後に自動で行われます（完了表示の「作成したファイルを確認しました」）。'
        '保存済みのバックアップを後から選んで検証する画面はありません。',
    )),
    ('steps', '4. 安全な復元手順（現行を上書きしない順序・手作業）', (
        '1) 新規環境では、コピーする前にアプリを起動し、空の保存先フォルダと Cookie ファイルを設定してから終了します。'
        '設定済みの環境でも、復元中に台帳や DB が変わらないよう、まずアプリを終了します。',
        '2) 復元したいバックアップのフォルダを、別のフォルダへコピーします。元のバックアップには触らず、'
        'コピー側で上の manifest 照合をし、data/ 以下の中身を確認します。',
        '3) 現行データを上書きしないために、まず現行の対象フォルダ・ファイルを別の場所へコピーして退避します（差し替えはその後）。'
        '-wal / -shm / -journal の付随ファイルもまとめて退避します。',
        '4) 戻す範囲を決めて差し替えます。台帳・世代の索引・receipt.json は食い違いを避けるため一組で戻します。'
        '管理保存領域の復元先にある active-generations の台帳関連ファイル（.journal / .mark を含む）は先にまとめて退避し、復元先から取り除いてからバックアップ内の一式をコピーします。'
        '差し替え先に古い .sqlite3-wal / .sqlite3-shm が残る場合は、退避したうえで取り除きます。',
        '・保存先フォルダの中の PixivVault-NiceGUI フォルダと、その直下の .pixivvault-* ファイルは残します。'
        '古い環境のものを上書きせず、このフォルダの中で対象だけを差し替えてください。',
        '・戻し先は下の対応表のとおりです。各フォルダの中身を元の名前・階層のまま一組で戻します。'
        '同じ戻し先に複数のまとまりがある場合は一緒に配置します。片方でもう片方を置き換えません。'
        '保存先にある空のフォルダも含めます。起動時ストアや個別指定のルートを使っていた場合は、その同じ種類の保存先に戻します。',
        *(f'・data/{u.destination} → PixivVault-NiceGUI/{u.native_target}' for u in backup_registry.UNITS),
        '・管理保存領域の空フォルダ、quarantine/operations、および author-storage も一組で戻します。'
        '別に保全した作者 ZIP は保存先フォルダ直下（PixivVault-NiceGUI の隣）に、元の名前で置きます。'
        '非ZIPの作者フォルダ「作者名(ID)」と「☆ブックマーク(ID)」も保存先直下（PixivVault-NiceGUI の隣）の元の位置に戻します。'
        '索引で同じファイルを指す作者側と☆側の組は、ハードリンク関係を保って戻します。別々のファイルとしてコピーするだけでは同じ実体になりません。'
        'artwork-originals 内に保存した画像・隔離中の画像は、その中の元と同じ相対位置に戻します。'
        '小説本文・挿絵は novels/exports/outputs の元の位置へ、うごイラは ugoira 内の各出力・フレーム・'
        '元 ZIP（request-incomplete/<識別子>/source.zip または requests/<識別子>/source.zip）、media/frames/<識別子>/ の各画像、gifs/<識別子>/animation.gif、mp4s/<識別子>/ の animation.mp4 と decoded_frames.zip を同じ相対位置に戻します。'
        '通常のメディア本体は別保全です。小説の書込みが分離している場合、確認できた本文と記録は data/jobs/novels に含まれます。フォルダ全体を案内先へ戻すと、本文と読取の記録を一緒に戻せます。',
        '・旧版の控えには単ページ・小説・一括・拡張・GIF・うごイラを開く記録が不足します。元環境を手放す前に新しい版で控えを取り直してください。',
        '・書き出しの履歴は data/jobs/exports を export-staging に戻します。別保全した作者ZIP・画像・小説等の本体は export-staging/archives と export-staging/projection の元の相対位置に戻します。projection/.bodies の拡張子のない本体も対象です。同じファイルを指すハードリンクはリンク関係を保てる方法で保全・復元し、旧式の ZIP は legacy-zip-exports の元の相対位置に戻します。',
        '5) アプリを起動して内容を確認します。問題があれば退避したデータを元に戻します。',
    )),
)


def restore_guide_sections(services=None):
    """Return the target machine's effective roots, not the source's private paths."""
    if services is None:
        return RESTORE_GUIDE_SECTIONS
    roots = backup_registry.unit_roots(services, _managed_root(services))
    lookup = {f'・data/{u.destination} → PixivVault-NiceGUI/{u.native_target}':
              f'・data/{u.destination} → {roots[u.root_key]}' for u in backup_registry.UNITS
              if roots.get(u.root_key) is not None}
    return tuple((key, title, tuple(lookup.get(line,line) for line in lines))
                 for key,title,lines in RESTORE_GUIDE_SECTIONS)


class LightweightBackupError(ValueError):
    """Typed user-safe backup failure with fixed diagnostic code."""

    def __init__(self, code: str, message: str, *, cleanup_failed: bool = False):
        super().__init__(message)
        self.code = code
        self.cleanup_failed = cleanup_failed


@dataclass(frozen=True, slots=True)
class BackupTarget:
    category: str
    source: Path
    relpath: str
    kind: str
    payload: bytes | None = None
    expected_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class BackupCategorySummary:
    id: str
    label: str
    file_count: int
    bytes: int


@dataclass(frozen=True, slots=True)
class LightweightBackupResult:
    path: Path
    manifest_path: Path
    created_at: str
    categories: tuple[BackupCategorySummary, ...]
    file_count: int
    total_bytes: int
    entries_sha256: str


def format_bytes(size: int) -> str:
    if size < 1024:
        return f'{size:,} B'
    if size < 1024 * 1024:
        return f'{size / 1024:.1f} KB'
    if size < 1024 * 1024 * 1024:
        return f'{size / (1024 * 1024):.2f} MB'
    return f'{size / (1024 * 1024 * 1024):.2f} GB'


def _canonical_json(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def _sha256_file(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    total = 0
    with native_io_path(path).open('rb') as stream:
        while chunk := stream.read(1024 * 1024):
            total += len(chunk)
            digest.update(chunk)
    return total, digest.hexdigest()


def _reject_links(path: Path, *, require_regular: bool = False) -> None:
    io_path = native_io_path(path)
    for item in (io_path, *io_path.parents):
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise _classify_os_error(exc, operation='inspect') from None
        if stat.S_ISLNK(info.st_mode) or (getattr(info, 'st_file_attributes', 0) & 0x400):
            raise LightweightBackupError(
                'invalid_destination',
                'リンクやジャンクションを含むパスは使用できません。別の保存先を選び直してください。',
            )
        if item == io_path and require_regular:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise LightweightBackupError(
                    'verification_failed',
                    '通常ファイル以外の項目が含まれています。',
                )


def _classify_os_error(exc: OSError, *, operation: str, cleanup_failed: bool = False) -> LightweightBackupError:
    err_no = getattr(exc, 'errno', None)
    win_err = getattr(exc, 'winerror', None)
    if operation == 'source':
        denied = (isinstance(exc,PermissionError) or err_no in (errno.EACCES,errno.EPERM)
                  or win_err in (5,32,33))
        return LightweightBackupError('source_permission' if denied else 'source_io',
            '元の記録を読み取れません。保存処理の状態と元データの読取権限を確認してください。',
            cleanup_failed=cleanup_failed)
    if err_no == errno.ENOSPC or win_err in (39, 112):
        return LightweightBackupError(
            'disk_space',
            '保存先の空き容量が不足しています。空き容量を確保するか、別の保存先を選び直してください。',
            cleanup_failed=cleanup_failed,
        )
    if (isinstance(exc, PermissionError)
            or err_no in (errno.EACCES, errno.EPERM, errno.EROFS)
            or win_err in (5, 19, 32, 1314)):
        return LightweightBackupError(
            'permission',
            '保存先フォルダへ書き込めません（アクセス権限または読み取り専用を確認してください）。別の保存先を選び直してください。',
            cleanup_failed=cleanup_failed,
        )
    if isinstance(exc, FileNotFoundError) or err_no == errno.ENOENT or win_err in (2, 3):
        if operation == 'destination':
            return LightweightBackupError(
                'invalid_destination',
                '保存先フォルダが見つかりません。存在するフォルダを選び直してください。',
                cleanup_failed=cleanup_failed,
            )
    return LightweightBackupError(
        'io_error',
        'バックアップの書き込みに失敗しました。保存先の状態を確認して選び直してください。',
        cleanup_failed=cleanup_failed,
    )


def _validate_destination(destination: Path | str, protected_roots: tuple[Path, ...] = ()) -> Path:
    if not isinstance(destination, (str, Path)):
        raise LightweightBackupError('invalid_destination', '保存先フォルダを指定してください。')
    raw = str(destination).strip()
    if not raw or '\x00' in raw:
        raise LightweightBackupError('invalid_destination', '保存先フォルダを指定してください。')
    dest = Path(raw)
    if not dest.is_absolute():
        raise LightweightBackupError(
            'invalid_destination',
            '保存先には絶対パスを指定してください。別の保存先を選び直してください。',
        )
    if '..' in dest.parts:
        raise LightweightBackupError(
            'invalid_destination',
            '親ディレクトリ参照（..）を含む保存先は使用できません。別の保存先を選び直してください。',
        )
    if dest == dest.parent:
        raise LightweightBackupError(
            'invalid_destination',
            'ドライブ直下は保存先に指定できません。フォルダを作成して選び直してください。',
        )
    _reject_links(dest)
    io_dest = native_io_path(dest)
    if not io_dest.exists():
        raise LightweightBackupError(
            'invalid_destination',
            '保存先フォルダが見つかりません。存在するフォルダを選び直してください。',
        )
    if not io_dest.is_dir():
        raise LightweightBackupError(
            'invalid_destination',
            '保存先にファイルが指定されています。フォルダを選び直してください。',
        )
    resolved_dest = dest.resolve()
    for root in protected_roots:
        if root is None:
            continue
        try:
            resolved_root = Path(root).resolve()
        except OSError:
            continue
        if resolved_dest == resolved_root or resolved_root in resolved_dest.parents:
            raise LightweightBackupError(
                'invalid_destination',
                'アプリのデータ保存領域の中にはバックアップを作成できません。別のフォルダを選び直してください。',
            )
    return logical_path(dest)


def _fsync_file(path: Path) -> None:
    with native_io_path(path).open('r+b') as stream:
        stream.flush()
        os.fsync(stream.fileno())


def _backup_sqlite_readonly(source: Path, dest: Path) -> tuple[int, str]:
    _source_io(_reject_links,source,require_regular=True)
    native_io_path(dest).parent.mkdir(parents=True, exist_ok=True)
    uri = sqlite_readonly_uri(source, immutable=False)
    src = None
    dst = None
    memory = None
    phase = "source"
    try:
        src = sqlite3.connect(uri, uri=True, timeout=5.0)
        src.execute('PRAGMA query_only=ON')
        src.execute('PRAGMA busy_timeout=5000')
        memory=sqlite3.connect(':memory:')
        src.backup(memory,pages=128)
        src.close();src=None
        # Slow output never holds the source connection or its SQLite reader.
        phase = "destination"
        dst = sqlite3.connect(str(native_io_path(dest)), timeout=5.0)
        dst.execute('PRAGMA busy_timeout=5000')
        memory.backup(dst,pages=128)
        # Convert any WAL-mode header copied from a live source into a standalone rollback DB.
        dst.execute('PRAGMA journal_mode=DELETE')
        status = dst.execute('PRAGMA integrity_check').fetchone()
        if status != ('ok',):
            raise LightweightBackupError(
                'verification_failed',
                'データベースコピーの整合性検証に失敗しました（途中出力は破棄しました）。',
            )
    except LightweightBackupError:
        raise
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        if 'full' in msg:
            raise LightweightBackupError(
                'disk_space',
                '保存先の空き容量が不足しています。別の保存先を選び直してください。',
            ) from None
        if 'readonly' in msg or 'permission' in msg or 'unable to open' in msg:
            if phase == 'source':
                raise LightweightBackupError('source_permission','元のデータベースを読み取れません。元データの権限と使用状態を確認してください。') from None
            if phase == 'snapshot':
                raise LightweightBackupError('io_error','データベースの読取または書込を確認できません。元と保存先の使用状態を確認してください。') from None
            raise LightweightBackupError(
                'permission',
                'バックアップ先のデータベースを書き込めません。保存先フォルダの権限を確認してください。',
            ) from None
        raise LightweightBackupError(
            'io_error',
            'データベースのバックアップ中にエラーが発生しました。処理が落ち着いてから再実行してください。',
        ) from None
    except sqlite3.Error:
        raise LightweightBackupError(
            'verification_failed',
            'データベースのバックアップ整合性を確認できませんでした。',
        ) from None
    finally:
        if memory is not None: memory.close()
        if dst is not None:
            dst.close()
        if src is not None:
            src.close()

    for suffix in ('-wal', '-shm', '-journal'):
        sidecar = native_io_path(Path(str(dest) + suffix))
        if sidecar.exists():
            sidecar.unlink()
    _fsync_file(dest)
    return _sha256_file(dest)


def _source_io(fn,*args,**kwargs):
    try: return fn(*args,**kwargs)
    except OSError as exc:
        raise _classify_os_error(exc,operation='source') from None


def _copy_file_readonly(source: Path, dest: Path) -> tuple[int, str]:
    _source_io(_reject_links,source,require_regular=True)
    io_src = native_io_path(source)
    io_dst = native_io_path(dest)
    io_dst.parent.mkdir(parents=True, exist_ok=True)
    for _attempt in range(3):
        before = _source_io(io_src.stat)
        if before.st_size > _MAX_SINGLE_FILE_BYTES:
            raise LightweightBackupError(
                'verification_failed',
                '軽量データの安全上限を超えるファイルが含まれているため中止しました。',
            )
        digest = hashlib.sha256()
        written = 0
        with _source_io(io_src.open,'rb') as incoming, io_dst.open('wb') as outgoing:
            while chunk := _source_io(incoming.read,1024 * 1024):
                written += len(chunk)
                if written > _MAX_SINGLE_FILE_BYTES:
                    raise LightweightBackupError(
                        'verification_failed',
                        '軽量データの安全上限を超えるファイルが含まれているため中止しました。',
                    )
                digest.update(chunk)
                outgoing.write(chunk)
            outgoing.flush()
            os.fsync(outgoing.fileno())
        after = _source_io(io_src.stat)
        if (after.st_size == before.st_size == written
                and after.st_mtime_ns == before.st_mtime_ns
                and after.st_ino == before.st_ino):
            return written, digest.hexdigest()
    raise LightweightBackupError(
        'source_changed',
        'バックアップ中に元データが更新されました。処理が落ち着いてから再実行してください。',
    )


def _validate_relpath(relpath: str) -> str:
    if (type(relpath) is not str or not relpath.startswith('data/')
            or '\\' in relpath or '//' in relpath or relpath.endswith('/')):
        raise LightweightBackupError('verification_failed', 'manifest 内のファイルパスが不正です。')
    parts = relpath.split('/')
    if any(part in ('', '.', '..') for part in parts):
        raise LightweightBackupError('verification_failed', 'manifest 内の相対パスが不正です。')
    suffix = Path(parts[-1]).suffix.lower()
    retained_epub = re.fullmatch(r'data/jobs/novels/exports/outputs/novel-[1-9][0-9]{0,19}-[a-f0-9]{32}/novel\.epub',relpath)
    if suffix in _FORBIDDEN_EXTENSIONS and not retained_epub:
        raise LightweightBackupError('verification_failed', '軽量データ以外のファイルが含まれています。')
    return relpath


def verify_backup_contents(backup_dir: Path) -> LightweightBackupResult:
    """Verify manifest integrity, file counts, sizes, hashes, and SQLite consistency."""
    root = logical_path(Path(backup_dir))
    io_root = native_io_path(root)
    if not root.is_absolute():
        raise LightweightBackupError('invalid_backup', 'バックアップのパスが不正です。')
    _reject_links(root)
    if not io_root.is_dir():
        raise LightweightBackupError('invalid_backup', 'バックアップフォルダが見つかりません。')

    manifest_path = root / 'manifest.json'
    io_manifest = native_io_path(manifest_path)
    _reject_links(manifest_path, require_regular=True)
    if not io_manifest.is_file():
        raise LightweightBackupError('verification_failed', 'manifest.json が存在しません。')
    if io_manifest.stat().st_size > _MAX_MANIFEST_BYTES:
        raise LightweightBackupError('verification_failed', 'manifest.json のサイズが不正です。')

    try:
        manifest = json.loads(io_manifest.read_bytes().decode('utf-8'))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise LightweightBackupError('verification_failed', 'manifest.json を読み取れません。') from None

    if not isinstance(manifest, dict):
        raise LightweightBackupError('verification_failed', 'manifest.json の形式が不正です。')
    if manifest.get('format') != BACKUP_FORMAT:
        raise LightweightBackupError('verification_failed', '未対応または破損したバックアップ形式です。')
    if manifest.get('includes_images') is not False:
        raise LightweightBackupError('verification_failed', '軽量バックアップの種別が一致しません。')
    created_at = manifest.get('created_at')
    if type(created_at) is not str or not created_at:
        raise LightweightBackupError('verification_failed', 'manifest の作成日時が不正です。')

    files = manifest.get('files')
    if not isinstance(files, list) or not files:
        raise LightweightBackupError('verification_failed', 'manifest に対象ファイルが含まれていません。')

    seen_paths: set[str] = set()
    category_counts: dict[str, int] = {}
    category_bytes: dict[str, int] = {}

    for entry in files:
        if not isinstance(entry, dict):
            raise LightweightBackupError('verification_failed', 'manifest の項目形式が不正です。')
        cat = entry.get('category')
        cat_label = entry.get('category_label')
        relpath = entry.get('path')
        kind = entry.get('kind')
        size = entry.get('bytes')
        expected_sha = entry.get('sha256')
        if cat not in CATEGORY_LABELS or cat_label != CATEGORY_LABELS[cat]:
            raise LightweightBackupError('verification_failed', 'manifest の対象区分が不正です。')
        relpath = _validate_relpath(relpath)
        if relpath in seen_paths:
            raise LightweightBackupError('verification_failed', 'manifest に重複パスがあります。')
        novel_body = re.fullmatch(r'data/jobs/novels/exports/outputs/novel-[1-9][0-9]{0,19}-[a-f0-9]{32}/novel\.(?:txt|epub)', relpath)
        if novel_body and kind!='meta':
            raise LightweightBackupError('verification_failed','小説本文の保存場所と種別が一致しません。')
        if kind not in _ALLOWED_KINDS:
            raise LightweightBackupError('verification_failed', 'manifest のファイル種別が不正です。')
        if type(size) is not int or size < 0:
            raise LightweightBackupError('verification_failed', 'manifest のサイズ値が不正です。')
        if type(expected_sha) is not str or not _SHA256_RE.fullmatch(expected_sha):
            raise LightweightBackupError('verification_failed', 'manifest のハッシュ値が不正です。')
        seen_paths.add(relpath)
        category_counts[cat] = category_counts.get(cat, 0) + 1
        category_bytes[cat] = category_bytes.get(cat, 0) + size

    expected_entries_sha = hashlib.sha256(_canonical_json(files)).hexdigest()
    if manifest.get('entries_sha256') != expected_entries_sha:
        raise LightweightBackupError('verification_failed', 'manifest のハッシュ照合に失敗しました。')

    from .backup_retained_novels import verify_bodies
    try:
        verify_bodies(native_io_path(backup_dir), files)
    except (OSError,ValueError,TypeError,KeyError) as exc:
        raise LightweightBackupError('verification_failed','読取り可能な小説の本文と元の証明が一致しません。') from exc

    expected_categories = [
        {
            'id': cat,
            'label': CATEGORY_LABELS[cat],
            'file_count': category_counts[cat],
            'bytes': category_bytes[cat],
        }
        for cat in CATEGORY_ORDER
        if cat in category_counts
    ]
    if manifest.get('categories') != expected_categories:
        raise LightweightBackupError('verification_failed', 'manifest のカテゴリ集計が一致しません。')

    expected_summary = {
        'category_count': len(expected_categories),
        'file_count': len(files),
        'total_bytes': sum(category_bytes.values()),
    }
    if manifest.get('summary') != expected_summary:
        raise LightweightBackupError('verification_failed', 'manifest の合計件数またはサイズが一致しません。')

    # Verify exact file tree on disk (no missing or unexpected files, no links)
    actual_paths: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(io_root, followlinks=False):
        current_dir = Path(dirpath)
        for dirname in dirnames:
            _reject_links(current_dir / dirname)
        for filename in filenames:
            item = current_dir / filename
            _reject_links(item, require_regular=True)
            rel = item.relative_to(io_root).as_posix()
            actual_paths.add(rel)

    expected_disk_paths = {'manifest.json'} | seen_paths
    if actual_paths != expected_disk_paths:
        raise LightweightBackupError('verification_failed', 'バックアップ内のファイル構成が manifest と一致しません。')

    # Verify every file's size, SHA-256 hash, and SQLite integrity
    for entry in files:
        file_path = root / Path(entry['path'])
        actual_size, actual_sha = _sha256_file(file_path)
        if actual_size != entry['bytes'] or actual_sha != entry['sha256']:
            raise LightweightBackupError(
                'verification_failed',
                'バックアップファイルのハッシュまたはサイズが manifest と一致しません。',
            )
        if entry['kind'] == 'sqlite':
            conn = None
            try:
                conn = sqlite3.connect(sqlite_readonly_uri(file_path, immutable=True), uri=True, timeout=5.0)
                conn.execute('PRAGMA query_only=ON')
                status = conn.execute('PRAGMA integrity_check').fetchone()
                if status != ('ok',):
                    raise LightweightBackupError(
                        'verification_failed',
                        'バックアップ済みデータベースの整合性検証に失敗しました。',
                    )
            except LightweightBackupError:
                raise
            except sqlite3.Error:
                raise LightweightBackupError(
                    'verification_failed',
                    'バックアップ済みデータベースを読み取れません。',
                ) from None
            finally:
                if conn is not None:
                    conn.close()

    summaries = tuple(
        BackupCategorySummary(
            id=item['id'],
            label=item['label'],
            file_count=item['file_count'],
            bytes=item['bytes'],
        )
        for item in expected_categories
    )
    return LightweightBackupResult(
        path=root,
        manifest_path=manifest_path,
        created_at=created_at,
        categories=summaries,
        file_count=expected_summary['file_count'],
        total_bytes=expected_summary['total_bytes'],
        entries_sha256=expected_entries_sha,
    )


def verify_backup(backup_path: Path | str) -> LightweightBackupResult:
    """Verify a published formal backup directory; temporary/orphan outputs are rejected."""
    path = logical_path(Path(backup_path))
    if path.name.startswith(TEMP_PREFIX) or not _FORMAL_NAME_RE.fullmatch(path.name):
        raise LightweightBackupError(
            'invalid_backup',
            '正式なバックアップではないため有効として扱えません。',
        )
    return verify_backup_contents(path)


def list_valid_backups(destination: Path | str) -> tuple[LightweightBackupResult, ...]:
    """Return only formally named and manifest-verified backups in destination."""
    root = logical_path(Path(destination))
    io_root = native_io_path(root)
    if not io_root.is_dir():
        return ()
    valid: list[LightweightBackupResult] = []
    for child in sorted(io_root.iterdir(), key=lambda p: p.name, reverse=True):
        if not _FORMAL_NAME_RE.fullmatch(child.name):
            continue
        try:
            valid.append(verify_backup(logical_path(child)))
        except LightweightBackupError:
            continue
    return tuple(valid)


def _add_if_file(
    targets: list[BackupTarget],
    seen_relpaths: set[str],
    *,
    category: str,
    source: Path,
    relpath: str,
    kind: str,
) -> None:
    io_src = native_io_path(source)
    try:
        info = io_src.lstat()
    except OSError:
        return
    if stat.S_ISLNK(info.st_mode) or (getattr(info, 'st_file_attributes', 0) & 0x400):
        return
    if not stat.S_ISREG(info.st_mode):
        return
    relpath = _validate_relpath(relpath)
    if relpath in seen_relpaths:
        return
    seen_relpaths.add(relpath)
    targets.append(BackupTarget(category=category, source=logical_path(source), relpath=relpath, kind=kind))


def _managed_root(services) -> Path | None:
    managed = getattr(services, 'managed_downloads', None)
    root = managed.root if managed is not None else getattr(services, 'pixiv_download_root', None)
    return Path(root) if root else None


def collect_service_backup_targets(services, *, _only_roots=None) -> tuple[tuple[BackupTarget, ...], tuple[Path, ...]]:
    """Collect allowlisted lightweight data files from ApplicationServices (no images/secrets)."""
    targets: list[BackupTarget] = []
    seen: set[str] = set()
    protected: list[Path] = []

    def protect(path: Path | None) -> None:
        if path is not None:
            protected.append(logical_path(Path(path)))

    # Protect sensitive/image/read-only roots from ever being chosen as backup destination
    for attr in (
        'library_image_root', 'legacy_diff_image_root', 'external_vault_root',
        'image_cache_root', 'legacy_zip_export_root', 'preferences_root',
        'discovery_root', 'learning_sandbox', 'following_sync_root',
        'recommendation_preferences_root', 'pixiv_download_root',
        'download_sandbox', 'novel_fixture_root', 'ugoira_root',
    ):
        value = getattr(services, attr, None)
        if value is not None:
            protect(Path(value))
    for attr in ('library_readonly_db', 'library_source_db', 'failed_queue_readonly_db'):
        value = getattr(services, attr, None)
        if value is not None:
            protect(Path(value).parent)
    native_profile = getattr(services, 'native_profile', None)
    if native_profile is not None and getattr(native_profile, 'store', None) is not None:
        protect(native_profile.store.root)

    roots = backup_registry.unit_roots(services, _managed_root(services))
    for unit in backup_registry.UNITS:
        if _only_roots is not None and unit.root_key not in _only_roots:
            continue
        root = roots[unit.root_key]
        protect(root)
        if root is None:continue
        if unit.root_key=='novels':
            from .backup_retained_novels import records as retained_records
            isolated, special=retained_records(services,root)
            for source,name,kind,payload,expected in special:
                relpath=_validate_relpath('data/'+unit.destination+'/'+name)
                if relpath in seen:raise ValueError('duplicate retained novel member')
                seen.add(relpath)
                targets.append(BackupTarget('jobs',source,relpath,kind,payload,expected))
            if isolated:continue
        for name in backup_registry.files(unit, root, _reject_links):
            _add_if_file(targets, seen, category=unit.destination.split('/')[0], source=root / name,
                         relpath=f'data/{unit.destination}/{name}', kind=backup_registry.kind(name))
    targets.sort(key=lambda item: item.relpath)
    return tuple(targets), tuple(protected)


def _verify_managed_copy(root: Path, entries: list[dict]) -> None:
    """Bind staged digests to a fresh, validated read while the writer fence is held."""
    from .author_storage import LEDGER, _ID as author_id, read_author_index
    from .managed_generations import ManagedGenerations
    from .native_profile import STORAGE_FOLDER

    storage = {e['path']: e['sha256'] for e in entries if e['category'] == 'storage'}
    io_root = native_io_path(root)
    ledger = io_root.parent / LEDGER
    if io_root.parent.name == STORAGE_FOLDER and ledger.is_dir():
        for path in ledger.iterdir():
            # Recovery belongs to the writer; never publish the old ledger in the gap.
            if path.suffix.lower() == '.pending' and author_id.fullmatch(path.stem):
                raise ValueError('unsettled author ledger')
            if _AUTHOR_LEDGER_RE.fullmatch(path.name):
                _reject_links(path, require_regular=True)
                read_author_index(path, path.stem)
                if storage.get(f'data/storage/{LEDGER}/{path.name}') != _sha256_file(path)[1]:
                    raise ValueError('author ledger mismatch')

    prefix = 'data/storage/managed/'
    copied = {key[len(prefix):]: digest for key, digest in storage.items() if key.startswith(prefix)}
    if not (io_root / 'active-generations.json').is_file():
        if any(name.startswith(('active-generations', 'generations/', 'quarantine/operations/'))
               for name in copied):
            raise ValueError('generation index missing')
        return  # Pre-index outputs and standalone databases are still supported.

    # A pending append or fold may be readable in place but cannot be restored
    # from the committed files alone. Do not include transaction scratch files.
    reader = ManagedGenerations.open_read_only(root)
    state = reader.state_snapshot(verify_quarantine_payloads=False, recover=False)
    if reader._pending_fold or any(native_io_path(reader.stage_dir).glob('append-*.prepared')):
        raise ValueError('unsettled generation')
    required = {row['relative_receipt']: row['sha256'] for row in state['entries'].values()}
    required.update({op['manifest']: op['manifest_sha256'] for op in state['operations'].values()})
    # Verify the exact witness bytes, including every retained journal/mark pair.
    fixed = {name for name, _ in _MANAGED_RECORDS}
    for path in io_root.iterdir():
        if path.name in fixed or _JOURNAL_FILE_RE.fullmatch(path.name):
            _reject_links(path, require_regular=True)
            required[path.name] = _sha256_file(path)[1]
    if any(copied.get(name) != digest for name, digest in required.items()):
        raise ValueError('managed snapshot mismatch')


def _is_reference(t):
    """Mutable roots of references. Copy these before discovering their immutable children."""
    p=Path(t.relpath)
    return (t.kind=='sqlite' or p.name in ('novel-journal.json','source-pointer.json',
            'portable-retained-v1.json') or p.name.startswith('active-generations')
            or p.parent.as_posix()=='data/storage/author-storage'
            or p.parent.as_posix()=='data/jobs/exports' and
               (p.name.endswith(('.export.json','.viewer-export.json','.zip-pending.json')) or p.name.startswith('zip-mutation-')))

def _retry_state(targets):
    # Retry hint only: NEVER invalidates a verified snapshot. Include SQLite
    # companions, directory membership and immutable members relevant to a failure.
    entries={}
    for t in targets:
        for p in (t.source,Path(str(t.source)+'-wal'),Path(str(t.source)+'-journal')) if t.kind=='sqlite' else (t.source,):
            try:
                v=native_io_path(p).stat();entries[str(p)]=(v.st_ino,v.st_size,v.st_mtime_ns)
            except FileNotFoundError:entries[str(p)]=None
    return entries

def create_service_backup(services, destination, *, _before_publish=None):
    """Try a verified cut from owner indices to immutable records, without blocking jobs."""
    from .managed_root_writer import writer_fence
    import time
    root=_managed_root(services);locked=root is not None and native_io_path(root).is_dir()
    previous_failure=None
    for attempt in range(6):
        try:
            with ExitStack() as locks:
                if locked:locks.enter_context(writer_fence(root))
                targets,protected=collect_service_backup_targets(services)
                def refreshed():
                    return collect_service_backup_targets(services)[0]
                def copied(stage,entries):
                    try:
                        backup_unit_verify.verify(native_io_path(stage),{e['path']:e['sha256'] for e in entries},targets)
                    except (ValueError,OSError,TypeError,KeyError,sqlite3.Error,RecursionError) as exc:
                        raise LightweightBackupError('verification_failed',
                            '控えに必要な記録が揃っていません。') from exc
                    if locked:_verify_managed_copy(root,entries)
                    locks.close()
                return create_lightweight_backup(targets,destination,protected_roots=protected,
                    _after_copy=copied,_before_publish=_before_publish,_refresh_members=refreshed)
        except LightweightBackupError as exc:
            if exc.code not in ('verification_failed','source_changed','source_io') or exc.cleanup_failed:
                raise
            failure=exc
        except (OSError, ValueError, RecursionError) as exc:
            failure=LightweightBackupError('verification_failed','保存の台帳と索引の整合性を確認できません。')
        if attempt==5:raise failure
        try:
            current,_=collect_service_backup_targets(services)
            state=_retry_state(current)
        except (OSError,ValueError,sqlite3.Error):
            raise failure
        if state==previous_failure:raise failure
        previous_failure=state
        time.sleep(.015)
    raise AssertionError('unreachable')


def create_lightweight_backup(
    targets: tuple[BackupTarget, ...] | list[BackupTarget],
    destination: Path | str,
    *,
    protected_roots: tuple[Path, ...] = (),
    _before_publish=None,
    _after_copy=None, _refresh_members=None,
) -> LightweightBackupResult:
    """Create a staged, manifest-verified lightweight backup and atomically publish it."""
    dest = _validate_destination(destination, protected_roots=protected_roots)
    target_list = sorted(targets, key=lambda item: item.relpath)
    if not target_list:
        raise LightweightBackupError('no_targets', 'バックアップ対象の軽量データが見つかりませんでした。')

    # Estimate required bytes (including SQLite -wal size if present) for pre-flight space check.
    estimated_bytes = _DISK_MARGIN_BYTES
    for target in target_list:
        try:
            estimated_bytes += native_io_path(target.source).stat().st_size
            if target.kind == 'sqlite':
                wal_path = native_io_path(Path(str(target.source) + '-wal'))
                if wal_path.is_file():
                    estimated_bytes += wal_path.stat().st_size
        except OSError:
            pass

    try:
        free_bytes = shutil.disk_usage(native_io_path(dest)).free
    except OSError as exc:
        raise _classify_os_error(exc, operation='destination') from None
    if free_bytes < estimated_bytes:
        raise LightweightBackupError(
            'disk_space',
            f'保存先の空き容量が不足しています（必要目安: {format_bytes(estimated_bytes)} / '
            f'空き: {format_bytes(free_bytes)}）。別の保存先を選び直してください。',
        )

    stage_dir = dest / f'{TEMP_PREFIX}{uuid4().hex}'
    io_stage = native_io_path(stage_dir)
    try:
        io_stage.mkdir(exist_ok=False)
    except OSError as exc:
        raise _classify_os_error(exc, operation='destination') from None

    published = False
    try:
        entries: list[dict[str, object]] = []
        category_counts: dict[str, int] = {}
        category_bytes: dict[str, int] = {}

        def stages():
            if _refresh_members is None:
                yield from target_list
                return
            yield from (t for t in target_list if t.kind=='sqlite')
            yield from (t for t in _refresh_members() if t.kind!='sqlite' and _is_reference(t))
            yield from (t for t in _refresh_members() if not _is_reference(t))
        for target in stages():
            relpath = _validate_relpath(target.relpath)
            out_path = stage_dir / Path(relpath)
            if target.relpath == 'data/jobs/ugoira/media/.writer.lock':
                from .ugoira_storage import portable_guard_value
                content = _source_io(portable_guard_value,target.source)
            else:
                content = target.payload
            if content is not None:
                out = native_io_path(out_path)
                out.parent.mkdir(parents=True,exist_ok=True)
                with out.open('xb') as stream:
                    stream.write(content);stream.flush();os.fsync(stream.fileno())
                size,digest=len(content),hashlib.sha256(content).hexdigest()
            elif target.kind == 'sqlite':
                size, digest = _backup_sqlite_readonly(target.source, out_path)
            else:
                size, digest = _copy_file_readonly(target.source, out_path)
            if target.expected_sha256 is not None and digest != target.expected_sha256:
                raise LightweightBackupError('source_changed','元の小説の照合値が変わりました。')
            entries.append({
                'category': target.category,
                'category_label': CATEGORY_LABELS[target.category],
                'path': relpath,
                'kind': 'meta' if target.kind=='novel-body' else target.kind,
                'bytes': size,
                'sha256': digest,
            })
            category_counts[target.category] = category_counts.get(target.category, 0) + 1
            category_bytes[target.category] = category_bytes.get(target.category, 0) + size

        staged_frames = io_stage / 'data/jobs/ugoira/media'
        if (staged_frames / '.pixivvault-ugoira-frames.json').is_file():
            for folder in ('incomplete','frames'):
                (staged_frames / folder).mkdir(exist_ok=True)
        if _after_copy is not None:
            _after_copy(stage_dir, entries)

        # Startup refuses an indexed root missing any of these directories.
        # Recreate the layout only, never copy incomplete transactions or media.
        staged_root = io_stage / 'data/storage/managed'
        if (staged_root / 'active-generations.json').is_file():
            for folder in ('outputs', 'generations', 'incomplete', 'generation-incomplete'):
                (staged_root / folder).mkdir(exist_ok=True)

        categories_payload = [
            {
                'id': cat,
                'label': CATEGORY_LABELS[cat],
                'file_count': category_counts[cat],
                'bytes': category_bytes[cat],
            }
            for cat in CATEGORY_ORDER
            if cat in category_counts
        ]
        entries_sha256 = hashlib.sha256(_canonical_json(entries)).hexdigest()
        created_at = datetime.now().astimezone().isoformat(timespec='seconds')
        manifest = {
            'format': BACKUP_FORMAT,
            'created_at': created_at,
            'includes_images': False,
            'categories': categories_payload,
            'summary': {
                'category_count': len(categories_payload),
                'file_count': len(entries),
                'total_bytes': sum(category_bytes.values()),
            },
            'files': entries,
            'entries_sha256': entries_sha256,
        }
        manifest_path = stage_dir / 'manifest.json'
        manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        with native_io_path(manifest_path).open('wb') as stream:
            stream.write(manifest_bytes)
            stream.flush()
            os.fsync(stream.fileno())

        # Verify staging directory completely BEFORE publishing to formal name.
        verify_backup_contents(stage_dir)
        if _before_publish is not None:
            _before_publish(stage_dir)
            verify_backup_contents(stage_dir)

        stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        final_dir = dest / f'{FORMAL_PREFIX}{stamp}_{uuid4().hex[:8]}'
        io_final = native_io_path(final_dir)
        os.rename(io_stage, io_final)
        published = True
        return verify_backup(final_dir)
    except LightweightBackupError as exc:
        cleanup_failed = False
        if not published and io_stage.exists():
            try:
                shutil.rmtree(io_stage)
            except OSError:
                cleanup_failed = True
        if cleanup_failed and not exc.cleanup_failed:
            raise LightweightBackupError(exc.code, str(exc), cleanup_failed=True) from None
        raise
    except OSError as exc:
        cleanup_failed = False
        if not published and io_stage.exists():
            try:
                shutil.rmtree(io_stage)
            except OSError:
                cleanup_failed = True
        raise _classify_os_error(exc, operation='write', cleanup_failed=cleanup_failed) from None
    except BaseException:
        if not published and io_stage.exists():
            try:
                shutil.rmtree(io_stage)
            except OSError:
                pass
        raise
