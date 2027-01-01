"""Read-only author tiles for the original last_backup history (H01).

Only already-attributed local images may represent an author. The same pinned
catalog supplies both the thumbnail URL and the verified on-disk location;
the history never guesses a missing image or fetches anything from Pixiv.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from heapq import nlargest
from pathlib import Path
import re
from zipfile import BadZipFile, ZipFile

from .library_models import LibrarySnapshot
from .local_media_adapter import ReadonlyLocalMediaCatalog


_AUTHOR_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_STILL_TYPES = frozenset({"illust", "manga", "illustration"})
HISTORY_LIMIT = 60


def backup_time(value: str) -> datetime:
    # Flet writes datetime.now().isoformat() in local time. Both managed
    # receipts and viewer publications carry an explicit UTC offset.
    try:
        return datetime.fromisoformat(value).astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        return datetime.min.replace(tzinfo=timezone.utc)


def _latest_by_author(entries):
    latest = {}
    for aid, saved_at, item in entries:
        stamp = backup_time(saved_at)
        if aid not in latest or stamp > latest[aid][0]:
            latest[aid] = stamp, item
    ids = nlargest(HISTORY_LIMIT, latest, key=lambda aid: (latest[aid][0], aid))
    return tuple(latest[aid][1] for aid in ids)


def recent_rows(*sources):
    """Each source need only contribute its newest 60 distinct authors."""
    return _latest_by_author((row['author_id'], row['saved_at'], row)
                             for rows in sources for row in rows)


def recent_managed_works(snapshot):
    # Use the managed snapshot before composition. A shared work ID can have
    # a different (even newer) last_backup in the old DB.
    return _latest_by_author((work.author_id, work.last_backup, work)
                             for work in snapshot.works if work.last_backup is not None)


def managed_backup_rows(works, images):
    """Use the first visible page in the already verified local catalog."""
    rows, errors = [], []
    for work in works:
        try:
            thumbnail = images.url(work.work_id, 0, 'thumb')
        except (OSError, ValueError, RuntimeError):
            errors.append('unavailable-managed-image')
            continue
        rows.append(dict(author_id=work.author_id, author_name=work.display_author_name,
                         work_id=work.work_id, title=work.artwork.title,
                         saved_at=work.last_backup, thumbnail=thumbnail,
                         catalog_token=images.token))
    return tuple(rows), tuple(errors)


def merge_legacy_rows(rows, snapshot, legacy, images):
    """Rank before skipping missing old images, as in Flet's LIMIT 60."""
    saved = {row['author_id']: row for row in rows}
    available = {row.author_id: row for row in legacy}
    candidates = recent_rows(rows, (
        dict(author_id=author.author_id, saved_at=author.last_backup)
        for author in snapshot.authors))
    result = []
    for candidate in candidates:
        aid = candidate['author_id']
        if candidate is saved.get(aid):
            result.append(candidate)
        elif aid in available:
            row = available[aid]
            result.append(dict(candidate, author_name=row.author_name, thumbnail=row.thumbnail,
                               work_id=row.work_id, legacy=row, images=images))
        elif aid in saved:
            # The old save is newer, but only the managed copy has an image.
            result.append(dict(saved[aid], saved_at=candidate['saved_at']))
    return tuple(result), len(candidates) - len(result)


@dataclass(frozen=True, slots=True)
class LegacyBackupAuthor:
    author_id: str
    author_name: str
    last_backup: str
    title: str
    work_id: str
    page_no: int
    thumbnail: str
    target: Path


def author_storage_target(image_root: Path, author_id: str, source: Path) -> Path | None:
    """Only a matching author folder or its ZIP.

    The source is supplied by PinnedLibraryImages.external_target, which
    validates the work/page identity and guards links and ZIP entries. The
    desktop launcher independently rechecks the final path before opening it.
    """
    root = Path(image_root).absolute()
    source = Path(source).absolute()
    if not _AUTHOR_ID.fullmatch(author_id) or not source.is_relative_to(root):
        return None
    if source.is_file() and source.suffix.lower() == ".zip":
        folder = source.with_suffix("")
        try:
            if (folder.is_dir() and not folder.is_symlink()
                    and not getattr(folder.lstat(), 'st_file_attributes', 0) & 0x400):
                return folder
        except OSError:
            pass
        return source
    if not source.is_file():
        return None
    for parent in source.parents:
        if parent == root:
            break
        if (parent.name.endswith(f"({author_id})")
                and not parent.name.startswith("☆ブックマーク(")):
            return parent
    return None


