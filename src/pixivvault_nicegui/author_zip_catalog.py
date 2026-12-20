"""Read-only entries for original-format ZIPs without a managed generation."""
from collections import defaultdict
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
from zipfile import BadZipFile
import zlib

from .author_storage import _member, _open_archive_bytes, _open_checked_directory
from .job_failure import JobFailure
from .managed_root_writer import writer_fence
from .managed_downloads import MAX_PAGE_BYTES, MAX_TOTAL, MAX_PAGES, _image, _safe_path

_ARCHIVE = re.compile(r'(.+)\(([1-9][0-9]{0,19})\)\.zip', re.I)
_PAGE = re.compile(r'([^/]*)\(([1-9][0-9]{0,19})\)(?:_([1-9][0-9]{0,3}))?\.(?:png|jpe?g|webp)', re.I)
_FOLDER = re.compile(r'([^/]*)\(([1-9][0-9]{0,19})\)/([1-9][0-9]{0,19})_p([0-9]{1,4})\.(?:png|jpe?g|webp)', re.I)


def _pages(archive, excluded):
    groups = defaultdict(list)
    for info in archive.infolist():
        match = _PAGE.fullmatch(info.filename)
        if match:
            title, wid, page = match.groups()
            page = int(page or '1')
        else:
            match = _FOLDER.fullmatch(info.filename)
            if not match or match[2] != match[3]:
                continue
            title, wid, _, number = match.groups()
            page = int(number) + 1
        if wid not in excluded:
            groups[wid].append((page, title, info))
    return groups


def _page_signatures(pages):
    return [[page, title, entry.filename, entry.file_size, entry.CRC, entry.header_offset,
             entry.compress_size, entry.compress_type, entry.flag_bits] for page, title, entry in pages]


def _match_page_proof(files, pages):
    if not isinstance(files, list) or len(files) != len(pages):
        return False
    for position, (entry, (_, _, info)) in enumerate(zip(files, pages), 1):
        if type(entry) is not dict:
            return False
        fmt = entry.get('format')
        if not isinstance(fmt, str):
            return False
        extension = {'jpeg': 'jpg', 'png': 'png', 'webp': 'webp'}.get(fmt)
        if (extension is None or entry.get('bytes') != info.file_size
                or entry.get('name') != f'page-{position}.{extension}'
                or type(entry.get('width')) is not int or entry['width'] <= 0
                or type(entry.get('height')) is not int or entry['height'] <= 0
                or not isinstance(entry.get('sha256'), str)
                or not re.fullmatch(r'[a-f0-9]{64}', entry['sha256'])):
            return False
    return True


def _work(archive, path, aid, author, wid, pages, stamp, proof=None):
    pages.sort(key=lambda row: row[0])
    if (len(pages) > MAX_PAGES or sum(info.file_size for _, _, info in pages) > MAX_TOTAL
            or len({title for _, title, _ in pages}) != 1):
        raise ValueError()
    names = []
    for index, (page, title, info) in enumerate(pages, 1):
        if page != index or not 0 < info.file_size <= MAX_PAGE_BYTES or len(title) > 256:
            raise ValueError()
        names.append(_member(info.filename))
    signatures = _page_signatures(pages)
    if (isinstance(proof, list) and len(proof) == 2 and proof[0] == signatures
            and _match_page_proof(proof[1], pages)):
        files = proof[1]
    else:
        files = []
        for index, (_, _, info) in enumerate(pages, 1):
            data = archive.read(info)
            ext, fmt, width, height = _image(data)
            files.append(dict(name=f'page-{index}.{ext}', bytes=len(data), sha256=sha256(data).hexdigest(),
                              format=fmt, width=width, height=height))
    title = pages[0][1]
    receipt = dict(version=1, source='pixiv-original', author_id=aid, work_id=wid, author_name=author,
                   page_count=len(files), title=title, files=files, tags=[], created_at='', saved_at=stamp,
                   illustration_type=0, x_restrict=0)
    digest = sha256(json.dumps([receipt, names], sort_keys=True).encode()).hexdigest()
    row = (f'author-zip/work-{wid}-{digest[:32]}/receipt.json', receipt, digest)
    return (row, (path.name, names)), [signatures, files]




def discover(storage, excluded):
    """Read the archive only; cache verified metadata in the private ledger."""
    excluded = frozenset(excluded)
    archives = defaultdict(list)
    for path in storage.parent.iterdir():
        match = _ARCHIVE.fullmatch(path.name)
        if match and not path.name.startswith('☆ブックマーク(') and not storage.author_held(match[2]):
            archives[match[2]].append((path, match[1]))
    found, ambiguous = {}, set()
    for aid, paths in archives.items():
        try:
            for path, _ in paths:
                _safe_path(path, file=True)
            path, author = min(paths, key=lambda item: (-item[0].stat().st_size, item[0].name))
            if len(paths) > 1:
                storage.warnings[aid] = f'作者 {aid} のZIPが複数あります。最大のものを使います。'
            identity = storage._zip_stamped(path)
            cache = storage.listings.get(aid)
            if cache is None or cache[:3] != (path, identity, excluded):
                stamp = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
                saved = storage._load_zip_listing(aid, path, identity)
                if cache is not None and cache[:2] == (path, identity):
                    saved.update(cache[4])
                proofs, rows = dict(saved), {}
                with _open_archive_bytes(path) as stream, _open_checked_directory(stream) as archive:
                    if storage._zip_stamped(path, stream) != identity or not archive.infolist():
                        raise BadZipFile()
                    for wid, pages in _pages(archive, excluded).items():
                        try:
                            rows[wid], proofs[wid] = _work(
                                archive, path, aid, author, wid, pages, stamp, saved.get(wid))
                        except (ValueError, BadZipFile, EOFError, zlib.error):
                            storage.warnings[aid] = f'作者 {aid} のZIPで一部の作品を確認できません。'
                if storage._zip_stamped(path) != identity:
                    raise ValueError()
                cache = storage.listings[aid] = (path, identity, excluded, rows, proofs)
                if proofs != saved and not getattr(storage, 'read_only', False):
                    try:
                        with writer_fence(storage.writer.root, blocking=False):
                            storage._check()
                            if (not storage.author_held(aid)
                                    and storage._zip_stamped(path) == identity):
                                storage._store_zip_listing(aid, path, identity, proofs)
                    except (OSError, ValueError, JobFailure):
                        pass  # any missing cache repeats validation, never weakens it

            for wid, item in cache[3].items():
                if wid in excluded:
                    continue
                if wid in found:
                    ambiguous.add(wid)
                found[wid] = item
        except (ValueError, OSError, BadZipFile, EOFError, RuntimeError, zlib.error):
            storage.warnings[aid] = f'作者 {aid} のZIPを読み取れません。内容を確認してください。'
    return {wid: item for wid, item in found.items() if wid not in ambiguous}
