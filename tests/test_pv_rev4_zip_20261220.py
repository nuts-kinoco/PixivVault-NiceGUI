"""Rev4 ZIP compatibility: byte-only isolated author storage fixtures."""
from hashlib import sha256
from zipfile import ZipFile, ZipInfo

import pytest

from pixivvault_nicegui import author_storage as implementation
from pixivvault_nicegui.job_failure import JobFailure, TargetExistsConflict
from test_author_storage_20261219 import open_writer


AUTHOR_ID = '456'


def _source(root, name, data):
    source = root / ('source-' + sha256(name.encode()).hexdigest()[:16] + '.bin')
    source.write_bytes(data)
    return implementation.Source(source, name, len(data), sha256(data).hexdigest())


def _publish(writer, row, *, author='tester', check=lambda: None):
    proof = sha256(row.name.encode()).hexdigest()
    writer.author_storage.publish(AUTHOR_ID, author, {proof: [row]}, check)
    return proof


def test_recreate_archive_deleted_by_user(tmp_path):
    writer = open_writer(tmp_path)
    try:
        first_proof = _publish(writer, _source(tmp_path, 'work(123).png', b'first'))
        target = tmp_path / 'tester(456).zip'
        target.unlink()  # the test fixture only
        second_proof = _publish(writer, _source(tmp_path, 'work(124).png', b'second'))
        with ZipFile(target) as archive:
            assert archive.namelist() == ['work(124).png']
            assert archive.read('work(124).png') == b'second'
        assert writer.author_storage.binding(AUTHOR_ID, first_proof) is None
        assert writer.author_storage.binding(AUTHOR_ID, second_proof)[0] == target.name
    finally:
        writer.close()


def test_rediscover_externally_renamed_archive(tmp_path):
    writer = open_writer(tmp_path)
    try:
        first_proof = _publish(writer, _source(tmp_path, 'work(123).png', b'first'))
        original = tmp_path / 'tester(456).zip'
        moved = tmp_path / 'alias(456).zip'
        original.rename(moved)  # the test fixture only
        second_proof = _publish(writer, _source(tmp_path, 'work(124).png', b'second'))
        expected = tmp_path / 'tester(alias)(456).zip'
        assert list(tmp_path.glob('*.zip')) == [expected]
        with ZipFile(expected) as archive:
            assert archive.namelist() == ['work(123).png', 'work(124).png']
            assert archive.read('work(123).png') == b'first'
            assert archive.read('work(124).png') == b'second'
        assert writer.author_storage.binding(AUTHOR_ID, first_proof)[0] == expected.name
        assert writer.author_storage.binding(AUTHOR_ID, second_proof)[0] == expected.name
    finally:
        writer.close()
    writer = open_writer(tmp_path)
    try:
        assert writer.author_storage.binding(AUTHOR_ID, first_proof)[0] == expected.name
    finally:
        writer.close()


def test_rediscovery_does_not_claim_replacement_of_managed_archive(tmp_path):
    writer = open_writer(tmp_path)
    try:
        _publish(writer, _source(tmp_path, 'work(123).png', b'first'))
        target = tmp_path / 'tester(456).zip'
        target.unlink()
        alien = tmp_path / 'alias(456).zip'
        with ZipFile(alien, 'w') as archive:
            archive.writestr('work(123).png', b'alien')
        before = alien.read_bytes()
        with pytest.raises(TargetExistsConflict):
            _publish(writer, _source(tmp_path, 'work(124).png', b'second'))
        assert alien.read_bytes() == before
        assert not target.exists()
    finally:
        writer.close()


class _Cp932Name(ZipInfo):
    def _encodeFilenameFlags(self):
        return self.filename.encode('cp932'), self.flag_bits & ~0x800


def test_unflagged_non_ascii_without_backslash_is_rejected_before_write(tmp_path):
    writer = open_writer(tmp_path)
    try:
        _publish(writer, _source(tmp_path, 'work(123).png', b'first'))
        target = tmp_path / 'tester(456).zip'
        with ZipFile(target, 'a') as archive:
            archive.writestr(_Cp932Name('画像.jpg'), b'old bytes')
        before = target.read_bytes()
        with pytest.raises(JobFailure) as err:
            _publish(writer, _source(tmp_path, 'work(124).png', b'second'))
        assert err.value.reason_code == 'author_zip_legacy_name'
        assert target.read_bytes() == before
        with ZipFile(target, metadata_encoding='cp932') as archive:
            assert archive.read('画像.jpg') == b'old bytes'
        assert not (writer.author_storage.ledger / '456.pending').exists()
    finally:
        writer.close()


def test_rediscovered_archive_recovers_after_published_index_failure(tmp_path, monkeypatch):
    writer = open_writer(tmp_path)
    destination = tmp_path / 'tester(alias)(456).zip'
    try:
        first_proof = _publish(writer, _source(tmp_path, 'work(123).png', b'first'))
        (tmp_path / 'tester(456).zip').rename(tmp_path / 'alias(456).zip')
        second = _source(tmp_path, 'work(124).png', b'second')
        second_proof = sha256(second.name.encode()).hexdigest()
        actual_write = implementation._json

        def interrupted(path, value):
            if path.name == '456.json':
                raise OSError('test: index write interrupted after publication')
            actual_write(path, value)

        with monkeypatch.context() as patch:
            patch.setattr(implementation, '_json', interrupted)
            with pytest.raises(OSError, match='index write interrupted'):
                _publish(writer, second)
        assert (writer.author_storage.ledger / '456.pending').exists()
        published = destination.read_bytes()
    finally:
        writer.close()

    writer = open_writer(tmp_path)
    try:
        assert not writer.author_storage.author_held(AUTHOR_ID)
        assert writer.author_storage.binding(AUTHOR_ID, first_proof)[0] == destination.name
        assert writer.author_storage.binding(AUTHOR_ID, second_proof)[0] == destination.name
        assert destination.read_bytes() == published
        assert not (writer.author_storage.ledger / '456.pending').exists()
    finally:
        writer.close()


