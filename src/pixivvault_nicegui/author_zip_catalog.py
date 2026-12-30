"""Read-only index of original-format author folders and ZIP directories."""
from collections import defaultdict
from datetime import datetime, timezone
from hashlib import blake2b, sha256
import json
import os
import re
import stat
import struct
from typing import NamedTuple
from zipfile import BadZipFile
import zlib

from PIL import Image

from .author_storage import (_member, _open_archive_bytes, _open_checked_directory,
                             _zip_path_info, PublishedContentChanged)
from .managed_downloads import MAX_PAGE_BYTES, MAX_TOTAL, MAX_PAGES, _image, _safe_path

_AUTHOR = re.compile(r'(.+)\(([1-9][0-9]{0,19})\)(\.zip)?', re.I)
_ID = r'([1-9][0-9]{0,19})'
_EXT = r'\.(png|jpe?g|webp|gif)'
_PAGE = re.compile(r'([^/]*)\(' + _ID + r'\)(?:_([1-9][0-9]{0,3}))?' + _EXT, re.I)
_FOLDER = re.compile(r'([^/]*)\(' + _ID + r'\)/\2_p([0-9]{1,4})' + _EXT, re.I)
_ERRORS = (ValueError, OSError, BadZipFile, EOFError, RuntimeError, zlib.error)


class Store(NamedTuple):
    container: str
    archive_stamp: tuple | None
    author: str
    saved_at: str


class Page(NamedTuple):
    number: int
    title: str
    extension: str
    name: str
    size: int
    stamp: tuple
    store: Store


class ExternalBinding(NamedTuple):
    container: str
    names: tuple
    stores: tuple
    stamps: tuple
    proofs: dict

    def path(self, parent, index):
        store = self.stores[index]
        container = parent / store.container
        return container if store.archive_stamp else container / self.names[index]

    def checked_receipt(self, receipt):
        if len(self.proofs) == receipt['page_count']:
            return dict(receipt, tags=list(receipt['tags']),
                        files=[self.proofs[i].copy() for i in range(receipt['page_count'])])
        return None


def copy_receipt(receipt):
    # The only containers inside an original listing are its files and tags.
    return dict(receipt, files=[entry.copy() for entry in receipt['files']], tags=list(receipt['tags']))


def _folder_stamp(info):
    return (info.st_size, info.st_mtime_ns, getattr(info, 'st_birthtime_ns', 0))


def _folder_pages(directory):
    pending = [(directory, '', False)]
    while pending:
        path, prefix, work_folder = pending.pop()
        _safe_path(path)
        with os.scandir(path) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                    continue
                name = prefix + entry.name
                if stat.S_ISREG(info.st_mode) and info.st_nlink in (0, 1):
                    # A child ending in (id) may itself be a different author's
                    # store. Only its explicit id_pN layout belongs to this one.
                    if not work_folder or _FOLDER.fullmatch(name):
                        yield name, info.st_size, _folder_stamp(info)
                elif stat.S_ISDIR(info.st_mode) and not work_folder:
                    pending.append((path / entry.name, name + '/', bool(_AUTHOR.fullmatch(entry.name))))


def _pages(entries, store, excluded):
    groups = defaultdict(dict)
    for name, size, stamp in entries:
        match = _PAGE.fullmatch(name.rsplit('/', 1)[-1])
        if match:
            title, wid, number, ext = match.groups()
            number = int(number or 1)
        else:
            match = _FOLDER.fullmatch(name)
            if not match:
                continue
            title, wid, number, ext = match.groups()
            number = int(number) + 1
        if wid not in excluded:
            # Duplicate names within a single directory are ambiguous. Never
            # rely on ZipFile.getinfo's last-entry-wins behavior.
            pages = groups[wid]
            pages[number] = Page(number, title, ext.lower(), name, size, stamp, store) if number not in pages else None
    return groups


