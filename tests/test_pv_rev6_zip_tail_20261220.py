"""Windows author ZIP tail recovery, using only disposable local fixtures."""
from hashlib import sha256
import os
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile, ZIP_STORED

import pytest

from pixivvault_nicegui import author_storage as implementation
from pixivvault_nicegui.job_failure import JobFailure
from test_author_storage_20261219 import open_writer, png


AID = '456'
OLD = 'tester(456).zip'
RENAMED = 'new(tester)(456).zip'
MEMBER = 'append.bin'
PROOF = '3' * 64
BODY = b'new addition' * 4000


def _archive(root, path=OLD, *, catalog=False):
    target = root / path
    with ZipFile(target, 'w', ZIP_STORED) as zip_file:
        zip_file.writestr('prior.bin', bytes(range(256)) * 1024)
        if catalog:
            zip_file.writestr('work(123).png', png())
        zip_file.comment = b'original comment' * 2048
    return target


def _append(writer, root, *, name='tester', member=MEMBER, body=BODY, proof=PROOF):
    source = root / 'disposable-input.bin'
    source.write_bytes(body)
    row = implementation.Source(source, member, len(body), sha256(body).hexdigest())
    writer.author_storage.publish(AID, name, {proof: [row]}, lambda: None)


def _snapshot(target):
    data = target.read_bytes()
    with ZipFile(target) as archive:
        return archive.start_dir, implementation._zip_directory(archive), archive.comment, data


def test_in_place_zip64_preserves_old_bytes_crc_position_comment(tmp_path, monkeypatch):
    import zipfile
    monkeypatch.setattr(zipfile, 'ZIP64_LIMIT', 64 << 10)
    target = _archive(tmp_path)
    start, previous, comment, old = _snapshot(target)
    identity = implementation._identity(target)[:2]
    writer = open_writer(tmp_path)
    try:
        _append(writer, tmp_path)
        _, actual, actual_comment, updated = _snapshot(target)
        assert implementation._identity(target)[:2] == identity
        assert actual[:-1] == previous
        assert updated[:start] == old[:start]
        assert actual_comment == comment
        with ZipFile(target) as zip_file:
            assert zip_file.read(MEMBER) == BODY
            assert zip_file.testzip() is None
    finally:
        writer.close()


def test_restart_warm_append_and_existence_never_read_unmatched_payloads(tmp_path, monkeypatch):
    target = _archive(tmp_path)
    writer = open_writer(tmp_path)
    try:
        _append(writer, tmp_path)
    finally:
        writer.close()
    writer = open_writer(tmp_path)
    opens = []
    original = ZipFile.open
    def observed(self, entry, mode='r', *args, **kwargs):
        if mode == 'r':
            opens.append(getattr(entry, 'filename', entry))
        return original(self, entry, mode, *args, **kwargs)
    monkeypatch.setattr(ZipFile, 'open', observed)
    try:
        writer.author_storage.existing(AID, '111', 'other title', 1)
        _append(writer, tmp_path, member='third.bin', proof='4'*64, body=b'third data')
        assert opens == ['third.bin']
        assert writer.author_storage.binding(AID, PROOF)[0] == target.name
    finally:
        writer.close()


_CHILD = r"""
from hashlib import sha256
import os, sys
from pathlib import Path
from pixivvault_nicegui import author_storage as a
from test_author_storage_20261219 import open_writer
root, phase, name = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
original_intent, original_apply, original_restore = a._zip_intent, a._apply_zip_tail, a._restore_zip_tail
def intent(path, value):
    original_intent(path, value)
    if phase == value['phase']:
        os._exit(83)
def apply(stream, redo, data, check):
    if phase in ('partial', 'during-rollback'):
        start, floor = data['base'], data['floor']
        stream.seek(start)
        redo.seek(start-floor)
        stream.write(redo.read(39))
        os.fsync(stream.fileno())
        os._exit(83)
    original_apply(stream, redo, data, check)
    if phase == 'after-data':
        os._exit(83)
def restore(stream, backup, size, data):
    original_restore(stream, backup, size, data)
    if phase == 'during-rollback':
        os._exit(83)
a._zip_intent, a._apply_zip_tail, a._restore_zip_tail = intent, apply, restore
writer = open_writer(root)
data = b'new addition' * 4000
source = root / 'disposable-input.bin'
source.write_bytes(data)
row = a.Source(source, 'append.bin', len(data), sha256(data).hexdigest())
writer.author_storage.publish('456', name, {'3'*64:[row]}, lambda: None)
os._exit(2)
"""