def _archive(path, members):
    with ZipFile(path, 'w') as archive:
        for name, value in members.items():
            archive.writestr(name, value)


def test_legacy_zip_suffix_and_largest_without_rename(tmp_path):
    unrelated = tmp_path / 'same(1456).zip'
    smaller = tmp_path / 'small(456).zip'
    larger = tmp_path / 'large(456).zip'
    _archive(unrelated, {'stay.bin': b'x' * 4096})
    _archive(smaller, {'small.bin': b'keep'})
    _archive(larger, {'large.bin': b'old' * 1024})
    untouched = {path: path.read_bytes() for path in (unrelated, smaller)}

    writer = open_writer(tmp_path)
    try:
        evidence = _publish(writer, _source(tmp_path, 'work(124).png', b'second'))
        assert writer.author_storage.binding(AUTHOR_ID, evidence)[0] == larger.name
        with ZipFile(larger) as archive:
            assert archive.namelist() == ['large.bin', 'work(124).png']
            assert archive.read('large.bin') == b'old' * 1024
            assert archive.read('work(124).png') == b'second'
        assert {path: path.read_bytes() for path in untouched} == untouched
        assert set(tmp_path.glob('*.zip')) == {unrelated, smaller, larger}
        assert '2' in writer.author_storage.warnings[AUTHOR_ID]
    finally:
        writer.close()


@pytest.mark.parametrize('existing', ['page_2.png', 'page(123)_2.png'])
def test_byte_identical_legacy_alias_does_not_add_a_second_page(tmp_path, existing):
    from dataclasses import replace

    legacy = tmp_path / 'tester(456).zip'
    _archive(legacy, {existing: b'first'})
    current = _source(tmp_path, 'page(123)_2.png', b'first')
    current = replace(current, aliases=('page(123)_2.png', 'page_2.png'))
    writer = open_writer(tmp_path)
    try:
        before = legacy.read_bytes()
        proof = _publish(writer, current)
        assert legacy.read_bytes() == before
        assert writer.author_storage.binding(AUTHOR_ID, proof) == [legacy.name, [existing]]
        with ZipFile(legacy) as archive:
            assert archive.namelist() == [existing]
    finally:
        writer.close()


def test_first_legacy_append_recovers_after_published_index_failure(tmp_path, monkeypatch):
    previous = tmp_path / 'old(456).zip'
    destination = tmp_path / 'tester(old)(456).zip'
    _archive(previous, {'old.bin': b'old'})
    writer = open_writer(tmp_path)
    try:
        second = _source(tmp_path, 'work(124).png', b'second')
        actual_write = implementation._json

        def interrupted(path, value):
            if path.name == '456.json':
                raise OSError('test: legacy index write interrupted after publication')
            actual_write(path, value)

        with monkeypatch.context() as patch:
            patch.setattr(implementation, '_json', interrupted)
            with pytest.raises(OSError, match='legacy index write interrupted'):
                _publish(writer, second)
        assert (writer.author_storage.ledger / '456.pending').exists()
        published = destination.read_bytes()
    finally:
        writer.close()

    writer = open_writer(tmp_path)
    try:
        proof = sha256(second.name.encode()).hexdigest()
        assert not writer.author_storage.author_held(AUTHOR_ID)
        assert writer.author_storage.binding(AUTHOR_ID, proof)[0] == destination.name
        assert destination.read_bytes() == published
        with ZipFile(destination) as archive:
            assert archive.read('old.bin') == b'old'
            assert archive.read('work(124).png') == b'second'
        assert not (writer.author_storage.ledger / '456.pending').exists()
    finally:
        writer.close()


def test_legacy_rejects_different_bytes_at_same_name(tmp_path):
    legacy = tmp_path / 'tester(456).zip'
    _archive(legacy, {'work(124).png': b'original'})
    before = legacy.read_bytes()
    writer = open_writer(tmp_path)
    try:
        with pytest.raises(TargetExistsConflict):
            _publish(writer, _source(tmp_path, 'work(124).png', b'replacement'))
        assert legacy.read_bytes() == before
        assert not writer.author_storage._index(AUTHOR_ID)
        assert not (writer.author_storage.ledger / '456.pending').exists()
    finally:
        writer.close()


def test_legacy_rename_unavailable_uses_original_path_without_loss(tmp_path, monkeypatch):
    legacy = tmp_path / 'old(456).zip'
    _archive(legacy, {'old.bin': b'old'})
    writer = open_writer(tmp_path)
    try:
        native_new = implementation._rename_open_zip

        def denied(stream, source, target):
            if source.name == legacy.name and target.name == 'tester(old)(456).zip':
                raise PermissionError('test: rename unavailable')
            return native_new(stream, source, target)

        monkeypatch.setattr(implementation, '_rename_open_zip', denied)
        evidence = _publish(writer, _source(tmp_path, 'work(124).png', b'second'))
        assert list(tmp_path.glob('*.zip')) == [legacy]
        assert writer.author_storage.binding(AUTHOR_ID, evidence)[0] == legacy.name
        assert not (writer.author_storage.ledger / '456.pending').exists()
        with ZipFile(legacy) as archive:
            assert archive.namelist() == ['old.bin', 'work(124).png']
            assert archive.read('old.bin') == b'old'
            assert archive.read('work(124).png') == b'second'
    finally:
        writer.close()

