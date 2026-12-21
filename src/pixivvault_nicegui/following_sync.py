"""Explicit follow-list GET synchronization into one owned, account-scoped DB.

No Cookie file, original DB, live client construction or remote mutation is used.
The caller supplies its existing read-only reader and explicitly requests sync.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
from threading import RLock, get_ident
import time

from .account_scope import AccountMismatch, AccountScope, ConfirmedFollowingSwitch, require_same_account
from .bookmark_remote_adapter import profile_image_url
from .fs_paths import native_io_path, sqlite_readonly_uri
from .managed_downloads import _safe_path, _read_bounded, _write, _fsync_dir
from .managed_network_stop_gate import (
    ManagedNetworkGateBusy,
    ManagedNetworkGateStorageError,
    ManagedNetworkStopped,
)
from .pixiv_read_client import (
    AuthenticationMissing,
    CookieSourceRejected,
    HTTPStatusRejected,
    MAX_FOLLOWED_AUTHORS,
    ReadDeadlineExceeded,
    ResponseLimitExceeded,
)
from .request_policy import bookmark_page_scope, request_checkpoint, request_scope
from .ugoira_storage import _owner_lock, _OWNER

MARKER = '.pixivvault-following-sync.json'
IDENTITY = b'{"application":"pixivvault-nicegui","purpose":"following-sync","version":1}\n'
DATABASE = 'following.sqlite3'
APPLICATION_ID = 0x50564631
MAX_AUTHORS = MAX_FOLLOWED_AUTHORS * 2
MAX_DB_BYTES = 256 * 1024 * 1024
_ID = re.compile(r'[1-9][0-9]{0,19}\Z')
_COLUMNS = ('user_id', 'name', 'account', 'profile_img', 'restrict_value',
            'follow_order', 'is_following', 'is_favorite', 'is_zipped', 'last_downloaded')


class FollowingSyncError(RuntimeError):
    code = 'following_sync_failed'
    def __init__(self, *, stage=None, error_type=None, status_code=None, category=None):
        self.stage = stage
        self.error_type = error_type
        self.status_code = (status_code if type(status_code) is int and 100 <= status_code <= 599
                            else None)
        self.category = category
        super().__init__(self.code)


def _classify_sync_error(error):
    error_type = type(error).__name__
    raw_status = getattr(error, 'status_code', None)
    status = raw_status if type(raw_status) is int and 100 <= raw_status <= 599 else None
    if isinstance(error, ManagedNetworkStopped):
        return error_type, status, 'stopped'
    if isinstance(error, ManagedNetworkGateBusy):
        return error_type, None, 'gate_busy'
    if isinstance(error, ManagedNetworkGateStorageError):
        return error_type, None, 'gate_storage'
    if isinstance(error, (AuthenticationMissing, CookieSourceRejected)):
        return error_type, None, 'auth'
    if isinstance(error, ReadDeadlineExceeded):
        return error_type, None, 'timeout'
    if isinstance(error, ResponseLimitExceeded):
        return error_type, None, 'limit'
    if isinstance(error, HTTPStatusRejected):
        return error_type, status, 'stopped' if status == 429 else 'other'
    return error_type, None, 'other'


class FollowingSyncConflict(FollowingSyncError):
    code = 'following_sync_conflict'


class FollowingSyncCancelled(FollowingSyncError):
    code = 'following_sync_cancelled'


class FollowingSyncTimedOut(FollowingSyncError):
    code = 'following_sync_timeout'


@dataclass(frozen=True, slots=True)
class FollowingAuthor:
    user_id: str
    name: str
    account: str
    profile_img: str
    restrict: int
    follow_order: int
    is_following: bool = True
    is_favorite: bool = False
    is_zipped: bool = False
    last_downloaded: str | None = None


@dataclass(frozen=True, slots=True)
class FollowingSnapshot:
    account_id: str
    revision: int
    last_synced_at: str | None
    authors: tuple[FollowingAuthor, ...]
    @property
    def following(self) -> tuple[FollowingAuthor, ...]:
        return tuple(row for row in self.authors if row.is_following)


def _identifier(value):
    if type(value) is not str or _ID.fullmatch(value) is None:
        raise FollowingSyncError()
    return value


def _text(value, maximum=256):
    if (type(value) is not str or len(value) > maximum
            or any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in value)):
        raise FollowingSyncError()
    return value


def _profile(value):
    value = _text(value, 4096)
    if value:
        try:
            profile_image_url(value)
        except (ValueError, TypeError):
            raise FollowingSyncError() from None
    return value


def _revision(value):
    if value is not None and (type(value) is not int or value < 0):
        raise FollowingSyncError()
    return value


def _stamp(value):
    if value is None:
        return None
    _text(value, 64)
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() != timezone.utc.utcoffset(parsed):
            raise ValueError()
    except (ValueError, TypeError):
        raise FollowingSyncError() from None
    return value


def subscribe_owner_on_loop(store, listener):
    """Deliver committed owner changes on the subscriber's event loop."""
    thread = get_ident()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    def changed(epoch):
        if get_ident() == thread:
            listener(epoch)
        elif loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(listener, epoch)

    return store.subscribe_owner(changed)