def _crash(root, phase, name):
    env = dict(os.environ)
    paths = [str(Path(__file__).parent), str(Path(__file__).parents[1] / 'src')]
    env['PYTHONPATH'] = os.pathsep.join(paths + [env.get('PYTHONPATH', '')])
    child = subprocess.run([sys.executable, '-B', '-c', _CHILD, str(root), phase, name],
                           capture_output=True, env=env, timeout=30)
    assert child.returncode == 83, child.stdout.decode(errors='replace') + child.stderr.decode(errors='replace')


@pytest.mark.parametrize('phase,name', [('prepared','tester'), ('partial','tester'),
                                       ('after-data','new'), ('ready','new')])
def test_startup_replays_only_known_transaction(tmp_path, phase, name):
    original = _archive(tmp_path)
    directory, signature, comment, old = _snapshot(original)
    _crash(tmp_path, phase, name)
    writer = open_writer(tmp_path)
    try:
        storage = writer.author_storage
        assert not storage.author_held(AID)
        assert not (storage.ledger / '456.pending').exists()
        assert not list(storage.ledger.glob('*.part'))
        if phase == 'ready':
            assert not original.exists()
            target = tmp_path / RENAMED
            _, after_sig, after_comment, data = _snapshot(target)
            assert data[:directory] == old[:directory]
            assert after_sig[:-1] == signature and after_comment == comment
            assert storage.binding(AID, PROOF) == [target.name, [MEMBER]]
            with ZipFile(target) as zip_file:
                assert zip_file.read(MEMBER) == BODY
        else:
            assert not (tmp_path / RENAMED).exists()
            assert original.read_bytes() == old
            assert storage.binding(AID, PROOF) is None
            _append(writer, tmp_path, name=name)
            target = original if name == 'tester' else tmp_path / RENAMED
            with ZipFile(target) as zip_file:
                assert zip_file.read(MEMBER) == BODY
    finally:
        writer.close()


def test_startup_second_crash_during_rollback_is_idempotent(tmp_path):
    original = _archive(tmp_path)
    old = original.read_bytes()
    _crash(tmp_path, 'partial', 'new')
    _crash(tmp_path, 'during-rollback', 'new')
    writer = open_writer(tmp_path)
    try:
        assert not writer.author_storage.author_held(AID)
        assert original.read_bytes() == old
        assert not (tmp_path / RENAMED).exists()
    finally:
        writer.close()


@pytest.mark.parametrize('mode',['replacement', 'foreign-tail', 'old-data'])
def test_recovery_holds_without_touching_unrelated_current_file(tmp_path, mode):
    original = _archive(tmp_path)
    start, _, _, _ = _snapshot(original)
    _crash(tmp_path, 'partial', 'tester')
    if mode == 'replacement':
        original.rename(tmp_path / 'parked.bin')
        _archive(tmp_path)
    else:
        with original.open('r+b') as stream:
            # Old payload offset is wholly outside the bounded prefix samples.
            stream.seek(start + 4 if mode == 'foreign-tail' else 65_000)
            stream.write(b'different bytes from independent editor')
    current = original.read_bytes()
    writer = open_writer(tmp_path)
    try:
        assert writer.author_storage.author_held(AID)
        assert original.read_bytes() == current
        assert (writer.author_storage.ledger / '456.pending').exists()
        assert writer.author_storage.binding(AID, PROOF) is None
    finally:
        writer.close()


def test_catalog_verified_existing_pages_reused_after_append_and_restart(tmp_path, monkeypatch):
    _archive(tmp_path, catalog=True)
    writer = open_writer(tmp_path)
    try:
        storage = writer.author_storage
        catalog = storage.discover(())
        assert len(catalog) == 1 and catalog[0][1]['work_id'] == '123'
        _append(writer, tmp_path)
    finally:
        writer.close()
    opened = []
    real_open = ZipFile.open
    def traced(self, entry, *args, **kwargs):
        opened.append(getattr(entry, 'filename', entry))
        return real_open(self, entry, *args, **kwargs)
    monkeypatch.setattr(ZipFile, 'open', traced)
    writer = open_writer(tmp_path)
    try:
        storage = writer.author_storage
        current = storage.discover(())
        assert len(current) == 1 and current[0][1]['files'] == catalog[0][1]['files']
        assert opened == []
        binding = storage.binding(AID, current[0][2])
        assert storage.read(binding, 0, current[0][1]['files'][0]) == png()
        assert opened == ['work(123).png']
    finally:
        writer.close()