def _display_name(snapshot: LibrarySnapshot, author_id: str, source: Path,
                  target: Path) -> str:
    registered = snapshot.author_names.get(author_id)
    if registered and registered.strip():
        return registered
    # Original gui.py falls back to the saved author directory/ZIP basename
    # when following_users has no name for this old download.
    store = source.stem if source.suffix.lower() == ".zip" else target.name
    match = re.fullmatch(r"(.*)\(" + re.escape(author_id) + r"\)", store)
    return match.group(1) if match and match.group(1) else f"ユーザー({author_id})"


def _recent_authors(snapshot: LibrarySnapshot):
    return nlargest(
        HISTORY_LIMIT,
        (author for author in snapshot.authors if author.last_backup is not None),
        key=lambda author: (backup_time(author.last_backup), author.author_id),
    )


def backup_history_snapshot(snapshot: LibrarySnapshot) -> LibrarySnapshot:
    """Keep every work of each candidate author for exact media attribution."""
    authors = _recent_authors(snapshot)
    names = snapshot.author_names
    return LibrarySnapshot(
        tuple(work for author in authors for work in author.works),
        author_names={author.author_id: names[author.author_id] for author in authors
                      if author.author_id in names},
    )


def legacy_backup_authors(snapshot: LibrarySnapshot, images, image_root: Path,
                          catalog: ReadonlyLocalMediaCatalog):
    """Original H01: latest non-null backup per author, first 60 candidates.

    A missing/novel-only author consumes its original top-60 slot, but never
    becomes a fabricated tile. Files and archives are only inspected; the
    image catalog performs the expensive safe attribution once off the UI loop.
    """
    if not isinstance(snapshot, LibrarySnapshot):
        raise TypeError("expected library snapshot")
    if not isinstance(catalog, ReadonlyLocalMediaCatalog):
        raise TypeError("expected read-only local media catalog")
    authors = _recent_authors(snapshot)
    # The media catalog has already attributed each filename/ZIP member to an
    # exact work and page (or rejected it as ambiguous). Reuse that single
    # bounded read-only index instead of crawling all author directories twice.
    works_by_id = {work.work_id: work for author in authors for work in author.works
                   if work.work_type in _STILL_TYPES}
    catalog._ensure_index()
    with catalog._lock:
        locations = tuple((key, paths) for key, paths in catalog._locations.items()
                          if key[0] in works_by_id)
        file_mtimes = dict(catalog._file_mtimes)

    zip_dates = {}
    by_author = {author.author_id: [] for author in authors}
    for (work_id, page_no), sources in locations:
        work = works_by_id[work_id]
        for path, member in sources:
            try:
                if member is None:
                    # Checked during this refresh's scan. The selected page
                    # still goes through external_target's checked open.
                    score = (1, file_mtimes[path])
                else:
                    if path not in zip_dates:
                        with catalog._checked_open(path) as file, ZipFile(file) as archive:
                            infos = archive.infolist()
                            if len(infos) > 100_000:
                                raise ValueError("archive member limit exceeded")
                            zip_dates[path] = {
                                info.filename: info.date_time for info in infos
                                if not info.is_dir()}
                    score = (0, zip_dates[path][member])
            except (OSError, ValueError, RuntimeError, BadZipFile, KeyError):
                continue
            by_author[work.author_id].append((score, work.last_backup or "",
                                              work_id, page_no))

    rows = []
    missing = 0
    for author in authors:
        if not _AUTHOR_ID.fullmatch(author.author_id):
            missing += 1
            continue
        # Original Flet H01 uses newest filesystem mtime for folders, or newest
        # ZIP entry date when no folder image exists. Keep its precedence, but
        # require a verified image identity before constructing each tile.
        selected = None
        tried = set()
        for _, _, work_id, page_no in sorted(by_author[author.author_id], reverse=True):
            if (work_id, page_no) in tried:
                continue
            tried.add((work_id, page_no))
            try:
                source = images.external_target(work_id, page_no)
                target = author_storage_target(image_root, author.author_id, source)
                if target is None:
                    continue
                thumbnail = images.url(work_id, page_no, "thumb")
            except (OSError, ValueError, RuntimeError):
                continue
            selected = LegacyBackupAuthor(
                author_id=author.author_id,
                author_name=_display_name(snapshot, author.author_id, Path(source), target),
                last_backup=author.last_backup or "",
                title=works_by_id[work_id].artwork.title,
                work_id=work_id,
                page_no=page_no,
                thumbnail=thumbnail,
                target=target,
            )
            break
        if selected is None:
            missing += 1
        else:
            rows.append(selected)
    return tuple(rows), missing
