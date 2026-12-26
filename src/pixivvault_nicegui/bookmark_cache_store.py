"""Application-owned durable bookmark snapshot, never the original DB."""
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from threading import RLock
import json
import re
import sqlite3

from .bookmark_remote_adapter import (
    KINDS, RemoteBookmark, VISIBILITIES,
    optional_bookmark_count, positive_id, thumbnail_url,
)
from .fs_paths import native_io_path
from .managed_downloads import _safe_path


_ACCOUNT_ID = re.compile(r'[1-9][0-9]{0,19}')
_FAST_PXIMG_URL = re.compile(r'https://i\.pximg\.net/[!-"$-\[\]-~]+\Z')
_VALID_KINDS = frozenset(KINDS)
_VALID_VISIBILITIES = frozenset(VISIBILITIES)
_VALID_TRISTATE = frozenset((0, 1, 2))
_SNAPSHOT_ENVELOPE_KEYS = frozenset(('account', 'records'))
_DISPLAY_ENVELOPE_KEYS = frozenset(('account', 'position', 'record'))
_SQL_IN_CHUNK = 500


def _record_to_dict(record):
    if type(record) is not RemoteBookmark:
        return asdict(record)
    return {
        'remote_id': record.remote_id,
        'kind': record.kind,
        'visibility': record.visibility,
        'title': record.title,
        'author_id': record.author_id,
        'author_name': record.author_name,
        'tags': record.tags,
        'thumbnail': record.thumbnail,
        'created_at': record.created_at,
        'page_count': record.page_count,
        'illustration_type': record.illustration_type,
        'x_restrict': record.x_restrict,
        'page_count_known': record.page_count_known,
        'viewed': record.viewed,
        'bookmark_count': record.bookmark_count,
        'first_view_url': record.first_view_url,
        'ai_type': record.ai_type,
    }


def _decode_row(item):
    if type(item) is not dict:
        raise ValueError('invalid bookmark row')
    kind = item.get('kind')
    visibility = item.get('visibility')
    if kind not in _VALID_KINDS or visibility not in _VALID_VISIBILITIES:
        raise ValueError('invalid bookmark route')
    preview = item.get('thumbnail')
    if not preview:
        raise ValueError('invalid bookmark row')
    if type(preview) is not str or _FAST_PXIMG_URL.match(preview) is None:
        preview = thumbnail_url(preview)
    remote_id = item.get('remote_id')
    if not (type(remote_id) is str and 0 < len(remote_id) <= 20
            and remote_id[0] != '0' and remote_id.isascii() and remote_id.isdecimal()):
        remote_id = positive_id(remote_id)
        if remote_id is None:
            raise ValueError('invalid remote bookmark ID')
    title = item.get('title') or ''
    name = item.get('author_name') or ''
    if type(title) is not str or type(name) is not str:
        raise ValueError('invalid bookmark metadata')
    author_id = item.get('author_id')
    if author_id is None:
        author_id = ''
    elif type(author_id) is int:
        author_id = str(author_id)
    elif type(author_id) is not str:
        raise ValueError('invalid author ID')
    raw_tags = item.get('tags')
    if not raw_tags:
        tags = ()
    elif isinstance(raw_tags, (list, tuple)):
        for tag in raw_tags:
            if type(tag) is not str:
                raise ValueError('invalid bookmark tags')
        tags = tuple(raw_tags) if type(raw_tags) is not tuple else raw_tags
    else:
        raise ValueError('invalid bookmark tags')
    if kind == 'novel':
        page_count = 1
    else:
        count = item.get('page_count')
        if type(count) is int:
            if not (1 <= count <= 1000):
                raise ValueError('invalid page count')
            page_count = count
        elif type(count) is str and count.isascii() and count.isdecimal():
            page_count = int(count)
            if not (1 <= page_count <= 1000):
                raise ValueError('invalid page count')
        else:
            raise ValueError('invalid page count')
    created = item.get('created_at') or ''
    if type(created) is not str:
        raise ValueError('invalid creation date')
    if kind == 'illustration':
        raw_type = item.get('illustration_type')
        if raw_type == 'ugoira':
            raw_type = 2
        if raw_type is not None and (type(raw_type) is not int or raw_type not in _VALID_TRISTATE):
            raise ValueError('invalid illustration type')
    else:
        raw_type = None
    raw_restriction = item.get('x_restrict')
    if type(raw_restriction) is not int or raw_restriction not in _VALID_TRISTATE:
        raise ValueError('invalid content restriction')
    raw_bc = item.get('bookmark_count')
    if raw_bc is None:
        bookmark_count = None
    elif type(raw_bc) is int:
        bookmark_count = raw_bc if raw_bc >= 0 else None
    else:
        bookmark_count = optional_bookmark_count(raw_bc)
    known = item.get('page_count_known')
    viewed = item.get('viewed')
    if type(known) is not bool or (viewed is not None and type(viewed) is not bool):
        raise ValueError('invalid bookmark row')
    return RemoteBookmark(
        remote_id, kind, visibility, title, author_id, name, tags,
        preview, created, page_count, raw_type, raw_restriction,
        page_count_known=known, viewed=viewed, bookmark_count=bookmark_count,
        ai_type=item.get('ai_type'),
    )