def _rows(aid, groups):
    rows = {}
    for wid, by_number in groups.items():
        if None in by_number.values():
            continue
        pages = [by_number[number] for number in sorted(by_number)]
        store = pages[0].store
        saved_at, author = store.saved_at, store.author
        title = pages[0].title
        if (len(pages) > MAX_PAGES or len(title) > 256 or sum(p.size for p in pages) > MAX_TOTAL
                or any(p.number != i or p.title != title or not 0 < p.size <= MAX_PAGE_BYTES
                       for i, p in enumerate(pages, 1))):
            continue
        try:
            names = tuple(_member(p.name) for p in pages)
        except ValueError:
            continue
        files = []
        for number, _, ext, _, size, _, _ in pages:
            fmt = 'jpeg' if ext in ('jpg', 'jpeg') else ext
            suffix = 'jpg' if fmt == 'jpeg' else fmt
            files.append(dict(name=f'page-{number}.{suffix}', bytes=size, format=fmt,
                              width=None, height=None, sha256=None))
        receipt = dict(version=1, source='pixiv-original', author_id=aid, work_id=wid, author_name=author,
                       page_count=len(files), title=title, files=files, tags=[], created_at='', saved_at=saved_at,
                       illustration_type=0, x_restrict=0)
        stamps = tuple(p.stamp for p in pages)
        binding = ExternalBinding(store.container, names, tuple(p.store for p in pages), stamps, {})
        digest = sha256(json.dumps([pages, aid, wid],
                                   separators=(',', ':')).encode()).hexdigest()
        rows[wid] = ((f'author-zip/work-{wid}-{digest[:32]}/receipt.json', receipt, digest), binding)
    return rows


def _stores(storage, directory, depth=0, *, inside_author=False):
    # Original find_author_stores searches up to two container levels.
    # A bookmark collection can have an (id) suffix just like an author.
    _safe_path(directory)
    with os.scandir(directory) as entries:
        for entry in entries:
            match = _AUTHOR.fullmatch(entry.name)
            if not match and inside_author:
                continue
            path = directory / entry.name
            if path == storage.base:
                continue
            author = match is not None and not entry.name.startswith('☆ブックマーク(')
            if author:
                yield path, match[1], match[2], bool(match[3])
            if depth < 2 and entry.is_dir(follow_symlinks=False):
                try:
                    _member(entry.name)
                    yield from _stores(storage, path, depth + 1, inside_author=author)
                except _ERRORS:
                    continue


