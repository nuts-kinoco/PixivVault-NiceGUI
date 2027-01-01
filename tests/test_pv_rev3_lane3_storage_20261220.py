"""Windows-compatible local functional regressions for author-storage findings 6–8."""
from hashlib import sha256
import os
from pathlib import Path
from zipfile import ZipFile, ZipInfo

import pytest

from pixivvault_nicegui import author_storage as storage
from pixivvault_nicegui import native_storage_move as move
from pixivvault_nicegui.fs_paths import logical_path
from pixivvault_nicegui.job_failure import JobFailure, job_failure_text
from pixivvault_nicegui.native_profile import STORAGE_FOLDER
from test_author_storage_20261219 import Job, open_writer
from test_managed_downloads import Context


def _group(root, work='123', pages=2):
    rows = []
    for i in range(pages):
        data = f'local fixture {work} page {i}'.encode()
        source = root / f'source-{work}-{i}.bin'
        source.write_bytes(data)
        rows.append(storage.Source(source, f'Item({work})/{work}_p{i}.png',
                                   len(data), sha256(data).hexdigest()))
    return {work: rows}, rows


def _master(parent, rows, name='tester(456)'):
    author = parent / name
    for row in rows:
        target = author / row.name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(row.path.read_bytes())
    return author


def test_existing_bookmark_link_does_not_leave_new_links_or_index(tmp_path):
    writer = open_writer(tmp_path)
    group, rows = _group(tmp_path)
    master = _master(tmp_path, rows)
    star = tmp_path / '☆ブックマーク(11)' / rows[1].name
    star.parent.mkdir(parents=True)
    os.link(master / rows[1].name, star)
    try:
        with pytest.raises((ValueError, JobFailure)):
            writer.author_storage.publish('456', 'tester', group, lambda: None,
                                          bookmark=('22', 'link'))
        assert (master / rows[0].name).stat().st_nlink == 1
        assert (master / rows[1].name).stat().st_nlink == 2
        assert star.samefile(master / rows[1].name)
        assert not list((tmp_path / '☆ブックマーク(22)').rglob('*.png'))
        assert not (writer.author_storage.ledger / '456.json').exists()
    finally:
        writer.close()


def test_bookmark_verification_fault_rolls_back_all_new_links_and_allows_retry(tmp_path, monkeypatch):
    writer = open_writer(tmp_path)
    group, rows = _group(tmp_path)
    master = _master(tmp_path, rows)
    store = writer.author_storage
    real_check = storage.linked_pair

    def second_fails(first, second):
        if first.name.endswith('_p1.png'):
            raise ValueError('synthetic verification failure')
        return real_check(first, second)

    try:
        with monkeypatch.context() as scope:
            scope.setattr(storage, 'linked_pair', second_fails)
            with pytest.raises(ValueError):
                store.publish('456', 'tester', group, lambda: None,
                              bookmark=('22', 'link'))
        for row in rows:
            assert (master / row.name).read_bytes() == row.path.read_bytes()
            assert (master / row.name).stat().st_nlink == 1
        assert not list((tmp_path / '☆ブックマーク(22)').rglob('*.png'))
        assert not (store.ledger / '456.json').exists()
        store.publish('456', 'tester', group, lambda: None, bookmark=('22', 'link'))
        assert len(list((tmp_path / '☆ブックマーク(22)').rglob('*.png'))) == 2
        assert (store.ledger / '456.json').exists()
    finally:
        writer.close()


