"""Explicit-path, read-only adapter for the legacy SQLite library schema."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
import re
import sqlite3
from threading import RLock

from .bookmark_remote_adapter import RemoteBookmark, parse_bookmark
from .fs_paths import sqlite_readonly_uri
from .models import Artwork
from .library_models import LibrarySnapshot, LibraryWork


def require_frozen_library_copy(db_path: str | Path) -> Path:
    """Fail before SQLite opens a source that could produce WAL/SHM writes.

    The application consumes a standalone, checkpointed copy of the old DB.
    Direct ReadonlyLibraryRepository callers may explicitly use live WAL via
    the default mode=ro API, but the application must never create shared
    memory/rollback files in the user's original data directory.
    """
    if db_path is None or not str(db_path).strip():
        raise ValueError('an explicit frozen legacy DB copy is required')
    path = Path(db_path).absolute()
    if not path.is_file():
        raise FileNotFoundError(path)
    for item in (path, *path.parents):
        try:
            observed=item.lstat()
        except FileNotFoundError:
            continue
        if item.is_symlink() or (getattr(observed, 'st_file_attributes', 0) & 0x400):
            raise ValueError('frozen legacy DB source must not use a reparse path')
    if any(Path(str(path)+suffix).exists() for suffix in ('-wal','-shm','-journal')):
        raise ValueError('legacy source needs a standalone checkpointed frozen copy; WAL/SHM present')
    return path


def legacy_library_image_root(db_path: Path) -> Path:
    """Resolve the selected frozen DB's save path for a read-only attachment.

    A relative Flet path is relative to its application directory. For a
    relocated copy, the caller must keep that layout beside the DB or select
    the media root explicitly.
    """
    from contextlib import closing

    from .managed_downloads import _safe_path
    from .test_owner_runtime import require_inside

    require_inside(db_path)
    with closing(ReadonlyLibraryRepository(db_path, immutable=True)) as repository:
        raw = repository.settings_values(('save_path',)).get('save_path') or 'Images'
    if not isinstance(raw, str) or '\x00' in raw:
        raise ValueError('invalid legacy save path')
    candidate = Path(raw)
    if '..' in candidate.parts or (candidate.anchor and not candidate.is_absolute()):
        raise ValueError('select the legacy image root explicitly')
    if not candidate.is_absolute():
        candidate = db_path.parent / candidate
    if candidate == candidate.parent or candidate.drive.startswith('\\\\'):
        raise ValueError('select the legacy image root explicitly')
    require_inside(candidate)
    _safe_path(candidate)
    if not candidate.is_dir():
        raise ValueError('legacy image root unavailable')
    return candidate


class ReadonlyLibraryRepository:
    """A snapshot-per-query reader; never initializes or migrates the legacy DB."""

    def __init__(self, db_path: str | Path, *, immutable: bool = False):
        if db_path is None or not str(db_path).strip():
            raise ValueError("explicit db_path required")
        path = Path(db_path).absolute()
        if not path.is_file():
            raise FileNotFoundError(path)
        self._lock = RLock()
        self._closed = False
        if type(immutable) is not bool:
            raise ValueError('immutable source option must be boolean')
        if immutable:
            path=require_frozen_library_copy(path)
        # Direct callers may read a live WAL version under mode=ro, whereas
        # the application always passes immutable=True after rejecting WAL.
        self._conn = sqlite3.connect(sqlite_readonly_uri(path, immutable=immutable), uri=True, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute("PRAGMA query_only=ON")
            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(works)")}
            required = {"work_id", "title", "page_count", "user_id", "tags", "is_deleted"}
            if not required <= columns:
                raise ValueError(f"unsupported works schema; missing {sorted(required - columns)}")
            authors = {row[1] for row in self._conn.execute("PRAGMA table_info(following_users)")}
            if not {"user_id", "name"} <= authors:
                raise ValueError("unsupported following_users schema")
        except BaseException:
            self._conn.close()
            raise

    def _ensure_open(self):
        if self._closed:
            raise RuntimeError("repository closed")

    def settings_values(self, keys):
        """Read only the settings named by the caller from the legacy copy."""
        with self._lock:
            self._ensure_open()
            columns = {row[1] for row in self._conn.execute('PRAGMA table_info(settings)')}
            if not {'key', 'value'} <= columns:
                return {}
            placeholders = ','.join('?' for _ in keys)
            return dict(self._conn.execute(
                f'SELECT key,value FROM settings WHERE key IN ({placeholders})', tuple(keys)))

    def bookmark_cache_fetched_at(self):
        """Read the timestamp belonging to the legacy cache, without writing it."""
        with self._lock:
            self._ensure_open()
            try:
                row = self._conn.execute(
                    "SELECT value FROM settings WHERE key=?", ('bookmark_cache_fetched_at',)
                ).fetchone()
            except sqlite3.OperationalError:
                return None
            return row[0] if row and isinstance(row[0], str) else None

    @staticmethod
    def _tags(raw: object) -> tuple[str, ...]:
        try:
            parsed = json.loads(raw or "[]")
        except (TypeError, ValueError, UnicodeError):
            return ()
        return tuple(tag for tag in parsed if type(tag) is str) if isinstance(parsed, list) else ()

    @staticmethod
    def _has_thumbnail_url(raw: object) -> bool:
        try:
            meta = json.loads(raw or 'null') or {}
        except (TypeError, ValueError, UnicodeError):
            return False
        if not isinstance(meta, dict):
            return False
        urls = meta.get('urls')
        if urls:
            return isinstance(urls, dict) and bool(urls.get('small') or urls.get('thumb'))
        return bool(meta.get('url'))

    @staticmethod
    def _thumbnail_url(raw: object):
        try:
            meta = json.loads(raw or 'null') or {}
            if not isinstance(meta, dict):
                return None
            urls = meta.get('urls')
            value = (urls.get('small') or urls.get('thumb')) if isinstance(urls, dict) and urls else meta.get('url')
            from .bookmark_remote_adapter import thumbnail_url
            return thumbnail_url(value)
        except (TypeError, ValueError, UnicodeError):
            return None

    @staticmethod
    def _metadata(row, *, viewed=None):
        keys=set(row.keys())
        return dict(author_id=str(row["user_id"] or "") if "user_id" in keys else None,
                    create_date=row["create_date"] if "create_date" in keys and isinstance(row["create_date"],str) else None,
                    viewed=viewed,
                    **{name:row[name] if name in keys and type(row[name]) is int and row[name]>=0 else None
                       for name in ("bookmark_count","x_restrict","ai_type")})

    def _history_ids(self, tables):
        if "discovery_view_history" not in tables:return None
        try:return {row[0] for row in self._conn.execute("SELECT work_id FROM discovery_view_history")}
        except sqlite3.OperationalError:return None

    @staticmethod
    def _ui_work_id(raw_id: object, content_type: object) -> str:
        # The legacy DB stores raw Pixiv IDs; the UI separates novel/illust IDs.
        raw = str(raw_id)
        return f"novel:{raw}" if content_type == "novel" else raw

    @staticmethod
    def _query(query: str) -> tuple[str, tuple]:
        if not isinstance(query, str):
            raise ValueError("query must be a string")
        if not query:
            return "", ()
        # Literal substring search: escape LIKE wildcard characters.
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        term = f"%{escaped}%"
        return (" AND (w.title LIKE ? ESCAPE '\\' OR w.work_id LIKE ? ESCAPE '\\' "
                "OR f.name LIKE ? ESCAPE '\\')", (term, term, term))

    def author_zip_flag(self, author_id: str) -> bool:
        """Original following_users flag; explicit author overrides live elsewhere."""
        return self.author_zip_flags((author_id,))[author_id]

    def author_zip_flags(self, author_ids, *, new_author_default=False) -> dict[str, bool]:
        """Read old flags in batches; apply the new-author default only to absent authors."""
        author_ids = tuple(set(author_ids))
        if any(type(aid) is not str or re.fullmatch(r'[1-9][0-9]{0,19}', aid) is None
               for aid in author_ids):
            raise ValueError('invalid author ID')
        with self._lock:
            self._ensure_open()
            result = dict.fromkeys(author_ids, new_author_default)
            if not author_ids:
                return result
            columns = {row[1] for row in self._conn.execute('PRAGMA table_info(following_users)')}
            flag = 'is_zipped' if 'is_zipped' in columns else '0 AS is_zipped'
            for offset in range(0, len(author_ids), 900):
                batch = author_ids[offset:offset + 900]
                slots = ','.join('?' for _ in batch)
                query = f'SELECT user_id,{flag} FROM following_users WHERE user_id IN ({slots})'
                for row in self._conn.execute(query, batch):
                    result[str(row['user_id'])] = bool(row['is_zipped'])
            return result

    def saved_work_keys(self) -> tuple[tuple[str, str], ...]:
        """Read the author and work IDs counted by the original download table."""
        with self._lock:
            self._ensure_open()
            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(works)")}
            content_type = "content_type" if "content_type" in columns else "NULL"
            rows = self._conn.execute(
                f"SELECT user_id,work_id,{content_type} FROM works "
                "WHERE is_deleted=0 AND user_id IS NOT NULL"
            ).fetchall()
        return tuple((str(author), self._ui_work_id(work, kind)) for author, work, kind in rows)

    def count_artworks(self, query: str = "") -> int:
        condition, params = self._query(query)
        with self._lock:
            self._ensure_open()
            return int(self._conn.execute(
                "SELECT COUNT(*) FROM works w LEFT JOIN following_users f ON f.user_id=w.user_id "
                "WHERE w.is_deleted=0" + condition, params).fetchone()[0])

    def list_artworks(self, query: str = "", offset: int = 0, limit: int = 50) -> tuple[Artwork, ...]:
        if type(offset) is not int or offset < 0 or offset > 1_000_000:
            raise ValueError("offset out of range")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit out of range")
        condition, params = self._query(query)
        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(
                "SELECT w.work_id, w.title, w.page_count, w.tags, w.user_id, f.name AS author_name "
                "FROM works w LEFT JOIN following_users f ON f.user_id=w.user_id "
                "WHERE w.is_deleted=0" + condition + " ORDER BY w.work_id LIMIT ? OFFSET ?",
                (*params, limit, offset)).fetchall()
        artworks = []
        for row in rows:
            tags = self._tags(row["tags"])
            # page_count can be NULL in the historical schema; Artwork requires >=1.
            pages = row["page_count"]
            pages = pages if type(pages) is int and pages > 0 else 1
            artworks.append(Artwork(work_id=str(row["work_id"]), title=row["title"] or "",
                                    author=row["author_name"] or str(row["user_id"] or ""),
                                    page_count=pages, tags=tags))
        return tuple(artworks)

    def library_snapshot(self, *, include_novel_previews=False):
        """Read an entire legacy library in a single consistent read transaction.

        Never synthesize remote entries or silently interpret a failed read as empty.
        """
        with self._lock:
            self._ensure_open()
            self._conn.execute("BEGIN")
            try:
                columns = {row[1] for row in self._conn.execute("PRAGMA table_info(works)")}
                author_columns={row[1] for row in self._conn.execute("PRAGMA table_info(following_users)")}
                author_order='follow_order ASC' if 'follow_order' in author_columns else 'rowid'
                author_names={str(row[0]):str(row[1] or '') for row in self._conn.execute(
                    f"SELECT user_id,name FROM following_users ORDER BY {author_order}")}
                optional = ("last_backup", "content_type", "create_date", "bookmark_count", "x_restrict", "ai_type", "work_meta")
                fields = [f"w.{name}" if name in columns else f"NULL AS {name}" for name in optional]
                tables = {row[0] for row in self._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                rows = self._conn.execute(
                    "SELECT w.work_id,w.title,w.page_count,w.tags,w.user_id,f.name AS author_name,"
                    + ",".join(fields)
                    + " FROM works w LEFT JOIN following_users f ON f.user_id=w.user_id"
                    " WHERE w.is_deleted=0 ORDER BY w.rowid"
                ).fetchall()
                viewed_ids = self._history_ids(tables)
                view_counts = {}
                if "discovery_view_history" in tables:
                    try:
                        view_counts = dict(self._conn.execute(
                            "SELECT h.work_id, SUM(h.open_count) FROM discovery_view_history h "
                            "JOIN works w ON w.work_id=h.work_id WHERE w.is_deleted=0 "
                            "GROUP BY h.work_id").fetchall())
                    except sqlite3.OperationalError:
                        # Original UI keeps works visible when optional history fails.
                        view_counts = {}
                capacity_by_author = {}
                if "library_capacity_cache" in tables:
                    try:
                        cached = self._conn.execute(
                            "SELECT user_id,total_bytes FROM library_capacity_cache").fetchall()
                        capacity_by_author = {
                            str(author): value for author, value in cached
                            if author is not None and (value is None or
                               (type(value) is int and value >= 0))
                        }
                    except sqlite3.OperationalError:
                        capacity_by_author = {}
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.rollback()
                raise
        works = []
        previews = {}
        for row in rows:
            if row["work_id"] is None:
                raise ValueError("legacy work without ID")
            tags = self._tags(row["tags"])
            pages = row["page_count"]
            known = type(pages) is int and pages > 0
            pages = pages if known else 1
            author_id = str(row["user_id"] or "")
            author_name = str(row["author_name"] or author_id)
            thumbnail = self._thumbnail_url(row["work_meta"])
            artwork = Artwork(self._ui_work_id(row["work_id"], row["content_type"]),
                              str(row["title"] or ""),
                              author_name, page_count=pages, tags=tags, thumbnail_url=thumbnail,
                              **self._metadata(row,viewed=None if viewed_ids is None else row["work_id"] in viewed_ids))
            works.append(LibraryWork(artwork, author_id,
                                     last_backup=row["last_backup"],
                                     page_count_known=known,
                                     view_count=max(0, int(view_counts.get(row["work_id"]) or 0)),
                                     work_type=str(row["content_type"] or "illust"),
                                     has_thumbnail_url=self._has_thumbnail_url(row["work_meta"]),
                                     author_name=author_name))
            if include_novel_previews and row['content_type'] == 'novel' and thumbnail is not None:
                previews[artwork.work_id] = thumbnail
        snapshot = LibrarySnapshot(tuple(works), author_capacities=capacity_by_author,author_names=author_names)
        return (snapshot, previews) if include_novel_previews else snapshot

    def library_snapshot_with_previews(self):
        return self.library_snapshot(include_novel_previews=True)

    def _bookmark_rows(self, *, include_local: bool = True, include_remote: bool = True
                       ) -> tuple[list[sqlite3.Row] | None, list[sqlite3.Row]]:
        """One read transaction; remote-only reads do not depend on local markers."""
        with self._lock:
            self._ensure_open()
            self._conn.execute("BEGIN")
            try:
                tables = {row[0] for row in self._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                columns = {row[1] for row in self._conn.execute("PRAGMA table_info(works)")}
                rows = None
                if include_remote and "bookmark_remote_cache" in tables:
                    # Legacy cache has no type/page_count columns. Only a matching,
                    # non-deleted downloaded work can supply that metadata.
                    local_type = ("w.content_type" if "content_type" in columns
                                  else "NULL")
                    local_count = "w.bookmark_count" if "bookmark_count" in columns else "NULL"
                    # Artwork and novel IDs have separate Pixiv namespaces even
                    # when the legacy SQLite table stores both as bare IDs.
                    kind_join = (
                        " AND ((b.is_novel=1 AND w.content_type='novel') OR "
                        "(b.is_novel=0 AND w.content_type!='novel'))"
                        if "content_type" in columns else ""
                    )
                    rows = self._conn.execute(
                        "SELECT b.work_id,b.is_novel,b.title,b.user_id,b.user_name,"
                        "b.tags,b.create_date,b.thumb_url,b.rest_type,b.x_restrict,"
                        f"w.page_count AS local_pages,{local_type} AS local_type,"
                        f"{local_count} AS local_bookmark_count "
                        "FROM bookmark_remote_cache b LEFT JOIN works w "
                        "ON w.work_id=b.work_id AND w.is_deleted=0"
                        + kind_join + " ORDER BY b.rowid"
                    ).fetchall()
                local_rows = []
                if include_local and "is_bookmarked" in columns:
                    local_type = ("w.content_type" if "content_type" in columns
                                  else "NULL")
                    metadata_fields = ','.join(f'w.{name}' if name in columns else f'NULL AS {name}'
                        for name in ('create_date','bookmark_count','x_restrict','ai_type'))
                    local_rows = self._conn.execute(
                        "SELECT w.work_id,w.title,w.page_count,w.tags,w.user_id,f.name AS author_name "
                        + f",{local_type} AS content_type,{metadata_fields} "
                        "FROM works w LEFT JOIN following_users f ON f.user_id=w.user_id "
                        "WHERE w.is_deleted=0 AND w.is_bookmarked=1 ORDER BY w.rowid"
                    ).fetchall()
                viewed_ids=self._history_ids(tables)
                def with_history(records):
                    return [dict(row,_viewed=None if viewed_ids is None else row['work_id'] in viewed_ids) for row in records]
                rows=None if rows is None else with_history(rows)
                local_rows=with_history(local_rows)
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.rollback()
                raise
        return rows, local_rows

    @staticmethod
    def _cache_records(rows: list[sqlite3.Row] | None) -> tuple[RemoteBookmark, ...] | None:
        if rows is None:
            return None
        records: dict[str, RemoteBookmark] = {}
        for row in rows:
            if type(row["is_novel"]) is not int or row["is_novel"] not in (0, 1):
                raise ValueError("invalid cached bookmark kind")
            kind = "novel" if row["is_novel"] else "illustration"
            local_type = row["local_type"]
            illustration_type = {"illust": 0, "manga": 1, "ugoira": 2}.get(local_type, 0)
            pages = row["local_pages"]
            locally_known = (
                kind == "illustration" and local_type in {"illust", "manga", "ugoira"}
                and type(pages) is int and 1 <= pages <= 1000
            )
            if not locally_known:
                pages = 1  # The original cache has no page_count; never infer it.
            try:
                raw_tags = json.loads(row["tags"] or "[]")
            except (ValueError, TypeError, UnicodeError):
                raw_tags = []  # Legacy get_bookmark_remote_cache's documented fallback.
            known_kind = (local_type == "novel" if kind == "novel"
                          else local_type in {"illust", "manga", "ugoira"})
            payload = {
                "id": row["work_id"], "title": row["title"], "user_id": row["user_id"],
                "user_name": row["user_name"], "tags": raw_tags,
                "thumb_url": row["thumb_url"], "create_date": row["create_date"],
                "page_count": pages, "type": illustration_type,
                "x_restrict": (0 if row["x_restrict"] is None else row["x_restrict"]),
                # Without kind metadata a bare-ID match cannot prove identity.
                "bookmark_count": row["local_bookmark_count"] if known_kind else None,
            }
            record = parse_bookmark(payload, kind=kind, visibility=row["rest_type"], legacy_mask=True)
            if record is not None:
                record = replace(record, page_count_known=(kind == "novel" or locally_known), viewed=row.get("_viewed"))
                records.setdefault(record.work_id, record)
        return tuple(records.values())

    def bookmark_records(self) -> tuple[RemoteBookmark, ...] | None:
        """Validated legacy cache records, or None if the cache table is absent.

        A corrupt cache raises; it is never silently published as an empty one.
        URL validation is pure and does not fetch images or contact pixiv.
        """
        rows, _ = self._bookmark_rows(include_local=False)
        return self._cache_records(rows)

    def bookmark_bundle(self) -> tuple[tuple[RemoteBookmark, ...] | None, tuple[Artwork, ...]]:
        """Read remote cache and downloaded flags from one SQLite snapshot.

        A missing remote-cache table produces None; corrupt records propagate
        errors instead of replacing a previously successful cache with empty.
        """
        rows, local_rows = self._bookmark_rows()
        records = self._cache_records(rows)
        return records, self._local_bookmark_artwork(local_rows)

    @classmethod
    def _local_bookmark_artwork(cls, local_rows) -> tuple[Artwork, ...]:
        local = []
        for row in local_rows:
            work_id = row["work_id"]
            if type(work_id) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", work_id):
                continue
            work_id = cls._ui_work_id(work_id, row["content_type"])
            pages = row["page_count"]
            local.append(Artwork(work_id, str(row["title"] or ""),
                                 str(row["author_name"] or row["user_id"] or ""),
                                 page_count=pages if type(pages) is int and pages > 0 else 1,
                                 tags=cls._tags(row["tags"]), **cls._metadata(row,viewed=row.get("_viewed"))))
        return tuple(local)

    def local_bookmark_snapshot(self) -> tuple[Artwork, ...]:
        """Downloaded flags do not depend on a stale or malformed remote cache."""
        _, local_rows = self._bookmark_rows(include_remote=False)
        return self._local_bookmark_artwork(local_rows)

    def bookmark_snapshots(self) -> tuple[tuple[Artwork, ...] | None, tuple[Artwork, ...]]:
        """Legacy UI projection of the same atomic remote/local bundle."""
        records, local = self.bookmark_bundle()
        return (None if records is None else tuple(record.as_artwork() for record in records),
                local)

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._conn.close()

    def __enter__(self):
        self._ensure_open()
        return self

    def __exit__(self, *_):
        self.close()
