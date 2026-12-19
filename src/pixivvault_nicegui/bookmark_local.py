"""Read exact legacy bookmark evidence, and mirror verified pages without GETs."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat

from .author_storage import _ID, _member, _identity, linked_pair
from .job_failure import TargetExistsConflict
from .managed_downloads import _safe_path
from .managed_root_writer import writer_fence

_EXT = r'(?:png|jpe?g|webp)'


@dataclass(frozen=True)
class LocalBookmark:
    layout: str
    author_folder: str
    pages: tuple
    star_state: str


def _regular(path, *, link_ok):
    _safe_path(path.parent)
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode)
            or info.st_nlink not in ((1, 2) if link_ok else (1,))
            or getattr(info, 'st_file_attributes', 0) & 0x400):
        raise ValueError('bookmark member is not an owned regular file')
    return info


def _matching(parent, wid, *, direct_author=None):
    """Find only the current work by explicit ID; do not guess using title."""
    _safe_path(parent)
    if not parent.is_dir():
        return []
    flat = re.compile(fr'.*\({wid}\)(?:_([1-9][0-9]{{0,3}}))?\.{_EXT}\Z', re.I)
    page_name = re.compile(fr'{wid}_p([0-9]{{1,4}})\.{_EXT}\Z', re.I)
    old = re.compile(fr'{wid}_.+_p([0-9]{{1,4}})\.{_EXT}\Z', re.I)
    prefix = re.compile(fr'^.+?\({direct_author}\)_', re.I) if direct_author else None
    out = []
    for p in parent.iterdir():
        name = p.name
        if prefix is not None:
            head = prefix.match(name)
            if head is None:
                continue
            name = name[head.end():]
        m = flat.fullmatch(name)
        if m is not None:
            _regular(p, link_ok=True)
            out.append((int(m[1] or '1'), p))
        elif prefix is not None:
            m = old.fullmatch(name)
            if m is not None:
                _regular(p, link_ok=True)
                out.append((int(m[1]) + 1, p))
        elif name.endswith(f'({wid})'):
            _safe_path(p)
            for child in p.iterdir():
                m = page_name.fullmatch(child.name)
                if m is not None:
                    _regular(child, link_ok=True)
                    out.append((int(m[1]) + 1, child))
    return out


def _state(rows, count):
    if not rows:
        return 'absent'
    pages = sorted(n for n, _ in rows)
    return 'complete' if pages == list(range(1, count + 1)) else 'unverified'


def plan(storage, *, account, aid, wid, count, layout):
    if (not all(type(x) is str and _ID.fullmatch(x) for x in (account, aid, wid))
            or type(count) is not int or not 1 <= count <= 10000 or layout not in ('direct', 'link')
            or storage.author_held(aid)):
        return LocalBookmark(layout, '', (), 'unverified')
    storage._check()
    star = storage.parent / f'☆ブックマーク({account})'
    _safe_path(star)
    direct = _matching(star, wid, direct_author=aid)
    nested = []
    if star.is_dir():
        for p in star.iterdir():
            if p.name.endswith(f'({aid})'):
                nested.extend(_matching(p, wid))
    states = [_state(rows, count) for rows in (direct, nested)]
    if 'complete' in states:
        return LocalBookmark(layout, '', (), 'complete')
    if 'unverified' in states:
        return LocalBookmark(layout, '', (), 'unverified')

    folders = storage._candidates(aid, False)
    if len(folders) != 1:
        return LocalBookmark(layout, '', (), 'unverified' if folders else 'absent')
    source = folders[0]
    rows = _matching(source, wid)
    pages = tuple(p.relative_to(source).as_posix() for _, p in sorted(rows)) if _state(rows, count) == 'complete' else ()
    return LocalBookmark(layout, source.name, pages, 'absent')


def project(storage, *, account, aid, wid, count, layout, check):
    """Hardlink exact old master pages. Never overwrite or fetch absent data."""
    from .bookmark_projection import arcname

    with writer_fence(storage.writer.root):
        item = plan(storage, account=account, aid=aid, wid=wid, count=count, layout=layout)
        if item.star_state == 'complete':
            return
        if not item.pages or item.star_state != 'absent' or storage._candidates(aid):
            raise TargetExistsConflict()
        src = storage.parent / item.author_folder
        star = storage.parent / f'☆ブックマーク({account})'
        pairs = []
        for rel in item.pages:
            name = Path(rel).name
            master = src / _member(rel)
            if layout == 'direct':
                page_match = re.fullmatch(fr'{wid}_p([0-9]{{1,4}})\.({_EXT})', name, re.I)
                if page_match:
                    folder_title = Path(rel).parent.name
                    number, ext = page_match.groups()
                    name = folder_title + ('' if count == 1 else f'_{int(number) + 1}') + '.' + ext
                output = item.author_folder + '_' + arcname(name, wid)
            else:
                output = item.author_folder + '/' + rel
            target = star / _member(output)
            _regular(master, link_ok=False)
            _safe_path(target.parent)
            if target.exists() or target.is_symlink():
                raise TargetExistsConflict()
            pairs.append((master, target, _identity(master)))
        done = []
        try:
            for master, target, expected in pairs:
                check()
                storage._check()
                _regular(master, link_ok=False)
                if _identity(master) != expected:
                    raise TargetExistsConflict()
                _safe_path(target.parent)
                target.parent.mkdir(parents=True, exist_ok=True)
                _safe_path(target.parent)
                os.link(master, target)  # exclusive: even a competing creator wins
                done.append((master, target, expected))
                linked_pair(master, target)
            check()  # keep the final ownership check inside rollback
        except BaseException:
            for master, target, expected in reversed(done):
                # Roll back only the links created by this call. Never remove a
                # path if any third-party change made its identity uncertain.
                try:
                    linked_pair(master, target)
                    if _identity(target) == expected:
                        target.unlink()
                except (ValueError, OSError, RuntimeError):
                    pass
            raise
