"""Local per-account new-arrival state, independent of viewing history."""

from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from threading import RLock

from .saved_media_guard import CORRUPT, verification_state


class _StaleUnread(Exception):
    pass


class UnreadPending(Exception):
    """The notified generation has not reached a conclusive local read."""


def _active_generation(writer, work_id):
    entry = writer._generations.current(work_id, recover=False)
    return (entry['relative_receipt'], entry['sha256']) if entry is not None else None


def saved_completion_proof(writer, work_id, relative):
    """Tie the notification to the receipt committed by this job."""
    if not isinstance(relative, str) or not relative:
        return None
    generation = None
    try:
        generation = _active_generation(writer, work_id)
        if generation is None or generation[0] != relative:
            return None
        state = verification_state(writer)
        return relative, generation[1], state is not None and state.is_verified_generation(
            'image', work_id, generation)
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return relative, generation[1] if generation is not None else None, None


def pre_save_membership(ledger, writer, account):
    """Freeze local membership before this save, only while its verified baseline is missing."""
    try:
        if ledger is not None and ledger.initialized(account):
            return None
    except sqlite3.OperationalError:
        pass  # A transient ledger read error need not lose the local before-image.
    try:
        return frozenset(writer._generations.state_snapshot(recover=False)['entries'])
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return None  # Without a proven boundary, preserve the conservative baseline.


def _identity(value):
    if type(value) is not str or not value:
        raise ValueError('invalid unread identity')
    return value


def _timestamp(value):
    if type(value) is not str:
        raise ValueError('invalid unread time')
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('unread time requires a timezone')
    return parsed.astimezone(timezone.utc).isoformat(timespec='microseconds')


class UnreadLedger:
    """A dedicated versioned store; no writes to history or saved media."""

    def __init__(self, root):
        from .managed_downloads import _safe_path
        root = Path(root)
        if not root.is_absolute():
            raise ValueError('unread store root must be absolute')
        _safe_path(root)
        root.mkdir(parents=True, exist_ok=True)
        _safe_path(root)
        path = root / 'd2-new-unread-v1.sqlite3'
        _safe_path(path, file=True)
        existed = path.exists()
        self._lock = RLock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        try:
            if existed:
                if self._conn.execute('SELECT kind FROM unread_identity').fetchone() != ('pixivvault-d2-unread-v1',):
                    raise ValueError('not an unread store')
            else:
                self._conn.executescript("BEGIN IMMEDIATE; CREATE TABLE unread_identity(kind TEXT NOT NULL); "
                    "INSERT INTO unread_identity VALUES('pixivvault-d2-unread-v1'); "
                    "CREATE TABLE baselines(account TEXT PRIMARY KEY); "
                    "CREATE TABLE seen(account TEXT NOT NULL,work_id TEXT NOT NULL,available_at TEXT,read_at TEXT, "
                    "PRIMARY KEY(account,work_id)); COMMIT;")
        except (sqlite3.Error, ValueError):
            self._conn.close()
            raise ValueError('not an unread store') from None

    def initialize(self, account, known_ids, verified_ids, *, fully_verified, validate=None):
        account = _identity(account)
        if fully_verified is not True:
            return False
        known = {_identity(value) for value in known_ids}
        verified = {_identity(value) for value in verified_ids}
        if not verified <= known:
            raise ValueError('verified baseline is outside known catalog')
        try:
            with self._lock, self._conn:
                if self._conn.execute('SELECT 1 FROM baselines WHERE account=?', (account,)).fetchone():
                    return False
                self._conn.execute('INSERT INTO baselines VALUES (?)', (account,))
                self._conn.executemany('INSERT INTO seen(account,work_id) VALUES (?,?)',
                                       ((account, wid) for wid in sorted(known)))
                if validate is not None and not validate():
                    raise _StaleUnread()
                return True
        except _StaleUnread:
            return False

    def saved_completion(self, account, work_id, *, verified, available_at, validate=None):
        account, work_id = _identity(account), _identity(work_id)
        stamp = _timestamp(available_at)
        try:
            with self._lock, self._conn:
                if not self._conn.execute('SELECT 1 FROM baselines WHERE account=?', (account,)).fetchone():
                    return False
                cursor = self._conn.execute('INSERT OR IGNORE INTO seen(account,work_id,available_at) VALUES (?,?,?)',
                                            (account, work_id, stamp if verified is True else None))
                if validate is not None and not validate():
                    raise _StaleUnread()
                return verified is True and cursor.rowcount == 1
        except _StaleUnread:
            return False

    def displayed(self, account, work_id, *, verified, displayed_at, validate=None, remember_display=False):
        account, work_id = _identity(account), _identity(work_id)
        if verified is not True:
            return False
        stamp = _timestamp(displayed_at)
        try:
            with self._lock, self._conn:
                cursor = self._conn.execute('UPDATE seen SET read_at=? WHERE account=? AND work_id=? '
                    'AND available_at IS NOT NULL AND read_at IS NULL', (stamp, account, work_id))
                if remember_display and cursor.rowcount == 0:
                    # The media may already be visible before the job's terminal notification.
                    cursor = self._conn.execute('INSERT OR IGNORE INTO seen(account,work_id,read_at) VALUES (?,?,?)',
                                                (account, work_id, stamp))
                if validate is not None and not validate():
                    raise _StaleUnread()
                return cursor.rowcount == 1
        except _StaleUnread:
            return False

    def unread(self, account, verified_ids):
        account = _identity(account)
        verified = {_identity(value) for value in verified_ids}
        with self._lock:
            rows = self._conn.execute('SELECT work_id FROM seen WHERE account=? AND available_at IS NOT NULL '
                'AND read_at IS NULL ORDER BY available_at DESC,work_id ASC', (account,)).fetchall()
        return tuple(row[0] for row in rows if row[0] in verified)

    def initialized(self, account):
        account = _identity(account)
        with self._lock:
            return self._conn.execute('SELECT 1 FROM baselines WHERE account=?', (account,)).fetchone() is not None

    def close(self):
        with self._lock:
            self._conn.close()


