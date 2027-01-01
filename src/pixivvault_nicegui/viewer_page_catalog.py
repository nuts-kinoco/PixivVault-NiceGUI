"""Read-only library projection of individually saved pages, never complete-work proof."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
import hashlib
import json
import os
import re
import stat
from types import MappingProxyType

from .composite_library import CompositeLocalCatalog, compose_library
from .fs_paths import native_io_path
from .library_models import LibrarySnapshot, LibraryWork
from .local_media_adapter import MediaMissing, MediaUnavailable
from .managed_downloads import (
    IDENTITY,
    MARKER,
    MAX_PAGE_BYTES,
    _json_unique,
    _read_bounded,
    _safe_path,
)
from .managed_viewer_page import (
    PAGE_IDENTITY,
    PAGE_MARKER,
    SavedViewerPage,
    _manifest,
    _verified_page,
)
from .models import Artwork


def _checked_root(owner):
    if owner.closed:
        raise ValueError("saved source closed")
    check = getattr(owner, "assert_owned", None)
    if check is not None:
        check()
    root = native_io_path(owner.root)
    pages = root / "viewer-pages"
    _safe_path(pages)
    for path, expected in (
        (root / MARKER, IDENTITY),
        (pages / PAGE_MARKER, PAGE_IDENTITY),
    ):
        if json.loads(_read_bounded(path, 4096), object_pairs_hook=_json_unique) != expected:
            raise ValueError("saved page owner changed")
    return pages


@dataclass(frozen=True)
class ViewerPagePin:
    owner: object
    work_id: str
    author_id: str
    source_page_no: int
    source_page_count: int
    receipt_sha256: str
    media_stamp: tuple | None = None

    def __post_init__(self):
        from .managed_viewer_page import selection

        selection(self.work_id, self.source_page_no, self.source_page_count, self.author_id)
        if not isinstance(self.receipt_sha256, str) or not re.fullmatch(
            "[a-f0-9]{64}", self.receipt_sha256
        ):
            raise ValueError("invalid saved page pin")

    @property
    def relative_receipt(self):
        return f"viewer-pages/work-{self.work_id}-page-{self.source_page_no + 1}/receipt.json"

    def validate(self, *, payload=False):
        try:
            pages = _checked_root(self.owner)
            self.owner.assert_page_visible(self.work_id, self.source_page_no)
            folder = pages / f"work-{self.work_id}-page-{self.source_page_no + 1}"
            args = (
                folder,
                self.work_id,
                self.source_page_no,
                self.source_page_count,
                self.author_id,
                self.owner,
            )
            row, digest, binding = _manifest(*args)
            if digest != self.receipt_sha256:
                raise MediaUnavailable("pinned page was replaced")

            def same_source():
                if self.media_stamp is not None and self.media_stamp != _payload_stamp(
                    self.owner, folder, row, digest
                ):
                    raise MediaUnavailable("pinned payload changed")

            same_source()
            data = binding
            if payload:
                _, _, data = _verified_page(*args, manifest=(row, digest, binding))
                same_source()
            self.owner.assert_page_visible(self.work_id, self.source_page_no)
            return row, data
        except (OSError, ValueError, IndexError, KeyError, TypeError, EOFError) as exc:
            raise MediaUnavailable("saved page not available") from exc

    def saved(self):
        row, _ = self.validate(payload=True)
        return SavedViewerPage(
            self.work_id,
            self.source_page_no,
            self.source_page_count,
            self.relative_receipt,
            self.receipt_sha256,
            self.relative_receipt.rsplit("/", 1)[0] + "/" + row["file"]["name"],
            True,
        )


class ViewerPageIndex:
    """Only caches immutable scalar receipts. Byte-serving checks remain live."""

    def __init__(self):
        self.entries = {}


def _stamp(info):
    return (
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_size,
        info.st_mode,
        info.st_ino,
        info.st_nlink,
        getattr(info, "st_file_attributes", 0),
    )


def _payload_stamp(owner, folder, row, digest, archive_tables=None):
    """Identity of the actual source, including the selected archive member."""
    entry = row["file"]
    storage = getattr(owner, "author_storage", None)
    binding = storage.binding(row["record"]["author_id"], digest) if storage else None
    if binding:
        if (
            not isinstance(binding, (tuple, list))
            or len(binding) not in (2, 3)
            or not isinstance(binding[0], str)
            or not binding[1]
            or not isinstance(binding[1][0], str)
        ):
            raise MediaUnavailable("unavailable bound page")
        path = storage.checked_location(binding, 0)
    else:
        path = folder / entry["name"]
        _safe_path(path, file=True)
    info = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ValueError("invalid saved payload")
    linked = bool(binding and len(binding) == 3)
    if info.st_nlink != (2 if linked else 1):
        raise ValueError("saved payload links changed")
    signature = (str(path), info.st_dev, _stamp(info))
    if binding and not linked and binding[0].lower().endswith(".zip"):
        # Reuse one verified central directory across page rows in the same archive.
        from .author_storage import _open_archive
        from zipfile import BadZipFile

        member = binding[1][0]
        try:
            table = archive_tables.get(signature) if archive_tables is not None else None
            if table is None:
                with _open_archive(path) as arc:
                    if archive_tables is None:
                        member_info = arc.getinfo(member)
                        token = (member_info.file_size, member_info.CRC, member_info.header_offset)
                        table = {member: token}
                    else:
                        table = {
                            i.filename: (i.file_size, i.CRC, i.header_offset) for i in arc.infolist()
                        }
                        if len(archive_tables) >= 8:
                            archive_tables.pop(next(iter(archive_tables)))
                        archive_tables[signature] = table
            token = table[member]
        except (KeyError, BadZipFile, EOFError, RuntimeError) as exc:
            raise MediaUnavailable("saved archive member unavailable") from exc
        if token[0] != entry["bytes"]:
            raise MediaUnavailable("saved archive member changed")
        return signature + (member, token)
    if info.st_size != entry["bytes"]:
        raise MediaUnavailable("saved payload size changed")
    return signature


def discover(owners, reserved, *, index=None, cancelled=lambda: False):
    """Read the complete private listing; revalidate changed receipts on refresh."""
    index = index if index is not None else ViewerPageIndex()
    previous, updated = index.entries, {}
    groups, claimed, archive_tables = {}, set(reserved), {}
    for owner in owners:
        if cancelled():
            raise MediaUnavailable("saved listing retired")
        if owner is None or not getattr(owner, "root", None):
            continue
        try:
            root = _checked_root(owner)
            # Bound the cost of checking an empty native exclusion journal.
            # Actual media resolution never reuses this projection snapshot.
            batch = getattr(owner, "partial_listing_visibility", None)
            visible = batch() if callable(batch) else owner.assert_page_visible
            scan = os.scandir(root)
        except FileNotFoundError:
            # A missing folder is normal. A present folder missing its proof
            # of ownership is not permission to consult an older copy.
            try:
                candidate = native_io_path(owner.root) / "viewer-pages"
                _safe_path(candidate)
                candidate.stat()
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                pass
            break
        except (OSError, ValueError, MediaUnavailable):
            # This source may own a hidden work; do not fall through to an
            # old root on unreadable/invalid ownership or guard metadata.
            break
        found, seen = {}, set()
        try:
            with scan:
                for entry in scan:
                    if cancelled():
                        raise MediaUnavailable("saved listing retired")
                    match = re.fullmatch(r"work-([1-9][0-9]{0,19})-page-([1-9][0-9]{0,3})", entry.name)
                    if not match or match[1] in claimed:
                        continue
                    wid, page = match[1], int(match[2]) - 1
                    seen.add(wid)
                    folder = root / entry.name
                    try:
                        # No cached permission decision. A newly excluded page
                        # cannot borrow an earlier positive receipt or another root.
                        visible(wid, page)
                        key = (id(owner), str(root), entry.name)
                        info = folder.stat(follow_symlinks=False)
                        if not stat.S_ISDIR(info.st_mode) or (
                            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                        ):
                            continue  # never look through a replaced folder to stat a receipt
                        stamp = (
                            _stamp(info),
                            _stamp((folder / "receipt.json").stat(follow_symlinks=False)),
                        )
                        # Cache immutable scalar observations only. A pane may
                        # retain them after leaving; no reader or media pin is retained.
                        prior = previous.get(key)
                        if prior is None or prior[0] != stamp:
                            row, digest, _ = _manifest(folder, wid, page, None, None, owner)
                        else:
                            _, digest, row, _, _ = prior
                        # Retain a failed marker so an unchanged damaged body
                        # cannot become a cold, apparently valid row next scan.
                        physical = None
                        try:
                            physical = _payload_stamp(owner, folder, row, digest, archive_tables)
                            if prior is not None and digest == prior[1]:
                                if not prior[4] and physical == prior[3]:
                                    updated[key] = prior
                                    continue
                                if physical != prior[3] or not prior[4]:
                                    _verified_page(folder, wid, page, None, None, owner)
                        except (OSError, ValueError, MediaUnavailable):
                            updated[key] = (stamp, digest, row, physical, False)
                            continue
                        rec = row["record"]
                        pin = ViewerPagePin(
                            owner, wid, rec["author_id"], page, rec["page_count"], digest, physical
                        )
                        updated[key] = (stamp, digest, row, physical, True)
                        found.setdefault(wid, []).append((pin, row))
                    except (OSError, ValueError, MediaUnavailable):
                        continue
        except (OSError, ValueError):
            # Can't establish precedence after a failed directory iteration.
            break
        claimed.update(seen)
        for wid, entries in found.items():
            if (
                len(
                    {
                        (p.author_id, p.source_page_count, r["record"]["illustration_type"])
                        for p, r in entries
                    }
                )
                == 1
            ):
                groups[wid] = tuple(sorted(entries, key=lambda pair: pair[0].source_page_no))
    index.entries = updated
    return groups


class ViewerPageCatalog:
    """Pinned sparse local pages, never a remote image provider or whole-work index."""

    def __init__(self, groups):
        self.closed = False
        self._pins = {wid: tuple(p for p, _ in rows) for wid, rows in groups.items()}
        self.works = {}
        self.source_pages = {
            wid: tuple(p.source_page_no for p in pins) for wid, pins in self._pins.items()
        }
        self.original_counts = {wid: pins[0].source_page_count for wid, pins in self._pins.items()}
        for wid, rows in groups.items():
            # The newest manifest supplies display metadata. A known age gate
            # on any saved page may not be weakened by older/missing metadata.
            _, latest = max(rows, key=lambda pair: datetime.fromisoformat(pair[1]["saved_at"]))
            rec = latest["record"]
            entry = rows[0][1]["file"]
            art = Artwork(
                wid,
                rec["title"],
                rec["author_name"],
                author_id=rec["author_id"],
                page_count=len(rows),
                tags=tuple(rec["tags"]),
                create_date=rec["created_at"] or None,
                x_restrict=max(r["record"]["x_restrict"] for _, r in rows),
                ai_type=max(
                    (r["display_ai_type"] for _, r in rows if r.get("display_ai_type") is not None),
                    default=None,
                ),
                bookmark_count=rec.get("bookmark_count"),
                aspect_ratio=entry["width"] / entry["height"],
            )
            self.works[wid] = LibraryWork(
                art,
                rec["author_id"],
                last_backup=latest["saved_at"],
                author_name=rec["author_name"],
                capacity_bytes=sum(r["file"]["bytes"] for _, r in rows),
                work_type="manga" if rec["illustration_type"] == 1 else "illust",
                saved_source_pages=self.source_pages[wid],
            )

    def source_page_identity(self, wid, page=0):
        if (
            self.closed
            or wid not in self._pins
            or type(page) is not int
            or not 0 <= page < len(self._pins[wid])
        ):
            raise MediaMissing("no saved page")
        return self._pins[wid][page]

    def url(self, wid, page=0, variant="view"):
        if variant not in ("original", "view", "thumb"):
            raise MediaMissing("unknown saved page variant")
        pin = self.source_page_identity(wid, page)
        # The pin can be retired, quarantined, missing, or inaccessible after
        # publication. Keep the listing renderable; never substitute other bytes.
        try:
            pin.validate()
        except (OSError, ValueError) as exc:
            raise MediaUnavailable("saved page unavailable") from exc
        return f"/media/{wid}/{page}/{variant}.png"

    def get(self, wid, page=0, variant="view"):
        from .image_budget import open_bounded_image, thumbnail_png
        from .image_original import verified_original_blob, verified_view_blob
        from .media import ImageBlob

        pin = self.source_page_identity(wid, page)
        try:
            row, data = pin.validate(payload=True)
            f = row["file"]
            if variant == "thumb":
                with open_bounded_image(data) as image:
                    thumb = thumbnail_png(image)
                result = ImageBlob(thumb, "image/png", '"' + hashlib.sha256(thumb).hexdigest() + '"')
            elif variant in ("view", "original"):
                convert = verified_view_blob if variant == "view" else verified_original_blob
                result = convert(
                    data,
                    expected_size=(f["width"], f["height"]),
                    known_sha256=f["sha256"],
                    max_bytes=MAX_PAGE_BYTES,
                    **({"already_decoded": True} if variant == "view" else {}),
                )
            else:
                raise MediaMissing("unsupported saved page variant")
            if self.closed:
                raise MediaUnavailable("saved source closed")
            return replace(result, source_token=(pin.receipt_sha256, f["sha256"]))
        except (OSError, ValueError) as exc:
            raise MediaUnavailable("saved page unavailable") from exc

    get_fresh = get

    def image_token(self, wid, page=0, variant="view"):
        pin = self.source_page_identity(wid, page)
        try:
            row, _ = pin.validate()
        except (OSError, ValueError) as exc:
            raise MediaUnavailable("saved page unavailable") from exc
        return pin.receipt_sha256, row["file"]["sha256"]

    def external_target(self, wid, page=0):
        pin = self.source_page_identity(wid, page)
        row, _ = pin.validate(payload=True)
        storage = getattr(pin.owner, "author_storage", None)
        binding = storage.binding(pin.author_id, pin.receipt_sha256) if storage else None
        if binding:
            return storage.checked_location(binding, 0)
        return (
            native_io_path(pin.owner.root)
            / pin.relative_receipt.rsplit("/", 1)[0]
            / row["file"]["name"]
        )

    def supports_original(self, wid):
        return not self.closed and wid in self.works

    def preload_permitted(self, wid, page):
        return False

    def preload_requires_background(self, wid, page):
        return True

    def configure_cache(self, shared):
        pass  # never cache partial bytes across visibility checks

    def peek(self, *args, **kwargs):
        return None

    def close(self):
        self.closed = True


class _PageOverlay(CompositeLocalCatalog):
    def __init__(self, composition, base, partial):
        super().__init__(composition, legacy_catalog=base, managed_catalog=partial)
        self.complete_catalog = base
        self._sparse = partial
        # The base can itself be a managed/legacy composition with tombstones
        # and sparse pages. Do not renumber any of its saved coordinates.
        self.source_pages = MappingProxyType({**self.source_pages, **getattr(base, "source_pages", {})})

    def close(self):
        # The registry holds a ref on the shared base version. This view owns
        # only its read-only partial projection, never another provider.
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._sparse.close()

    def _still_open(self):
        super()._still_open()
        valid = getattr(self, "source_active", None)
        if valid is not None and not valid():
            raise MediaUnavailable("saved source generation retired")

    def _select(self, work_id, page_no, variant):
        self._still_open()
        return super()._select(work_id, page_no, variant)

    def allows_external_target(self, wid):
        return wid not in self._sparse.works

    def external_target(self, wid, page=0):
        if wid in self._sparse.works:
            raise MediaUnavailable("partial listing is for in-app viewing")
        return super().external_target(wid, page)

    def shelf_source_name(self, wid):
        selection = self.composition.selections[wid]
        return type(self._providers[selection.source]).__name__

    def source_page_identity(self, wid, visible_page_no=0):
        selected = self._select(wid, visible_page_no, "original")
        method = getattr(selected, "source_page_identity", None)
        result = method(wid, visible_page_no) if method else None
        self._still_open()
        return result


def apply_overlay(groups, base, snapshot, local, reserved=()):
    blocked = set(getattr(base, "source_pages", {})) | set(getattr(base, "works", {})) | set(reserved)
    groups = {wid: rows for wid, rows in groups.items() if wid not in blocked}
    if not groups:
        return base, snapshot, local
    partial = ViewerPageCatalog(groups)
    works = tuple(partial.works.values())
    combined = compose_library(
        snapshot,
        LibrarySnapshot(works),
        local,
        (),  # partial rows are for the library listing, not downloaded badges
        managed_source_pages=partial.source_pages,
        managed_original_page_counts=partial.original_counts,
    )
    return (
        _PageOverlay(combined, base, partial),
        combined.snapshot,
        local,
    )
