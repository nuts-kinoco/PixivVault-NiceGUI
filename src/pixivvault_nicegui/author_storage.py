"""Native artwork destinations. Only the private ledger owns temporary files."""
from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, replace
from hashlib import sha256, file_digest
import errno
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import time
from urllib.parse import urlsplit
from uuid import uuid4
from zipfile import BadZipFile, ZipFile, ZIP_DEFLATED
import zlib

from .fs_paths import logical_path, native_io_path
from .job_failure import JobFailure, TargetExistsConflict
from .legacy_zip_export import (_INVALID_FILENAME, _page_names, author_zip_candidates,
                                largest_author_zip)
from .managed_downloads import _safe_path, _write, _read_bounded, _fsync_dir, _json_unique
from .managed_root_writer import writer_fence
from .native_profile import STORAGE_FOLDER, STORAGE_MARKER, STORAGE_IDENTITY, _owned_marker

LEDGER = 'author-storage'
_STAGE_RECORD = re.compile(r'[a-f0-9]{32}\.stage\Z')
# New stages can be attributed by file ID; previous unlabeled .part files
# are never swept. Leave a short recovery window in case an OS handle remains.
_ZIP_REPLACE_BUDGET = 0.75
_STAGE_STALE_NS = 60 * 60 * 1_000_000_000
_ID = re.compile(r'[1-9][0-9]{0,19}\Z')
# Reserved key in the existing ledger shape (container, list of safe members).
# Never a receipt binding: it names one verified archive member and its bytes.
_ARCHIVE_WITNESS = sha256(b'pixivvault.author-zip-witness.v1').hexdigest()


class _AuthorZipRenameFailed(Exception):
    pass


def _archive_witness_key(name):
    return sha256(b'pixivvault.author-zip-witness.v2:' + os.path.normcase(name).encode()).hexdigest()


def _component(name):
    if (not name or name.endswith((' ', '.')) or _INVALID_FILENAME.search(name)
            or any(ord(ch) < 32 for ch in name) or PureWindowsPath(name).name != name
            or re.fullmatch(r'(?i)(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?', name)):
        raise ValueError('unsafe output name')
    return name


def _member(name):
    for part in name.split('/'):
        _component(part)
    return name


@contextmanager
def _open_archive_bytes(path):
    from .managed_generations import _open_shared
    _safe_path(path, file=True)
    with _open_shared(path) as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink not in (0, 1)
                or getattr(info, 'st_file_attributes', 0) & 0x400):
            raise ValueError('unexpected author archive')
        yield stream


@contextmanager
def _open_archive(path):
    # Product readers keep a consistent descriptor and share delete. A
    # successful atomic replace can publish a new pathname concurrently.
    with _open_archive_bytes(path) as stream, ZipFile(stream) as archive:
        yield archive


def _digest(path):
    with _open_archive_bytes(path) as source:
        return file_digest(source, 'sha256').hexdigest()


def _identity(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _new(source, target):
    # A competing creator must win even after our last existence check.
    if os.name == 'nt':
        source.rename(target)
    else:
        os.link(source, target)
        source.unlink()


def _replace_zip(source, target, check):
    from .managed_generations import _posix_replace
    deadline = time.monotonic() + _ZIP_REPLACE_BUDGET
    delay = 0.015
    while True:
        check()
        try:
            os.replace(source, target)
            return
        except PermissionError as error:
            if os.name != 'nt' or getattr(error, 'winerror', None) not in (5, 32, 33):
                raise
            check()
            if _posix_replace(source, target):
                return
            remain = deadline - time.monotonic()
            if remain <= 0:
                raise JobFailure(reason_code='author_zip_busy') from None
            time.sleep(min(remain, delay))
            delay = min(delay * 2, 0.08)


def _regular_file_id(path):
    """Identity of a regular directory entry, independent of its number of links."""
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or not info.st_ino
            or getattr(info, 'st_file_attributes', 0) & 0x400):
        raise ValueError('expected regular file')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _remove_created_file(path, expected):
    """Remove only an entry we published, never a replacement or reparse path."""
    try:
        _safe_path(path.parent)
        current = _regular_file_id(path)
        if current[:2] != expected[:2]:
            return True  # a different file is not ours to remove
        if current != expected:
            return False  # another writer may have changed these bytes
        path.unlink()
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False
    return True


def _assert_appendable_legacy_names(source):
    # zipfile decodes unflagged names as CP437, which need not be their real
    # encoding. Refuse names an append would re-encode or normalize.
    with ZipFile(source) as archive:
        for member in archive.infolist():
            if ((not member.flag_bits & 0x800 and not member.orig_filename.isascii())
                    or member.orig_filename != member.filename
                    or chr(0x5C) in member.orig_filename):
                raise JobFailure(reason_code='author_zip_legacy_name')


def _json(path, value):
    temp = path.with_name(uuid4().hex + '.tmp')
    _write(temp, json.dumps(value, ensure_ascii=False).encode())
    os.replace(temp, path)
    _fsync_dir(path.parent)


def _load(path):
    return json.loads(_read_bounded(path, 128 << 20), object_pairs_hook=_json_unique)


def _inventory(path):
    """Read through EOF (including CRC), retain order, duplicates and directories."""
    rows = []
    with _open_archive(path) as archive:
        for entry in archive.infolist():
            with archive.open(entry) as stream:
                digest = file_digest(stream, 'sha256').hexdigest()
            rows.append((entry.filename, entry.file_size, entry.CRC, digest))
    if not rows:
        raise BadZipFile('empty archive')
    return rows


@dataclass(frozen=True)
class Source:
    path: Path
    name: str
    size: int
    digest: str
    aliases: tuple = ()


def artwork_sources(folder, receipt, urls=()):
    wid = receipt['work_id']
    title = _INVALID_FILENAME.sub('_', receipt['title'])
    rows = []
    for index, page in enumerate(receipt['files']):
        name, aliases = _page_names(receipt, index)
        if urls:
            filename = urlsplit(urls[index]).path.split('/')[-1]
            name = f'{title[:30]}({wid})/{_component(filename)}'
        rows.append(Source(folder / page['name'], name, page['bytes'], page['sha256'], tuple(aliases)))
    return rows