class UnreadCoordinator:
    """Bind unread decisions to the shared verification and current account."""

    def __init__(self, ledger, writer, account):
        self.ledger, self.writer, self.account = ledger, writer, account

    def _catalog(self, *, require_complete=False):
        state = verification_state(self.writer)
        account = self.account()
        if state is None or not account:
            return None
        before, complete = state.coverage('image')
        if require_complete and not complete:
            return None
        index = self.writer._generations.state_snapshot()
        if require_complete and any(
                not state.is_checked_generation('image', wid,
                    (entry.get('relative_receipt'), entry.get('sha256')))
                for wid, entry in index['entries'].items()):
            return None
        catalog = self.writer.catalog_snapshot_tolerant(verify_pages=False, verified_only=True)
        verified = {receipt['work_id'] for relative, receipt, digest in catalog.receipts
                    if catalog.source_pages.get(receipt['work_id'], ())
                    and state.is_verified_generation('image', receipt['work_id'], (relative, digest))}
        after, complete_after = state.coverage('image')
        current = self.writer._generations.state_snapshot()
        if (before != after or (require_complete and not complete_after) or
                index['revision'] != current['revision'] or catalog.revision != current['revision'] or
                verification_state(self.writer) is not state or self.account() != account):
            return None
        return account, set(index['entries']) | verified, verified, state, after, catalog

    def initialize(self, *, pre_save_known=None):
        snapshot = self._catalog(require_complete=True)
        if snapshot is None:
            return False
        account, known, verified, state, revision, _catalog = snapshot
        current, complete = state.coverage('image')
        if current != revision or not complete or self.account() != account:
            return False
        if pre_save_known is not None:
            # Commit only after full local verification, but seed the pre-save membership.
            # Later additions need their own verified completion, never just a catalog entry.
            known = pre_save_known
            verified = verified & known
        return self.ledger.initialize(account, known, verified, fully_verified=True,
            validate=lambda: state.coverage('image') == (revision, True) and self.account() == account)

    def _work_current(self, work_id, generation, state, account, current, *, verified=True, display=None):
        if not current() or self.account() != account or verification_state(self.writer) is not state:
            return False
        try:
            if _active_generation(self.writer, work_id) != generation:
                return False
            if verified and not state.is_verified_generation('image', work_id, generation):
                if state.status('image', work_id, generation=generation) != CORRUPT:
                    raise UnreadPending()
                return False
            if display is not None:
                if self.writer._generations.work_state_token(work_id, recover=False) != display.work_state_token:
                    return False
                self.writer.assert_page_visible(work_id, display.source_page_no)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            from .managed_downloads import ManagedPageQuarantined
            if isinstance(error, ManagedPageQuarantined):
                return False
            raise UnreadPending() from error
        return current() and self.account() == account and verification_state(self.writer) is state

    def saved_completion(self, work_id, available_at, *, proof, current=lambda: True):
        state, account = verification_state(self.writer), self.account()
        if state is None or not account:
            raise UnreadPending()
        relative, digest, was_verified = proof
        if digest is None:
            try:
                generation = _active_generation(self.writer, work_id)
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
                raise UnreadPending() from error
            if generation is None or generation[0] != relative:
                return False
        else:
            generation = relative, digest
        verified = was_verified is not False

        def validate():
            return self._work_current(work_id, generation, state, account, current, verified=verified)

        if not validate():
            return False
        if verified:
            try:
                catalog = self.writer.catalog_snapshot_tolerant(verify_pages=False, verified_only=True)
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
                raise UnreadPending() from error
            if not validate():
                return False
            if not any((path, checksum) == generation and receipt['work_id'] == work_id
                       for path, receipt, checksum in catalog.receipts):
                raise UnreadPending()
            verified = bool(catalog.source_pages.get(work_id, ()))
        return self.ledger.saved_completion(account, work_id, verified=verified,
                                            available_at=available_at, validate=validate)

    def displayed(self, work_id, displayed_at, *, identity, current=lambda: True):
        if identity.work_id != work_id:
            return False
        state, account = verification_state(self.writer), self.account()
        if state is None or not account:
            raise UnreadPending()
        generation = identity.relative_receipt, identity.receipt_sha256

        def validate():
            return self._work_current(work_id, generation, state, account, current, display=identity)

        return (validate() and self.ledger.displayed(account, work_id, verified=True,
            displayed_at=displayed_at, validate=validate, remember_display=True))

    def unread(self):
        snapshot = self._catalog()
        if snapshot is None:
            return None
        account, _, verified, state, revision, _catalog = snapshot
        result = self.ledger.unread(account, verified)
        return result if state.coverage('image')[0] == revision and self.account() == account else None