def discover(storage, excluded, *, sparse=None):
    publish_sparse = getattr(storage, '_replace_sparse_display', None) if sparse is None else None
    if publish_sparse is not None:
        sparse = {}
    found, ambiguous = {}, set()
    sparse_ambiguous, prior = set(), {}
    stores = defaultdict(list)
    for path, author, aid, zipped in _stores(storage, storage.parent):
        if len(author) <= 256 and not storage.author_held(aid):
            try:
                _safe_path(path, file=zipped)
                stores[aid].append((path, author, zipped))
            except _ERRORS:
                continue
    prev_cache = getattr(storage, '_zip_discover_cache', None)
    if not isinstance(prev_cache, dict):
        prev_cache = {}
    next_cache = {}
    for aid, candidates in stores.items():
        # find_author_stores walks sorted names; pick_all_pages takes the
        # first matching source of each page (also for bookmark copies).
        candidates.sort(key=lambda item: item[0].parts)
        if len(candidates) == 1 and candidates[0][2]:
            path, author, _ = candidates[0]
            container = path.relative_to(storage.parent).as_posix()
            try:
                _member(container)
                saved_at = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
                with _open_archive_bytes(path) as stream:
                    identity = tuple(storage._zip_stamped(path, stream))
                    cache_key = (aid, container, identity, author, saved_at)
                    cached = prev_cache.get(cache_key)
                    if cached is not None:
                        if tuple(storage._zip_stamped(path, stream)) != identity:
                            raise ValueError('archive changed during discovery')
                        raw_groups, full_rows, full_sparse = cached
                        next_cache[cache_key] = cached
                    else:
                        with _open_checked_directory(stream) as archive:
                            entries = ((i.filename, i.file_size, (i.header_offset, i.CRC, i.compress_size))
                                       for i in archive.infolist())
                            raw_groups = _pages(entries, Store(container, identity, author, saved_at), frozenset())
                            if tuple(storage._zip_stamped(path, stream)) != identity:
                                raise ValueError('archive changed during discovery')
                        full_rows = _rows(aid, raw_groups)
                        full_sparse = None
                        if sparse is not None:
                            from .sparse_display import rows as sparse_rows
                            full_sparse = sparse_rows(aid, raw_groups)
                        next_cache[cache_key] = (raw_groups, full_rows, full_sparse)
                if not excluded or not (raw_groups.keys() & excluded):
                    author_rows = {
                        wid: (row, ExternalBinding(b.container, b.names, b.stores, b.stamps, {}))
                        for wid, (row, b) in full_rows.items()
                    }
                    if sparse is not None:
                        if full_sparse is None:
                            from .sparse_display import rows as sparse_rows
                            full_sparse = sparse_rows(aid, raw_groups)
                            next_cache[cache_key] = (raw_groups, full_rows, full_sparse)
                        sparse_ambiguous.update(raw_groups.keys() & prior.keys())
                        prior.update(dict.fromkeys(raw_groups))
                        sparse.update(full_sparse)
                else:
                    groups = {wid: pages for wid, pages in raw_groups.items() if wid not in excluded}
                    author_rows = _rows(aid, groups)
                    if sparse is not None:
                        from .sparse_display import rows as sparse_rows
                        sparse_ambiguous.update(groups.keys() & prior.keys())
                        prior.update(dict.fromkeys(groups))
                        sparse.update(sparse_rows(aid, groups))
                ambiguous.update(author_rows.keys() & found.keys())
                found.update(author_rows)
                continue
            except _ERRORS:
                storage.warnings[aid] = f'作者 {aid} の保存先を読み取れません。内容を確認してください。'
                continue
        groups = defaultdict(dict)
        for path, author, zipped in candidates:
            container = path.relative_to(storage.parent).as_posix()
            try:
                _member(container)
                saved_at = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
                if zipped:
                    with _open_archive_bytes(path) as stream, _open_checked_directory(stream) as archive:
                        identity = tuple(storage._zip_stamped(path, stream))
                        entries = ((i.filename, i.file_size, (i.header_offset, i.CRC, i.compress_size))
                                   for i in archive.infolist())
                        partial = _pages(entries, Store(container, identity, author, saved_at), excluded)
                        if tuple(storage._zip_stamped(path, stream)) != identity:
                            raise ValueError('archive changed during discovery')
                else:
                    partial = _pages(_folder_pages(path), Store(container, None, author, saved_at), excluded)
                for wid, pages in partial.items():
                    for number, page in pages.items():
                        groups[wid].setdefault(number, page)
            except _ERRORS:
                storage.warnings[aid] = f'作者 {aid} の保存先を読み取れません。内容を確認してください。'
        author_rows = _rows(aid, groups)
        if sparse is not None:
            from .sparse_display import rows
            sparse_ambiguous.update(groups.keys() & prior.keys())
            prior.update(dict.fromkeys(groups))
            sparse.update(rows(aid, groups))
        ambiguous.update(author_rows.keys() & found.keys())
        found.update(author_rows)
    try:
        storage._zip_discover_cache = next_cache
    except AttributeError:
        pass
    for wid in ambiguous:
        del found[wid]
    if sparse is not None:
        for wid in sparse_ambiguous | found.keys():
            sparse.pop(wid, None)
        if publish_sparse is not None:
            publish_sparse(sparse)
    return found


def _inspect(data, entry):
    if entry['format'] == 'gif':
        from .viewer_gif import gif_info
        metadata = gif_info(data, require_loop=False)
        return 'gif', metadata['width'], metadata['height']
    _, fmt, width, height = _image(data)
    return fmt, width, height


_THUMB_SAMPLE_BYTES = 4096


