"""Read-only entries for original-format ZIPs without a managed generation."""
from collections import defaultdict
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
from zipfile import BadZipFile
import zlib

from .author_storage import _identity, _member, _open_archive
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


def _work(archive, path, aid, author, wid, pages, stamp):
    pages.sort(key=lambda row: row[0])
    if (len(pages) > MAX_PAGES or sum(info.file_size for _, _, info in pages) > MAX_TOTAL
            or len({title for _, title, _ in pages}) != 1):
        raise ValueError()
    files, names = [], []
    for index, (page, title, info) in enumerate(pages, 1):
        if page != index or not 0 < info.file_size <= MAX_PAGE_BYTES or len(title) > 256:
            raise ValueError()
        names.append(_member(info.filename))
        data = archive.read(info)
        ext, fmt, width, height = _image(data)
        files.append(dict(name=f'page-{index}.{ext}', bytes=len(data), sha256=sha256(data).hexdigest(),
                          format=fmt, width=width, height=height))
    receipt = dict(version=1, source='pixiv-original', author_id=aid, work_id=wid, author_name=author,
                   page_count=len(files), title=title, files=files, tags=[], created_at='', saved_at=stamp,
                   illustration_type=0, x_restrict=0)
    proof = sha256(json.dumps([receipt, names], sort_keys=True).encode()).hexdigest()
    return (f'author-zip/work-{wid}-{proof[:32]}/receipt.json', receipt, proof), (path.name, names)


def discover(storage, excluded):
    """No import, extraction or file creation. Only explicit work IDs are displayable."""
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
            identity = _identity(path)
            cache = storage.listings.get(aid)
            if cache is None or cache[:2] != (path, identity):
                stamp = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
                rows = {}
                with _open_archive(path) as archive:
                    if not archive.infolist():
                        raise BadZipFile()
                    for wid, pages in _pages(archive, excluded).items():
                        try:
                            rows[wid] = _work(archive, path, aid, author, wid, pages, stamp)
                        except (ValueError, BadZipFile, EOFError, zlib.error):
                            storage.warnings[aid] = f'作者 {aid} のZIPで一部の作品を確認できません。'
                if _identity(path) != identity:
                    raise ValueError()
                cache = storage.listings[aid] = (path, identity, rows)
            for wid, item in cache[2].items():
                if wid in excluded:
                    continue
                if wid in found:
                    ambiguous.add(wid)
                found[wid] = item
        except (ValueError, OSError, BadZipFile, EOFError, RuntimeError, zlib.error):
            storage.warnings[aid] = f'作者 {aid} のZIPを読み取れません。内容を確認してください。'
    return {wid: item for wid, item in found.items() if wid not in ambiguous}
