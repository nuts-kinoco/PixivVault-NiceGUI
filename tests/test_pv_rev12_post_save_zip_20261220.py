"""Native-library post-save ZIP checks, all I/O scoped to pytest's fixture root."""

from hashlib import sha256
from struct import unpack
from threading import Event, Thread
from types import SimpleNamespace
from zipfile import BadZipFile, ZipFile

import pytest

from pixivvault_nicegui.author_storage import _identity
from pixivvault_nicegui.job_failure import JobFailure
from pixivvault_nicegui.post_save_zip_check import _MAX_PENDING, _WARNING
from pixivvault_nicegui.save_exports import SaveExports

from test_author_storage_20261219 import open_writer
from test_pv_rev6_zip_tail_20261220 import AID, OLD, _append, _archive


@pytest.fixture
def checked(tmp_path):
    writer = open_writer(tmp_path)
    writer.author_storage.enable_post_save_zip_check()
    try:
        yield writer, writer.author_storage._post_save_zip_check
    finally:
        writer.author_storage.close_post_save_zip_check()
        writer.close()


def warning_rows(writer):
    view = SimpleNamespace(s=SimpleNamespace(managed_downloads=writer))
    return tuple(m for m in SaveExports.status_messages(view) if '破損を検出' in m)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def ledger(writer):
    return {path.name: digest(path) for path in writer.author_storage.ledger.iterdir() if path.is_file()}


def damage_old_member(path):
    # The fixture is a small STORED ZIP supplied by this test. Emulate one
    # ordinary changed data byte, with its original metadata/CRC untouched.
    with ZipFile(path) as z:
        info = z.getinfo('prior.bin')
    with path.open('r+b') as f:
        f.seek(info.header_offset + 26)
        name_len, extra_len = unpack('<HH', f.read(4))
        position = info.header_offset + 30 + name_len + extra_len
        f.seek(position + 3)
        value = f.read(1)
        assert value
        f.seek(position + 3)
        f.write(bytes([value[0] ^ 1]))
    with ZipFile(path) as z:
        assert z.testzip() == 'prior.bin'


def gate_before_open(worker, monkeypatch):
    waiting = Event()
    release = Event()
    inspect = worker._inspect

    def gated(request):
        waiting.set()
        assert release.wait(5.0)
        return inspect(request)

    monkeypatch.setattr(worker, '_inspect', gated)
    return waiting, release


def test_saved_zip_later_damaged_updates_existing_warning_without_writing(tmp_path, checked, monkeypatch):
    writer, worker = checked
    target = _archive(tmp_path)
    waiting, release = gate_before_open(worker, monkeypatch)
    try:
        _append(writer, tmp_path)
        assert waiting.wait(2)
        identity = _identity(target)[:2]
        damage_old_member(target)
        expected = digest(target), ledger(writer)
        assert _identity(target)[:2] == identity
        assert warning_rows(writer) == ()
    finally:
        release.set()
    assert worker.wait_idle(3)
    assert (digest(target), ledger(writer)) == expected
    assert len(warning_rows(writer)) == 1
    assert '作者 456 ' in warning_rows(writer)[0]
    assert str(tmp_path) not in warning_rows(writer)[0]


def test_reoffered_identical_bad_generation_does_not_publish_duplicate_warning(tmp_path, checked, monkeypatch):
    writer, worker = checked
    target = _archive(tmp_path)
    writes = []
    class Warnings(dict):
        def __setitem__(self, key, value):
            if key.startswith(_WARNING):
                writes.append(key)
            super().__setitem__(key, value)

    writer.author_storage.warnings = Warnings()
    waiting, release = gate_before_open(worker, monkeypatch)
    try:
        _append(writer, tmp_path)
        assert waiting.wait(2)
        damage_old_member(target)
    finally:
        release.set()
    assert worker.wait_idle(3) and writes == [_WARNING + AID]
    worker.submit(AID, target, writer.author_storage._zip_stamped(target))
    assert worker.wait_idle(3)
    assert writes == [_WARNING + AID] and len(warning_rows(writer)) == 1


def test_managed_publication_does_not_wait_for_own_reader_and_supersedes_old_failure(tmp_path, checked, monkeypatch):
    writer, worker = checked
    target = _archive(tmp_path)
    opened, release, stale = Event(), Event(), Event()
    calls = []
    read_all = worker._read_all

    def gated(stream, cancelled):
        calls.append(cancelled)
        if len(calls) == 1:
            opened.set()
            if release.wait(5):
                stale.set()
                raise BadZipFile('synthetic late old result')
        return read_all(stream, cancelled)

    monkeypatch.setattr(worker, '_read_all', gated)
    try:
        _append(writer, tmp_path)
        assert opened.wait(2)
        result = []
        decided = Event()

        def next_save():
            try:
                _append(writer, tmp_path, member='next.bin', body=b'new owned content', proof='4'*64)
            except Exception as error:
                result.append(error)
            finally:
                decided.set()

        thread = Thread(target=next_save, daemon=True)
        thread.start()
        assert decided.wait(3), 'foreground waited for the blocked read'
        thread.join(1)
        assert result == []
        assert calls[0].is_set()
        assert release.is_set() is False
    finally:
        release.set()
    assert worker.wait_idle(3)
    assert stale.is_set() and len(calls) == 2
    assert warning_rows(writer) == ()
    with ZipFile(target) as z:
        assert z.testzip() is None and z.read('next.bin') == b'new owned content'


