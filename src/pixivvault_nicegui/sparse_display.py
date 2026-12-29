"""Read-only projection of existing physical pages from incomplete original stores."""
from dataclasses import dataclass
from hashlib import sha256
from types import MappingProxyType

from .library_models import LibrarySnapshot, LibraryWork
from .local_media_adapter import MediaMissing, MediaUnavailable
from .models import Artwork


@dataclass(frozen=True)
class SparsePage:
    physical_page: int
    name: str
    size: int
    ext: str
    stamp: tuple
    store: object


@dataclass(frozen=True)
class SparseWork:
    work_id: str
    author_id: str
    title: str
    pages: tuple[SparsePage, ...]

    def library_work(self):
        store = self.pages[0].store
        art = Artwork(self.work_id, self.title, store.author, page_count=len(self.pages),
                      author_id=self.author_id, x_restrict=None)
        return LibraryWork(art, self.author_id, last_backup=store.saved_at,
                           author_name=store.author, work_type_known=False,
                           display_only_pages=tuple(p.physical_page for p in self.pages),
                           capacity_bytes=sum(page.size for page in self.pages))


def rows(aid, groups):
    from .author_zip_catalog import _member, MAX_PAGES, MAX_TOTAL, MAX_PAGE_BYTES
    result = {}
    for wid, by_number in groups.items():
        if None in by_number.values():
            continue
        actual = sorted(by_number)
        if actual == list(range(1, len(actual) + 1)):
            continue
        pages = [by_number[number] for number in actual]
        title = pages[0].title
        if (len(pages) > MAX_PAGES or len(title) > 256
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in title)
                or actual[-1] > MAX_PAGES
                or sum(p.size for p in pages) > MAX_TOTAL
                or any(p.title != title or not 0 < p.size <= MAX_PAGE_BYTES for p in pages)):
            continue
        try:
            items = tuple(SparsePage(p.number - 1, _member(p.name), p.size,
                                     p.extension, p.stamp, p.store) for p in pages)
        except ValueError:
            continue
        result[wid] = SparseWork(wid, aid, title, items)
    return result


def checked_page(owner, work, logical_page):
    storage = owner.author_storage
    if (owner.closed or type(logical_page) is not int or not 0 <= logical_page < len(work.pages)
            or storage is None or storage.sparse_display.get(work.work_id) != work
            or work.work_id in storage.external or storage.author_held(work.author_id)):
        raise ValueError("sparse page selection changed")
    storage._check()
    state = owner._generations.state_snapshot(recover=False)
    if work.work_id in state["entries"]:
        raise ValueError("managed generation has priority")
    page = work.pages[logical_page]
    owner._generations.assert_page_visible(work.work_id, page.physical_page, recover=False)
    legacy = owner.legacy_quarantine
    if legacy is not None and page.physical_page in legacy.excluded_pages(work.work_id, recover=False):
        raise ValueError("sparse page quarantined")
    return page


def read_page(owner, work, logical_page, variant, *, proofs=None):
    from .author_zip_catalog import ExternalBinding, read
    from .image_budget import open_bounded_image, thumbnail_png, MAX_ORIGINAL_PIXELS
    from .image_original import verified_view_blob
    from .managed_download_catalog import _DECODE, _MAX_SOURCE
    from .managed_downloads import _STAND_IN_SHA
    from .media import ImageBlob
    page = checked_page(owner, work, logical_page)
    # Independent proof dictionary: never published in AuthorStorage.external_bindings.
    binding = ExternalBinding(page.store.container, (page.name,), (page.store,), (page.stamp,),
                              {} if proofs is None else proofs)
    fmt = "jpeg" if page.ext in ("jpg", "jpeg") else page.ext
    with _DECODE:
        data = read(owner.author_storage, binding, 0, {"bytes": page.size, "format": fmt, "sha256": None})
        proof = binding.proofs[0]
        if proof["sha256"] == _STAND_IN_SHA:
            raise ValueError("sparse page quarantined")
        if variant == "thumb":
            with open_bounded_image(data, max_pixels=MAX_ORIGINAL_PIXELS) as image:
                content = thumbnail_png(image)
            blob = ImageBlob(content, "image/png", '"' + sha256(content).hexdigest() + '"')
        else:
            blob = verified_view_blob(data, expected_size=(proof["width"], proof["height"]),
                                      known_sha256=proof["sha256"], already_decoded=True,
                                      max_bytes=_MAX_SOURCE)
    if checked_page(owner, work, logical_page) != page:
        raise ValueError("sparse page changed after reading")
    return blob