class FollowingSyncStore:
    """One process owner; views share this instance and synchronize with CAS."""
    def __init__(self, root):
        self._lock = RLock()
        self._owner_epoch = 0
        self._owner_listeners = set()
        self._closed = False
        self._connection = self._owner = None
        try:
            raw = Path(root)
            if not raw.is_absolute() or '..' in raw.parts or raw == raw.parent:
                raise FollowingSyncError()
            self.root = native_io_path(raw)
            self.path = self.root / DATABASE
            _safe_path(self.root)
            if not self.root.exists():
                if not self.root.parent.is_dir():
                    raise FollowingSyncError()
                self.root.mkdir(mode=0o700)
                _write(self.root / MARKER, IDENTITY)
                _fsync_dir(self.root)
            self._check_root()
            owner = _owner_lock(self.root)
            owner.__enter__()
            self._owner = owner
            _safe_path(self.path, file=True)
            existed = self.path.exists()
            if existed:
                if self.path.stat().st_size > MAX_DB_BYTES:
                    raise FollowingSyncError()
                with closing(sqlite3.connect(sqlite_readonly_uri(self.path), uri=True)) as check:
                    self._verify_schema(check)
            else:
                descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                                     | getattr(os, 'O_NOFOLLOW', 0), 0o600)
                os.close(descriptor)
            self._connection = sqlite3.connect(str(self.path), timeout=0.1,
                isolation_level=None, check_same_thread=False)
            self._connection.execute('PRAGMA foreign_keys=ON')
            self._connection.execute('PRAGMA synchronous=FULL')
            if not existed:
                self._connection.executescript(f'''
                    BEGIN IMMEDIATE;
                    PRAGMA application_id={APPLICATION_ID};
                    PRAGMA user_version=1;
                    CREATE TABLE following_accounts (
                        account_id TEXT PRIMARY KEY,
                        revision INTEGER NOT NULL CHECK(revision>=0),
                        last_synced_at TEXT);
                    CREATE TABLE following_authors (
                        account_id TEXT NOT NULL,
                        user_id TEXT NOT NULL,
                        name TEXT NOT NULL DEFAULT '',
                        account TEXT NOT NULL DEFAULT '',
                        profile_img TEXT NOT NULL DEFAULT '',
                        restrict_value INTEGER NOT NULL CHECK(restrict_value IN (0,1)),
                        follow_order INTEGER NOT NULL,
                        is_following INTEGER NOT NULL DEFAULT 1 CHECK(is_following IN (0,1)),
                        is_favorite INTEGER NOT NULL DEFAULT 0 CHECK(is_favorite IN (0,1)),
                        is_zipped INTEGER NOT NULL DEFAULT 0 CHECK(is_zipped IN (0,1)),
                        last_downloaded TEXT,
                        PRIMARY KEY(account_id,user_id),
                        FOREIGN KEY(account_id) REFERENCES following_accounts(account_id));
                    COMMIT;
                ''')
            self._verify_schema(self._connection)
            metadata = self.path.lstat()
            self._identity = metadata.st_dev, metadata.st_ino
            metadata = self.root.lstat()
            self._root_identity = metadata.st_dev, metadata.st_ino
        except Exception:
            try:
                self.close()
            except Exception:
                pass
            raise FollowingSyncError() from None

    def _check_root(self):
        _safe_path(self.root)
        if _read_bounded(self.root / MARKER, len(IDENTITY)) != IDENTITY:
            raise FollowingSyncError()
        allowed = {MARKER, _OWNER, DATABASE, DATABASE + '-journal'}
        for child in self.root.iterdir():
            if child.name not in allowed:
                raise FollowingSyncError()
            _safe_path(child, file=True)

    @staticmethod
    def _verify_schema(connection):
        if (connection.execute('PRAGMA application_id').fetchone() != (APPLICATION_ID,)
                or connection.execute('PRAGMA user_version').fetchone() != (1,)):
            raise FollowingSyncError()
        tables = {r[0] for r in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        if tables != {'following_accounts', 'following_authors'}:
            raise FollowingSyncError()
        account_columns = tuple(r[1] for r in connection.execute('PRAGMA table_info(following_accounts)'))
        author_columns = tuple(r[1] for r in connection.execute('PRAGMA table_info(following_authors)'))
        if (account_columns != ('account_id', 'revision', 'last_synced_at')
                or author_columns != ('account_id', *_COLUMNS)):
            raise FollowingSyncError()

    def _ensure_open(self):
        if self._closed or self._connection is None:
            raise FollowingSyncError()
        self._check_root()
        metadata = self.root.lstat()
        if (metadata.st_dev, metadata.st_ino) != self._root_identity:
            raise FollowingSyncError()
        _safe_path(self.path, file=True)
        metadata = self.path.lstat()
        if ((metadata.st_dev, metadata.st_ino) != self._identity
                or metadata.st_size > MAX_DB_BYTES):
            raise FollowingSyncError()

    def _read_snapshot(self, account_id):
        state = self._connection.execute(
            'SELECT revision,last_synced_at FROM following_accounts WHERE account_id=?',
            (account_id,)).fetchone()
        rows = self._connection.execute(
            'SELECT ' + ','.join(_COLUMNS) +
            ' FROM following_authors WHERE account_id=? ORDER BY follow_order,user_id',
            (account_id,)).fetchmany(MAX_AUTHORS + 1)
        if len(rows) > MAX_AUTHORS or (state is None and rows):
            raise FollowingSyncError()
        if state is None:
            return FollowingSnapshot(account_id, 0, None, ())
        revision, stamp = state
        if type(revision) is not int or revision < 0:
            raise FollowingSyncError()
        authors = []
        for uid, name, account, profile, restrict, order, active, favorite, zipped, downloaded in rows:
            if (type(restrict) is not int or restrict not in (0, 1)
                    or type(order) is not int
                    or any(type(v) is not int or v not in (0, 1) for v in (active, favorite, zipped))):
                raise FollowingSyncError()
            authors.append(FollowingAuthor(
                _identifier(uid), _text(name), _text(account), _profile(profile), restrict, order,
                bool(active), bool(favorite), bool(zipped),
                None if downloaded is None else _text(downloaded, 128)))
        return FollowingSnapshot(account_id, revision, _stamp(stamp), tuple(authors))

    def _abort(self, error):
        try:
            if self._connection is not None and self._connection.in_transaction:
                self._connection.execute('ROLLBACK')
        except Exception:
            try:
                self.close()
            except Exception:
                pass
            raise FollowingSyncError() from None
        if isinstance(error, (FollowingSyncError, AccountMismatch)):
            raise error from None
        if isinstance(error, Exception):
            raise FollowingSyncError() from None
        raise error

    def snapshot(self, account_id):
        account_id = _identifier(account_id)
        with self._lock:
            try:
                self._ensure_open()
                self._connection.execute('BEGIN')
                result = self._read_snapshot(account_id)
                self._connection.execute('COMMIT')
                return result
            except BaseException as error:
                self._abort(error)

    def subscribe_owner(self, listener):
        """Notify listeners of committed owner changes, without account data."""
        with self._lock:
            self._ensure_open()
            self._owner_listeners.add(listener)

        def unsubscribe():
            with self._lock:
                self._owner_listeners.discard(listener)

        return unsubscribe

    def _owner_changed(self, previous, current):
        if current == previous:
            return ()
        self._owner_epoch += 1
        return tuple((listener, self._owner_epoch) for listener in self._owner_listeners)

    @staticmethod
    def _publish_owner_change(listeners):
        for listener, epoch in listeners:
            try:
                listener(epoch)
            except Exception:
                # A disconnected view cannot undo an already committed sync.
                pass

    def _commit(self, account_id, expected_revision, mutate, *, synced_at=None, checkpoint=lambda: None,
                bump_revision=True):
        with self._lock:
            try:
                self._ensure_open()
                checkpoint()
                previous_owner = self.last_synced_account() if synced_at is not None else None
                self._connection.execute('BEGIN IMMEDIATE')
                before = self._read_snapshot(account_id)
                if expected_revision is not None and before.revision != expected_revision:
                    raise FollowingSyncConflict()
                checkpoint()
                self._connection.execute(
                    'INSERT INTO following_accounts VALUES(?,0,NULL) ON CONFLICT(account_id) DO NOTHING',
                    (account_id,))
                if not mutate(self._connection, before):
                    self._connection.execute('ROLLBACK')
                    return before
                if not bump_revision:
                    pass
                elif synced_at is None:
                    self._connection.execute(
                        'UPDATE following_accounts SET revision=revision+1 WHERE account_id=?', (account_id,))
                else:
                    self._connection.execute(
                        'UPDATE following_accounts SET revision=revision+1,last_synced_at=? WHERE account_id=?',
                        (synced_at, account_id))
                result = self._read_snapshot(account_id)
                checkpoint()
                current_owner = self.last_synced_account() if synced_at is not None else None
                self._connection.execute('COMMIT')
                listeners = self._owner_changed(previous_owner, current_owner)
            except BaseException as error:
                self._abort(error)
        self._publish_owner_change(listeners)
        return result

    def sync(self, reader, *, expected_revision=None, cancelled=None, timeout=120, progress=None,
             _verify_list_owner=None):
        if not callable(getattr(reader, 'require_identity', None)):
            raise AccountMismatch()
        expected_revision = _revision(expected_revision)
        if (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0
                or (cancelled is not None and not callable(cancelled))
                or (progress is not None and not callable(progress))):
            raise FollowingSyncError()
        progress_lock = RLock()
        last_progress = time.monotonic()
        stage = 'identity'

        def mark_progress(event=None):
            nonlocal last_progress, stage
            with progress_lock:
                last_progress = time.monotonic()
                if event is not None and event != 'page':
                    stage = event
            if progress is not None and event is not None:
                progress(event)

        def checkpoint():
            if self._closed:
                raise FollowingSyncError(stage=stage, error_type='FollowingSyncError', category='other')
            if cancelled is not None and cancelled():
                raise FollowingSyncCancelled(stage=stage, error_type='FollowingSyncCancelled', category='cancelled')
            with progress_lock:
                if time.monotonic() - last_progress >= timeout:
                    raise FollowingSyncTimedOut(stage=stage, error_type='FollowingSyncTimedOut', category='timeout')

        try:
            with (request_scope(checkpoint=checkpoint, allow_retry=False, wait_for_local_read_gate=True),
                  bookmark_page_scope(lambda: mark_progress('page'))):
                mark_progress('identity')
                checkpoint()
                account_id = _identifier(reader.require_identity())
                mark_progress('snapshot')
                before = self.snapshot(account_id)
                if expected_revision is not None and before.revision != expected_revision:
                    raise FollowingSyncConflict(stage=stage, error_type='FollowingSyncConflict', category='conflict')
                candidate = {}
                mark_progress('following')
                for restrict, visibility in enumerate(('show', 'hide')):
                    checkpoint()
                    rows = reader.get_following_users_detailed(account_id, visibility)
                    checkpoint()
                    for index, row in enumerate(rows):
                        checkpoint()
                        if index >= MAX_FOLLOWED_AUTHORS or type(row) is not dict:
                            raise FollowingSyncError(stage=stage, error_type='ResponseLimitExceeded'
                                                     if index >= MAX_FOLLOWED_AUTHORS else 'InvalidPayload',
                                                     category='limit' if index >= MAX_FOLLOWED_AUTHORS else 'other')
                        if set(row) != {'user_id', 'name', 'account', 'profile_img'}:
                            raise FollowingSyncError(stage=stage, error_type='InvalidPayload', category='other')
                        uid = _identifier(row['user_id'])
                        order = candidate[uid].follow_order if uid in candidate else len(candidate)
                        candidate[uid] = FollowingAuthor(uid, _text(row['name']), _text(row['account']),
                            _profile(row['profile_img']), restrict, order)
                        if len(candidate) > MAX_AUTHORS:
                            raise FollowingSyncError(stage=stage, error_type='ResponseLimitExceeded', category='limit')
                checkpoint()
                require_same_account(account_id, _identifier(reader.require_identity()),
                                     error=FollowingSyncError(stage=stage, error_type='AuthenticationMissing', category='auth'))
                checkpoint()
                mark_progress('commit')
                if _verify_list_owner is not None:
                    _verify_list_owner()

                def publish(connection, previous):
                    connection.execute('UPDATE following_authors SET is_following=0 WHERE account_id=?',
                                       (account_id,))
                    for row in candidate.values():
                        checkpoint()
                        connection.execute('''INSERT INTO following_authors
                            (account_id,user_id,name,account,profile_img,restrict_value,follow_order,is_following)
                            VALUES(?,?,?,?,?,?,?,1)
                            ON CONFLICT(account_id,user_id) DO UPDATE SET
                            name=excluded.name,account=excluded.account,profile_img=excluded.profile_img,
                            restrict_value=excluded.restrict_value,follow_order=excluded.follow_order,is_following=1''',
                            (account_id,row.user_id,row.name,row.account,row.profile_img,row.restrict,row.follow_order))
                    return True
                return self._commit(account_id, before.revision, publish,
                    synced_at=datetime.now(timezone.utc).isoformat(), checkpoint=request_checkpoint)
        except FollowingSyncError as error:
            if not isinstance(error, (FollowingSyncCancelled, FollowingSyncConflict)):
                err_stage = error.stage or stage
                err_type = error.error_type or type(error).__name__
                logging.getLogger(__name__).warning('following sync stage=%s type=%s status=%s',
                                                    err_stage, err_type, error.status_code)
            raise
        except ReadDeadlineExceeded:
            logging.getLogger(__name__).warning('following sync stage=%s type=%s status=%s',
                                                stage, 'ReadDeadlineExceeded', None)
            raise FollowingSyncTimedOut(stage=stage, error_type='ReadDeadlineExceeded', category='timeout') from None
        except Exception as error:
            error_type, status_code, category = _classify_sync_error(error)
            logging.getLogger(__name__).warning('following sync stage=%s type=%s status=%s',
                                                stage, error_type, status_code)
            raise FollowingSyncError(stage=stage, error_type=error_type,
                                     status_code=status_code, category=category) from None

    def last_synced_account(self):
        """Account of the newest completed sync (the original's saved my_user_id)."""
        with self._lock:
            try:
                self._ensure_open()
                rows = self._connection.execute(
                    'SELECT account_id,last_synced_at FROM following_accounts '
                    'WHERE last_synced_at IS NOT NULL').fetchall()
                newest = max(((_stamp(stamp), _identifier(account)) for account, stamp in rows),
                             default=None)
                return None if newest is None else newest[1]
            except BaseException as error:
                self._abort(error)

    @staticmethod
    def _require_scope(account_id, scope):
        if type(scope) is not AccountScope:
            raise AccountMismatch()
        scope.verify_observed()
        require_same_account(account_id, scope.account_id)

    def clear_account(self, account_id, *, scope):
        """Delete one account's saved following data (the original's account switch).

        Irreversible: is_favorite / is_zipped / last_downloaded exist only here.
        Callers must have the user's explicit confirmation first.
        """
        account_id = _identifier(account_id)
        with self._lock:
            try:
                self._ensure_open()
                previous_owner = self.last_synced_account()
                self._connection.execute('BEGIN IMMEDIATE')
                if type(scope) is ConfirmedFollowingSwitch:
                    scope.verify(account_id, previous_owner)
                else:
                    self._require_scope(account_id, scope)
                self._connection.execute('DELETE FROM following_authors WHERE account_id=?', (account_id,))
                self._connection.execute('DELETE FROM following_accounts WHERE account_id=?', (account_id,))
                current_owner = self.last_synced_account()
                self._connection.execute('COMMIT')
                listeners = self._owner_changed(previous_owner, current_owner)
            except BaseException as error:
                self._abort(error)
        self._publish_owner_change(listeners)

    def record_followed(self, account_id, user_id, name='', restrict=0, *, scope, expected_revision=None):
        account_id, user_id = _identifier(account_id), _identifier(user_id)
        name = _text(name)
        expected_revision = _revision(expected_revision)
        if type(restrict) is not int or restrict not in (0, 1):
            raise FollowingSyncError()
        def record(connection, before):
            self._require_scope(account_id, scope)
            existing = next((row for row in before.authors if row.user_id == user_id), None)
            if existing is not None:
                if existing.is_following and existing.restrict == restrict:
                    return False
                connection.execute('''UPDATE following_authors SET is_following=1,restrict_value=?
                    WHERE account_id=? AND user_id=?''', (restrict, account_id, user_id))
            else:
                order = min((row.follow_order for row in before.authors), default=1) - 1
                connection.execute('''INSERT INTO following_authors
                    (account_id,user_id,name,restrict_value,follow_order,is_following)
                    VALUES(?,?,?,?,?,1)''', (account_id, user_id, name, restrict, order))
            return True
        return self._commit(account_id, expected_revision, record)

    def record_unfollowed(self, account_id, user_id, *, scope, expected_revision=None):
        account_id, user_id = _identifier(account_id), _identifier(user_id)
        expected_revision = _revision(expected_revision)
        def record(connection, before):
            self._require_scope(account_id, scope)
            if not any(row.user_id == user_id and row.is_following for row in before.authors):
                return False
            connection.execute('UPDATE following_authors SET is_following=0 WHERE account_id=? AND user_id=?',
                               (account_id, user_id))
            return True
        return self._commit(account_id, expected_revision, record)

    def set_favorite(self, account_id, user_id, favorite, *, expected_revision=None):
        """The single owned home of the original's following_users.is_favorite star."""
        account_id, user_id = _identifier(account_id), _identifier(user_id)
        expected_revision = _revision(expected_revision)
        if type(favorite) is not bool:
            raise FollowingSyncError()
        def record(connection, before):
            existing = next((row for row in before.authors if row.user_id == user_id), None)
            if existing is None or existing.is_favorite == favorite:
                return False
            connection.execute('UPDATE following_authors SET is_favorite=? WHERE account_id=? AND user_id=?',
                               (int(favorite), account_id, user_id))
            return True
        with self._lock:
            require_same_account(account_id, self.last_synced_account())
            return self._commit(account_id, expected_revision, record)

    def replace_favorites(self, account_id, author_ids):
        """Replace the stars in one following-ledger transaction."""
        account_id = _identifier(account_id)
        wanted = {_identifier(user_id) for user_id in author_ids}
        result = [(), ()]

        def record(connection, before):
            rows = {row.user_id: row for row in before.authors}
            eligible = {uid for uid, row in rows.items() if row.is_following or row.is_favorite}
            result[:] = [tuple(sorted(wanted & eligible, key=int)),
                         tuple(sorted(wanted - eligible, key=int))]
            changed = False
            for user_id, row in rows.items():
                favorite = user_id in eligible and user_id in wanted
                if row.is_favorite != favorite:
                    connection.execute('UPDATE following_authors SET is_favorite=? WHERE account_id=? AND user_id=?',
                                       (int(favorite), account_id, user_id))
                    changed = True
            return changed

        with self._lock:
            require_same_account(account_id, self.last_synced_account())
            self._commit(account_id, None, record)
        return tuple(result)

    def record_downloaded(self, account_id, user_id, at=None, *, scope, expected_revision=None):
        """Stamp last_downloaded for one author the account already has a row for.

        Mirrors the original's `UPDATE following_users SET last_downloaded` (0 rows
        for an author that was never followed). It does not bump the list revision:
        the follow list itself is unchanged, and a revision bump on every finished
        author would make an unrelated in-flight follow sync fail with a conflict.
        """
        account_id, user_id = _identifier(account_id), _identifier(user_id)
        expected_revision = _revision(expected_revision)
        at = _stamp(datetime.now(timezone.utc).isoformat() if at is None else at)
        def record(connection, before):
            self._require_scope(account_id, scope)
            if not any(row.user_id == user_id for row in before.authors):
                return False
            connection.execute('UPDATE following_authors SET last_downloaded=? WHERE account_id=? AND user_id=?',
                               (at, account_id, user_id))
            return True
        return self._commit(account_id, expected_revision, record, bump_revision=False)

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                if self._connection is not None:
                    self._connection.close()
            finally:
                self._connection = None
                owner, self._owner = self._owner, None
                if owner is not None:
                    owner.__exit__(None, None, None)
