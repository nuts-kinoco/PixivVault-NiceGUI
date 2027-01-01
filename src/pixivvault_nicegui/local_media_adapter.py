"""Read-only legacy media from author folders and ZIPs.

Resolve a work ID first. Older title-only names need unique attribution
within the author and the same page-number rules as current names.
"""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict, OrderedDict
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import stat
import zlib
from threading import BoundedSemaphore, Lock, RLock, local
from zipfile import ZipFile, BadZipFile

from PIL import Image, UnidentifiedImageError

from .image_budget import MAX_ORIGINAL_PIXELS as _MAX_PIXELS, DimensionLimit, open_bounded_image, thumbnail_png
from .library_models import LibrarySnapshot
from .media import ImageBlob


_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_IMAGE = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
_COVER_IMAGE = _IMAGE | {".gif"}
_MAX_FILE = 24 * 1024 * 1024
_MAX_MEMBERS = 100_000
_MAX_RATIO = 200
_MAX_FILES = 250_000
_MAX_STORES = 20_000
_DECODE_SLOTS = BoundedSemaphore(min(8, max(4, os.cpu_count() or 4)))
_THUMB_SAMPLE_BYTES = 4096
_INVALID_FILENAME = re.compile(r'[\\/:*?"<>|]+')
_PAGE_SUFFIX = re.compile(r'^(.*)_(\d{1,5})$')
_STORE_AUTHOR_ID = re.compile(r"\(([A-Za-z0-9_-]{1,128})\)\Z")
_DIRECT_AUTHOR_MARKER = re.compile(r"\(([A-Za-z0-9_-]{1,128})\)_")


def _safe_stat(info: os.stat_result) -> bool:
    return not (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400)