@pytest.mark.parametrize('fault', ['promotion', 'second-link', 'same-name-present'])
def test_storage_move_undoes_new_copies_not_unrelated_files(tmp_path, monkeypatch, fault):
    source, dest = tmp_path / 'src', tmp_path / 'dst'
    source.mkdir()
    dest.mkdir()
    keep = dest / 'already-present.bin'
    keep.write_bytes(b'keep')
    writer = open_writer(source)
    try:
        writer.run(Job(), Context())
        group, rows = _group(source, '734')
        master = _master(source, rows, 'second(457)')
        writer.author_storage.publish('457', 'second', group, lambda: None,
                                      bookmark=('22', 'link'))
    finally:
        writer.close()
    source_zip = source / 'tester(456).zip'
    original = source_zip.read_bytes()
    prior = dest / source_zip.name
    expected = {keep}
    if fault == 'same-name-present':
        prior.write_bytes(original)
        expected.add(prior)
    before_state = {p: (p.read_bytes(), p.stat().st_ino, p.stat().st_mtime_ns) for p in expected}
    rename, link = Path.rename, os.link

    def fault_rename(path, target):
        if path.name.startswith('.pixivvault-move-stage-'):
            raise PermissionError('controlled promotion refusal')
        return rename(path, target)

    def fault_link(src, dst, *args, **kwargs):
        path = Path(logical_path(dst))
        if path.name.endswith('_p1.png') and 'second(457)' in path.parts:
            raise PermissionError('controlled hardlink refusal')
        return link(src, dst, *args, **kwargs)

    with monkeypatch.context() as scope:
        if fault != 'second-link':
            scope.setattr(Path, 'rename', fault_rename)
        else:
            scope.setattr(os, 'link', fault_link)
        with pytest.raises(move.StorageMoveError):
            move.copy_and_verify_storage(source, dest)

    assert set(p for p in dest.rglob('*') if p.is_file()) == expected
    assert {p: (p.read_bytes(), p.stat().st_ino, p.stat().st_mtime_ns) for p in expected} == before_state
    assert not (dest / STORAGE_FOLDER).exists()
    assert not list(dest.glob('.pixivvault-move-stage-*'))
    assert keep.read_bytes() == b'keep'
    assert source_zip.read_bytes() == original
    for row in rows:
        assert (master / row.name).stat().st_nlink == 2
    move.copy_and_verify_storage(source, dest)
    assert (dest / STORAGE_FOLDER).is_dir()
    assert (dest / source_zip.name).read_bytes() == original
    assert len(list((dest / '☆ブックマーク(22)').rglob('*.png'))) == 2


class _LegacyJapaneseName(ZipInfo):
    def _encodeFilenameFlags(self):
        return self.filename.encode('cp932'), self.flag_bits & ~0x800


@pytest.mark.parametrize('name,legacy,blocked', [
    ('表紙.jpg', True, True),
    ('表紙.jpg', False, False),
    ('画像.jpg', True, False),
])
def test_legacy_zip_name_policy_keeps_old_bytes_and_has_exact_diagnostic(tmp_path, name, legacy, blocked):
    writer = open_writer(tmp_path)
    archive_path = tmp_path / 'tester(456).zip'
    writer.run(Job(), Context())  # establish the archive's author ownership first
    with ZipFile(archive_path, 'a') as archive:
        archive.writestr(_LegacyJapaneseName(name) if legacy else name, b'local fixture')
    before = archive_path.read_bytes()
    with ZipFile(archive_path) as archive:
        before_entries = len(archive.namelist())
    group, _ = _group(tmp_path, pages=1)
    store = writer.author_storage
    ledger = store.ledger / '456.json'
    existing_ledger = ledger.read_bytes()
    # Keep all historical test IDs. Rev5 changes only the previously accepted
    # unflagged CP932 case; UTF-8 and the earlier blocked case are unchanged.
    blocked = blocked or (legacy and not name.isascii())
    try:
        if blocked:
            with pytest.raises(JobFailure) as error:
                store.publish('456', 'tester', group, lambda: None)
            assert error.value.reason_code == 'author_zip_legacy_name'
            assert '元のZIP' in job_failure_text(error.value.reason_code)
            assert archive_path.read_bytes() == before
            assert ledger.read_bytes() == existing_ledger
            assert not (store.ledger / '456.pending').exists()
            assert not list(store.ledger.glob('*.part'))
            # Another author remains able to save, independent of this decision.
            store.publish('459', 'other', group, lambda: None)
            assert (tmp_path / 'other(459).zip').exists()
        else:
            store.publish('456', 'tester', group, lambda: None)
            assert archive_path.read_bytes() != before
        with ZipFile(archive_path, metadata_encoding='cp932' if blocked else None) as archive:
            disk_name = name.encode('cp932').decode('cp437') if legacy and not blocked else name
            assert archive.read(disk_name) == b'local fixture'
            assert len(archive.namelist()) == before_entries + (0 if blocked else 1)
    finally:
        writer.close()