def test_replacement_at_same_path_is_not_old_generation(tmp_path, checked, monkeypatch):
    writer, worker = checked
    target = _archive(tmp_path)
    waiting, release = gate_before_open(worker, monkeypatch)
    try:
        _append(writer, tmp_path)
        assert waiting.wait(2)
        original_file = _identity(target)[:2]
        replacement = tmp_path / 'owned-replacement'
        replacement.write_bytes(b'not the file that was published')
        replacement.replace(target)
        assert original_file != _identity(target)[:2]
        current = digest(target), ledger(writer)
    finally:
        release.set()
    assert worker.wait_idle(3)
    assert warning_rows(writer) == ()
    assert (digest(target), ledger(writer)) == current


def test_changed_after_read_before_verdict_is_reexamined(tmp_path, checked, monkeypatch):
    writer, worker = checked
    target = _archive(tmp_path)
    read_all = worker._read_all
    seen = []

    def unstable(stream, cancelled):
        seen.append(stream)
        if len(seen) == 1:
            # The small fixture is changed to another ordinary generation
            # of this same file before the old synthetic error is returned.
            with target.open('r+b') as f:
                f.seek(0, 2)
                f.write(b'X')
            raise BadZipFile('early read was not stable')
        read_all(stream, cancelled)

    monkeypatch.setattr(worker, '_read_all', unstable)
    _append(writer, tmp_path)
    assert worker.wait_idle(3)
    assert len(seen) == 2
    assert warning_rows(writer) == ()


def test_shutdown_cancels_reader_and_never_publishes_late_warning(tmp_path, checked, monkeypatch):
    writer, worker = checked
    target = _archive(tmp_path)
    started, exited = Event(), Event()

    def block(stream, cancelled):
        started.set()
        if cancelled.wait(5):
            exited.set()
            raise BadZipFile('late synthetic error while closing')

    monkeypatch.setattr(worker, '_read_all', block)
    _append(writer, tmp_path)
    assert started.wait(2)
    prev = digest(target), ledger(writer)
    writer.author_storage.begin_post_save_zip_shutdown()
    writer.author_storage.close_post_save_zip_check(timeout=3)
    assert exited.is_set()
    assert not worker._worker.is_alive()
    assert warning_rows(writer) == ()
    assert (digest(target), ledger(writer)) == prev


def test_existing_cold_rejection_does_not_enqueue_or_change_prior_bytes(tmp_path, checked):
    writer, worker = checked
    target = _archive(tmp_path)
    damage_old_member(target)
    prev = digest(target), ledger(writer)
    with pytest.raises(JobFailure) as error:
        _append(writer, tmp_path)
    assert error.value.reason_code == 'author_zip_invalid'
    assert (digest(target), ledger(writer)) == prev
    assert worker._worker is None
    assert warning_rows(writer) == ()


def test_reader_infrastructure_error_is_not_corruption(tmp_path, checked, monkeypatch):
    writer, worker = checked
    target = _archive(tmp_path)
    observed = Event()
    def fail_read(*args):
        observed.set()
        raise PermissionError('injected ordinary I/O refusal')
    monkeypatch.setattr(worker, '_read_all', fail_read)
    _append(writer, tmp_path)
    assert worker.wait_idle(3) and observed.is_set()
    assert warning_rows(writer) == ()
    with ZipFile(target) as z:
        assert z.testzip() is None


def test_bounded_latest_only_queue_records_overflow_not_corruption(tmp_path, checked, monkeypatch):
    writer, worker = checked
    target = _archive(tmp_path)
    started = Event()

    def block(request):
        started.set()
        request.cancelled.wait(5)

    monkeypatch.setattr(worker, '_inspect', block)
    stamp = writer.author_storage._zip_stamped(target)
    worker.submit('999', target, stamp)
    assert started.wait(2)
    for i in range(1, _MAX_PENDING + 3):
        worker.submit(str(i), target, stamp)
    assert len(worker._pending) == _MAX_PENDING
    assert set(list(worker._pending)[-2:]) == {str(_MAX_PENDING + 1), str(_MAX_PENDING + 2)}
    worker.submit(str(_MAX_PENDING + 2), target, stamp)
    assert len(worker._pending) == _MAX_PENDING
    assert '未実施' in writer.author_storage.warnings['zip-postcheck-unavailable']
    assert warning_rows(writer) == ()
    worker.close(timeout=3)
    assert not worker._worker.is_alive() and not worker._pending