def _target(parent, container, member):
    _component(container)
    _member(member)
    path = parent / container
    return path if container.lower().endswith('.zip') else path / member


def linked_pair(first, second):
    for item in (first, second):
        _safe_path(item.parent)
        info = item.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 2
                or getattr(info, 'st_file_attributes', 0) & 0x400):
            raise ValueError('unexpected bookmark link')
    if first == second or not first.samefile(second):
        raise ValueError('bookmark source changed')
    return info.st_dev, info.st_ino, info.st_nlink


def read_member(parent, container, member, size, digest, *, master=None):
    path = _target(parent, container, member)
    if master is not None:
        expected = linked_pair(path, master)
        with path.open('rb') as stream:
            info = os.fstat(stream.fileno())
            if (info.st_dev, info.st_ino, info.st_nlink) != expected:
                raise ValueError('bookmark changed')
            data = stream.read(size + 1)
    elif container.lower().endswith('.zip'):
        _safe_path(path, file=True)
        try:
            with _open_archive(path) as archive:
                if archive.getinfo(member).file_size != size:
                    raise ValueError('member size changed')
                with archive.open(member) as stream:
                    data = stream.read(size + 1)
        except (BadZipFile, KeyError, RuntimeError, EOFError, zlib.error):
            raise ValueError('author ZIP unreadable') from None
    else:
        data = _read_bounded(path, size)
    if len(data) != size or sha256(data).hexdigest() != digest:
        raise ValueError('published content changed')
    return data


