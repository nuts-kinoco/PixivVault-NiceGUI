"""Owned Egara embedding ledger and legacy-compatible combined similarity source.

Only verified saved image bytes are accepted as new input. Historical source
SQLite stays immutable and is never opened as a writer. The 1024-float vectors
share the original EgaraNet style/composition namespace; all pages are indexed
with the original 1-based page identity, not the GUI's zero-based index.
"""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from functools import partial
from hashlib import sha256
import math
from pathlib import Path
import re
import sqlite3
import struct
from threading import Condition, Event, Lock, RLock, get_ident
from time import monotonic
from typing import NamedTuple

from .egara_inference import EGARA_BB_SHA256, MODEL, STYLE, COMPOSITION
from .fs_paths import native_io_path, sqlite_readonly_uri
from .managed_downloads import _safe_path, _write, _read_bounded
from .similar_saved import (SavedSimilaritySource, SimilaritySourceError, SearchCancelled,
                            decode_embeddings_pages, search_similar, search_similar_encoded, encoded_page_keys,
                            STATUS_NO_QUERY_EMBEDDING, STATUS_EMPTY_POOL, STATUS_OK,
                            TOP_K, MIN_SIMILARITY, DEFAULT_CHUNK_ROWS, DEFAULT_CACHE_MAX_BYTES,
                            normalize_key, _normalize_allowed, _numpy, _float32_array,
                            decode_vector_block, _prepare_query_vector, _score_block,
                            _TopKRanker, _CachedKindIndex)

MARKER = '.pixivvault-egara-index-v1'
IDENTITY = b'PixivVault NiceGUI EgaraNet managed embeddings v1\n'
DATABASE = 'embeddings.sqlite3'
APPLICATION_ID = 1347831108
_SHA = re.compile('[a-f0-9]{64}\\Z')
_ID = re.compile('[1-9][0-9]{0,19}\\Z')
# close() publishes cancellation, then waits at most this long. A longer
# noncancellable read (SHA/index/ZIP) is reported, never treated as closed.
CLOSE_DRAIN_SECONDS = 30.0
# A failed media identity is retried on every explicit search; rescanning the
# whole private legacy index to see recovered storage is rate-limited.
MEDIA_REFRESH_SECONDS = 30.0


class ManagedSimilarityError(ValueError):
    pass


class SimilaritySourceChanged(SimilaritySourceError):
    """The verified catalog or a chunked index read moved during one search; retry."""


# Background analysis commits a page every few seconds, so a search can see the
# catalog or a chunked read move under it. Retry a few times before reporting.
_SOURCE_CHANGED_ATTEMPTS = 3
_QUERY_NOT_LOOKED_UP = object()


class SimilarityPreparationBusy(SimilaritySourceError):
    """Retryable: another explicit search is preparing the owned proof cache."""
    def __init__(self):
        ValueError.__init__(self, 'similarity preparation in progress; retry')


class LegacyCpuPreparation(NamedTuple):
    """Keys only; never vectors, local paths or media identities."""
    prepared: frozenset  # complete pair and identity proved in this run
    ineligible: frozenset  # incomplete/invalid frozen pair: final for this DB SHA
    retry: frozenset  # media identity unavailable now; a later use retries it


def _validate_embedding(data):
    if type(data) is not bytes or len(data) != 4096:
        raise ManagedSimilarityError('解析結果の次元が不正です。')
    arr = _float32_array(data)
    norm = math.sumprod(arr, arr)
    if not math.isfinite(norm):
        raise ManagedSimilarityError('解析結果が不正です。')
    if not 0.99 <= norm <= 1.01:
        raise ManagedSimilarityError('解析結果の正規化が不正です。')


def _validate_managed_chunk(blobs, *, np_mod=None):
    try:
        return decode_vector_block(blobs, 1024, check_unit_norm=True,
                                   skip_invalid=False, np_mod=np_mod)
    except ValueError as error:
        reason = str(error)
        if reason == 'dim':
            raise ManagedSimilarityError('解析結果の次元が不正です。') from None
        if reason == 'non-finite':
            raise ManagedSimilarityError('解析結果が不正です。') from None
        raise ManagedSimilarityError('解析結果の正規化が不正です。') from None