class BookmarkCacheStore:
    def __init__(self, directory):
        directory = Path(directory)
        if not directory.is_absolute() or not directory.is_dir():
            raise ValueError('bookmark cache directory unavailable')
        _safe_path(directory)
        path = directory / 'bookmark-cache.sqlite3'
        _safe_path(path, file=True)
        existed = path.exists()
        self._lock = RLock()
        self._snapshot_cache = None
        self._db = sqlite3.connect(str(native_io_path(path)), check_same_thread=False, isolation_level=None)
        try:
            if existed:
                if self._db.execute('SELECT kind FROM bookmark_cache_identity').fetchone() != ('pixivvault-bookmark-cache-v1',):
                    raise ValueError('unowned bookmark cache')
            else:
                self._db.executescript("BEGIN IMMEDIATE; CREATE TABLE bookmark_cache_identity(kind TEXT NOT NULL); INSERT INTO bookmark_cache_identity VALUES('pixivvault-bookmark-cache-v1'); CREATE TABLE snapshot(id INTEGER PRIMARY KEY CHECK(id=1), account TEXT NOT NULL, fetched_at TEXT NOT NULL, payload TEXT NOT NULL); CREATE TABLE cache_revision(value INTEGER NOT NULL); INSERT INTO cache_revision VALUES(0); COMMIT;")
        except BaseException:
            self._db.close()
            raise

    def has_snapshot(self):
        with self._lock:
            return self._db.execute('SELECT 1 FROM snapshot WHERE id=1').fetchone() is not None

    def revision(self):
        with self._lock:
            row = self._db.execute('SELECT value FROM cache_revision').fetchone()
            if row is None or type(row[0]) is not int or row[0] < 0:
                raise ValueError('invalid bookmark cache revision')
            return row[0]

    def read(self, account):
        if type(account) is not str:
            return None
        with self._lock:
            row = self._db.execute(
                'SELECT account,fetched_at,payload FROM snapshot WHERE id=1 AND account=?',
                (account,),
            ).fetchone()
            cached = self._snapshot_cache
        if row is None or row[0] != account:
            return None
        stamp, payload = row[1:]
        if not isinstance(stamp, str): raise ValueError('invalid bookmark timestamp')
        if not isinstance(payload, str) or len(payload) > 128 * 1024 * 1024:
            raise ValueError('invalid bookmark payload')
        if cached is not None and cached[0] == account and cached[1] == stamp and cached[2] == payload:
            return cached[3], stamp
        datetime.fromisoformat(stamp)
        envelope = json.loads(payload)
        # Older snapshots did not bind account inside the payload. Keep them
        # intact until a complete verified refresh, but never expose them.
        if type(envelope) is list:
            return None
        if type(envelope) is not dict or envelope.keys() != _SNAPSHOT_ENVELOPE_KEYS or envelope['account'] != account:
            raise ValueError('bookmark account binding invalid')
        rows = envelope['records']
        if type(rows) is not list or len(rows) > 200000:
            raise ValueError('invalid bookmark rows')
        records = self._decode_rows(rows)
        with self._lock:
            self._snapshot_cache = (account, stamp, payload, records)
        return records, stamp

    @staticmethod
    def _decode_rows(rows):
        records, seen = [], set()
        for item in rows:
            record = _decode_row(item)
            wid = record.work_id
            if wid in seen:
                raise ValueError('duplicate bookmark row')
            seen.add(wid)
            records.append(record)
        return tuple(records)

    def write(self, account, stamp, records, *, expected_revision):
        if type(account) is not str or _ACCOUNT_ID.fullmatch(account) is None:
            raise ValueError('invalid bookmark account')
        datetime.fromisoformat(stamp)
        payload = json.dumps({'account': account, 'records': [_record_to_dict(record) for record in records]},
                             ensure_ascii=False, separators=(',', ':'))
        with self._lock:
            self._snapshot_cache = None
            self._db.execute('BEGIN IMMEDIATE')
            try:
                row = self._db.execute('SELECT value FROM cache_revision').fetchone()
                if row is None or row[0] != expected_revision:
                    self._db.execute('ROLLBACK')
                    return False
                self._db.execute('INSERT INTO snapshot VALUES (1,?,?,?) ON CONFLICT(id) DO UPDATE SET account=excluded.account,fetched_at=excluded.fetched_at,payload=excluded.payload', (account, stamp, payload))
                self._db.execute('UPDATE cache_revision SET value=value+1')
                self._db.execute('COMMIT')
                return True
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute('ROLLBACK')
                else:
                    # A COMMIT may have reached disk even when its result was lost.
                    # Read back the exact candidate; never repeat the write.
                    try:
                        row = self._db.execute('SELECT account,fetched_at,payload FROM snapshot WHERE id=1').fetchone()
                        revision = self._db.execute('SELECT value FROM cache_revision').fetchone()
                        if row == (account, stamp, payload) and revision == (expected_revision + 1,):
                            return True
                    except Exception:
                        pass
                raise

    _DISPLAY_TABLE = (
        "CREATE TABLE IF NOT EXISTS bookmark_display_page_v1 ("
        "account TEXT NOT NULL, source_stamp TEXT NOT NULL, position INTEGER NOT NULL,"
        "work_id TEXT NOT NULL, payload TEXT NOT NULL,"
        "PRIMARY KEY (account,source_stamp,position), UNIQUE(account,source_stamp,work_id))"
    )
    _DISPLAY_AI_TABLE = (
        "CREATE TABLE IF NOT EXISTS bookmark_display_ai_v1 ("
        "account TEXT NOT NULL, source_stamp TEXT NOT NULL, position INTEGER NOT NULL,"
        "work_id TEXT NOT NULL, payload TEXT NOT NULL, ai_type INTEGER NOT NULL,"
        "PRIMARY KEY(account,source_stamp,position))"
    )

    def has_displayed(self, account):
        """Metadata for a known owner only; no global cache discovery/auth request."""
        if type(account) is not str or _ACCOUNT_ID.fullmatch(account) is None:
            return False
        with self._lock:
            if not self._has_display_table():
                return False
            return self._db.execute(
                "SELECT 1 FROM bookmark_display_page_v1 WHERE account=? LIMIT 1", (account,)
            ).fetchone() is not None

    def has_displayed_snapshot(self):
        """Presence only, like has_snapshot; no account or private row read."""
        with self._lock:
            return (self._has_display_table() and self._db.execute(
                "SELECT 1 FROM bookmark_display_page_v1 LIMIT 1"
            ).fetchone() is not None)

    def _has_display_table(self):
        return self._db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bookmark_display_page_v1'"
        ).fetchone() is not None

    def read_displayed(self, account):
        """Return the latest successful generation's displayed rows with source ordinals.

        This is deliberately not the complete-bookmark snapshot and never
        shares the full snapshot generation or its revision.
        """
        with self._lock:
            if not self._has_display_table():
                return None
            stamp_row = self._db.execute(
                "SELECT MAX(source_stamp) FROM bookmark_display_page_v1 WHERE account=?", (account,)
            ).fetchone()
            stamp = stamp_row[0] if stamp_row else None
            if stamp is None:
                return None
            values = self._db.execute(
                "SELECT position,work_id,payload FROM bookmark_display_page_v1 "
                "WHERE account=? AND source_stamp=? ORDER BY position LIMIT 200001",
                (account, stamp),
            ).fetchall()
            has_ai = self._db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bookmark_display_ai_v1'"
            ).fetchone()
            ai_rows = self._db.execute(
                "SELECT position,work_id,payload,ai_type FROM bookmark_display_ai_v1 "
                "WHERE account=? AND source_stamp=? LIMIT 200001", (account, stamp)
            ).fetchall() if has_ai else ()
        ai_values = {(pos, wid, payload): flag for pos, wid, payload, flag in ai_rows
                     if type(flag) is int and flag in (0, 1, 2)}
        datetime.fromisoformat(stamp)
        if not values or len(values) > 200000:
            raise ValueError('invalid displayed bookmark row count')
        for position, _, payload in values:
            if type(position) is not int or not 0 <= position < 200000:
                raise ValueError('invalid displayed bookmark position')
            if type(payload) is not str or len(payload) > 1024 * 1024:
                raise ValueError('invalid displayed bookmark payload')
        decoded = []
        seen = set()
        loads = json.loads
        for position, work_id, payload in values:
            envelope = loads(payload)
            if (type(envelope) is not dict or envelope.keys() != _DISPLAY_ENVELOPE_KEYS
                    or envelope['account'] != account or envelope['position'] != position):
                raise ValueError('displayed bookmark owner or position changed')
            record = _decode_row(envelope['record'])
            ai_type = ai_values.get((position, work_id, payload))
            if ai_type is not None:
                record = replace(record, ai_type=ai_type)
            wid = record.work_id
            if wid in seen:
                raise ValueError('duplicate bookmark row')
            seen.add(wid)
            if wid != work_id:
                raise ValueError('displayed bookmark identity changed')
            decoded.append((position, record))
        return tuple(decoded), stamp

    def write_displayed(self, account, stamp, indexed_records, *, current):
        """Atomic append of the visible metadata, with no media I/O."""
        if type(account) is not str or _ACCOUNT_ID.fullmatch(account) is None:
            raise ValueError('invalid displayed bookmark account')
        datetime.fromisoformat(stamp)
        rows = []
        ai_rows = []
        dumps = json.dumps
        for position, record in indexed_records:
            if type(position) is not int or not 0 <= position < 200000:
                raise ValueError('invalid displayed bookmark position')
            row = _record_to_dict(record)
            # The v1 page payload must remain byte-compatible with 1588c53e.
            ai_type = row.pop('ai_type', None)
            payload = dumps({'account': account, 'position': position, 'record': row},
                            ensure_ascii=False, separators=(',', ':'))
            if len(payload) > 1024 * 1024:
                raise ValueError('displayed bookmark payload exceeds limit')
            rows.append((account, stamp, position, record.work_id, payload))
            if type(ai_type) is int and ai_type in (0, 1, 2):
                ai_rows.append((account, stamp, position, record.work_id, payload, ai_type))
        if not rows or not current():
            return False
        unique_rows = []
        by_position = {}
        in_batch_conflict = False
        for row in rows:
            position = row[2]
            pair = (row[3], row[4])
            previous = by_position.get(position)
            if previous is not None:
                if previous != pair:
                    in_batch_conflict = True
                    break
                continue
            by_position[position] = pair
            unique_rows.append(row)
        with self._lock:
            if not current():
                return False
            if in_batch_conflict:
                raise ValueError('displayed bookmark position already belongs to another record')
            self._db.execute('BEGIN IMMEDIATE')
            try:
                self._db.execute(self._DISPLAY_TABLE)
                # Never let a duplicate silently change the recorded ordinal.
                before_changes = self._db.total_changes
                self._db.executemany(
                    "INSERT INTO bookmark_display_page_v1 VALUES (?,?,?,?,?) "
                    "ON CONFLICT(account,source_stamp,position) DO NOTHING", unique_rows)
                inserted = self._db.total_changes - before_changes
                if inserted != len(unique_rows):
                    positions = [row[2] for row in unique_rows]
                    existing = {}
                    for start in range(0, len(positions), _SQL_IN_CHUNK):
                        chunk = positions[start:start + _SQL_IN_CHUNK]
                        placeholders = ",".join("?" * len(chunk))
                        for pos, wid, pl in self._db.execute(
                            "SELECT position,work_id,payload FROM bookmark_display_page_v1 "
                            f"WHERE account=? AND source_stamp=? AND position IN ({placeholders})",
                            (account, stamp, *chunk),
                        ):
                            existing[pos] = (wid, pl)
                    for _, _, position_, work_id, payload in unique_rows:
                        if existing.get(position_) != (work_id, payload):
                            raise ValueError('displayed bookmark position already belongs to another record')
                if ai_rows:
                    self._db.execute(self._DISPLAY_AI_TABLE)
                    self._db.executemany(
                        "INSERT OR REPLACE INTO bookmark_display_ai_v1 VALUES (?,?,?,?,?,?)", ai_rows)
                if not current():
                    self._db.execute('ROLLBACK')
                    return False
                self._db.execute('COMMIT')
                return True
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute('ROLLBACK')
                raise

    def close(self):
        with self._lock:
            self._snapshot_cache = None
            self._db.close()