class Catalog:
    """Augment display only; existing provider remains authoritative for all saved operations."""
    def __init__(self, standard, extra):
        self.standard = self.complete_catalog = standard
        self.extra = MappingProxyType(extra)
        self.works = MappingProxyType({**standard.works, **{wid: work.library_work()
                                      for wid, (_, work) in extra.items()}})
        self.closed = False
        self._view_proofs = {}

    def __getattr__(self, name):
        return getattr(self.standard, name)

    def close(self):
        self.closed = True
        self._view_proofs.clear()

    def listing_thumbnail_source_base(self, wid):
        return None if wid in self.extra else self.standard

    def shelf_source_name(self, wid):
        if wid in self.extra:
            return "sparse-display"
        return getattr(self.standard, "shelf_source_name", lambda _: type(self.standard).__name__)(wid)

    def allows_external_target(self, wid):
        return wid not in self.extra and getattr(self.standard, "allows_external_target", lambda _: True)(wid)

    def display_can_open_work(self, wid):
        if wid not in self.extra:
            return None
        for index in range(len(self.extra[wid][1].pages)):
            try:
                self._selection(wid, index, "view")
                return True
            except MediaMissing:
                continue
        return False

    def _selection(self, wid, page, variant):
        if self.closed or variant not in ("view", "thumb"):
            raise MediaMissing("sparse resource is not a managed original")
        owner, work = self.extra[wid]
        try:
            item = checked_page(owner, work, page)
        except (OSError, ValueError, KeyError) as exc:
            raise MediaMissing("sparse page unavailable") from exc
        return owner, work, item

    def artwork_for(self, wid):
        if wid in self.extra:
            return None if self.closed else self.works[wid].artwork
        return self.standard.artwork_for(wid)

    def supports_original(self, wid):
        return False if wid in self.extra else self.standard.supports_original(wid)

    def supports_novel_cover(self, wid):
        return False if wid in self.extra else bool(getattr(self.standard, "supports_novel_cover", lambda _: False)(wid))

    def is_animation(self, wid):
        return False if wid in self.extra else bool(getattr(self.standard, "is_animation", lambda _: False)(wid))

    def source_page_identity(self, wid, page_no=0):
        return None if wid in self.extra else self.standard.source_page_identity(wid, page_no)

    def external_target(self, wid, page_no=0):
        if wid in self.extra:
            raise MediaMissing("sparse page is not a managed original")
        return self.standard.external_target(wid, page_no)

    def peek(self, wid, page_no, variant, *, promote=True):
        return None if wid in self.extra else self.standard.peek(wid, page_no, variant, promote=promote)

    def preload_permitted(self, wid, page_no):
        return False if wid in self.extra else self.standard.preload_permitted(wid, page_no)

    def preload_blob_valid(self, wid, page_no, blob):
        return False if wid in self.extra else self.standard.preload_blob_valid(wid, page_no, blob)

    def url(self, wid, page_no=0, variant="view"):
        if wid not in self.extra:
            return self.standard.url(wid, page_no, variant)
        try:
            self._selection(wid, page_no, variant)
        except MediaMissing as exc:
            raise MediaUnavailable("sparse page unavailable") from exc
        return f"/media/{wid}/{page_no}/{variant}.png"

    def image_token(self, wid, page_no=0, variant="view"):
        if wid not in self.extra:
            return self.standard.image_token(wid, page_no, variant)
        _, work, item = self._selection(wid, page_no, variant)
        return sha256(repr(("sparse-display-v1", work.author_id, item)).encode()).hexdigest()

    def get(self, wid, page_no=0, variant="view"):
        if wid not in self.extra:
            return self.standard.get(wid, page_no, variant)
        owner, work, _ = self._selection(wid, page_no, variant)
        try:
            proofs = self._view_proofs.setdefault((wid, page_no), {})
            blob = read_page(owner, work, page_no, variant, proofs=proofs)
        except (OSError, ValueError, KeyError, RuntimeError) as exc:
            raise MediaUnavailable("sparse page could not be verified") from exc
        if self.closed:
            raise MediaUnavailable("catalog closed")
        return blob

    def get_fresh(self, wid, page_no=0, variant="view"):
        return self.get(wid, page_no, variant) if wid in self.extra else self.standard.get_fresh(wid, page_no, variant)


def augment(visible, provider, candidates):
    extra = {}
    reserved = {item.work_id for item in getattr(provider, "unreadable_works", ())}
    standard_managed = getattr(provider, "_managed_catalog", None)
    reserved.update(item.work_id for item in getattr(standard_managed, "unreadable_works", ()))
    for wid, owner, work in candidates:
        if wid in reserved:
            continue
        if visible.work_for_id(wid) is None and wid not in getattr(provider, "source_pages", {}) and wid not in provider.works:
            extra[wid] = (owner, work)
    if not extra:
        return visible, provider
    bound = Catalog(provider, extra)
    return overlay_snapshot(visible, tuple(bound.works[wid] for wid in extra)), bound


def overlay_snapshot(base, extra):
    if not extra:
        return base
    capacities = dict(base.author_capacities)
    for item in extra:
        if capacities.get(item.author_id) is not None:
            capacities[item.author_id] += item.capacity_bytes
    return LibrarySnapshot((*base.works, *extra), author_capacities=capacities,
                           author_names=base.author_names)