class ManagedSimilarityIndex:
    """One app-owned SQLite database, two vectors committed per saved page."""

    def __init__(self, root):
        self.root = Path(root)
        if not self.root.is_absolute():
            raise ManagedSimilarityError('解析保存先には絶対パスが必要です。')
        self.root = native_io_path(self.root)
        self._lock = RLock()
        self._closed = False
        self._mutation_version = 0
        _safe_path(self.root)
        marker = self.root / MARKER
        if self.root.exists():
            _safe_path(marker, file=True)
            if not marker.is_file() or _read_bounded(marker, 4096) != IDENTITY:
                raise ManagedSimilarityError('未所有の解析保存先です。')
        else:
            if not self.root.parent.is_dir():
                raise ManagedSimilarityError('解析保存先の親フォルダがありません。')
            self.root.mkdir(exist_ok=False)
            _write(marker, IDENTITY)
        self.path = self.root / DATABASE
        self._check_paths()
        self._conn = None
        try:
            self._conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
            current = self._conn.execute('PRAGMA application_id').fetchone()[0]
            if current not in (0, APPLICATION_ID) or (self.path.stat().st_size > 0 and current == 0):
                raise ManagedSimilarityError('解析台帳の形式が違います。')
            self._conn.execute('PRAGMA busy_timeout=3000')
            self._conn.execute('PRAGMA journal_mode=DELETE')
            self._conn.execute('PRAGMA synchronous=FULL')
            if current == 0:
                self._conn.executescript(f"""
                    BEGIN IMMEDIATE;
                    PRAGMA application_id={APPLICATION_ID};
                    CREATE TABLE pages(
                        work_id TEXT NOT NULL, page INTEGER NOT NULL,
                        model TEXT NOT NULL, source_sha256 TEXT NOT NULL,
                        receipt_sha256 TEXT NOT NULL, model_sha256 TEXT NOT NULL,
                        PRIMARY KEY(work_id,page,model)
                    );
                    CREATE TABLE work_embeddings(
                        work_id TEXT NOT NULL, kind TEXT NOT NULL, model TEXT NOT NULL,
                        page INTEGER NOT NULL, dim INTEGER NOT NULL, vec BLOB NOT NULL,
                        PRIMARY KEY(work_id,kind,model,page)
                    );
                    CREATE TABLE legacy_provenance(
                        work_id TEXT NOT NULL, page INTEGER NOT NULL,
                        model TEXT NOT NULL, db_sha256 TEXT NOT NULL,
                        PRIMARY KEY(work_id,page,model)
                    );
                    CREATE TABLE legacy_cpu_adoption(
                        work_id TEXT NOT NULL, page INTEGER NOT NULL,
                        model TEXT NOT NULL, db_sha256 TEXT NOT NULL,
                        media_token TEXT NOT NULL,
                        PRIMARY KEY(work_id,page,model)
                    );
                    COMMIT;
                """)
            required = {'pages', 'work_embeddings'}
            tables = {r[0] for r in self._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not required <= tables:
                raise ManagedSimilarityError('解析台帳が不完全です。')
            if 'legacy_provenance' not in tables:
                self._conn.execute('CREATE TABLE legacy_provenance('
                    'work_id TEXT NOT NULL,page INTEGER NOT NULL,model TEXT NOT NULL,'
                    'db_sha256 TEXT NOT NULL,PRIMARY KEY(work_id,page,model))')
            if 'legacy_cpu_adoption' not in tables:
                self._conn.execute('CREATE TABLE legacy_cpu_adoption('
                    'work_id TEXT NOT NULL,page INTEGER NOT NULL,model TEXT NOT NULL,'
                    'db_sha256 TEXT NOT NULL,media_token TEXT NOT NULL,'
                    'PRIMARY KEY(work_id,page,model))')
            stat = self.path.stat()
            self._db_identity = (stat.st_dev, stat.st_ino)
        except BaseException:
            if self._conn is not None:
                self._conn.close()
            raise

    def _check_paths(self):
        _safe_path(self.root)
        if _read_bounded(self.root / MARKER, 4096) != IDENTITY:
            raise ManagedSimilarityError('解析保存先の所有情報が変わりました。')
        for suffix in ('', '-wal', '-shm', '-journal'):
            _safe_path(Path(str(self.path) + suffix), file=True)

    def _check(self):
        if self._closed:
            raise ManagedSimilarityError('解析台帳は終了しています。')
        try:
            self._check_paths()
            stat = self.path.stat()
        except OSError:
            raise ManagedSimilarityError('解析台帳がありません。') from None
        if not self.path.is_file() or (stat.st_dev, stat.st_ino) != self._db_identity:
            raise ManagedSimilarityError('解析台帳がありません。')

    @contextmanager
    def read_snapshot(self):
        """One read transaction held under the index lock; nested use joins it.

        Analysis commits take the same lock, so they wait until the snapshot is
        released and a search never sees the index move between its reads.
        """
        me = get_ident()
        if getattr(self, '_snapshot_owner', None) == me:
            yield
            return
        with self._lock:
            self._check()
            self._conn.execute('BEGIN')
            self._snapshot_owner = me
            try:
                yield
            finally:
                self._snapshot_owner = None
                self._conn.execute('ROLLBACK')

    def _complete_vectors(self, work_id, page):
        rows = self._conn.execute(
            'SELECT kind,dim,vec FROM work_embeddings WHERE work_id=? AND page=? AND model=?',
            (work_id, page, MODEL)).fetchall()
        if len(rows) != 2 or {row[0] for row in rows} != {STYLE, COMPOSITION}:
            return False
        try:
            for _, dim, data in rows:
                if dim != 1024:
                    return False
                _validate_embedding(data)
        except ManagedSimilarityError:
            return False
        return True

    def source_status(self, work_id, page, image_sha256, receipt_sha256):
        with self.read_snapshot():
            row = self._conn.execute(
                'SELECT source_sha256,receipt_sha256,model_sha256 FROM pages WHERE work_id=? AND page=? AND model=?',
                (work_id, page, MODEL)).fetchone()
            return (row == (image_sha256, receipt_sha256, EGARA_BB_SHA256)
                    and self._complete_vectors(work_id, page))

    def commit(self, work_id, page, image_sha256, receipt_sha256, vectors, *,
               model_sha256=EGARA_BB_SHA256, legacy_db_sha256=None):
        if (type(work_id) is not str or not _ID.fullmatch(work_id) or
                type(page) is not int or not 1 <= page <= 1000 or
                any(type(digest) is not str or not _SHA.fullmatch(digest)
                    for digest in (image_sha256, receipt_sha256, model_sha256)) or
                model_sha256 != EGARA_BB_SHA256 or type(vectors) is not dict or
                set(vectors) != {STYLE, COMPOSITION} or
                (legacy_db_sha256 is not None and
                 (type(legacy_db_sha256) is not str or not _SHA.fullmatch(legacy_db_sha256)))):
            raise ManagedSimilarityError('解析保存要求が不正です。')
        for value in vectors.values():
            _validate_embedding(value)
        with self._lock:
            self._check()
            self._conn.execute('BEGIN IMMEDIATE')
            try:
                existing = self._conn.execute(
                    'SELECT source_sha256,receipt_sha256,model_sha256 FROM pages WHERE work_id=? AND page=? AND model=?',
                    (work_id, page, MODEL)).fetchone()
                if (existing == (image_sha256, receipt_sha256, model_sha256)
                        and self._complete_vectors(work_id, page)):
                    self._conn.execute('ROLLBACK')
                    return False
                self._conn.execute('INSERT OR REPLACE INTO pages VALUES(?,?,?,?,?,?)',
                                   (work_id, page, MODEL, image_sha256,
                                    receipt_sha256, model_sha256))
                for kind in (STYLE, COMPOSITION):
                    self._conn.execute('INSERT OR REPLACE INTO work_embeddings VALUES(?,?,?,?,?,?)',
                                       (work_id, kind, MODEL, page, 1024, vectors[kind]))
                if legacy_db_sha256 is not None:
                    self._conn.execute('INSERT OR REPLACE INTO legacy_provenance VALUES(?,?,?,?)',
                                       (work_id,page,MODEL,legacy_db_sha256))
                else:
                    self._conn.execute('DELETE FROM legacy_provenance WHERE work_id=? AND page=? AND model=?',
                                       (work_id,page,MODEL))
                self._conn.execute('DELETE FROM legacy_cpu_adoption WHERE work_id=? AND page=? AND model=?',
                                   (work_id,page,MODEL))
                self._conn.execute('COMMIT')
                self._mutation_version = getattr(self, '_mutation_version', 0) + 1
            except BaseException:
                self._conn.execute('ROLLBACK')
                raise
            return True

    def owned_keys(self):
        with self._lock:
            self._check()
            return frozenset(self._conn.execute('SELECT work_id,page FROM pages WHERE model=?', (MODEL,)))

    def has_owned_key(self, work_id, page):
        """Point lookup: never load N owned keys for each of N legacy pages."""
        with self._lock:
            self._check()
            return self._conn.execute(
                'SELECT 1 FROM pages WHERE work_id=? AND page=? AND model=? LIMIT 1',
                (str(work_id), page, MODEL)).fetchone() is not None

    def current_legacy_page(self, legacy, work_id, page):
        """A stale owned key must not supersede valid frozen CPU vectors."""
        with self._lock:
            self._check()
            row = self._conn.execute(
                'SELECT source_sha256,receipt_sha256,model_sha256 FROM pages '
                'WHERE work_id=? AND page=? AND model=?', (str(work_id), page, MODEL)).fetchone()
            if (row is None or row[2] != EGARA_BB_SHA256
                    or not self._complete_vectors(str(work_id), page)):
                return False
        # File/ZIP identity I/O runs only after the SQL lock is released.
        return legacy.matches(str(work_id), page, row[1])

    def legacy_db_replaced(self, legacy, work_id, page):
        """Only explicit DB provenance distinguishes replacement from media drift."""
        with self._lock:
            self._check()
            row = self._conn.execute(
                'SELECT db_sha256 FROM legacy_provenance WHERE work_id=? AND page=? AND model=?',
                (str(work_id),page,MODEL)).fetchone()
            return bool(row and row[0] != legacy.source._signature[-1].hex())

    def accept_legacy_cpu(self, legacy, work_id, page):
        """Read-only validation of an earlier pinned replacement CPU pair.

        Preparation is separate from this read-only predicate. A removed or
        changed image invalidates the pin without making unrelated queries
        fail. Only the app-owned proof cache is ever written by preparation.
        """
        work_id=str(work_id)
        db_sha=legacy.source._signature[-1].hex()
        with self._lock:
            self._check()
            proof=self._conn.execute('SELECT db_sha256,media_token FROM legacy_cpu_adoption '
                'WHERE work_id=? AND page=? AND model=?',(work_id,page,MODEL)).fetchone()
        return bool(proof and proof[0] == db_sha
                    and legacy.matches(work_id,page,proof[1]))

    def legacy_cpu_adoption_pending(self, legacy, work_id, page):
        """A new frozen generation has not yet pinned this old GPU key."""
        db_sha = legacy.source._signature[-1].hex()
        with self._lock:
            self._check()
            return self._conn.execute(
                'SELECT 1 FROM legacy_provenance l LEFT JOIN legacy_cpu_adoption a '
                'ON l.work_id=a.work_id AND l.page=a.page AND l.model=a.model '
                'WHERE l.work_id=? AND l.page=? AND l.model=? AND l.db_sha256<>? '
                'AND (a.db_sha256 IS NULL OR a.db_sha256<>?) LIMIT 1',
                (str(work_id), page, MODEL, db_sha, db_sha)).fetchone() is not None

    def reconcile_legacy_cpu(self, legacy, *, only=None, cancelled=None):
        return len(self.prepare_legacy_cpu_proofs(
            legacy, only=only, cancelled=cancelled).prepared)

    def prepare_legacy_cpu_proofs(self, legacy, *, only=None, skip=frozenset(),
                                  tokens=None, cancelled=None):
        """Prepare complete replacement CPU proofs on explicit use, not startup.

        Only pages that were GPU-indexed from an explicitly different frozen
        SQLite generation are candidates. Missing/ambiguous/corrupt media is
        reported for retry, never settled; an incomplete or corrupt pair is
        never adopted. If this SAME frozen DB was already pinned, its token is
        retained so media drift across a restart cannot silently reset that
        proof. No source or media is edited; only the owned ledger is written.

        The SQL lock covers only the candidate snapshot and the final atomic
        commit. Frozen-DB reads, SHA boundaries and file/ZIP identity I/O run
        without it, and cancelled() is polled between candidates.
        """
        db_sha = legacy.source._signature[-1].hex()
        from .local_media_adapter import MediaAmbiguous, MediaMissing, MediaUnavailable
        where = ''
        parameters = (MODEL, db_sha)
        if only is not None:
            work_id, page = only
            if (type(work_id) is not str or not _ID.fullmatch(work_id)
                    or type(page) is not int or not 1 <= page <= 1000):
                raise ManagedSimilarityError('旧CPU照合の対象が不正です。')
            where = ' AND p.work_id=? AND p.page=?'
            parameters += (work_id, page)
        with self._lock:
            self._check()
            candidates = self._conn.execute(
                'SELECT p.work_id,p.page,a.db_sha256,a.media_token '
                'FROM pages p JOIN legacy_provenance l ON '
                'p.work_id=l.work_id AND p.page=l.page AND p.model=l.model '
                'LEFT JOIN legacy_cpu_adoption a ON '
                'p.work_id=a.work_id AND p.page=a.page AND p.model=a.model '
                'WHERE p.model=? AND l.db_sha256<>?' + where + ' ORDER BY p.work_id,p.page',
                parameters).fetchall()
        # The query includes only potentially replaced old GPU generations.
        # skip holds pairs already found incomplete/invalid in this same
        # immutable generation; adopted keys are excluded by the query.
        candidates = [(wid,page) for wid,page,pinned_sha,_ in candidates
                      if pinned_sha != db_sha and (wid,page) not in skip]
        if not candidates:
            return LegacyCpuPreparation(frozenset(), frozenset(), frozenset())

        def stop():
            if cancelled is not None and cancelled():
                raise ManagedSimilarityError('旧CPU照合は取消されました。')

        if tokens is None:
            tokens = legacy.search_tokens()
        # Preparation remains enclosed by full SHA checks off the UI thread.
        # Each chunk is cancellable; do not weaken this to stat-only checks.
        legacy.check(cancelled=cancelled)
        prepared, ineligible, retry = [], set(), set()
        connection = None
        try:
            connection = sqlite3.connect(sqlite_readonly_uri(legacy.source.path,immutable=True),uri=True)
            connection.execute('PRAGMA query_only=ON')
            columns = {row[1] for row in connection.execute('PRAGMA table_info(work_embeddings)')}
            if not {'work_id','page','kind','model','dim','vec'} <= columns:
                # A generation without its vector table proves nothing; fail
                # closed instead of reporting a completed preparation.
                raise ManagedSimilarityError('旧解析元の形式が不正です。')
            for work_id,page in candidates:
                stop()
                rows = connection.execute(
                    'SELECT kind,dim,vec FROM work_embeddings '
                    'WHERE work_id=? AND page=? AND model=?',
                    (work_id,page,MODEL)).fetchall()
                if len(rows) != 2 or {row[0] for row in rows} != {STYLE,COMPOSITION}:
                    ineligible.add((work_id,page))
                    continue
                try:
                    for _,dim,blob in rows:
                        if dim != 1024:
                            raise ManagedSimilarityError('旧CPUの次元が不正です。')
                        _validate_embedding(blob)
                except ManagedSimilarityError:
                    ineligible.add((work_id,page))
                    continue
                # Page-local: a missing, locked or corrupt original neither
                # aborts other candidates nor settles this one.
                try:
                    token = tokens.token(work_id,page)
                except (MediaMissing, MediaUnavailable, MediaAmbiguous, OSError, ValueError):
                    retry.add((work_id,page))
                    continue
                prepared.append((work_id,page,MODEL,db_sha,token))
        except sqlite3.Error:
            raise ManagedSimilarityError('旧解析元を読み取れません。') from None
        finally:
            if connection is not None:
                connection.close()
        legacy.check(cancelled=cancelled)
        # close() may have started during the reads; publish nothing then.
        stop()
        if prepared:
            with self._lock:
                self._check()
                self._conn.execute('BEGIN IMMEDIATE')
                try:
                    for item in prepared:
                        stop()
                        # Another client may already have completed the same
                        # adoption. Never replace a proof from this DB generation.
                        old = self._conn.execute(
                            'SELECT db_sha256 FROM legacy_cpu_adoption '
                            'WHERE work_id=? AND page=? AND model=?',item[:3]).fetchone()
                        if old is not None and old[0] == db_sha:
                            continue
                        # A GPU result committed meanwhile for this generation
                        # (or a managed one) needs no replacement proof.
                        replaced = self._conn.execute(
                            'SELECT 1 FROM legacy_provenance WHERE work_id=? AND page=? '
                            'AND model=? AND db_sha256<>?',item[:3] + (db_sha,)).fetchone()
                        if replaced is None:
                            continue
                        self._conn.execute(
                            'INSERT OR REPLACE INTO legacy_cpu_adoption VALUES(?,?,?,?,?)',item)
                    self._conn.execute('COMMIT')
                except BaseException:
                    self._conn.execute('ROLLBACK')
                    raise
        return LegacyCpuPreparation(frozenset(item[:2] for item in prepared),
                                    frozenset(ineligible), frozenset(retry))

    @staticmethod
    def _live_map(current):
        if current is None:
            return None
        live = {}
        for _, receipt, checksum in current.receipts:
            wid = receipt['work_id']
            files = receipt['files']
            for page in current.source_pages[wid]:
                live[(wid, page + 1)] = (files[page]['sha256'], checksum)
        return live

    def accepted_legacy_keys(self, legacy, rows, *, tokens=None):
        """Use a single ledger snapshot to decide which frozen CPU rows survive."""
        accepted = {(str(wid), int(page)) for kind in (STYLE, COMPOSITION)
                    for wid, page, _, _ in rows[kind]}
        return self._suppressed_legacy_keys(legacy, accepted, tokens=tokens)

    def _suppressed_legacy_keys(self, legacy, accepted, *, tokens=None):
        db_sha = legacy.source._signature[-1].hex()
        with self._lock:
            self._check()
            # A single read snapshot instead of N marker reads/path walks and
            # N separate queries for N stale keys. Only a current-generation
            # adoption proof warrants opening its legacy file/ZIP identity.
            proofs = self._conn.execute(
                'SELECT p.work_id,p.page,a.db_sha256,a.media_token FROM pages p '
                'LEFT JOIN legacy_cpu_adoption a ON p.work_id=a.work_id '
                'AND p.page=a.page AND p.model=a.model WHERE p.model=?',
                (MODEL,)).fetchall()
        # Identity I/O after the SQL lock; one search shares one token cache.
        if tokens is None:
            tokens = legacy.search_tokens()
        return {(str(wid), page) for wid, page, source_sha, token in proofs
                if (str(wid), page) not in accepted and
                not (source_sha == db_sha and tokens.matches(str(wid), page, token))}

    def accepted_live_keys(self, current=None, legacy=None, *, live=None, tokens=None, cancelled=None):
        """Return accepted (work_id, page) identities across both kinds without loading BLOBs."""
        if live is None and current is not None:
            live = self._live_map(current)
        with self._lock:
            self._check()
            rows = self._conn.execute(
                'SELECT DISTINCT e.work_id,e.page,p.source_sha256,p.receipt_sha256 '
                'FROM work_embeddings e JOIN pages p '
                'ON p.work_id=e.work_id AND p.page=e.page AND p.model=e.model '
                'WHERE e.model=? AND e.kind IN (?,?) AND p.model_sha256=?',
                (MODEL, STYLE, COMPOSITION, EGARA_BB_SHA256)).fetchall()
        if legacy is not None and tokens is None:
            tokens = legacy.search_tokens(cancelled=cancelled)
        accepted = set()
        for wid, page, image_sha, receipt_sha in rows:
            if cancelled is not None and cancelled():
                raise SearchCancelled()
            if live is not None or legacy is not None:
                managed_current = live is not None and live.get((wid, page)) == (image_sha, receipt_sha)
                managed_work = current is not None and wid in current.source_pages
                legacy_current = (not managed_work and legacy is not None
                                  and tokens.matches(wid, page, receipt_sha))
                if not managed_current and not legacy_current:
                    continue
            accepted.add((str(wid), int(page)))
        return accepted

    def count_kind_rows(self, kind):
        with self._lock:
            self._check()
            return int(self._conn.execute(
                'SELECT COUNT(*) FROM work_embeddings e JOIN pages p '
                'ON p.work_id=e.work_id AND p.page=e.page AND p.model=e.model '
                'WHERE e.model=? AND e.kind=? AND p.model_sha256=?',
                (MODEL, kind, EGARA_BB_SHA256)).fetchone()[0])

    def point_lookup(self, kind, work_id, page, current=None, legacy=None, *,
                     live=None, tokens=None, read_version=None):
        """O(1) verified lookup for a single query page embedding."""
        if live is None and current is not None:
            live = self._live_map(current)
        with self._lock:
            self._check()
            if read_version is not None and getattr(self, '_mutation_version', 0) != read_version:
                raise SimilaritySourceChanged()
            row = self._conn.execute(
                'SELECT e.dim,e.vec,p.source_sha256,p.receipt_sha256 '
                'FROM work_embeddings e JOIN pages p '
                'ON p.work_id=e.work_id AND p.page=e.page AND p.model=e.model '
                'WHERE e.work_id=? AND e.page=? AND e.model=? AND e.kind=? AND p.model_sha256=?',
                (str(work_id), int(page), MODEL, kind, EGARA_BB_SHA256)).fetchone()
        if row is None:
            return None
        dim, data, image_sha, receipt_sha = row
        wid = str(work_id)
        pg = int(page)
        if live is not None or legacy is not None:
            managed_current = live is not None and live.get((wid, pg)) == (image_sha, receipt_sha)
            managed_work = current is not None and wid in current.source_pages
            legacy_current = (not managed_work and legacy is not None
                              and (tokens or legacy.search_tokens()).matches(wid, pg, receipt_sha))
            if not managed_current and not legacy_current:
                return None
        if dim != 1024:
            raise ManagedSimilarityError('解析台帳の次元が不正です。')
        _validate_embedding(data)
        return data

    def iter_validated_blocks(self, kind, current=None, legacy=None, *,
                              live=None, tokens=None, chunk_size=DEFAULT_CHUNK_ROWS,
                              cancelled=None, np_mod=None, read_version=None):
        """Stream validated float32 vector blocks in fixed-size chunks.

        Preserves exact generation/receipt verification and unit-norm checks
        without materializing full row lists or both kinds simultaneously.
        """
        if live is None and current is not None:
            live = self._live_map(current)
        if np_mod is None:
            np_mod = _numpy()
        start_version = (getattr(self, '_mutation_version', 0)
                         if read_version is None else read_version)

        def _filter_and_validate(batch):
            keys = []
            blobs = []
            for wid, page, dim, data, image_sha, receipt_sha in batch:
                if live is not None or legacy is not None:
                    managed_current = live is not None and live.get((wid, page)) == (image_sha, receipt_sha)
                    managed_work = current is not None and wid in current.source_pages
                    legacy_current = (not managed_work and legacy is not None
                                      and tokens.matches(wid, page, receipt_sha))
                    if not managed_current and not legacy_current:
                        continue
                if dim != 1024:
                    raise ManagedSimilarityError('解析台帳の次元が不正です。')
                keys.append((str(wid), int(page)))
                blobs.append(data)
            if not blobs:
                return None
            vec_block = _validate_managed_chunk(blobs, np_mod=np_mod)
            return tuple(keys), vec_block

        if legacy is None:
            # No external file/ZIP I/O per row: stream in one read transaction
            # (or inside the caller's snapshot, which then spans the search).
            with self.read_snapshot():
                if getattr(self, '_mutation_version', 0) != start_version:
                    raise SimilaritySourceChanged()
                cursor = self._conn.execute(
                    'SELECT e.work_id,e.page,e.dim,e.vec,p.source_sha256,p.receipt_sha256 '
                    'FROM work_embeddings e JOIN pages p '
                    'ON p.work_id=e.work_id AND p.page=e.page AND p.model=e.model '
                    'WHERE e.model=? AND e.kind=? AND p.model_sha256=? '
                    'ORDER BY e.work_id,e.page', (MODEL, kind, EGARA_BB_SHA256))
                while True:
                    if cancelled is not None and cancelled():
                        raise SearchCancelled()
                    batch = cursor.fetchmany(chunk_size)
                    if not batch:
                        break
                    result = _filter_and_validate(batch)
                    if result is not None:
                        yield result
            return

        # Legacy file/ZIP identity I/O runs outside self._lock via keyset chunks.
        if tokens is None:
            tokens = legacy.search_tokens(cancelled=cancelled)
        last_key = None
        while True:
            if cancelled is not None and cancelled():
                raise SearchCancelled()
            with self._lock:
                self._check()
                if getattr(self, '_mutation_version', 0) != start_version:
                    raise SimilaritySourceChanged()
                if last_key is None:
                    batch = self._conn.execute(
                        'SELECT e.work_id,e.page,e.dim,e.vec,p.source_sha256,p.receipt_sha256 '
                        'FROM work_embeddings e JOIN pages p '
                        'ON p.work_id=e.work_id AND p.page=e.page AND p.model=e.model '
                        'WHERE e.model=? AND e.kind=? AND p.model_sha256=? '
                        'ORDER BY e.work_id,e.page LIMIT ?',
                        (MODEL, kind, EGARA_BB_SHA256, chunk_size)).fetchall()
                else:
                    batch = self._conn.execute(
                        'SELECT e.work_id,e.page,e.dim,e.vec,p.source_sha256,p.receipt_sha256 '
                        'FROM work_embeddings e JOIN pages p '
                        'ON p.work_id=e.work_id AND p.page=e.page AND p.model=e.model '
                        'WHERE e.model=? AND e.kind=? AND p.model_sha256=? '
                        'AND (e.work_id>? OR (e.work_id=? AND e.page>?)) '
                        'ORDER BY e.work_id,e.page LIMIT ?',
                        (MODEL, kind, EGARA_BB_SHA256, last_key[0], last_key[0], last_key[1], chunk_size)).fetchall()
            if not batch:
                break
            last_key = (batch[-1][0], batch[-1][1])
            result = _filter_and_validate(batch)
            if result is not None:
                yield result

    def snapshot_rows(self, current=None, legacy=None, *, tokens=None):
        live = self._live_map(current)
        if legacy is not None and tokens is None:
            tokens = legacy.search_tokens()
        np_mod = _numpy()
        rows = {}
        # Validate in fixed-size chunks instead of per-row struct.unpack loops.
        with self.read_snapshot():
            raw_found = {}
            for kind in (STYLE, COMPOSITION):
                if legacy is None:
                    accepted = []
                    cursor = self._conn.execute(
                        'SELECT e.work_id,e.page,e.dim,e.vec,p.source_sha256,p.receipt_sha256 '
                        'FROM work_embeddings e JOIN pages p '
                        'ON p.work_id=e.work_id AND p.page=e.page AND p.model=e.model '
                        'WHERE e.model=? AND e.kind=? AND p.model_sha256=? '
                        'ORDER BY e.work_id,e.page', (MODEL, kind, EGARA_BB_SHA256))
                    while True:
                        batch = cursor.fetchmany(DEFAULT_CHUNK_ROWS)
                        if not batch:
                            break
                        chunk_rows = []
                        chunk_blobs = []
                        for wid, page, dim, data, image_sha, receipt_sha in batch:
                            if live is not None and live.get((wid, page)) != (image_sha, receipt_sha):
                                continue
                            if dim != 1024:
                                raise ManagedSimilarityError('解析台帳の次元が不正です。')
                            chunk_rows.append((wid, page, dim, data))
                            chunk_blobs.append(data)
                        if chunk_blobs:
                            _validate_managed_chunk(chunk_blobs, np_mod=np_mod)
                            accepted.extend(chunk_rows)
                    rows[kind] = tuple(accepted)
                else:
                    raw_found[kind] = self._conn.execute(
                        'SELECT e.work_id,e.page,e.dim,e.vec,p.source_sha256,p.receipt_sha256 '
                        'FROM work_embeddings e JOIN pages p '
                        'ON p.work_id=e.work_id AND p.page=e.page AND p.model=e.model '
                        'WHERE e.model=? AND e.kind=? AND p.model_sha256=? '
                        'ORDER BY e.work_id,e.page', (MODEL, kind, EGARA_BB_SHA256)).fetchall()
        if legacy is not None:
            for kind in (STYLE, COMPOSITION):
                accepted = []
                chunk_rows = []
                chunk_blobs = []
                for wid, page, dim, data, image_sha, receipt_sha in raw_found[kind]:
                    managed_current = live is not None and live.get((wid, page)) == (image_sha, receipt_sha)
                    managed_work = current is not None and wid in current.source_pages
                    legacy_current = (not managed_work and tokens.matches(wid, page, receipt_sha))
                    if not managed_current and not legacy_current:
                        continue
                    if dim != 1024:
                        raise ManagedSimilarityError('解析台帳の次元が不正です。')
                    chunk_rows.append((wid, page, dim, data))
                    chunk_blobs.append(data)
                    if len(chunk_blobs) >= DEFAULT_CHUNK_ROWS:
                        _validate_managed_chunk(chunk_blobs, np_mod=np_mod)
                        accepted.extend(chunk_rows)
                        chunk_rows.clear()
                        chunk_blobs.clear()
                if chunk_blobs:
                    _validate_managed_chunk(chunk_blobs, np_mod=np_mod)
                    accepted.extend(chunk_rows)
                rows[kind] = tuple(accepted)
        return rows

    def analyze_saved_page(self, writer, inference, work_id, zero_page, *, is_current=None):
        """One pinned receipt; no Pixiv GET and no image changes."""
        if type(zero_page) is not int or not 0 <= zero_page < 1000:
            raise ManagedSimilarityError('画像ページが不正です。')
        if getattr(inference, 'model_sha256', None) != EGARA_BB_SHA256:
            raise ManagedSimilarityError('互換モデルではありません。')
        pinned = writer.verified_saved_receipt(work_id, verify_pages=False)
        if pinned is None:
            raise ManagedSimilarityError('保存済み画像が見つかりません。')
        relative, receipt, receipt_digest, _, _ = pinned
        if zero_page >= receipt['page_count']:
            raise ManagedSimilarityError('画像ページが存在しません。')
        writer.assert_page_visible(work_id, zero_page)
        image_sha = receipt['files'][zero_page]['sha256']
        if self.source_status(work_id, zero_page+1, image_sha, receipt_digest):
            if is_current is not None and not is_current():
                raise ManagedSimilarityError('解析操作は取消されました。')
            current = writer.verified_saved_receipt(work_id, verify_pages=False)
            if current is None or current[2] != receipt_digest:
                raise ManagedSimilarityError('解析中に保存世代が変わりました。')
            writer.assert_page_visible(work_id, zero_page)
            return False
        data = writer.read_saved_page(relative, zero_page, receipt_digest)
        if sha256(data).hexdigest() != image_sha:
            raise ManagedSimilarityError('保存画像の検証に失敗しました。')
        if self.source_status(work_id, zero_page+1, image_sha, receipt_digest):
            return False
        if is_current is not None and not is_current():
            raise ManagedSimilarityError('解析操作は取消されました。')
        vectors = inference.infer(data)
        with writer.work_lock(work_id):
            current = writer.verified_saved_receipt(work_id, verify_pages=False)
            if current is None or current[2] != receipt_digest:
                raise ManagedSimilarityError('解析中に保存世代が変わりました。')
            writer.assert_page_visible(work_id, zero_page)
            if is_current is not None and not is_current():
                raise ManagedSimilarityError('解析操作は取消されました。')
            return self.commit(work_id, zero_page+1, image_sha, receipt_digest,
                               vectors, model_sha256=inference.model_sha256)

    def close(self):
        with self._lock:
            if not self._closed:
                self._closed = True
                self._conn.close()


def _catalog_contains(before, after):
    """True when every verified receipt and page read before is unchanged after.

    A finished download only adds works and never invalidates an answer; a
    removed, quarantined or regenerated work does, and the search is retried.
    """
    if before is None or after is before or after.revision == before.revision:
        return True
    later = {receipt['work_id']: (relative, checksum)
             for relative, receipt, checksum in after.receipts}
    for relative, receipt, checksum in before.receipts:
        wid = receipt['work_id']
        if (later.get(wid) != (relative, checksum)
                or tuple(after.source_pages.get(wid, ())) != tuple(before.source_pages[wid])):
            return False
    return True


class CombinedSimilaritySource:
    """Read immutable legacy vectors and owned newly generated vectors together."""
    def __init__(self, frozen_db, managed_index, *, writer=None, legacy=None,
                 cache_max_bytes=DEFAULT_CACHE_MAX_BYTES):
        self.old = (frozen_db if isinstance(frozen_db, SavedSimilaritySource)
                    else SavedSimilaritySource(frozen_db) if frozen_db is not None else None)
        self.new = managed_index
        self.writer = writer
        self.legacy = legacy
        self._closed = False
        self._lock = RLock()
        self._condition = Condition(self._lock)
        self._closing = Event()
        self._active = 0
        self._search_seq = 0
        self._cache_lock = Lock()
        self._cache = None
        self._signature_memo = None
        self._cache_max_bytes = cache_max_bytes
        self._prepare_lock = Lock()
        self._legacy_cpu_prepared = False
        self._legacy_cpu_ineligible = frozenset()
        self._legacy_cpu_retry = frozenset()
        self._legacy_cpu_failure = False
        self._legacy_media_refresh_after = None

    @contextmanager
    def _operation(self):
        with self._condition:
            if self._closed or self._closing.is_set():
                raise SimilaritySourceError()
            self._active += 1
        try:
            yield
        finally:
            with self._condition:
                self._active -= 1
                self._condition.notify_all()

    def _prepare_legacy_cpu(self, tokens):
        if self.legacy is None:
            return
        if not self._prepare_lock.acquire(blocking=False):
            raise SimilarityPreparationBusy()
        try:
            if self._closing.is_set():
                raise SimilaritySourceError()
            if self._legacy_cpu_failure:
                raise ManagedSimilarityError('旧解析元の照合を完了できません。凍結コピーを確認してください。')
            if self._legacy_cpu_prepared and not self._legacy_cpu_retry:
                return
            if self._legacy_cpu_retry:
                # One explicit retry may rebuild the private index to see
                # recovered removable storage or a previously corrupt ZIP.
                # Never reset same-generation adoption tokens already stored.
                now = monotonic()
                if (self._legacy_media_refresh_after is None
                        or now >= self._legacy_media_refresh_after):
                    # Reserve the window BEFORE I/O so an unavailable device
                    # does not trigger a whole-library rescan on every click.
                    # Individual page proofs below still retry immediately.
                    self._legacy_media_refresh_after = now + MEDIA_REFRESH_SECONDS
                    self.legacy.refresh_media_index()
            try:
                result = self.new.prepare_legacy_cpu_proofs(
                    self.legacy, skip=self._legacy_cpu_ineligible,
                    tokens=tokens, cancelled=self._closing.is_set)
            except Exception:
                if not self._closing.is_set():
                    # An immutable DB/schema/ledger failure requires explicit
                    # source repair; don't rehash/index it on every timer/click.
                    self._legacy_cpu_failure = True
                raise
            self._legacy_cpu_ineligible |= result.ineligible
            self._legacy_cpu_retry = result.retry
            self._legacy_cpu_prepared = True
        finally:
            self._prepare_lock.release()

    def prepare_legacy_cpu(self):
        """Explicit off-UI preparation; no global lock is held during I/O."""
        with self._operation():
            tokens = self.legacy.search_tokens(cancelled=self._closing.is_set) if self.legacy else None
            self._prepare_legacy_cpu(tokens)

    def _retry_changed(self, call):
        # One sequence number per user search: a retry must never supersede a
        # newer search that was accepted while this one was running.
        with self._lock:
            self._search_seq += 1
            seq = self._search_seq
        for attempt in range(_SOURCE_CHANGED_ATTEMPTS):
            try:
                return call(seq)
            except SimilaritySourceChanged:
                if attempt == _SOURCE_CHANGED_ATTEMPTS - 1:
                    raise

    def _search_page_once(self, work_id, page=1, *, candidate_work_ids=None,
                          allowed_page_keys=None, verified_only=False, cancelled=None, _seq):
        return self._search(normalize_key((work_id, page)), candidate_work_ids=candidate_work_ids,
                            allowed_page_keys=allowed_page_keys, verified_only=verified_only,
                            cancelled=cancelled, _seq=_seq)

    def _search_author_once(self, work_ids, representative_id, *, candidate_work_ids=None,
                            allowed_page_keys=None, verified_only=False, cancelled=None, _seq):
        work_ids = tuple(str(value) for value in work_ids)
        representative_id = str(representative_id)
        if not work_ids or representative_id not in work_ids:
            raise ValueError('invalid author similarity origin')
        return self._search((representative_id, 1), candidates=work_ids,
                            candidate_work_ids=candidate_work_ids, allowed_page_keys=allowed_page_keys,
                            verified_only=verified_only, cancelled=cancelled, _seq=_seq)

    def search(self, work_id, page=1, *, candidate_work_ids=None,
               allowed_page_keys=None, verified_only=False, cancelled=None):
        return self._retry_changed(lambda seq: self._search_page_once(
            work_id, page, candidate_work_ids=candidate_work_ids, allowed_page_keys=allowed_page_keys,
            verified_only=verified_only, cancelled=cancelled, _seq=seq))

    def search_author(self, work_ids, representative_id, *, candidate_work_ids=None,
                      allowed_page_keys=None, verified_only=False, cancelled=None):
        return self._retry_changed(lambda seq: self._search_author_once(
            work_ids, representative_id, candidate_work_ids=candidate_work_ids,
            allowed_page_keys=allowed_page_keys, verified_only=verified_only, cancelled=cancelled, _seq=seq))

    def run_verified_search(self, operation, *, cancelled=None):
        """Retry catalog proof and index reads as one ordered search, not nested searches."""
        if cancelled is not None and cancelled():
            raise SearchCancelled()

        def attempt(seq):
            def superseded():
                return (self._closing.is_set() or seq != self._search_seq
                        or (cancelled is not None and cancelled()))

            if superseded():
                raise SearchCancelled()
            result = operation(partial(self._search_page_once, _seq=seq),
                               partial(self._search_author_once, _seq=seq), superseded)
            if superseded():
                raise SearchCancelled()
            return result

        return self._retry_changed(attempt)

    @staticmethod
    def _snapshot_signature(current):
        if current is None:
            return None
        digest = sha256()
        digest.update(str(current.revision).encode('utf-8'))
        for _, receipt, checksum in current.receipts:
            wid = receipt['work_id']
            pages = current.source_pages[wid]
            digest.update(b'\0')
            digest.update(str(wid).encode('utf-8'))
            digest.update(b':')
            digest.update(str(checksum).encode('utf-8'))
            digest.update(b':')
            digest.update(','.join(str(p) for p in pages).encode('ascii'))
        return current.revision, len(current.receipts), digest.digest()

    def _get_cached_kind(self, kind, base_key, current):
        with self._cache_lock:
            entry = self._cache
            if entry is None:
                return None, None
            cached_kind, cached_base, cached_obj, cached_sig, cached_index = entry
            if cached_kind != kind or cached_base != base_key:
                return None, None
            if current is cached_obj:
                if (current is None or (current.revision == cached_sig[0]
                                        and len(current.receipts) == cached_sig[1])):
                    return cached_index, cached_sig
            # One hash per snapshot object: an author search asks for every
            # candidate work while it holds the index lock.
            memo = self._signature_memo
            if (memo is None or memo[0] is not current
                    or memo[1][:2] != (current.revision, len(current.receipts))):
                memo = self._signature_memo = (current, self._snapshot_signature(current))
            sig = memo[1]
            if sig == cached_sig:
                return cached_index, sig
            return None, sig

    def _set_cached_kind(self, kind, base_key, current, current_sig, cached_index):
        with self._cache_lock:
            if not self._closed and not self._closing.is_set():
                self._cache = (kind, base_key, current, current_sig, cached_index)

    def _clear_cache(self):
        with self._cache_lock:
            self._cache = None
            self._signature_memo = None

    def _read_version(self, base_key):
        # The managed-only search reads inside one index snapshot, so the index
        # cannot move under it; only legacy-combined reads still pin a version.
        return None if self.legacy is None else base_key[0]

    def _probe_managed_origin(self, kind, origin, *, current, live, tokens, base_key):
        cached, _ = self._get_cached_kind(kind, base_key, current)
        if cached is not None:
            return cached.has_key(origin), _QUERY_NOT_LOOKED_UP
        blob = self.new.point_lookup(kind, *origin, current, live=live, tokens=tokens,
                                     read_version=self._read_version(base_key))
        return blob is not None, blob

    def _search_managed_kind(self, kind, origin, *, current, live, tokens,
                             candidate_work_ids, allowed_page_keys, verified_only,
                             base_key, is_cancelled, origin_blob=_QUERY_NOT_LOOKED_UP):
        """Verified-generation-pinned chunked scan and cache for pure managed index."""
        np_mod = _numpy()
        can_cache = self.legacy is None
        current_sig = None
        if can_cache:
            cached_index, current_sig = self._get_cached_kind(kind, base_key, current)
            if cached_index is not None:
                self.new._check()
                return cached_index.search(
                    origin, candidate_work_ids=candidate_work_ids,
                    allowed_page_keys=allowed_page_keys, cancelled=is_cancelled)

        if is_cancelled():
            raise SearchCancelled()

        # O(1) origin lookup before streaming so scoring happens in one pass.
        if origin_blob is _QUERY_NOT_LOOKED_UP:
            origin_blob = self.new.point_lookup(kind, origin[0], origin[1], current,
                                                self.legacy, live=live, tokens=tokens,
                                                read_version=self._read_version(base_key))
        origin_allowed = (origin_blob is not None
                          and (allowed_page_keys is None or origin in allowed_page_keys))
        origin_vec = (_prepare_query_vector(origin_blob, 1024, np_mod=np_mod)
                      if origin_allowed else None)

        max_bytes = self._cache_max_bytes
        if can_cache:
            est_rows = self.new.count_kind_rows(kind)
            if est_rows * 1024 * 4 > max_bytes:
                can_cache = False
            else:
                # Evict previous kind/generation BEFORE allocating new blocks.
                self._clear_cache()

        ranker = _TopKRanker(origin, TOP_K, MIN_SIMILARITY, candidate_work_ids)
        pool = omitted = 0
        seen = set()
        cache_blocks = [] if can_cache else None
        cached_bytes = 0
        base_index = 0

        for chunk_keys, vec_block in self.new.iter_validated_blocks(
                kind, current, self.legacy, live=live, tokens=tokens,
                cancelled=is_cancelled, np_mod=np_mod, read_version=self._read_version(base_key)):
            if is_cancelled():
                raise SearchCancelled()
            n_chunk = len(chunk_keys)
            if cache_blocks is not None:
                cached_bytes += n_chunk * 1024 * 4
                if cached_bytes <= max_bytes:
                    cache_blocks.append((chunk_keys, vec_block, base_index))
                else:
                    cache_blocks.clear()
                    cache_blocks = None
                    can_cache = False

            all_chunk_allowed = (allowed_page_keys is None)
            if not all_chunk_allowed:
                # Fast check for common case where all chunk keys are allowed.
                allowed_flags = [k in allowed_page_keys for k in chunk_keys]
                all_chunk_allowed = all(allowed_flags)
            else:
                allowed_flags = None

            score_local = []
            score_keys = []
            score_gidx = []
            for l_idx, key in enumerate(chunk_keys):
                if key in seen:
                    raise ValueError('duplicate embedding identity')
                seen.add(key)
                if not all_chunk_allowed and not allowed_flags[l_idx]:
                    omitted += 1
                    continue
                pool += 1
                if origin_vec is None or key == origin:
                    continue
                same_origin_work = key[0] == origin[0]
                if candidate_work_ids is not None and not same_origin_work and key[0] not in candidate_work_ids:
                    continue
                score_local.append(l_idx)
                score_keys.append(key)
                score_gidx.append(base_index + l_idx)

            if score_local:
                indices_arg = None if len(score_local) == n_chunk else score_local
                scores = _score_block(vec_block, origin_vec, 1024, indices=indices_arg, np_mod=np_mod)
                ranker.add_scored_block(score_keys, score_gidx, scores, np_mod=np_mod)
            base_index += n_chunk

        if origin_vec is not None and ranker.needs_below_revisit():
            if cache_blocks is not None:
                for chunk_keys, vec_block, b_idx in cache_blocks:
                    if is_cancelled():
                        raise SearchCancelled()
                    sel_idx = []
                    sel_gidx = []
                    for l_idx, key in enumerate(chunk_keys):
                        if ((allowed_page_keys is not None and key not in allowed_page_keys)
                                or key[0] == origin[0] or key[0] in candidate_work_ids):
                            continue
                        sel_idx.append(l_idx)
                        sel_gidx.append(b_idx + l_idx)
                    if not sel_idx:
                        continue
                    scores = _score_block(vec_block, origin_vec, 1024, indices=sel_idx, np_mod=np_mod)
                    if np_mod is not None and hasattr(scores, 'dtype'):
                        below_mask = scores < MIN_SIMILARITY
                        if bool(np_mod.any(below_mask)):
                            max_below = scores[below_mask].max()
                            pos = int(np_mod.flatnonzero(below_mask & (scores == max_below))[0])
                            ranker.update_below(float(max_below), sel_gidx[pos])
                    else:
                        for pos, score in enumerate(scores):
                            if score < MIN_SIMILARITY:
                                ranker.update_below(score, sel_gidx[pos])
            else:
                b_idx = 0
                for chunk_keys, vec_block in self.new.iter_validated_blocks(
                        kind, current, self.legacy, live=live, tokens=tokens,
                        cancelled=is_cancelled, np_mod=np_mod, read_version=self._read_version(base_key)):
                    if is_cancelled():
                        raise SearchCancelled()
                    sel_idx = []
                    sel_gidx = []
                    for l_idx, key in enumerate(chunk_keys):
                        if ((allowed_page_keys is not None and key not in allowed_page_keys)
                                or key[0] == origin[0] or key[0] in candidate_work_ids):
                            continue
                        sel_idx.append(l_idx)
                        sel_gidx.append(b_idx + l_idx)
                    if sel_idx:
                        scores = _score_block(vec_block, origin_vec, 1024, indices=sel_idx, np_mod=np_mod)
                        if np_mod is not None and hasattr(scores, 'dtype'):
                            below_mask = scores < MIN_SIMILARITY
                            if bool(np_mod.any(below_mask)):
                                max_below = scores[below_mask].max()
                                pos = int(np_mod.flatnonzero(below_mask & (scores == max_below))[0])
                                ranker.update_below(float(max_below), sel_gidx[pos])
                        else:
                            for pos, score in enumerate(scores):
                                if score < MIN_SIMILARITY:
                                    ranker.update_below(score, sel_gidx[pos])
                    b_idx += len(chunk_keys)

        result = ranker.finalize(pool, origin_vec is not None,
                                 omitted=omitted if allowed_page_keys is not None else None)
        if can_cache and cache_blocks is not None and not is_cancelled():
            if current_sig is None:
                current_sig = self._snapshot_signature(current)
            built = _CachedKindIndex(1024, cache_blocks, np_mod=np_mod)
            return result, (kind, base_key, current, current_sig, built)
        return result, None

    def _search_managed_snapshot(self, origin, *, candidates, candidate_work_ids,
                                 allowed_page_keys, current, is_cancelled):
        """Managed index only: every read of one search in one index snapshot.

        Choosing the author origin, the origin vectors, counts, scans and the
        COMPOSITION to STYLE switch share one read transaction held under the
        index lock, so analysis commits wait and nothing has to be retried
        because of them. Cancellation leaves the scan and releases at once.
        """
        live = ManagedSimilarityIndex._live_map(current)
        cache_payload = None
        with self.new.read_snapshot():
            start_version = getattr(self.new, '_mutation_version', 0)
            base_key = (start_version, getattr(self.new, '_db_identity', None), None, True)
            if candidates is not None:
                chosen = self._find_managed_author_origin(
                    origin, candidates, current=current, live=live, tokens=None,
                    allowed_page_keys=allowed_page_keys, base_key=base_key,
                    is_cancelled=is_cancelled)
                if chosen is None:
                    # Nothing analysed yet: offer analysis on the first verified work.
                    chosen = next(((wid, 1) for wid in (origin[0], *candidates)
                                   if (wid, 1) in allowed_page_keys), None)
                if chosen is not None:
                    origin = chosen
            kind = COMPOSITION
            outcome = self._search_managed_kind(
                COMPOSITION, origin, current=current, live=live, tokens=None,
                candidate_work_ids=candidate_work_ids, allowed_page_keys=allowed_page_keys,
                verified_only=True, base_key=base_key, is_cancelled=is_cancelled)
            result, cache_payload = outcome if isinstance(outcome, tuple) else (outcome, None)
            if result['status'] == STATUS_NO_QUERY_EMBEDDING:
                outcome = self._search_managed_kind(
                    STYLE, origin, current=current, live=live, tokens=None,
                    candidate_work_ids=candidate_work_ids, allowed_page_keys=allowed_page_keys,
                    verified_only=True, base_key=base_key, is_cancelled=is_cancelled)
                result, cache_payload = outcome if isinstance(outcome, tuple) else (outcome, None)
                kind = STYLE
            if getattr(self.new, '_mutation_version', 0) != start_version:
                cache_payload = None   # never seed the cache from a moved version
        return origin, dict(result, kind=kind), cache_payload

    def _find_managed_author_origin(self, origin, candidates, *, current, live,
                                    tokens, allowed_page_keys, base_key, is_cancelled):
        # None means no eligible first page had either embedding at this version.
        for wid in (origin[0], *candidates):
            if is_cancelled():
                raise SearchCancelled()
            key = (wid, 1)
            if allowed_page_keys is not None and key not in allowed_page_keys:
                continue
            for kind in (COMPOSITION, STYLE):
                if self.legacy is None:
                    cached_index, _ = self._get_cached_kind(kind, base_key, current)
                    if cached_index is not None:
                        if cached_index.has_key(key):
                            return key
                        continue
                if self.new.point_lookup(kind, wid, 1, current, self.legacy,
                                         live=live, tokens=tokens, read_version=self._read_version(base_key)) is not None:
                    return key
        return None

    def _search_combined_streaming(self, origin, *, candidates, candidate_work_ids,
                                   allowed_page_keys, verified_only, current, live,
                                   tokens, shared_source, start_version, is_cancelled):
        """Bounded chunked search combining frozen legacy DB and managed index."""
        replaced = ({receipt['work_id'] for _, receipt, _ in current.receipts}
                    if current is not None else set())
        if self.legacy is not None:
            accepted_keys = self.new.accepted_live_keys(
                current, self.legacy, live=live, tokens=tokens, cancelled=is_cancelled)
            suppressed = self.new._suppressed_legacy_keys(
                self.legacy, accepted_keys, tokens=tokens)
        else:
            suppressed = self.new.owned_keys()

        old_sig = self.old._signature
        base_key = (start_version, getattr(self.new, '_db_identity', None), old_sig, verified_only)
        np_mod = _numpy()

        with self.old._lock:
            if (self.old._closed or
                    (not shared_source and
                     self.old._check_fingerprint(cancelled=is_cancelled) != self.old._signature)):
                raise SimilaritySourceError()
            connection = None
            try:
                connection = sqlite3.connect(sqlite_readonly_uri(self.old.path, immutable=True), uri=True)
                connection.execute('PRAGMA query_only=ON')
                columns = {r[1] for r in connection.execute('PRAGMA table_info(work_embeddings)')}
                if not {'work_id', 'page', 'kind', 'model', 'dim', 'vec'} <= columns:
                    raise SimilaritySourceError()

                def iter_merged_raw(kind):
                    """Yield (wid, page, dim, blob) in sorted (str(wid), int(page)) order in chunks."""
                    new_iter = self.new.iter_validated_blocks(
                        kind, current, self.legacy, live=live, tokens=tokens,
                        cancelled=is_cancelled, np_mod=np_mod, read_version=start_version)
                    # Convert validated blocks back to sorted key+vec items without loading all rows.
                    def new_items():
                        for chunk_keys, vec_block in new_iter:
                            for l_idx, key in enumerate(chunk_keys):
                                if np_mod is not None:
                                    blob = vec_block[l_idx].astype('<f4', copy=False).tobytes()
                                else:
                                    start = l_idx * 1024
                                    blob = vec_block[start:start + 1024].tobytes()
                                yield key, (key[0], key[1], 1024, blob)

                    def old_items():
                        cursor = connection.execute(
                            'SELECT work_id,page,dim,vec FROM work_embeddings '
                            'WHERE model=? AND kind=? ORDER BY CAST(work_id AS TEXT),page',
                            (MODEL, kind))
                        while True:
                            if is_cancelled():
                                raise SearchCancelled()
                            batch = cursor.fetchmany(DEFAULT_CHUNK_ROWS)
                            if not batch:
                                break
                            for wid, page, dim, blob in batch:
                                swid = str(wid)
                                if swid in replaced:
                                    continue
                                if type(page) is int and page >= 1 and (swid, page) in suppressed:
                                    continue
                                yield (swid, page), (wid, page, dim, blob)

                    n_gen = new_items()
                    o_gen = old_items()
                    n_cur = next(n_gen, None)
                    o_cur = next(o_gen, None)
                    while n_cur is not None or o_cur is not None:
                        if n_cur is None:
                            yield o_cur[1]
                            o_cur = next(o_gen, None)
                        elif o_cur is None:
                            yield n_cur[1]
                            n_cur = next(n_gen, None)
                        else:
                            nk, nv = n_cur
                            ok, ov = o_cur
                            if nk == ok:
                                yield nv
                                n_cur = next(n_gen, None)
                                o_cur = next(o_gen, None)
                            elif nk < ok:
                                yield nv
                                n_cur = next(n_gen, None)
                            else:
                                yield ov
                                o_cur = next(o_gen, None)

                class MergedRows:
                    def __init__(self, kind):
                        self._kind = kind
                    def __iter__(self):
                        return iter_merged_raw(self._kind)

                if candidates is not None:
                    chosen = origin[0]
                    for wid in (origin[0], *candidates):
                        if is_cancelled():
                            raise SearchCancelled()
                        if allowed_page_keys is not None and (wid, 1) not in allowed_page_keys:
                            continue
                        found_p1 = False
                        for kind in (COMPOSITION, STYLE):
                            if self.new.point_lookup(kind, wid, 1, current, self.legacy,
                                                     live=live, tokens=tokens,
                                                     read_version=start_version) is not None:
                                found_p1 = True
                                break
                            if wid not in replaced and (wid, 1) not in suppressed:
                                row = connection.execute(
                                    'SELECT dim,vec FROM work_embeddings '
                                    'WHERE CAST(work_id AS TEXT)=? AND page=1 AND model=? AND kind=? LIMIT 1',
                                    (wid, MODEL, kind)).fetchone()
                                if row is not None and type(row[0]) is int and row[0] > 0:
                                    _, valid = decode_vector_block(
                                        (row[1],), row[0], skip_invalid=True, np_mod=np_mod)
                                    if valid:
                                        found_p1 = True
                                        break
                        if found_p1:
                            chosen = wid
                            break
                    origin = (chosen, 1)

                def run_kind(kind):
                    if self.legacy is None:
                        cached_index, current_sig = self._get_cached_kind(kind, base_key, current)
                        if cached_index is not None:
                            return cached_index.search(
                                origin, candidate_work_ids=candidate_work_ids,
                                allowed_page_keys=allowed_page_keys, cancelled=is_cancelled), None
                    else:
                        current_sig = None

                    # Determine target dimension cleanly via grouped SQL + managed count.
                    dim_counts = Counter()
                    for dim, cnt in connection.execute(
                            'SELECT dim, COUNT(*) FROM work_embeddings WHERE model=? AND kind=? '
                            'GROUP BY dim ORDER BY MIN(rowid)', (MODEL, kind)):
                        if type(dim) is int and dim > 0:
                            dim_counts[dim] += cnt
                    managed_cnt = self.new.count_kind_rows(kind)
                    if managed_cnt:
                        dim_counts[1024] += managed_cnt
                    target = max(dim_counts, key=dim_counts.get) if dim_counts else None
                    can_cache = (self.legacy is None and target is not None
                                 and dim_counts[target] * target * 4 <= self._cache_max_bytes)

                    if can_cache:
                        self._clear_cache()
                        expected_bytes = 4 * target
                        blocks = []
                        seen = set()
                        base_index = 0
                        chunk_keys = []
                        chunk_blobs = []
                        cached_bytes = 0
                        for wid, page, dim, blob in iter_merged_raw(kind):
                            if is_cancelled():
                                raise SearchCancelled()
                            if dim != target or not isinstance(blob, bytes) or len(blob) != expected_bytes:
                                continue
                            try:
                                key = normalize_key((wid, page))
                            except (TypeError, ValueError):
                                continue
                            chunk_keys.append(key)
                            chunk_blobs.append(blob)
                            if len(chunk_blobs) >= DEFAULT_CHUNK_ROWS:
                                vec_block, valid_idx = decode_vector_block(
                                    chunk_blobs, target, skip_invalid=True, np_mod=np_mod)
                                if valid_idx:
                                    kept = tuple(chunk_keys[i] for i in valid_idx)
                                    for k in kept:
                                        if k in seen:
                                            raise ValueError('duplicate embedding identity')
                                        seen.add(k)
                                    cached_bytes += len(kept) * target * 4
                                    if cached_bytes > self._cache_max_bytes:
                                        can_cache = False
                                        blocks.clear()
                                        break
                                    blocks.append((kept, vec_block, base_index))
                                    base_index += len(kept)
                                chunk_keys.clear()
                                chunk_blobs.clear()
                        if can_cache and chunk_blobs:
                            vec_block, valid_idx = decode_vector_block(
                                chunk_blobs, target, skip_invalid=True, np_mod=np_mod)
                            if valid_idx:
                                kept = tuple(chunk_keys[i] for i in valid_idx)
                                for k in kept:
                                    if k in seen:
                                        raise ValueError('duplicate embedding identity')
                                    seen.add(k)
                                cached_bytes += len(kept) * target * 4
                                if cached_bytes > self._cache_max_bytes:
                                    can_cache = False
                                    blocks.clear()
                                else:
                                    blocks.append((kept, vec_block, base_index))
                                    base_index += len(kept)
                        if can_cache:
                            built = _CachedKindIndex(target, blocks, np_mod=np_mod)
                            res = built.search(
                                origin, candidate_work_ids=candidate_work_ids,
                                allowed_page_keys=allowed_page_keys, cancelled=is_cancelled)
                            if current_sig is None:
                                current_sig = self._snapshot_signature(current)
                            return res, (kind, base_key, current, current_sig, built)

                    res = search_similar_encoded(
                        MergedRows(kind), origin, candidate_work_ids=candidate_work_ids,
                        allowed_page_keys=allowed_page_keys, cancelled=is_cancelled)
                    return res, None

                result, cache_payload = run_kind(COMPOSITION)
                kind = COMPOSITION
                if result['status'] == STATUS_NO_QUERY_EMBEDDING:
                    result, cache_payload = run_kind(STYLE)
                    kind = STYLE
                if not shared_source and self.old._check_fingerprint(cancelled=is_cancelled) != self.old._signature:
                    raise SimilaritySourceError()
                return origin, dict(result, kind=kind), cache_payload
            except (SearchCancelled, ManagedSimilarityError, SimilaritySourceError):
                raise
            except (sqlite3.Error, OSError):
                raise SimilaritySourceError() from None
            finally:
                if connection is not None:
                    connection.close()

    def _search(self, origin, *, candidates=None, candidate_work_ids=None,
                allowed_page_keys=None, verified_only=False, cancelled=None, _seq=None):
        if verified_only and (allowed_page_keys is None or self.writer is None):
            raise SimilaritySourceError()
        if allowed_page_keys is not None:
            allowed_page_keys = _normalize_allowed(allowed_page_keys)
        if candidate_work_ids is not None:
            candidate_work_ids = frozenset(str(wid) for wid in candidate_work_ids)
        with self._lock:
            if _seq is None:
                self._search_seq += 1
                my_seq = self._search_seq
            else:
                my_seq = _seq

        def is_cancelled():
            return (self._closing.is_set() or self._search_seq != my_seq
                    or (cancelled is not None and cancelled()))

        with self._operation():
            if is_cancelled():
                raise SearchCancelled()
            tokens = self.legacy.search_tokens(cancelled=is_cancelled) if self.legacy else None
            self._prepare_legacy_cpu(tokens)
            def catalog():
                return (self.writer.catalog_snapshot_tolerant(verify_pages=False, verified_only=True)
                        if verified_only else self.writer.catalog_snapshot(verify_pages=False))
            current = catalog() if self.writer is not None else None
            shared_source = (self.old is not None and self.legacy is not None
                             and self.old is self.legacy.source)
            if self.legacy is not None:
                self.legacy.check(cancelled=is_cancelled)

            # Real ManagedSimilarityIndex with verified_only=True uses bounded
            # chunked loading, bulk decode, early filtering and generation cache.
            if (verified_only and self.old is None and self.legacy is None
                    and hasattr(self.new, 'read_snapshot')):
                origin, result, cache_payload = self._search_managed_snapshot(
                    origin, candidates=candidates, candidate_work_ids=candidate_work_ids,
                    allowed_page_keys=allowed_page_keys, current=current,
                    is_cancelled=is_cancelled)
                if self.writer is not None and not _catalog_contains(current, catalog()):
                    self._clear_cache()
                    raise SimilaritySourceChanged()
                if is_cancelled():
                    raise SearchCancelled()
                if cache_payload is not None:
                    self._set_cached_kind(*cache_payload)
                return (origin[0], result) if candidates is not None else result

            if verified_only and hasattr(self.new, 'iter_validated_blocks'):
                start_version = getattr(self.new, '_mutation_version', 0)
                live = ManagedSimilarityIndex._live_map(current)
                cache_payload = None
                if self.old is None:
                    base_key = (start_version, getattr(self.new, '_db_identity', None), None, True)
                    origin_blob = _QUERY_NOT_LOOKED_UP
                    missing_at_start = False
                    if candidates is not None:
                        chosen = self._find_managed_author_origin(
                            origin, candidates, current=current, live=live,
                            tokens=tokens, allowed_page_keys=allowed_page_keys,
                            base_key=base_key, is_cancelled=is_cancelled)
                        if chosen is not None:
                            origin = chosen
                        elif self.legacy is None and origin in allowed_page_keys:
                            missing_at_start = True
                    elif self.legacy is None and origin in allowed_page_keys:
                        has_composition, origin_blob = self._probe_managed_origin(
                            COMPOSITION, origin, current=current, live=live, tokens=tokens,
                            base_key=base_key)
                        if not has_composition:
                            has_style, _ = self._probe_managed_origin(
                                STYLE, origin, current=current, live=live, tokens=tokens,
                                base_key=base_key)
                            missing_at_start = not has_style
                    outcome = self._search_managed_kind(
                        COMPOSITION, origin, current=current, live=live, tokens=tokens,
                        candidate_work_ids=candidate_work_ids, allowed_page_keys=allowed_page_keys,
                        verified_only=True, base_key=base_key, is_cancelled=is_cancelled,
                        origin_blob=origin_blob)
                    if isinstance(outcome, tuple):
                        result, cache_payload = outcome
                    else:
                        result = outcome
                    kind = COMPOSITION
                    if result['status'] == STATUS_NO_QUERY_EMBEDDING:
                        try:
                            if getattr(self.new, '_mutation_version', 0) != start_version:
                                self._clear_cache()
                                raise SimilaritySourceChanged()
                            outcome = self._search_managed_kind(
                                STYLE, origin, current=current, live=live, tokens=tokens,
                                candidate_work_ids=candidate_work_ids, allowed_page_keys=allowed_page_keys,
                                verified_only=True, base_key=base_key, is_cancelled=is_cancelled)
                        except SimilaritySourceChanged:
                            if not missing_at_start:
                                raise
                            if is_cancelled():
                                raise SearchCancelled()
                            # The completed snapshot established no query embedding.
                            # A later lookup can only veto that answer, not add
                            # candidates or counts from a different version.
                            latest_key = (getattr(self.new, '_mutation_version', 0), *base_key[1:])
                            if candidates is not None:
                                chosen = self._find_managed_author_origin(
                                    origin, candidates, current=current, live=live,
                                    tokens=tokens, allowed_page_keys=allowed_page_keys,
                                    base_key=latest_key, is_cancelled=is_cancelled)
                                if chosen is not None:
                                    raise
                            else:
                                for origin_kind in (COMPOSITION, STYLE):
                                    present, _ = self._probe_managed_origin(
                                        origin_kind, origin, current=current, live=live, tokens=tokens,
                                        base_key=latest_key)
                                    if present:
                                        raise
                            cache_payload = None
                        else:
                            if isinstance(outcome, tuple):
                                result, cache_payload = outcome
                            else:
                                result = outcome
                            kind = STYLE
                    result = dict(result, kind=kind)
                else:
                    origin, result, cache_payload = self._search_combined_streaming(
                        origin, candidates=candidates, candidate_work_ids=candidate_work_ids,
                        allowed_page_keys=allowed_page_keys, verified_only=True,
                        current=current, live=live, tokens=tokens,
                        shared_source=shared_source, start_version=start_version,
                        is_cancelled=is_cancelled)

                if self.writer is not None and catalog().revision != current.revision:
                    self._clear_cache()
                    raise SimilaritySourceChanged()
                if getattr(self.new, '_mutation_version', 0) != start_version:
                    self._clear_cache()
                    if self.old is not None or self.legacy is not None:
                        raise SimilaritySourceChanged()
                    # Every scan checked start_version under its read lock, and
                    # any kind switch also checked it. A write after the last
                    # read is safe for this answer, but must not seed the cache.
                    cache_payload = None
                if self.legacy is not None:
                    self.legacy.check(cancelled=is_cancelled)
                if is_cancelled():
                    raise SearchCancelled()
                if cache_payload is not None:
                    self._set_cached_kind(*cache_payload)
                return (origin[0], result) if candidates is not None else result

            # Compatibility path: both kinds are read in one index snapshot.
            start_version = getattr(self.new, '_mutation_version', 0)
            new_rows = self.new.snapshot_rows(current, self.legacy, tokens=tokens)
            replaced = ({receipt['work_id'] for _, receipt, _ in current.receipts}
                        if current is not None else set())
            old_rows = {STYLE: (), COMPOSITION: ()}
            if self.old is not None:
                with self.old._lock:
                    if (self.old._closed or
                            (not shared_source and
                             self.old._check_fingerprint(cancelled=is_cancelled) != self.old._signature)):
                        raise SimilaritySourceError()
                    connection = None
                    try:
                        connection = sqlite3.connect(sqlite_readonly_uri(self.old.path, immutable=True), uri=True)
                        connection.execute('PRAGMA query_only=ON')
                        columns = {r[1] for r in connection.execute('PRAGMA table_info(work_embeddings)')}
                        if not {'work_id','page','kind','model','dim','vec'} <= columns:
                            raise SimilaritySourceError()
                        for kind in (STYLE, COMPOSITION):
                            old_rows[kind] = tuple(connection.execute(
                                'SELECT work_id,page,dim,vec FROM work_embeddings '
                                'WHERE model=? AND kind=? ORDER BY work_id,page',
                                (MODEL, kind)))
                    except (sqlite3.Error, OSError):
                        raise SimilaritySourceError() from None
                    finally:
                        if connection is not None:
                            connection.close()
                    if not shared_source and self.old._check_fingerprint(cancelled=is_cancelled) != self.old._signature:
                        raise SimilaritySourceError()
            suppressed = (self.new.accepted_legacy_keys(self.legacy, new_rows, tokens=tokens)
                          if self.legacy is not None
                          else (self.new.owned_keys() if self.old is not None else frozenset()))
            def combined_rows(kind):
                if self.old is None:
                    return sorted(new_rows[kind], key=lambda r: (str(r[0]), r[1]))
                current_keys = {(str(wid), int(page)) for wid, page, _, _ in new_rows[kind]}
                combined = {(str(wid), int(page)): (wid, page, dim, blob)
                            for wid, page, dim, blob in old_rows[kind]
                            if str(wid) not in replaced and
                            ((str(wid),page) not in current_keys) and
                            ((str(wid),page) not in suppressed)}
                for wid, page, dim, blob in new_rows[kind]:
                    combined[(str(wid), int(page))] = (wid, page, dim, blob)
                return sorted(combined.values(), key=lambda r: (str(r[0]), r[1]))
            comp_rows = combined_rows(COMPOSITION)
            style_rows = combined_rows(STYLE)
            if verified_only:
                comp_keys = encoded_page_keys(comp_rows) if candidates is not None else ()
                style_keys = encoded_page_keys(style_rows) if candidates is not None else ()
            else:
                comp_keys, comp_matrix = decode_embeddings_pages(comp_rows)
                style_keys, style_matrix = decode_embeddings_pages(style_rows)
            if candidates is not None:
                all_keys = set(comp_keys) | set(style_keys)
                if allowed_page_keys is not None:
                    all_keys.intersection_update(allowed_page_keys)
                chosen = next((wid for wid in (origin[0], *candidates)
                               if (wid,1) in all_keys), origin[0])
                origin = (chosen,1)
            result = (search_similar_encoded(comp_rows, origin, candidate_work_ids=candidate_work_ids,
                                             allowed_page_keys=allowed_page_keys, cancelled=is_cancelled) if verified_only else
                      search_similar(comp_keys, comp_matrix, origin, candidate_work_ids=candidate_work_ids,
                                     allowed_page_keys=allowed_page_keys))
            kind = COMPOSITION
            if result['status'] == STATUS_NO_QUERY_EMBEDDING:
                result = (search_similar_encoded(style_rows, origin, candidate_work_ids=candidate_work_ids,
                                                 allowed_page_keys=allowed_page_keys, cancelled=is_cancelled) if verified_only else
                          search_similar(style_keys, style_matrix, origin, candidate_work_ids=candidate_work_ids,
                                         allowed_page_keys=allowed_page_keys))
                kind = STYLE
            result = dict(result, kind=kind)
            if self.writer is not None and catalog().revision != current.revision:
                raise SimilaritySourceChanged()
            if self.old is not None and getattr(self.new, '_mutation_version', 0) != start_version:
                raise SimilaritySourceChanged()
            if self.legacy is not None:
                self.legacy.check(cancelled=is_cancelled)
            if is_cancelled():
                raise SearchCancelled()
            return (origin[0], result) if candidates is not None else result

    def close(self):
        # Publish cancellation before acquiring any lock used by a search.
        # Never close old SQLite guards while active preparation still uses it.
        self._closing.set()
        deadline = monotonic() + CLOSE_DRAIN_SECONDS
        with self._condition:
            if self._closed:
                return
            while self._active:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError('similarity search shutdown not confirmed')
                self._condition.wait(min(.1, remaining))
            self._closed = True
            self._clear_cache()
            if self.old is not None:
                self.old.close()