def _sample_file_digest(source, size: int) -> str:
    """Bounded head+mid+tail digest to catch same-size/same-mtime edits without full read."""
    hasher = hashlib.blake2b(digest_size=16)
    if size <= _THUMB_SAMPLE_BYTES * 3:
        source.seek(0)
        hasher.update(source.read(size))
    else:
        source.seek(0)
        hasher.update(source.read(_THUMB_SAMPLE_BYTES))
        source.seek((size - _THUMB_SAMPLE_BYTES) // 2)
        hasher.update(source.read(_THUMB_SAMPLE_BYTES))
        source.seek(size - _THUMB_SAMPLE_BYTES)
        hasher.update(source.read(_THUMB_SAMPLE_BYTES))
    return hasher.hexdigest()


class MediaMissing(ValueError):
    pass


class MediaAmbiguous(ValueError):
    pass


class MediaUnavailable(RuntimeError):
    pass


class LegacyRecoveryRequired(MediaUnavailable):
    """A legacy source has an unresolved physical operation."""


def _safe_path_stat(path: Path, root: Path) -> os.stat_result | None:
    if not path.is_relative_to(root):
        return None
    entry = None
    for node in (path, *path.parents):
        if node == root.parent:
            break
        try:
            info = node.lstat()
        except OSError:
            return None
        if not _safe_stat(info):
            return None
        if entry is None:
            entry = info
    return entry


def _safe_file(path: Path, root: Path) -> bool:
    return _safe_path_stat(path, root) is not None


def _safe_entry(name: str) -> bool:
    # PurePosixPath normalizes away '.', so inspect the original components.
    components = name.rstrip("/").split("/")
    return (bool(name) and not name.startswith("/") and "\\" not in name
            and ":" not in name and not name.endswith("//")
            and all(part not in ("", ".", "..") for part in components))


def _saved_title(title: str) -> str:
    """Match the original application's filename sanitization exactly."""
    return _INVALID_FILENAME.sub("_", title)


class ReadonlyLocalMediaCatalog:
    """Identifies exact ID/page still images only; never writes or extracts ZIPs."""

    def __init__(self, image_root: Path, snapshot: LibrarySnapshot, *, capture_file_mtimes=False):
        root = Path(image_root).absolute()
        if not root.is_dir() or root.is_symlink():
            raise ValueError("explicit existing non-symlink image root required")
        self.root = root.resolve()
        self.works = {work.work_id: work for work in snapshot.works}
        self._lock = RLock()
        self._index_lock = Lock()
        self._closed = False
        self._locations: dict[tuple[str, int], tuple[tuple[Path, str | None], ...]] = {}
        self._file_mtimes: dict[Path, int] | None = {} if capture_file_mtimes else None
        self._novel_covers: dict[tuple[str, int], tuple[tuple[Path, str | None], ...]] = {}
        self._failed_authors: set[str] = set()
        self._ambiguous: set[tuple[str, int]] = set()
        self._presence_uncertain_authors: set[str] = set()
        self._indexed = False
        self._indexed_authors: set[str] = set()
        self._discovered_stores: tuple[dict[str, list[Path]], list[Path]] | None = None
        self._active_index_generation: int | None = None
        self._generation = 0
        self._cache: OrderedDict[tuple[str, int, str], ImageBlob] = OrderedDict()
        self._cache_bytes = 0
        self._cache_limit = 32 * 1024 * 1024
        self._shared_cache=None
        self._shared_owner=None
        self._analysis_state = local()

    @contextmanager
    def analysis_checkpoint(self, checkpoint):
        """Optional cancellation for off-UI inference index construction only."""
        previous = getattr(self._analysis_state, 'checkpoint', None)
        def composed():
            if previous is not None:
                previous()
            checkpoint()
        self._analysis_state.checkpoint = composed
        try:
            composed()
            yield
        finally:
            self._analysis_state.checkpoint = previous

    def _analysis_checkpoint(self):
        checkpoint = getattr(self._analysis_state, 'checkpoint', None)
        if checkpoint is not None:
            checkpoint()

    def configure_cache(self, shared_cache):
        """Bind one application-owned aggregate cache before publication."""
        with self._lock:
            if self._closed: raise RuntimeError("image catalog closed")
            if self._shared_owner is shared_cache: return
            if self._shared_cache is not None: self._shared_cache.close()
            self._cache.clear()
            if hasattr(self,"_bytes"):self._bytes=0
            if hasattr(self,"_cache_bytes"):self._cache_bytes=0
            self._shared_owner=shared_cache
            self._shared_cache=shared_cache.namespace()

    @contextmanager
    def _checked_open(self, path: Path):
        """Check the opened file's identity, including after the read.

        Path checks alone leave a window where an entry can be replaced with a
        symlink or junction. Verification against the open handle fails closed.
        """
        if not _safe_file(path, self.root):
            raise MediaUnavailable("media path changed")
        with path.open("rb") as source:
            before = os.fstat(source.fileno())
            before_key = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)

            def unchanged() -> bool:
                current = _safe_path_stat(path, self.root)
                if current is None:
                    return False
                resolved = path.resolve(strict=True)
                if not resolved.is_relative_to(self.root):
                    return False
                opened = os.fstat(source.fileno())
                return ((current.st_dev, current.st_ino, current.st_size,
                         current.st_mtime_ns) ==
                        (opened.st_dev, opened.st_ino, opened.st_size,
                         opened.st_mtime_ns) ==
                        before_key)

            if not unchanged():
                raise MediaUnavailable("media path changed")
            yield source
            if not unchanged():
                raise MediaUnavailable("media changed during read")

    def _discover_stores(self) -> tuple[dict[str, list[Path]], list[Path]]:
        """Scan each storage parent only once, regardless of author count."""
        stores: dict[str, list[Path]] = defaultdict(list)
        wrappers: list[Path] = []
        count = 0
        if not _safe_file(self.root, self.root):
            return stores, wrappers

        def scan_parent(parent: Path, depth: int) -> None:
            nonlocal count
            with os.scandir(parent) as entries:
                for entry in entries:
                    self._analysis_checkpoint()
                    count += 1
                    if count > _MAX_STORES:
                        raise MediaUnavailable("too many storage entries")
                    name = entry.name
                    wrapper = name.startswith("☆ブックマーク(")
                    is_zip = name.lower().endswith(".zip")
                    match = _STORE_AUTHOR_ID.search(name[:-4] if is_zip else name)
                    try:
                        if not wrapper and match is None and (
                                depth == 2 or not entry.is_dir(follow_symlinks=False)):
                            continue
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if not _safe_stat(info):
                        continue
                    node = Path(entry.path)
                    is_dir = stat.S_ISDIR(info.st_mode)
                    if is_dir and wrapper:
                        wrappers.append(node)
                    elif match and (is_dir or (is_zip and stat.S_ISREG(info.st_mode))):
                        stores[match.group(1)].append(node)
                        continue
                    if is_dir and depth < 2 and _safe_file(node, self.root):
                        try:
                            scan_parent(node, depth + 1)
                        except OSError:
                            continue

        scan_parent(self.root, 0)
        for author, paths in stores.items():
            depth = min(len(path.relative_to(self.root).parts) for path in paths)
            # An explicitly selected author store takes priority over a copy
            # in an archive container. Same-depth conflicts stay ambiguous.
            stores[author] = [path for path in paths if len(path.relative_to(self.root).parts) == depth]
        return stores, wrappers

    @staticmethod
    def _page_for(name: str, work) -> int | None:
        path = PurePosixPath(name)
        if path.suffix.lower() not in _IMAGE:
            return None
        work_id = work.work_id
        displayed_pages = work.page_count
        # Folder form: title(work_id)/<work_id>_p0.jpg (zero-based).
        if len(path.parts) >= 2 and path.parts[-2].endswith(f"({work_id})"):
            match = re.fullmatch(re.escape(work_id) + r"_p(\d+)(?:_.*)?", path.stem)
            if match:
                if len(match.group(1)) > 5:
                    return None
                number = int(match.group(1))
                return number if number < displayed_pages else None
        # Flat current form: title(work_id)_1.jpg (one-based).
        head, marker, tail = path.stem.rpartition(f"({work_id})")
        match = (re.fullmatch(r"(?:_(\d+))?", tail)
                 if marker and re.fullmatch(r".+", head) else None)
        if match:
            if match.group(1) is not None and len(match.group(1)) > 5:
                return None
            suffix = match.group(1)
            if suffix is None:
                return 0
            if displayed_pages == 1 and work.page_count_known:
                # Only a title literally ending in _N can create a suffixed
                # single-page filename. Never guess from page-count alone.
                title = _saved_title(work.artwork.title)
                number_title = _PAGE_SUFFIX.fullmatch(title)
                if (number_title is not None and
                        path.stem == f"{number_title.group(1)}({work_id})_{number_title.group(2)}"):
                    return 0
            number = int(suffix) - 1
            return number if 0 <= number < displayed_pages else None
        return None

    @staticmethod
    def _legacy_pages(name: str, titles: dict, ordered_titles: tuple[str, ...]) -> tuple[tuple[str, int], ...]:
        """Resolve ID-less old names only when no alternative attribution exists."""
        path = PurePosixPath(name)
        if len(path.parts) != 1 or path.suffix.lower() not in _IMAGE:
            return ()
        stem = path.stem
        if re.search(r"\([A-Za-z0-9_-]{1,128}\)(?:_\d+)?$", stem):
            return ()
        def match_title(head):
            if head in titles:
                return titles[head]
            if len(head) < 10:
                return None
            index = bisect_left(ordered_titles, head)
            if index == len(ordered_titles) or not ordered_titles[index].startswith(head):
                return None
            if index + 1 < len(ordered_titles) and ordered_titles[index + 1].startswith(head):
                return None
            return titles[ordered_titles[index]]

        matches = set()
        exact = match_title(stem)
        if exact is not None and exact.page_count == 1 and (
                exact.page_count_known or _PAGE_SUFFIX.fullmatch(stem) is None):
            matches.add((exact.work_id, 0))
        suffix = _PAGE_SUFFIX.fullmatch(stem)
        if suffix is not None:
            work = match_title(suffix.group(1))
            if work is not None:
                number = int(suffix.group(2)) - 1
                if 0 <= number < work.page_count and (
                        work.page_count_known and work.page_count > 1 or
                        not work.page_count_known and number == 0):
                    matches.add((work.work_id, number))
        return tuple(sorted(matches))

    @staticmethod
    def _id_from_name(name: str) -> str | None:
        path = PurePosixPath(name)
        # An ID on the image itself takes precedence over an outer folder ID.
        for stem in (path.stem, (path.parts[-2] if len(path.parts) > 1 else "")):
            match = re.search(r"\(([A-Za-z0-9_-]{1,128})\)(?:_\d+)?$", stem)
            if match:
                return match.group(1)
        return None

    def _index(self, works) -> tuple[dict, set, set, set, dict, dict | None]:
        locations = defaultdict(list)
        covers = defaultdict(list)
        file_mtimes = {} if self._file_mtimes is not None else None
        failed_authors: set[str] = set()
        ambiguous: set[tuple[str, int]] = set()
        uncertain_authors: set[str] = set()
        grouped = defaultdict(dict)
        novels = defaultdict(dict)
        title_indexes = {}
        examined = 0
        stores_by_author, wrappers = self._discover_stores_cached()
        for work in works.values():
            if work.work_type not in {"ugoira", "novel"}:
                grouped[work.author_id][work.work_id] = work
            elif work.work_type == "novel":
                raw_id = work.work_id.removeprefix("novel:")
                if _ID.fullmatch(raw_id):
                    novels[work.author_id][raw_id] = work.work_id
                    grouped.setdefault(work.author_id, {})
        for author_id, author_works in grouped.items():
            by_title = defaultdict(list)
            self._analysis_checkpoint()
            for work in author_works.values():
                by_title[_saved_title(work.artwork.title)].append(work)
            titles = {title: items[0] if len(items) == 1 else None
                      for title, items in by_title.items() if title}
            title_indexes[author_id] = titles, tuple(sorted(titles))

        def append(location: tuple[Path, str | None], matches, mtime=None) -> None:
            matches = tuple(matches)
            if matches and mtime is not None and file_mtimes is not None:
                file_mtimes[location[0]] = mtime
            if len(matches) > 1:
                ambiguous.update(matches)
            for key in matches:
                if location not in locations[key]:
                    locations[key].append(location)

        def resolve(name: str, author_id: str, author_works: dict, titles: dict):
            embedded_id = self._id_from_name(name)
            if embedded_id is not None:
                work = author_works.get(embedded_id)
                if work is None:
                    return ()
                page = self._page_for(name, work)
                if page is None and PurePosixPath(name).suffix.lower() in _IMAGE:
                    # An identified but unsupported legacy page name is not
                    # proof the work is absent: its page index is uncertain.
                    uncertain_authors.add(author_id)
                return () if page is None else ((work.work_id, page),)
            matches = self._legacy_pages(name, *titles)
            if PurePosixPath(name).suffix.lower() in _IMAGE and len(matches) != 1:
                # A legacy name may belong to a same-title work even when
                # the viewer intentionally has no safe attribution for it.
                uncertain_authors.add(author_id)
            return matches

        for author_id, author_works in grouped.items():
            for store in stores_by_author.get(author_id, ()):
                self._analysis_checkpoint()
                if store.suffix.lower() == ".zip":
                    if not author_works:
                        continue
                    try:
                        with self._checked_open(store) as source, ZipFile(source) as archive:
                            infos = archive.infolist()
                            if len(infos) > _MAX_MEMBERS:
                                raise MediaUnavailable("archive too large")
                            names = set()
                            for info in infos:
                                self._analysis_checkpoint()
                                examined += 1
                                if examined > _MAX_FILES:
                                    raise MediaUnavailable("too many media entries")
                                if (len(info.filename) > 4096 or
                                    not _safe_entry(info.filename) or
                                    info.filename in names or
                                    stat.S_IFMT(info.external_attr >> 16) == stat.S_IFLNK):
                                    raise MediaUnavailable("unsafe archive entry")
                                names.add(info.filename)
                                if (info.file_size > _MAX_FILE or
                                    (info.file_size and info.compress_size == 0) or
                                    (info.compress_size and info.file_size / info.compress_size > _MAX_RATIO)):
                                    raise MediaUnavailable("archive entry exceeds limits")
                                if not info.is_dir():
                                    append((store, info.filename), resolve(
                                        info.filename, author_id, author_works, title_indexes[author_id]))
                    except (BadZipFile, MediaUnavailable, OSError, ValueError, RuntimeError,
                            NotImplementedError, zlib.error):
                        failed_authors.add(author_id)
                        continue
                else:
                    if not _safe_file(store, self.root):
                        continue
                    stack: list[tuple[Path, str]] = [(store, "")]
                    while stack:
                        current_dir, prefix = stack.pop()
                        try:
                            with os.scandir(current_dir) as entries:
                                for entry in entries:
                                    self._analysis_checkpoint()
                                    examined += 1
                                    if examined > _MAX_FILES:
                                        raise MediaUnavailable("too many media entries")
                                    try:
                                        info = entry.stat(follow_symlinks=False)
                                    except OSError:
                                        continue
                                    if not _safe_stat(info):
                                        continue
                                    rel_name = f"{prefix}/{entry.name}" if prefix else entry.name
                                    if stat.S_ISDIR(info.st_mode):
                                        stack.append((Path(entry.path), rel_name))
                                        continue
                                    if not stat.S_ISREG(info.st_mode):
                                        continue
                                    path = Path(entry.path)
                                    if path.suffix.lower() in _COVER_IMAGE and path.stem.startswith("cover_"):
                                        novel_id = novels[author_id].get(path.stem[6:])
                                        if novel_id is not None:
                                            covers[(novel_id, 0)].append((path, None))
                                    append((path, None), resolve(rel_name, author_id, author_works,
                                                                 title_indexes[author_id]), info.st_mtime_ns)
                        except OSError:
                            continue
        # Legacy direct bookmark placement: ☆ブックマーク(owner)/作者(uid)_題名(workid)_N.png
        for wrapper in wrappers:
            if not _safe_file(wrapper, self.root):
                continue
            try:
                with os.scandir(wrapper) as entries:
                    for entry in entries:
                        self._analysis_checkpoint()
                        examined += 1
                        if examined > _MAX_FILES:
                            raise MediaUnavailable("too many media entries")
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if not _safe_stat(info) or not stat.S_ISREG(info.st_mode):
                            continue
                        path = Path(entry.path)
                        # Parse the embedded author ID once per possible marker rather
                        # than searching every author for every direct-mode image.
                        for match in _DIRECT_AUTHOR_MARKER.finditer(path.stem):
                            author_id = match.group(1)
                            author_works = grouped.get(author_id)
                            if not author_works or match.start() == 0:
                                continue
                            suffix_name = path.stem[match.end():] + path.suffix
                            append((path, None), resolve(suffix_name, author_id, author_works,
                                                         title_indexes[author_id]), info.st_mtime_ns)
            except OSError:
                continue
        return ({key: tuple(items) for key, items in locations.items()},
                failed_authors, ambiguous, uncertain_authors,
                {key: tuple(items) for key, items in covers.items()}, file_mtimes)

    def _discover_stores_cached(self) -> tuple[dict[str, list[Path]], list[Path]]:
        generation = self._active_index_generation
        with self._lock:
            if self._closed or (generation is not None and self._generation != generation):
                raise MediaUnavailable("obsolete library index")
            cached = self._discovered_stores
            if cached is not None:
                return cached
        discovered = self._discover_stores()
        with self._lock:
            if self._closed or (generation is not None and self._generation != generation):
                raise MediaUnavailable("obsolete library index")
            self._discovered_stores = discovered
            return discovered

    def _ensure_index(self, author_id: str | None = None) -> None:
        self._analysis_checkpoint()
        with self._lock:
            if self._closed:
                raise MediaUnavailable("catalog closed")
            if self._indexed or (author_id is not None and author_id in self._indexed_authors):
                return
        # Exclusive construction, but never hold the UI-facing catalog lock
        # while scanning the filesystem or ZIP central directories.
        while not self._index_lock.acquire(timeout=0.1):
            self._analysis_checkpoint()
        try:
            with self._lock:
                if self._closed:
                    raise MediaUnavailable("catalog closed")
                if self._indexed or (author_id is not None and author_id in self._indexed_authors):
                    return
                generation = self._generation
                if author_id is not None:
                    works = {wid: w for wid, w in self.works.items() if w.author_id == author_id}
                else:
                    works = {wid: w for wid, w in self.works.items()
                             if w.author_id not in self._indexed_authors}
            self._active_index_generation = generation
            try:
                locations, failures, ambiguous, uncertain_authors, covers, file_mtimes = self._index(works)
            finally:
                self._active_index_generation = None
            self._analysis_checkpoint()
            with self._lock:
                if self._closed or self._generation != generation:
                    raise MediaUnavailable("obsolete library index")
                self._locations.update(locations)
                if self._file_mtimes is not None:
                    self._file_mtimes.update(file_mtimes)
                self._novel_covers.update(covers)
                self._failed_authors.update(failures)
                self._ambiguous.update(ambiguous)
                self._presence_uncertain_authors.update(uncertain_authors)
                if author_id is not None:
                    self._indexed_authors.add(author_id)
                else:
                    self._indexed_authors.update(w.author_id for w in works.values())
                    self._indexed = True
        finally:
            self._index_lock.release()

    def inspect_presence(self, work_id: str) -> bool | None:
        """Read-only, conservative proof of all local pages for one known work.

        None means neither presence nor absence is proved. The author's other
        unambiguous media must establish that the selected storage location is
        populated before missing pages can be reported as absent.
        """
        with self._lock:
            if self._closed:
                raise MediaUnavailable("catalog closed")
            if type(work_id) is not str or not _ID.fullmatch(work_id):
                raise MediaMissing("invalid work ID")
            work = self.works.get(work_id)
            if work is None or work.work_type in {"ugoira", "novel"}:
                return None
            if not work.page_count_known or not work.author_id:
                return None
            author_id = work.author_id
        self._ensure_index(author_id)
        with self._lock:
            if self._closed:
                raise MediaUnavailable("catalog closed")
            work = self.works.get(work_id)
            if (work is None or work.work_type in {"ugoira", "novel"}
                    or not work.page_count_known or not work.author_id
                    or work.author_id in self._failed_authors):
                return None

            def confirmed(key: tuple[str, int]) -> bool | None:
                if key in self._ambiguous:
                    return None
                if not self._locations.get(key):
                    return False
                try:
                    path, member = self._source(*key, "view")
                    if not _safe_file(path, self.root) or not path.is_file():
                        return None
                    if member is not None:
                        # Check only the ZIP directory; never read/decode pixels.
                        with self._checked_open(path) as opened, ZipFile(opened) as archive:
                            if archive.getinfo(member).is_dir():
                                return None
                    return True
                except (MediaMissing, MediaAmbiguous, MediaUnavailable,
                        OSError, ValueError, BadZipFile, KeyError, RuntimeError):
                    return None

            keys = tuple((work_id, page) for page in range(work.page_count))
            statuses = tuple(confirmed(key) for key in keys)
            if any(status is None for status in statuses):
                return None
            if all(status is True for status in statuses):
                return True
            # Unattributed old names could be missing pages; only a fully
            # identified author inventory can establish definite absence.
            if work.author_id in self._presence_uncertain_authors:
                return None
            for key in self._locations:
                other = self.works.get(key[0])
                if (other is not None and other.author_id == work.author_id
                        and confirmed(key) is True):
                    return False
            return None

    def _source(self, work_id: str, page_no: int, variant: str):
        if self._closed:
            raise MediaUnavailable("catalog closed")
        work = self.works.get(work_id)
        valid_id = _ID.fullmatch(work_id.removeprefix("novel:")) if isinstance(work_id, str) else False
        if (work is None or not valid_id or
            type(page_no) is not int or not 0 <= page_no < work.page_count or
            variant not in {"thumb", "cover", "view", "original"}):
            raise MediaMissing("image not found")
        if work.work_type == "novel":
            if variant not in {"thumb", "cover"} or page_no != 0:
                raise MediaMissing("unsupported media type")
            choices = self._novel_covers.get((work_id, 0), ())
            if not choices:
                raise MediaMissing("image not found")
            if len(choices) != 1:
                raise MediaAmbiguous("multiple novel covers")
            return choices[0]
        if work.work_type == "ugoira":
            raise MediaMissing("unsupported media type")
        if variant == "cover":
            raise MediaMissing("unsupported media type")
        if not self._indexed and work.author_id not in self._indexed_authors:
            raise MediaUnavailable("library index not yet prepared")
        if work.author_id in self._failed_authors:
            raise MediaUnavailable("author storage unreadable")
        if (work_id, page_no) in self._ambiguous:
            raise MediaAmbiguous("legacy filename belongs to multiple works")
        choices = self._locations.get((work_id, page_no), ())
        if not choices:
            raise MediaMissing("image not found")
        if len(choices) != 1:
            # The original app hardlinks master files into its bookmark tree.
            # Two paths to the *same inode* are one image, not ambiguity.
            try:
                identities = [(p.stat().st_dev, p.stat().st_ino, p.stat().st_size)
                              for p, member in choices if member is None and _safe_file(p, self.root)]
            except OSError as exc:
                raise MediaUnavailable("media changed during lookup") from exc
            if len(identities) != len(choices) or len(set(identities)) != 1:
                raise MediaAmbiguous("multiple images for same work/page")
        return choices[0]

    def analysis_source_identity(self, work_id, page_no=0):
        """Fresh identity for an inference input; never uses the display cache.

        A ZIP/member is identified by the checked archive handle and its central
        directory entry. A changed file, archive or mapping invalidates a saved
        inference proof, including after a source is removed or quarantined.
        The caller stores a digest, never the private locator itself.
        """
        self.url(work_id, page_no, 'original')
        with self._lock:
            work = self.works.get(work_id)
            author_id = work.author_id if work is not None else None
        self._ensure_index(author_id)
        with self._lock:
            path, member = self._source(work_id, page_no, 'original')
            generation = self._generation
        with self._checked_open(path) as source:
            info = os.fstat(source.fileno())
            entry = None
            if member is not None:
                with ZipFile(source) as archive:
                    item = archive.getinfo(member)
                    if (not _safe_entry(item.filename) or item.is_dir()
                            or item.file_size > _MAX_FILE
                            or (item.file_size and item.compress_size == 0)
                            or (item.compress_size and item.file_size / item.compress_size > _MAX_RATIO)
                            or stat.S_IFMT(item.external_attr >> 16) == stat.S_IFLNK):
                        raise MediaUnavailable('unsafe analysis archive member')
                    entry = (member, item.CRC, item.file_size, item.compress_size, item.header_offset)
            elif info.st_size > _MAX_FILE:
                raise MediaUnavailable('analysis image exceeds limits')
        with self._lock:
            if self._closed or generation != self._generation:
                raise MediaUnavailable('analysis source changed')
        return (str(self.root), str(path.relative_to(self.root)), info.st_dev,
                info.st_ino, info.st_size, info.st_mtime_ns, entry)

    def external_target(self, work_id, page_no=0):
        """Resolve only indexed saved content; ZIP stays an archive, never extracted."""
        self.url(work_id,page_no,'view')
        with self._lock:
            work = self.works.get(work_id)
            author_id = work.author_id if work is not None else None
        self._ensure_index(author_id)
        with self._lock:
            path,member=self._source(work_id,page_no,'view')
            generation=self._generation
        with self._checked_open(path) as source:
            if member is not None:
                with ZipFile(source) as archive:
                    info=archive.getinfo(member)
                    if not _safe_entry(info.filename) or info.is_dir():raise MediaUnavailable('saved archive changed')
        with self._lock:
            if self._closed or generation!=self._generation:raise MediaUnavailable('saved snapshot changed')
        return path

    def url(self, work_id: str, page_no: int = 0, variant: str = "view") -> str:
        with self._lock:
            if self._closed:
                raise MediaUnavailable("catalog closed")
            work = self.works.get(work_id)
            if (work is None or not isinstance(work_id, str) or not _ID.fullmatch(work_id.removeprefix("novel:")) or type(page_no) is not int
                    or not 0 <= page_no < work.page_count or variant not in {"thumb", "cover", "view", "original"}):
                raise MediaMissing("image not found")
            if work.work_type == 'novel' and (variant not in {'thumb', 'cover'} or page_no != 0):
                raise MediaMissing("unsupported media type")
            if work.work_type != 'novel' and variant == 'cover':
                raise MediaMissing("unsupported media type")
            return f"/media/{work_id}/{page_no}/{variant}.png"

    def supports_novel_cover(self, work_id):
        with self._lock:
            work = self.works.get(work_id)
            return not self._closed and work is not None and work.work_type == 'novel'

    def supports_original(self, work_id: str) -> bool:
        with self._lock:
            work=self.works.get(work_id)
            return (not self._closed and work is not None and
                    work.work_type not in {'novel','ugoira'})

    @staticmethod
    def _regular_thumb_disk_key(work_id: str, page_no: int, source, info: os.stat_result) -> str:
        sample = _sample_file_digest(source, info.st_size)
        return (
            f"local-thumbnail-v2:{work_id}:{page_no}:file:"
            f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}:{sample}"
        )

    @staticmethod
    def _zip_thumb_disk_key(work_id: str, page_no: int, source, info) -> str:
        st = os.fstat(source.fileno())
        return (
            f"local-thumbnail-v2:{work_id}:{page_no}:zip:"
            f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}:"
            f"{info.CRC}:{info.file_size}:{info.compress_size}:{info.header_offset}"
        )

    def _read_thumbnail_source(
        self, work_id: str, page_no: int, path: Path, member: str | None,
        key: tuple[str, int, str], request_cache, cache_generation,
        generation: int, *, disk_enabled: bool,
    ) -> tuple[bytes | None, ImageBlob | None, str | None]:
        with self._checked_open(path) as source:
            if member is None:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
                    raise MediaUnavailable("media source unavailable")
                if info.st_size > _MAX_FILE:
                    raise MediaUnavailable("image exceeds limits")
                if disk_enabled:
                    disk_key = self._regular_thumb_disk_key(work_id, page_no, source, info)
                    cached = request_cache.get(key, disk_key=disk_key, generation=cache_generation)
                    if cached is not None:
                        return None, cached, disk_key
                    with self._lock:
                        if self._closed or generation != self._generation:
                            raise MediaUnavailable("obsolete image request")
                else:
                    disk_key = None
                source.seek(0)
                data = source.read(info.st_size + 1)
            else:
                with ZipFile(source) as archive:
                    info = archive.getinfo(member)
                    if (not _safe_entry(info.filename) or info.is_dir() or
                            info.file_size <= 0 or info.file_size > _MAX_FILE or
                            (info.file_size and info.compress_size == 0) or
                            (info.compress_size and info.file_size / info.compress_size > _MAX_RATIO) or
                            stat.S_IFMT(info.external_attr >> 16) == stat.S_IFLNK):
                        raise MediaUnavailable("unsafe archive member")
                    if disk_enabled:
                        disk_key = self._zip_thumb_disk_key(work_id, page_no, source, info)
                        cached = request_cache.get(key, disk_key=disk_key, generation=cache_generation)
                        if cached is not None:
                            return None, cached, disk_key
                        with self._lock:
                            if self._closed or generation != self._generation:
                                raise MediaUnavailable("obsolete image request")
                    else:
                        disk_key = None
                    with archive.open(info) as stream:
                        data = stream.read(info.file_size + 1)
                    if len(data) > info.file_size:
                        raise MediaUnavailable("archive entry exceeds limits")
        if len(data) > _MAX_FILE:
            raise MediaUnavailable("image exceeds limits")
        return data, None, disk_key

    def _read_source_bytes(self, path, member, *, with_token=True):
        with self._checked_open(path) as source:
            source_token = (self._open_image_token(source, path, member)
                            if with_token else None)
            if member is None:
                size = source.seek(0, 2)
                if size > _MAX_FILE:
                    raise MediaUnavailable("image exceeds limits")
                source.seek(0)
                data = source.read(size + 1)
            else:
                with ZipFile(source) as archive:
                    info = archive.getinfo(member)
                    if (not _safe_entry(info.filename) or info.is_dir() or
                            info.file_size > _MAX_FILE or
                            (info.file_size and info.compress_size == 0) or
                            (info.compress_size and info.file_size / info.compress_size > _MAX_RATIO) or
                            stat.S_IFMT(info.external_attr >> 16) == stat.S_IFLNK):
                        raise MediaUnavailable("unsafe archive member")
                    with archive.open(info) as stream:
                        data = stream.read(info.file_size + 1)
                    if len(data) > info.file_size:
                        raise MediaUnavailable("archive entry exceeds limits")
        if len(data) > _MAX_FILE:
            raise MediaUnavailable("image exceeds limits")
        return data, source_token

    def reading_content_etag(self, work_id, page_no):
        """Hash one attributed page without delaying its request for a decode."""
        self.url(work_id, page_no, 'view')
        with self._lock:
            work = self.works[work_id]
        self._ensure_index(work.author_id)
        with self._lock:
            try:
                path, member = self._source(work_id, page_no, 'view')
            except MediaAmbiguous:
                return None  # The normal reader also compares duplicate files.
            generation = self._generation
        data, _ = self._read_source_bytes(path, member)
        with self._lock:
            if self._closed or generation != self._generation:
                raise MediaUnavailable('obsolete reading identity')
        if data.startswith(b'BM'):
            # BMP progress refers to the lossless PNG served by the viewer.
            # Reuse the bytes just read, keeping its conversion requirement.
            from .image_original import verified_view_blob
            with _DECODE_SLOTS:
                return verified_view_blob(data, allow_bmp=True, max_pixels=_MAX_PIXELS).etag
        return '"' + hashlib.sha256(data).hexdigest() + '"'

    def get(self, work_id: str, page_no: int = 0, variant: str = "view", *, _fresh=False, _verified_etag=None) -> ImageBlob:
        # Reject invalid requests before any expensive filesystem scan.
        with self._lock:
            if self._closed:
                raise MediaUnavailable("catalog closed")
            work = self.works.get(work_id)
            if (work is None or not isinstance(work_id, str) or not _ID.fullmatch(work_id.removeprefix("novel:"))
                    or type(page_no) is not int or not 0 <= page_no < work.page_count
                    or variant not in {"thumb", "cover", "view", "original"}
                    or work.work_type == "ugoira"
                    or (work.work_type == "novel" and (variant not in {"thumb", "cover"} or page_no != 0))
                    or (work.work_type != "novel" and variant == "cover")):
                raise MediaMissing("image not found")
            author_id = work.author_id
            request_cache = self._shared_cache
            cache_generation = request_cache.generation if request_cache is not None else None
        self._ensure_index(author_id)
        with self._lock:
            key = (work_id, page_no, variant)
            if self._closed:
                raise MediaUnavailable("catalog closed")
            if not _fresh and request_cache is not None:
                cached=request_cache.get(key,generation=cache_generation)
                if cached is not None:return cached
            elif not _fresh and key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
            copy_path = None
            try:
                path, member = self._source(work_id, page_no, variant)
            except MediaAmbiguous:
                # Two regular files with the same explicit attribution can
                # render the same page once their contents have been compared.
                page_key = (work_id, page_no)
                choices = self._locations.get(page_key, ())
                if (variant not in {'thumb', 'view'} or page_key in self._ambiguous
                        or len(choices) != 2 or any(
                            entry is not None or self._id_from_name(p.name) != work_id
                            for p, entry in choices)):
                    raise
                (path, member), (copy_path, _) = choices
            generation = self._generation
        # I/O and decoding are deliberately outside the catalog lock: concurrent
        # requests for different pages must not serialize behind a large image.
        from_disk = False
        try:
            with self._lock:
                if self._closed or generation != self._generation:
                    raise MediaUnavailable("obsolete image request")
            is_thumb = variant in {"thumb", "cover"}
            disk_enabled = (
                is_thumb and not _fresh and request_cache is not None
                and (not hasattr(request_cache, "owner") or request_cache.owner.disk is not None)
            )
            if is_thumb and copy_path is None:
                data, cached, disk_key = self._read_thumbnail_source(
                    work_id, page_no, path, member, key, request_cache,
                    cache_generation, generation, disk_enabled=disk_enabled,
                )
                source_token = None
            else:
                data, source_token = self._read_source_bytes(
                    path, member, with_token=variant in ('view', 'original'))
                if copy_path is not None:
                    with self._checked_open(copy_path) as copy:
                        if copy.read(len(data) + 1) != data:
                            raise MediaAmbiguous("multiple images for same work/page")
                disk_key = (
                    f"local-thumbnail-v2:{work_id}:{page_no}:dup:"
                    f"{hashlib.blake2b(data, digest_size=16).hexdigest()}"
                ) if disk_enabled else None
                cached = (
                    request_cache.get(key, disk_key=disk_key, generation=cache_generation)
                    if disk_enabled and disk_key is not None else None
                )
            if cached is not None:
                from_disk = True
                blob = cached
                png = cached.data
            elif variant in ('view', 'original'):
                # Serve verified browser-safe source bytes directly (BMP is
                # losslessly converted to PNG) without destructive downscaling
                # or expensive PNG re-encoding.
                from .image_original import verified_original_blob, verified_view_blob
                verified_digest = None
                if variant == 'view' and _verified_etag is not None and not data.startswith(b'BM'):
                    verified_digest = hashlib.sha256(data).hexdigest()
                    if '"' + verified_digest + '"' != _verified_etag:
                        raise MediaUnavailable('confirmed reading content changed')

                try:
                    if variant == 'view':
                        with _DECODE_SLOTS:
                            with self._lock:
                                if self._closed or generation != self._generation:
                                    raise MediaUnavailable("obsolete image request")
                            blob = verified_view_blob(data, allow_bmp=True, max_pixels=_MAX_PIXELS,
                                                      known_sha256=verified_digest,
                                                      already_decoded=verified_digest is not None)
                    else:
                        blob = verified_original_blob(data, max_pixels=_MAX_PIXELS)
                except ValueError as exc:
                    if "dimension" in str(exc):
                        raise MediaUnavailable("image dimension limit") from exc
                    raise
                blob = ImageBlob(blob.data, blob.media_type, blob.etag, source_token)
                png = blob.data
            else:
                # Bound concurrent full-pixel thumbnail decoders across clients.
                with _DECODE_SLOTS:
                    with self._lock:
                        if self._closed or generation != self._generation:
                            raise MediaUnavailable("obsolete image request")
                    with open_bounded_image(data, max_pixels=_MAX_PIXELS) as img:
                        png = thumbnail_png(img)
                blob = ImageBlob(png, "image/png", '"' + hashlib.sha256(png).hexdigest() + '"')
        except MediaAmbiguous:
            raise
        except DimensionLimit as exc:
            raise MediaUnavailable("image dimension limit") from exc
        except (OSError, BadZipFile, UnidentifiedImageError, Image.DecompressionBombError,
                ValueError, KeyError, NotImplementedError, zlib.error) as exc:
            raise MediaUnavailable("media read failed") from exc
        with self._lock:
            if self._closed or generation != self._generation:
                raise MediaUnavailable("obsolete image request")
            if _fresh or from_disk:
                return blob
            # Two requests may have decoded the same key while the lock was
            # released. Reuse the winner and account for its bytes only once.
            if request_cache is not None:
                cached=request_cache.get(key,generation=cache_generation)
                if cached is not None:return cached
            elif key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
            if self._shared_cache is not None:
                if self._shared_cache is request_cache:
                    request_cache.put(key,blob,disk_key=disk_key,generation=cache_generation)
                return blob
            if len(png) <= self._cache_limit:
                while self._cache and self._cache_bytes + len(png) > self._cache_limit:
                    _, oldest = self._cache.popitem(last=False)
                    self._cache_bytes -= len(oldest.data)
                self._cache[key] = blob
                self._cache_bytes += len(png)
            return blob

    def image_token(self, work_id, page_no=0, variant='view'):
        with self._lock:
            work = self.works.get(work_id)
            author_id = work.author_id if work is not None else None
        self._ensure_index(author_id)
        with self._lock:
            path, member = self._source(work_id, page_no, variant)
        return self._image_path_token(path, member)

    def _image_path_token(self, path, member):
        # Check readability and identity without reading image or ZIP data.
        with self._checked_open(path) as source:
            return self._open_image_token(source, path, member)

    @staticmethod
    def _open_image_token(source, path, member):
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or not info.st_size:
            raise MediaUnavailable("media source unavailable")
        return (str(path), member, info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)

    def get_verified_view(self, work_id, page_no, etag):
        return self.get(work_id, page_no, 'view', _verified_etag=etag)

    def get_fresh(self, work_id, page_no=0, variant='view'):
        return self.get(work_id, page_no, variant, _fresh=True)

    def peek(self, work_id: str, page_no: int, variant: str, *, promote=True):
        """Cached metadata only; a speculative probe need not touch recency."""
        key = (work_id, page_no, variant)
        with self._lock:
            if self._closed:
                raise MediaUnavailable("catalog closed")
            if self._shared_cache is None:
                return self._cache.get(key)
            if not promote:
                return self._shared_cache.peek_memory(key)
            return self._shared_cache.get(key)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._shared_cache is not None:self._shared_cache.close()
            self._locations.clear()
            if self._file_mtimes is not None:
                self._file_mtimes.clear()
            self._novel_covers.clear()
            self._failed_authors.clear()
            self._ambiguous.clear()
            self._presence_uncertain_authors.clear()
            self._indexed_authors.clear()
            self._discovered_stores = None
            self._cache.clear()
            self._cache_bytes = 0
            if self._shared_cache is not None:self._shared_cache.clear()
            self._generation += 1

    def replace_snapshot(self, snapshot: LibrarySnapshot) -> None:
        """Invalidate completed index; future requests use the new DB identity set."""
        with self._lock:
            if self._closed:
                raise MediaUnavailable("catalog closed")
            self.works = {work.work_id: work for work in snapshot.works}
            self._locations.clear()
            if self._file_mtimes is not None:
                self._file_mtimes.clear()
            self._novel_covers.clear()
            self._failed_authors.clear()
            self._ambiguous.clear()
            self._presence_uncertain_authors.clear()
            self._indexed = False
            self._indexed_authors.clear()
            self._discovered_stores = None
            self._cache.clear()
            self._cache_bytes = 0
            if self._shared_cache is not None:
                self._shared_cache.close()
                self._shared_cache=self._shared_owner.namespace()
            self._generation += 1


class CombinedImageCatalog:
    """Leave ranking/learning fixtures separate from the opted-in library."""

    def __init__(self, library: ReadonlyLocalMediaCatalog, demo):
        self.library = library
        self.demo = demo

    def _catalog(self, work_id: str):
        return self.library if work_id in self.library.works else self.demo

    def supports_original(self, work_id: str) -> bool:
        provider=self._catalog(work_id)
        supports=getattr(provider,'supports_original',None)
        return bool(callable(supports) and supports(work_id))

    def external_target(self,work_id,page_no=0):
        provider=self._catalog(work_id)
        method=getattr(provider,'external_target',None)
        if method is None:raise MediaMissing('saved target unavailable')
        return method(work_id,page_no)

    def url(self, work_id: str, page_no: int = 0, variant: str = "view") -> str:
        return self._catalog(work_id).url(work_id, page_no, variant)

    def get(self, work_id: str, page_no: int = 0, variant: str = "view") -> ImageBlob:
        return self._catalog(work_id).get(work_id, page_no, variant)

    def cache_control(self, work_id: str) -> str:
        return "no-store" if work_id in self.library.works else "private, max-age=3600"

    def close(self):
        self.library.close()
        self.demo.close()
