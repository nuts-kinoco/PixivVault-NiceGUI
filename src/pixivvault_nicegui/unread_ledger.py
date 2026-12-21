"""Local per-account new-arrival state, independent of viewing history."""

from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from threading import RLock


class _StaleUnread(Exception):
    pass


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
        if verified is not True:
            return False
        stamp = _timestamp(available_at)
        try:
            with self._lock, self._conn:
                if not self._conn.execute('SELECT 1 FROM baselines WHERE account=?', (account,)).fetchone():
                    return False
                cursor = self._conn.execute('INSERT OR IGNORE INTO seen(account,work_id,available_at) VALUES (?,?,?)',
                                            (account, work_id, stamp))
                if validate is not None and not validate():
                    raise _StaleUnread()
                return cursor.rowcount == 1
        except _StaleUnread:
            return False

    def displayed(self, account, work_id, *, verified, displayed_at, validate=None):
        account, work_id = _identity(account), _identity(work_id)
        if verified is not True:
            return False
        stamp = _timestamp(displayed_at)
        try:
            with self._lock, self._conn:
                cursor = self._conn.execute('UPDATE seen SET read_at=? WHERE account=? AND work_id=? '
                    'AND available_at IS NOT NULL AND read_at IS NULL', (stamp, account, work_id))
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
        from .saved_media_guard import verification_state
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

    def initialize(self):
        snapshot = self._catalog(require_complete=True)
        if snapshot is None:
            return False
        account, known, verified, state, revision, _catalog = snapshot
        current, complete = state.coverage('image')
        if current != revision or not complete or self.account() != account:
            return False
        return self.ledger.initialize(account, known, verified, fully_verified=True,
            validate=lambda: state.coverage('image') == (revision, True) and self.account() == account)

    def saved_completion(self, work_id, available_at):
        snapshot = self._catalog()
        if snapshot is None:
            return False
        account, _, verified, state, revision, _catalog = snapshot
        if state.coverage('image')[0] != revision or self.account() != account:
            return False
        return self.ledger.saved_completion(account, str(work_id), verified=str(work_id) in verified,
            available_at=available_at, validate=lambda: state.coverage('image')[0] == revision and self.account() == account)

    def displayed(self, work_id, displayed_at, *, identity=None):
        snapshot = self._catalog()
        if snapshot is None or identity is None:
            return False
        account, _, verified, state, revision, catalog = snapshot
        work_id = str(work_id)
        try:
            matching = any(receipt['work_id'] == work_id and relative == identity.relative_receipt
                           and digest == identity.receipt_sha256
                           for relative, receipt, digest in catalog.receipts)
            if (identity.work_id != work_id or not matching or
                    identity.source_page_no not in catalog.source_pages.get(work_id, ()) or
                    catalog.work_tokens.get(work_id) != identity.work_state_token):
                return False
        except AttributeError:
            return False
        if state.coverage('image')[0] != revision or self.account() != account:
            return False
        return self.ledger.displayed(account, work_id, verified=work_id in verified,
            displayed_at=displayed_at, validate=lambda: state.coverage('image')[0] == revision and self.account() == account)

    def unread(self):
        snapshot = self._catalog()
        if snapshot is None:
            return None
        account, _, verified, state, revision, _catalog = snapshot
        result = self.ledger.unread(account, verified)
        return result if state.coverage('image')[0] == revision and self.account() == account else None