class AuthorStorage:
    def __init__(self, services, writer):
        self.services = services
        self.writer = writer
        self.base = native_io_path(writer.root.parent)
        self.parent = self.base.parent
        self.ledger = self.base / LEDGER
        self._cache = {}
        self._blocked_authors = set()
        self._held_watch = {}
        self.warnings = {}
        self.listings = {}
        self._verified_names = {}
        self.external = {}
        self.external_bindings = {}
        self._roots = None
        self._check()
        with writer_fence(writer.root):
            self.ledger.mkdir(exist_ok=True)
            self._roots = self._root_ids()
            for pending in self.ledger.glob('*.pending'):
                if not _ID.fullmatch(pending.stem):
                    continue  # unrelated private files are never replayed
                self._settle_pending(pending)
            self._reap_stages()

    def _pending_paths(self, pending, data):
        aid = pending.stem
        if not _ID.fullmatch(aid):
            raise ValueError('invalid pending author')
        target = self.parent / _component(data['name'])
        old = self.parent / _component(data['old']) if data['before'] is not None else None
        for path in (target, old):
            if path is not None and not path.name.lower().endswith(f'({aid}).zip'):
                raise ValueError('invalid pending destination')
        return target, old

    @staticmethod
    def _watch_stamp(paths):
        def stamp(path):
            try:
                _safe_path(path, file=True)
                return _identity(path)
            except (OSError, ValueError, RuntimeError) as error:
                return type(error).__name__, getattr(error, 'winerror', None)
        return tuple(stamp(path) for path in paths)

    def _hold_author(self, pending):
        aid = pending.stem
        try:
            paths = (pending, *(p for p in self._pending_paths(pending, _load(pending)) if p is not None))
        except (OSError, ValueError, JobFailure, TypeError, KeyError, RuntimeError, AttributeError):
            paths = (pending,)
        self._held_watch[aid] = paths, self._watch_stamp(paths)
        self._blocked_authors.add(aid)
        self.warnings[aid] = (f'作者 {aid} のZIPは保存が未確定のため新規保存を保留しました。'
                              '元のZIPを確認し、復旧後にライブラリを更新してください。')

    def _settle_pending(self, pending):
        aid = pending.stem
        try:
            self._recover(pending)
        except (OSError, ValueError, JobFailure, TypeError, KeyError, RuntimeError, AttributeError,
                BadZipFile, EOFError, zlib.error, NotImplementedError):
            self._hold_author(pending)
            return False
        if self.author_held(aid):
            self._blocked_authors.discard(aid)
            self._held_watch.pop(aid, None)
            self._cache.pop(aid, None)
            self.warnings.pop(aid, None)
        return True

    def _retry_changed_pending(self):
        from .managed_downloads import ManagedDownloadError
        for aid, (paths, previous) in tuple(self._held_watch.items()):
            if self._watch_stamp(paths) == previous:
                continue
            try:
                with writer_fence(self.writer.root, blocking=False):
                    if self._held_watch.get(aid) != (paths, previous):
                        continue
                    self._check()
                    self._settle_pending(paths[0])
            except ManagedDownloadError:
                continue  # a concurrent writer will not block the library refresh

    def author_held(self, aid):
        return aid in self._blocked_authors

    @staticmethod
    def _stage_identity(info):
        return [info.st_dev, info.st_ino, info.st_birthtime_ns if os.name == 'nt' else 0]

    def _reap_stages(self):
        # Caller holds the managed-root writer fence for all operations.
        # A valid record and unchanged single-link regular file are both
        # required. Unknown paths or replaced files are not ours to remove.
        cutoff = time.time_ns() - _STAGE_STALE_NS
        for record in self.ledger.glob('*.stage'):
            if not _STAGE_RECORD.fullmatch(record.name):
                continue
            stage = record.with_suffix('.part')
            try:
                _safe_path(record, file=True)
                if record.stat().st_mtime_ns > cutoff:
                    continue
                meta = _load(record)
                if (type(meta) is not dict or meta.get('version') != 1
                        or not isinstance(meta.get('author'), str)
                        or not _ID.fullmatch(meta['author']) or self.author_held(meta['author'])):
                    continue
                _safe_path(stage, file=True)
                if stage.exists():
                    info = stage.stat()
                    if info.st_mtime_ns > cutoff or self._stage_identity(info) != meta.get('identity'):
                        continue
                    stage.unlink()
                record.unlink()
            except (OSError, ValueError, TypeError, RuntimeError):
                continue  # keep indeterminate material; never touch live originals

    def _record_stage(self, stage, aid, identity):
        record = stage.with_suffix('.stage')
        _write(record, json.dumps(dict(version=1, author=aid, identity=identity)).encode())
        return _identity(record)[:2]

    def _clear_stage(self, stage, identity, record_id):
        # Do not clean a colliding UUID or a fragment/marker replaced by
        # someone else, even when the current write raises immediately.
        if identity is None:
            return
        try:
            self._check()
            _safe_path(stage, file=True)
            if stage.exists():
                if self._stage_identity(stage.stat()) != identity:
                    return
                stage.unlink()
            if record_id is not None:
                record = stage.with_suffix('.stage')
                _safe_path(record, file=True)
                if _identity(record)[:2] == record_id:
                    record.unlink()
        except (OSError, ValueError, RuntimeError):
            pass  # preserve uncertain fragments for conservative recovery

    def _root_ids(self):
        return tuple(_identity(path)[:2] for path in (self.parent, self.base, self.ledger))

    def _check(self):
        if self.base.name != STORAGE_FOLDER or self.writer.closed:
            raise ValueError('native destination unavailable')
        _safe_path(self.ledger)
        _owned_marker(self.base, STORAGE_MARKER, STORAGE_IDENTITY)
        if self._roots and self._roots != self._root_ids():
            raise ValueError('destination directory changed')

    def _viewer_pages(self):
        pages = native_io_path(self.writer.root) / 'viewer-pages'
        _safe_path(pages)
        if pages.exists():
            for folder in pages.iterdir():
                match = re.fullmatch(r'work-([1-9][0-9]{0,19})-(gif|page-[1-9][0-9]{0,3})', folder.name)
                if match:
                    yield folder, match[1], match[2] == 'gif'

    def discover(self, excluded):
        from .author_zip_catalog import discover
        self._check()
        self._retry_changed_pending()
        # Individual page receipts never establish a complete work.
        partial = {wid for _, wid, gif in self._viewer_pages() if not gif}
        entries = discover(self, set(excluded) | partial)
        self.external_bindings = {(row[1]['author_id'], row[2]): binding for row, binding in entries.values()}
        self.external = {wid: row for wid, (row, binding) in entries.items()}
        return tuple(self.external.values())

    def can_open(self, target):
        self._check()
        path = native_io_path(target)
        if path == self.parent:
            return True
        if not path.is_relative_to(self.parent):
            return False
        if any(self.parent / name == path for name, _ in self.external_bindings.values()):
            return True
        for index in self.ledger.glob('*.json'):
            if _ID.fullmatch(index.stem):
                for container, names in self._index(index.stem).values():
                    if container != path.relative_to(self.parent).parts[0]:
                        continue
                    for name in names:
                        item = _target(self.parent, container, name)
                        if path == item or path == item.parent:
                            return True
        return False

    def _index(self, aid, *, known_reads=False):
        if not _ID.fullmatch(aid):
            raise ValueError('invalid author')
        if self.author_held(aid) and not known_reads:
            return {}
        path = self.ledger / (aid + '.json')
        try:
            _safe_path(path, file=True)
            key = _identity(path)
        except FileNotFoundError:
            return {}
        cached = self._cache.get(aid)
        if cached is None or cached[0] != key:
            rows = _load(path)
            if not isinstance(rows, dict):
                raise ValueError('invalid author index')
            for proof, value in rows.items():
                if (not re.fullmatch(r'[a-f0-9]{64}(?:\.master)?', proof)
                        or not isinstance(value, list) or len(value) != 2):
                    raise ValueError('invalid author proof')
                container, members = value
                _component(container)
                if (not container.lower().endswith((f'({aid}).zip', f'({aid})'))
                        and not re.fullmatch(r'☆ブックマーク\([1-9][0-9]{0,19}\)', container)):
                    raise ValueError('invalid author destination')
                if not isinstance(members, list) or not members:
                    raise ValueError('invalid member list')
                for name in members:
                    _member(name)
            cached = key, rows
            self._cache[aid] = cached
        return cached[1]

    def binding(self, aid, proof):
        held = self.author_held(aid)
        try:
            # A previous committed binding is independent of pending. Each
            # member still has to match the caller's known size and digest.
            entries = self._index(aid, known_reads=held)
        except (OSError, ValueError, RuntimeError, TypeError, KeyError):
            if held:
                return None
            raise
        item = entries.get(proof)
        if item and proof + '.master' in entries:
            return (*item, entries[proof + '.master'])
        return item if held else item or self.external_bindings.get((aid, proof))

    def location(self, binding, index):
        return _target(self.parent, binding[0], binding[1][index])

    def checked_location(self, binding, index):
        path = self.location(binding, index)
        if len(binding) == 3:
            linked_pair(path, self.location(binding[2], index))
        else:
            _safe_path(path, file=True)
        return path

    def read(self, binding, index, entry):
        master = self.location(binding[2], index) if len(binding) == 3 else None
        return read_member(self.parent, binding[0], binding[1][index], entry['bytes'], entry['sha256'],
                           master=master)

    def _recover(self, pending):
        """Only commit the index for the exact published bytes. Never replay a write."""
        data = _load(pending)
        aid = pending.stem
        path, old = self._pending_paths(pending, data)

        def owned_prior_name(*names):
            return any(container in names
                       for container, _ in self._index(aid, known_reads=True).values())

        def owned_rediscovery(current):
            prior = data.get('prior_name')
            return (isinstance(prior, str) and prior.lower().endswith(f'({aid}).zip')
                    and _component(prior) == prior and owned_prior_name(prior)
                    and self._proven_archive(
                        current, self._index(aid, known_reads=True),
                        self._known_members(_inventory(current)), aid, prior_name=prior))

        def owned_legacy_transaction(current, phase):
            # A legacy archive has no prior ledger. A new-format transaction
            # records the exact preflight or staged file, inside the writer's
            # owned ledger. Never apply this recovery to an older intent.
            if old is None or data.get('legacy_zip') != 1:
                return False
            identity = data.get(phase + '_identity')
            if (not isinstance(identity, list) or len(identity) != 4
                    or any(type(value) is not int for value in identity)
                    or tuple(identity) != _identity(current)):
                return False
            return phase == 'before' or self._proven_archive(
                current, data['index'], self._known_members(_inventory(current)), aid)

        if path.exists() and _digest(path) == data['after']:
            # An old pending format alone cannot adopt an unmanaged ZIP
            # that an earlier release may have moved or overwritten.
            if (old is not None and not owned_prior_name(old.name, path.name)
                    and not owned_rediscovery(path) and not owned_legacy_transaction(path, 'after')):
                raise TargetExistsConflict()
            _json(self.ledger / (aid + '.json'), data['index'])
        elif old is not None:
            if not old.exists() and path.exists() and _digest(path) == data['before']:
                if (not owned_prior_name(old.name) and not owned_rediscovery(path)
                        and not owned_legacy_transaction(path, 'before')):
                    raise TargetExistsConflict()
                _new(path, old)
            if _digest(old) != data['before']:
                raise ValueError('unsettled author ZIP')
        elif path.exists():
            raise TargetExistsConflict()
        pending.unlink()

    def _candidates(self, aid, zipped=True):
        if not _ID.fullmatch(aid):
            raise ValueError('invalid author')
        suffix = f'({aid})' + ('.zip' if zipped else '')
        found = []
        for path in self.parent.iterdir():
            if path.name.startswith('☆ブックマーク(') or not path.name.lower().endswith(suffix):
                continue
            _safe_path(path, file=zipped)
            found.append(path)
        if len(found) > 1:
            self.warnings[aid] = f'作者 {aid} の保存先が{len(found)}件あります。最大のものを使います。'
        return sorted(found, key=lambda p: (-p.stat().st_size, p.name))

    @staticmethod
    def _read_folder_member(path):
        # A saved page can have one verified local star alias. This is
        # filename evidence only; writers still require their normal fences.
        _safe_path(path.parent)
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink not in (1, 2)
                or getattr(info, 'st_file_attributes', 0) & 0x400):
            raise ValueError('unexpected saved folder member')

    def existing(self, aid, wid, title, count):
        """Match explicit IDs first. Old title-only matches cannot prove ownership."""
        from .author_download import Difference
        from .legacy_zip_export import legacy_filename
        if self.author_held(aid):
            return Difference.UNKNOWN
        title = _INVALID_FILENAME.sub('_', title or wid)
        names = set()
        try:
            archives = self._candidates(aid)
            if archives:
                path = archives[0]
                stamp = _identity(path)
                cached = self._verified_names.get(aid)
                if not cached or cached[:2] != (path, stamp):
                    verified = tuple(row[0] for row in _inventory(path))
                    if _identity(path) != stamp:
                        raise BadZipFile()
                    cached = self._verified_names[aid] = (path, stamp, verified)
                names.update(cached[2])
            folders = self._candidates(aid, False)
            if folders:
                for path in folders[0].iterdir():
                    if path.name.endswith(f'({wid})'):
                        _safe_path(path)
                        for child in path.iterdir():
                            self._read_folder_member(child)
                            names.add(path.name + '/' + child.name)
                    elif (path.suffix.lower() in ('.png', '.jpg', '.webp', '.jpeg')
                          and (f'({wid})' in path.name or re.fullmatch(
                              re.escape(title) + r'(?:_[0-9]+)?\.[^.]+', path.name, re.I))):
                        self._read_folder_member(path)
                        names.add(path.name)
        except (OSError, ValueError, BadZipFile, EOFError, RuntimeError, zlib.error):
            self.warnings[aid] = f'作者 {aid} の保存先を確認できないため保留しました。'
            return Difference.UNKNOWN
        if not names:
            return Difference.NEW
        pages, uncertain = set(), False
        for name in names:
            match = re.fullmatch(r'.*\(' + wid + r'\)(?:_([0-9]+))?\.(?:png|jpe?g|webp)', name, re.I)
            if match:
                pages.add(int(match[1] or '1'))
            match = re.fullmatch(r'[^/]*\(' + wid + r'\)/' + wid + r'_p([0-9]+)\.(?:png|jpe?g|webp)', name, re.I)
            if match:
                pages.add(int(match[1]) + 1)
            if re.fullmatch(re.escape(title) + r'(?:_[0-9]+)?\.(?:png|jpe?g|webp)', name, re.I):
                uncertain = True
        if count == 1 and any(legacy_filename(title, wid, 0, 1, ext) in names for ext in ('png','jpg','webp')):
            return Difference.SKIPPED
        if pages:
            if pages == set(range(1, count + 1)):
                return Difference.SKIPPED
            return Difference.MISSING if max(pages) <= count else Difference.UNKNOWN
        return Difference.UNKNOWN if uncertain else Difference.NEW

    def remember_bookmark(self, operation, aid, kind, wid):
        exports = self.services.save_exports
        account = exports.account
        if not account or not _ID.fullmatch(account):
            raise ValueError('bookmark account not verified')
        layout = self.services.preferences.get_setting('bookmark_download_mode', 'direct')
        path = self.ledger / ('bookmark-' + sha256(operation.encode()).hexdigest())
        value = [aid, kind, wid, account, layout]
        if path.exists():
            if _load(path) != value:
                raise ValueError('bookmark intent changed')
        else:
            _json(path, value)

    def bookmark_for(self, job, kind='illustration', wid=None, aid=None):
        owner = self.services.author_media.owner_jobs(kind)
        for operation in owner.operation_ids(job.job_id):
            path = self.ledger / ('bookmark-' + sha256(operation.encode()).hexdigest())
            if path.exists():
                author, media, work, account, layout = _load(path)
                if (author != aid or media != kind or work != (wid or job.target_id)
                        or account != self.services.save_exports.account):
                    raise ValueError('bookmark request changed')
                return account, layout
        return None

    def _zip_enabled(self, aid):
        s = self.services
        if s.preferences.get_setting('zip_all_after_download', '1') == '1':
            return True
        setting = s.author_media.author_zip_setting(aid)
        if setting is None:
            default = s.preferences.get_setting('auto_archive_new_users', '0') == '1'
            if s.library_repository is None:
                return default
            s._assert_legacy_library_source()
            setting = s.library_repository.author_zip_flags({aid}, new_author_default=default)[aid]
            s._assert_legacy_library_source()
        return bool(setting)

    @staticmethod
    def _archive_names(aid, index):
        return {container for container, _ in index.values()
                if container.lower().endswith(f'({aid}).zip')}

    def owned_archive(self, aid, index=None):
        self._check()
        entries = self._index(aid) if index is None else index
        found = []
        for name in self._archive_names(aid, entries):
            path = self.parent / _component(name)
            _safe_path(path, file=True)
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            found.append(path)
        return largest_author_zip(sorted(found)) if found else None

    def _resolve_archive(self, aid, title, stem, index):
        target = self.parent / (stem + '.zip')
        candidates = author_zip_candidates(self.parent, aid)
        names = self._archive_names(aid, index)
        if not candidates:
            # A deleted archive is never confused with an unreadable one.
            # A case variant or invalid path cannot fall through to overwrite.
            missing = set()
            for name in names:
                old = self.parent / _component(name)
                _safe_path(old, file=True)
                try:
                    old.lstat()
                except FileNotFoundError:
                    missing.add(name)
                else:
                    candidates.append(old)
            if not candidates:
                for key, (container, _) in tuple(index.items()):
                    if container in missing:
                        del index[key]
                return None, target, None, False

        # Match the library view for equal-size ZIPs, independently of
        # enumeration order; file size remains the deciding criterion.
        old = largest_author_zip(sorted(candidates, key=lambda path: path.name))
        _safe_path(old, file=True)
        prior_name = next((name for name in sorted(names)
                           if os.path.normcase(name) == os.path.normcase(old.name)), None)
        if prior_name is None:
            missing = []
            for name in names:
                prior = self.parent / _component(name)
                _safe_path(prior, file=True)
                try:
                    prior.lstat()
                except FileNotFoundError:
                    missing.append(name)
            if len(missing) > 1:
                raise TargetExistsConflict()
            prior_name = missing[0] if missing else None
        legacy = prior_name is None
        if prior_name == old.name:
            prior_name = None

        if len(candidates) > 1:
            self.warnings[aid] = f'作者 {aid} のZIPが{len(candidates)}件あります。最大のものを使います。'
            target = old  # never merge or rename a multiple-archive selection
        elif old == target:
            target = old  # preserve the actual spelling on Windows
        else:
            alias = old.stem[:-len(f'({aid})')]
            if alias.startswith(title + '(') and alias.endswith(')'):
                target = old
            else:
                renamed = f'{title}({alias})({aid}).zip'
                if len(renamed) <= 150:
                    target = self.parent / _component(renamed)
                else:
                    self.warnings[aid] = f'作者 {aid} のZIP名が長いため、旧名を省きました。'
                if target.exists() or target.is_symlink():
                    self.warnings[aid] = f'作者 {aid} のZIP改名先が既にあります。現在の名前を使います。'
                    target = old
        return old, target, prior_name, legacy

    @staticmethod
    def _known_members(inventory):
        known = defaultdict(list)
        for name, size, _, digest in inventory:
            known[name.casefold()].append((name, size, digest))
        return known

    def _proven_archive(self, old, index, known, aid, *, prior_name=None):
        # A moved archive must independently match the receipt or witness
        # attached to its former ledger path, never its new ID suffix alone.
        ledger_name = old.name if prior_name is None else prior_name

        def matches(name, size, digest):
            return known.get(name.casefold(), ()) == [(name, size, digest)]

        witness = index.get(_archive_witness_key(ledger_name))
        if witness is None:
            primary = index.get(_ARCHIVE_WITNESS)
            if primary is not None and primary[0] == ledger_name:
                witness = primary
        if witness is not None:
            name, rows = witness
            metadata, slash, member = rows[0].partition('/')
            size, dot, digest = metadata.partition('.')
            return (name == ledger_name and len(rows) == 1 and slash and dot
                    and size.isascii() and size.isdecimal() and 0 < len(size) <= 20
                    and re.fullmatch(r'[a-f0-9]{64}', digest) is not None
                    and matches(member, int(size), digest))

        # Pre-upgrade ledgers did not store a witness. A still-retained receipt
        # identified by the old ledger proof establishes content ownership.
        def proves(proof, files):
            destination = index.get(proof)
            return (destination is not None and destination[0] == ledger_name and files
                    and len(destination[1]) == len(files)
                    and all(matches(member, page['bytes'], page['sha256'])
                            for member, page in zip(destination[1], files)))

        for entry in self.writer._generations.state_snapshot()['entries'].values():
            proof = entry['sha256']
            if proof not in index or index[proof][0] != ledger_name:
                continue
            try:
                receipt, actual = self.writer._receipt(entry['relative_receipt'], verify_pages=False)
                if proof == actual and receipt['author_id'] == aid and proves(proof, receipt['files']):
                    return True
            except (OSError, ValueError, JobFailure, TypeError, KeyError):
                continue
        for folder, _, _ in self._viewer_pages():
            try:
                from .managed_downloads import MAX_RECEIPT_BYTES
                raw = _read_bounded(folder / 'receipt.json', MAX_RECEIPT_BYTES)
                proof = sha256(raw).hexdigest()
                if proof not in index or index[proof][0] != ledger_name:
                    continue
                receipt = json.loads(raw, object_pairs_hook=_json_unique)
                if receipt['record']['author_id'] == aid and proves(proof, [receipt['file']]):
                    return True
            except (OSError, ValueError, JobFailure, TypeError, KeyError):
                continue
        for kind, owner in (('novel', self.services.novel_jobs), ('ugoira', self.services.ugoira)):
            if owner is None:
                continue
            try:
                entries = owner.saved_entries() if kind == 'novel' else owner.library()
                for entry in entries:
                    source, rows = self.media(kind, entry)
                    if source['author_id'] == aid and proves(source['proof'], [
                            {'bytes': row.size, 'sha256': row.digest} for row in rows]):
                        return True
            except (OSError, ValueError, JobFailure, TypeError, KeyError):
                continue
        return False

    def existing_update_page(self, record, previous, index, url):
        # The original keeps the already saved page at the same name even
        # when updateDate changes. Reuse only the accepted prior receipt,
        # not a same-title member guessed from an unowned/legacy ZIP.
        _, receipt, proof = previous
        if receipt['author_id'] != record.author_id or index >= receipt['page_count']:
            return None
        entries = self._index(record.author_id)
        binding = entries.get(proof)
        if not binding or proof + '.master' in entries or binding[0].startswith('☆ブックマーク('):
            return None
        if binding[0].lower().endswith('.zip') != self._zip_enabled(record.author_id):
            return None
        page = receipt['files'][index]
        filename = urlsplit(url).path.rsplit('/', 1)[-1]
        ext = {'jpeg': 'jpg', 'png': 'png', 'webp': 'webp'}[page['format']]
        suffixes = ('.jpg', '.jpeg') if ext == 'jpg' else ('.' + ext,)
        if not filename.lower().endswith(suffixes):
            return None
        if self.services.preferences.get_setting('use_work_folder', '0') == '1':
            title = _INVALID_FILENAME.sub('_', record.title)
            name = f'{title[:30]}({record.remote_id})/{_component(filename)}'
        else:
            from .legacy_zip_export import legacy_filename
            name = legacy_filename(record.title, record.remote_id, index, record.page_count, ext)
        if binding[1][index].casefold() != name.casefold():
            return None
        return self.read(binding, index, page)

    def publish_viewer_page(self, aid, author, proof, member, data, digest, check):
        # Legacy unprojected page: stage exactly one already verified item.
        # The caller holds the writer and work locks. Keep crash ownership of
        # the local fragment, and never inspect or convert the author's catalog.
        stage = self.ledger / (uuid4().hex + '.part')
        fragment_id = record_id = None
        try:
            with stage.open('xb') as stream:
                fragment_id = self._stage_identity(os.fstat(stream.fileno()))
                record_id = self._record_stage(stage, aid, fragment_id)
                _fsync_dir(self.ledger)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            row = Source(stage, member, len(data), digest)
            self.publish(aid, author, {proof: [row]}, check)
        finally:
            self._clear_stage(stage, fragment_id, record_id)

    def publish(self, aid, author, groups, check, *, convert=False, bookmark=None):
        with writer_fence(self.writer.root):
            self._check()
            pending = self.ledger / (aid + '.pending') if _ID.fullmatch(aid) else None
            if pending is None:
                raise ValueError('invalid author')
            if pending.exists() or pending.is_symlink() or self.author_held(aid):
                if not self._settle_pending(pending):
                    raise JobFailure(reason_code='author_zip_unsettled') from None
            title = _INVALID_FILENAME.sub('_', author)
            stem = _component(f'{title}({aid})')
            index = dict(self._index(aid))
            if bookmark or not (convert or self._zip_enabled(aid)):
                self._folders(aid, stem, groups, index, check, bookmark)
                _json(self.ledger / (aid + '.json'), index)
                return
            old, target, prior_name, legacy = self._resolve_archive(aid, title, stem, index)
            if target != old and (target.exists() or target.is_symlink()):
                self.warnings[aid] = f'作者 {aid} のZIPの保存先に既存ファイルがあるため、変更しません。'
                raise TargetExistsConflict()
            try:
                try:
                    self._archive(old, target, groups, dict(index), check, pending,
                                  prior_name=prior_name, legacy=legacy)
                except _AuthorZipRenameFailed as error:
                    # Legacy keeps the current name if rename is unavailable.
                    # Retry only when the prior transaction established that
                    # its owned intent was removed without any publication.
                    expected_id, expected_hash = error.args
                    if (pending.exists() or pending.is_symlink() or _identity(old) != expected_id
                            or _digest(old) != expected_hash):
                        raise error.__cause__ from None
                    self.warnings[aid] = f'作者 {aid} のZIPを改名できません。現在の名前を使います。'
                    self._archive(old, old, groups, index, check, pending,
                                  prior_name=prior_name, legacy=legacy)
            except (BadZipFile, EOFError, zlib.error, NotImplementedError):
                raise JobFailure(reason_code='author_zip_invalid') from None

    def _archive(self, old, target, groups, index, check, pending, *, prior_name=None, legacy=False):
        before = _digest(old) if old else None
        old_id = _identity(old) if old else None
        original = _inventory(old) if old else []
        known = self._known_members(original)
        if old and not legacy and not self._proven_archive(old, index, known, pending.stem, prior_name=prior_name):
            self.warnings[pending.stem] = f'作者 {pending.stem} のZIPの中身を管理記録と照合できず、変更しません。'
            raise TargetExistsConflict()
        additions = []
        witness = None
        if old and (old != target or prior_name is not None):
            ledger_name = prior_name or old.name
            index.update({key: [target.name, names] for key, (container, names) in index.items()
                          if container == ledger_name})
            old_key = _archive_witness_key(ledger_name)
            new_key = _archive_witness_key(target.name)
            if old_key != new_key and old_key in index:
                index[new_key] = index.pop(old_key)
        owners = {}
        for proof, rows in groups.items():
            names = []
            for row in rows:
                name = _member(row.name)
                matches = [item for key in dict.fromkeys(n.casefold() for n in (name, *row.aliases))
                           for item in known.get(key, ())]
                if matches:
                    if len(matches) != 1 or matches[0][1:] != (row.size, row.digest):
                        raise TargetExistsConflict()
                    name = matches[0][0]
                    # A single legacy alias with identical bytes needs no
                    # second copy. Never let two incoming proofs claim the same
                    # alias in this operation or overwrite mismatching members.
                    if row.aliases and name in owners and owners[name] != proof:
                        raise TargetExistsConflict()
                else:
                    additions.append(row)
                    known[name.casefold()].append((name, row.size, row.digest))
                owners[name] = proof
                names.append(name)
                if witness is None:
                    witness = f'{row.size}.{row.digest}/{name}'
            index[proof] = [target.name, names]
        if witness is not None:
            primary = index.get(_ARCHIVE_WITNESS)
            key = (_ARCHIVE_WITNESS if primary is None or primary[0] == target.name
                   else _archive_witness_key(target.name))
            index[key] = [target.name, [witness]]
        if old and additions:
            _safe_path(old, file=True)
            _assert_appendable_legacy_names(old)
        required = (old_id[2] if old else 0) + sum(r.size for r in additions)
        if additions and shutil.disk_usage(self.ledger).free < required:
            raise OSError(errno.ENOSPC, 'author archive')
        stage = self.ledger / (uuid4().hex + '.part')
        fragment_id = record_id = pending_id = None
        published = False
        try:
            after = before
            if additions:
                with stage.open('xb+') as stream:
                    fragment_id = self._stage_identity(os.fstat(stream.fileno()))
                    record_id = self._record_stage(stage, pending.stem, fragment_id)
                    _fsync_dir(self.ledger)
                    if old:
                        with old.open('rb') as source:
                            shutil.copyfileobj(source, stream, 1 << 20)
                        _assert_appendable_legacy_names(stream)
                    with ZipFile(stream, 'a' if old else 'w', ZIP_DEFLATED, allowZip64=True) as archive:
                        for row in additions:
                            _safe_path(row.path, file=True)
                            with row.path.open('rb') as source, archive.open(
                                    row.name, 'w', force_zip64=row.size >= (1 << 31)) as output:
                                shutil.copyfileobj(source, output, 1 << 20)
                    stream.flush()
                    os.fsync(stream.fileno())
                stage_id = _identity(stage)
                actual = _inventory(stage)
                if (actual[:len(original)] != original or
                        [(n, size, digest) for n, size, _, digest in actual[len(original):]]
                        != [(r.name, r.size, r.digest) for r in additions]):
                    raise BadZipFile('archive verification failed')
                after = _digest(stage)
            if after is None:
                raise ValueError('empty publication')
            def prepublish():
                check()
                self._check()
                if old and (_identity(old) != old_id or _digest(old) != before):
                    raise TargetExistsConflict()
                if old != target and (target.exists() or target.is_symlink()):
                    raise TargetExistsConflict()
                if additions and (_identity(stage) != stage_id or _digest(stage) != after):
                    raise BadZipFile('candidate changed')

            # No durable intent until stop/root/destination checks pass.
            prepublish()
            intent = dict(name=target.name, old=old.name if old else None,
                          before=before, after=after, index=index)
            if prior_name is not None:
                intent['prior_name'] = prior_name
            if legacy:
                intent.update(legacy_zip=1, before_identity=old_id,
                              after_identity=stage_id if additions else old_id)
            _json(pending, intent)
            pending_id = _identity(pending)
            if old is None:
                prepublish()
                _new(stage, target)
            else:
                if old != target:
                    prepublish()
                    try:
                        _new(old, target)
                    except OSError as error:
                        raise _AuthorZipRenameFailed(old_id, before) from error
                if additions:
                    def still_ready():
                        check()
                        self._check()
                        if _identity(target) != old_id:
                            raise TargetExistsConflict()
                        if _identity(stage) != stage_id:
                            raise BadZipFile('candidate changed')
                    try:
                        _replace_zip(stage, target, still_ready)
                    except BaseException:
                        if old != target and _digest(target) == before:
                            _new(target, old)
                        raise
                elif old == target:
                    prepublish()
            published = True
            if _digest(target) != after:
                raise BadZipFile('published archive changed')
            _json(self.ledger / (pending.stem + '.json'), index)
            pending.unlink()
        except BaseException:
            if pending_id is not None and not published:
                self._discard_unpublished(pending, pending_id, old, old_id, before, target)
            raise
        finally:
            self._clear_stage(stage, fragment_id, record_id)

    def _discard_unpublished(self, pending, pending_id, old, old_id, before, target):
        try:
            self._check()
            _safe_path(pending, file=True)
            if _identity(pending) != pending_id:
                return
            if old is not None and (_identity(old) != old_id or _digest(old) != before):
                return
            if old != target and (target.exists() or target.is_symlink()):
                return
            pending.unlink()
            _fsync_dir(self.ledger)
        except (OSError, ValueError, RuntimeError):
            pass  # no deletion when current proof cannot exclude publication

    def media(self, kind, entry):
        from .bookmark_projection import novel_snapshot, ugoira_snapshot
        if kind == 'novel':
            source = novel_snapshot(self.services, entry.work_id, entry.output_format, saved=entry)
        else:
            spec = entry['spec']
            source = ugoira_snapshot(self.services, spec['work_id'], spec['output'], entry=entry)
        return source, [Source(row['path'], row['relative'], row['bytes'], row['sha256'])
                        for row in source['files']]

    def publish_media(self, job, kind, entry, check):
        source, rows = self.media(kind, entry)
        aid = source['author_id']
        wid = entry.work_id if kind == 'novel' else entry['spec']['work_id']
        bookmark = self.bookmark_for(job, kind, wid, aid)
        self.publish(aid, source['author'], {source['proof']: rows}, check, bookmark=bookmark)

    def media_reader(self, kind, entry):
        source, rows = self.media(kind, entry)
        binding = self.binding(source['author_id'], source['proof'])
        if not binding:
            return _read_bounded
        by_path = {native_io_path(row.path): i for i, row in enumerate(rows)}

        def read(path, limit):
            index = by_path[native_io_path(path)]
            row = rows[index]
            if row.size > limit:
                raise ValueError('media limit exceeded')
            return self.read(binding, index, dict(bytes=row.size, sha256=row.digest))
        return read

    def convert(self, only_author=None):
        """The index is the per-author checkpoint. Retain the original CAS in full."""
        writer = self.writer
        snapshot = writer.catalog_snapshot_tolerant()
        groups = defaultdict(dict)
        authors, tokens = {}, defaultdict(dict)
        skipped = len(snapshot.unreadable)
        media_entries = defaultdict(list)
        viewer_entries = defaultdict(list)

        def pending(aid, proof):
            if only_author and aid != only_author:
                return False
            binding = self.binding(aid, proof)
            return not binding or (only_author and not binding[0].lower().endswith('.zip')
                                   and not binding[0].startswith('☆ブックマーク('))

        def add(aid, proof, rows):
            binding = self.binding(aid, proof)
            if binding:
                rows = [replace(row, path=self.checked_location(binding, i)) for i, row in enumerate(rows)]
            groups[aid][proof] = rows

        for relative, receipt, proof in sorted(snapshot.receipts, key=lambda item: item[1]['saved_at']):
            aid, wid = receipt['author_id'], receipt['work_id']
            if not pending(aid, proof):
                continue
            if len(snapshot.source_pages[wid]) != receipt['page_count']:
                skipped += 1
                continue
            add(aid, proof, artwork_sources(native_io_path(writer.root / relative).parent, receipt))
            authors[aid] = receipt['author_name']
            tokens[aid][wid] = (proof, snapshot.work_tokens[wid])
        from .managed_downloads import MAX_RECEIPT_BYTES
        from .viewer_exports import source as viewer_source
        from .legacy_zip_export import legacy_filename
        for folder, wid, gif in self._viewer_pages():
            try:
                raw = _read_bounded(folder / 'receipt.json', MAX_RECEIPT_BYTES)
                packet = json.loads(raw, object_pairs_hook=_json_unique)
                proof = sha256(raw).hexdigest()
                if not pending(packet['record']['author_id'], proof):
                    continue
                page = 0 if gif else packet['page_no']
                count = 1 if gif else packet['record']['page_count']
                identity = dict(work_id=wid, page_no=page, page_count=count, sha256=proof,
                                receipt=f'viewer-pages/{folder.name}/receipt.json',
                                use_work_folder=False, original_name=None)
                meta, data, _, ext = viewer_source(writer, identity)
                aid = meta['author_id']
                title = _INVALID_FILENAME.sub('_', meta['title'])
                name = f'{title}({wid}).gif' if gif else legacy_filename(title, wid, page, count, ext)
                add(aid, proof, [Source(folder / packet['file']['name'], name, len(data), sha256(data).hexdigest())])
                viewer_entries[aid].append(identity)
                authors.setdefault(aid, meta['author_name'])
            except (OSError, ValueError, JobFailure, TypeError, KeyError):
                skipped += 1
        for kind, owner in (('novel', self.services.novel_jobs), ('ugoira', self.services.ugoira)):
            if owner is None:
                continue
            try:
                entries = owner.saved_entries() if kind == 'novel' else owner.library()
            except (OSError, ValueError, JobFailure):
                if only_author:
                    raise
                skipped += 1
                continue
            for entry in entries:
                source, rows = self.media(kind, entry)
                aid, proof = source['author_id'], source['proof']
                if not pending(aid, proof):
                    continue
                add(aid, proof, rows)
                media_entries[aid].append((kind, owner, entry))
                authors.setdefault(aid, source['author'])
        success = 0
        failed = []
        for aid, group in groups.items():
            def recheck():
                if self.services.closing:
                    raise ValueError('destination closing')
                for identity in viewer_entries[aid]:
                    viewer_source(writer, identity)
                for kind, owner, entry in media_entries[aid]:
                    if kind == 'novel':
                        chapters = (entry.metadata or {}).get('chapters', ())
                        current = owner.current(entry.work_id, entry.output_format,
                                                chapter_ids=chapters if len(chapters) > 1 else ())
                    else:
                        current = owner.current(entry['spec']['work_id'], entry['spec']['output'])
                    if current != entry:
                        raise ValueError('media source changed')
                for wid, (proof, token) in tokens[aid].items():
                    current = writer.verified_saved_receipt(wid)
                    if (current is None or current[2] != proof or writer._generations.work_state_token(wid) != token
                            or len(writer.visible_source_pages(wid)) != current[1]['page_count']):
                        raise ValueError('conversion source changed')
            try:
                with writer_fence(writer.root):
                    recheck()
                    self.publish(aid, authors[aid], group, recheck, convert=True)
                success += 1
            except (OSError, ValueError, JobFailure) as exc:
                if only_author:
                    raise
                from .job_failure import job_failure_code, job_failure_text
                failed.append(f'{aid}（{job_failure_text(job_failure_code(exc))}）')
        result = f'ZIP変換済み {success} 作者、隔離・読取不可 {skipped} 件、保留 {len(failed)} 作者。'
        if failed:
            result += ' '.join(failed[:5]) + ' 確認後にもう一度実行してください。'
        return result

    def _folders(self, aid, stem, groups, index, check, bookmark):
        folders = self._candidates(aid, False)
        main = folders[0] if folders else self.parent / stem
        if bookmark:
            account, layout = bookmark
            if not _ID.fullmatch(account) or layout not in ('link', 'direct') or self._candidates(aid):
                raise TargetExistsConflict()
            star = self.parent / f'☆ブックマーク({account})'
        plan, links = {}, {}
        for proof, rows in groups.items():
            names = []
            for row in rows:
                name = _member(row.name)
                if not bookmark or folders:
                    plan[main / name] = row
                if bookmark:
                    from .bookmark_projection import arcname
                    master = main / name
                    ids = re.findall(r'\(([1-9][0-9]*)\)', name)
                    flat = arcname(name, ids[-1]) if ids else Path(name).name
                    name = _member(stem + '/' + name if layout == 'link' else stem + '_' + flat)
                    if folders:
                        links[star / name] = master
                    else:
                        plan[star / name] = row
                names.append(name)
            index[proof] = [(star if bookmark else main).name, names]
            if bookmark and folders:
                index[proof + '.master'] = [main.name, [row.name for row in rows]]
        for link, master in links.items():
            _safe_path(link.parent)
            if link.exists() or link.is_symlink():
                raise TargetExistsConflict()
        for path, row in plan.items():
            _safe_path(path, file=True)
            if path.exists() and _digest(path) != row.digest:
                raise TargetExistsConflict()
        check()
        for path, row in plan.items():
            if not path.exists():
                _safe_path(path.parent)
                path.parent.mkdir(parents=True, exist_ok=True)
                temp = self.ledger / (uuid4().hex + '.part')
                fragment_id = record_id = None
                try:
                    _safe_path(row.path, file=True)
                    with row.path.open('rb') as source, temp.open('xb') as dest:
                        fragment_id = self._stage_identity(os.fstat(dest.fileno()))
                        record_id = self._record_stage(temp, aid, fragment_id)
                        _fsync_dir(self.ledger)
                        shutil.copyfileobj(source, dest)
                        dest.flush()
                        os.fsync(dest.fileno())
                    if _digest(temp) != row.digest:
                        raise ValueError('source changed')
                    _new(temp, path)
                finally:
                    self._clear_stage(temp, fragment_id, record_id)
            if _digest(path) != row.digest:
                raise TargetExistsConflict()
        created = []
        try:
            for link, master in links.items():
                _safe_path(link.parent)
                link.parent.mkdir(parents=True, exist_ok=True)
                _safe_path(link.parent)
                _safe_path(master, file=True)
                identity = _regular_file_id(master)
                os.link(master, link)
                created.append((link, identity))
                linked_pair(master, link)
        except BaseException:
            # Do not use linked_pair for rollback: link count is precisely
            # what may have invalidated a link made by this attempt.
            cleaned = [_remove_created_file(link, identity) for link, identity in reversed(created)]
            if not all(cleaned):
                raise JobFailure(reason_code='bookmark_link_rollback_unconfirmed') from None
            raise