def _sample_file_digest(stream, size):
    """Bounded head+mid+tail digest to catch same-size/same-mtime edits without full read."""
    hasher = blake2b(digest_size=16)
    if size <= _THUMB_SAMPLE_BYTES * 3:
        stream.seek(0)
        hasher.update(stream.read(size))
    else:
        stream.seek(0)
        hasher.update(stream.read(_THUMB_SAMPLE_BYTES))
        stream.seek((size - _THUMB_SAMPLE_BYTES) // 2)
        hasher.update(stream.read(_THUMB_SAMPLE_BYTES))
        stream.seek(size - _THUMB_SAMPLE_BYTES)
        hasher.update(stream.read(_THUMB_SAMPLE_BYTES))
    return hasher.hexdigest()


def _verify_zip_local_header(stream, name, size, stamp):
    """Fast local-header check for standard ZIPs; returns False when central directory fallback is needed."""
    offset, expected_crc, expected_csize = stamp
    if offset < 0 or size >= 0xFFFFFFFF or expected_csize >= 0xFFFFFFFF:
        return False
    stream.seek(offset)
    header = stream.read(30)
    if len(header) != 30:
        raise ValueError('member changed')
    sig, _ver, flags, _method, _mtime, _mdate, crc, csize, usize, fname_len, _extra_len = struct.unpack(
        '<IHHHHHIIIHH', header)
    if sig != 0x04034B50:
        raise ValueError('member changed')
    if (flags & 0x08) or csize == 0xFFFFFFFF or usize == 0xFFFFFFFF:
        return False
    if crc != expected_crc or csize != expected_csize or usize != size:
        raise ValueError('member changed')
    raw_name = stream.read(fname_len)
    if len(raw_name) != fname_len:
        raise ValueError('member changed')
    decoded = raw_name.decode('utf-8' if (flags & 0x800) else 'cp437')
    if decoded != name:
        raise ValueError('member changed')
    return True


def thumb_disk_key(storage, binding, index, entry, work_id, source_page, digest):
    """Validate pinned file/ZIP identity without decompressing or decoding pixels."""
    path = binding.path(storage.parent, index)
    size = entry['bytes']
    archive_stamp = binding.stores[index].archive_stamp
    try:
        with _open_archive_bytes(path) as stream:
            if archive_stamp:
                if tuple(storage._zip_stamped(path, stream)) != archive_stamp:
                    raise ValueError('archive changed')
                offset, crc, compress_size = binding.stamps[index]
                if not _verify_zip_local_header(stream, binding.names[index], size, binding.stamps[index]):
                    with _open_checked_directory(stream) as archive:
                        info = archive.getinfo(binding.names[index])
                        if (info.file_size != size or (info.header_offset, info.CRC, info.compress_size)
                                != binding.stamps[index]):
                            raise ValueError('member changed')
                if tuple(storage._zip_stamped(path, stream)) != archive_stamp:
                    raise ValueError('archive changed')
                stamp_str = ':'.join(str(x) for x in archive_stamp)
                return (
                    f'managed-ext-thumb-v1:{work_id}:{source_page}:{digest}:zip:'
                    f'{stamp_str}:{crc}:{size}:{compress_size}:{offset}'
                )
            if _folder_stamp(_zip_path_info(stream, path)) != binding.stamps[index]:
                raise ValueError('folder page changed')
            sample = _sample_file_digest(stream, size)
            if _folder_stamp(_zip_path_info(stream, path)) != binding.stamps[index]:
                raise ValueError('folder page changed')
            stamp_str = ':'.join(str(x) for x in binding.stamps[index])
            return f'managed-ext-thumb-v1:{work_id}:{source_page}:{digest}:file:{stamp_str}:{sample}'
    except (*_ERRORS, KeyError):
        raise PublishedContentChanged('original page unavailable or changed') from None


def read(storage, binding, index, entry):
    """Check the pinned location and bounded content before publishing a page proof."""
    path = binding.path(storage.parent, index)
    size = entry['bytes']
    archive_stamp = binding.stores[index].archive_stamp
    try:
        with _open_archive_bytes(path) as stream:
            if archive_stamp:
                if tuple(storage._zip_stamped(path, stream)) != archive_stamp:
                    raise ValueError('archive changed')
                with _open_checked_directory(stream) as archive:
                    info = archive.getinfo(binding.names[index])
                    if (info.file_size != size or (info.header_offset, info.CRC, info.compress_size)
                            != binding.stamps[index]):
                        raise ValueError('member changed')
                    with archive.open(info) as member:
                        data = member.read(size + 1)
                if tuple(storage._zip_stamped(path, stream)) != archive_stamp:
                    raise ValueError('archive changed')
            else:
                if _folder_stamp(_zip_path_info(stream, path)) != binding.stamps[index]:
                    raise ValueError('folder page changed')
                data = stream.read(size + 1)
                if _folder_stamp(_zip_path_info(stream, path)) != binding.stamps[index]:
                    raise ValueError('folder page changed')
        if len(data) != size:
            raise ValueError('size changed')
        digest = sha256(data).hexdigest()
        proof = binding.proofs.get(index)
        if proof is None:
            fmt, width, height = _inspect(data, entry)
            if fmt != entry['format']:
                raise ValueError('format changed')
            proof = binding.proofs.setdefault(index, dict(entry, width=width, height=height, sha256=digest))
        if digest != proof['sha256'] or entry['sha256'] not in (None, digest):
            raise ValueError('content changed')
        return data
    except (*_ERRORS, KeyError, SyntaxError, Image.DecompressionBombError):
        raise PublishedContentChanged('original page unavailable or changed') from None
