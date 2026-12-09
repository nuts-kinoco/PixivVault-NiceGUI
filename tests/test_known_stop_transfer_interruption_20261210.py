import time
from threading import Event, Thread

import pytest

from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped, _trip_before_admission
from pixivvault_nicegui.managed_network_stop_shared_transport import create_shared_profile_reader
from pixivvault_nicegui.pixiv_read_client import ReadDeadlineExceeded
from pixivvault_nicegui.request_policy import (
    _SerialGetNotSent, explicit_gate_wait, request_scope, serial_get_checkpoint, serial_get_wait,
)
from pixivvault_nicegui.ui.managed_download_view import BookmarkRefreshInterrupted
from test_stage5_r1_shared_stop_transport import generated_owners


@pytest.mark.parametrize('status', [401, 403, 429])
@pytest.mark.parametrize('interrupt', [ReadDeadlineExceeded, BookmarkRefreshInterrupted])
def test_reader_transfers_existing_local_stop_despite_interruption(tmp_path, monkeypatch, status, interrupt):
    local, shared, _, cookie = generated_owners(tmp_path)
    sends = []
    reader = create_shared_profile_reader(local, cookie, shared, transport=lambda *_: sends.append(True))
    reader._verified_identity = '55'
    local.gate.trip(status)
    detected = Event()
    original = local.gate._require_open_locked
    def detect():
        try:
            return original()
        except ManagedNetworkStopped:
            detected.set()
            if interrupt is ReadDeadlineExceeded:
                time.sleep(.2)
            raise
    monkeypatch.setattr(local.gate, '_require_open_locked', detect)
    def checkpoint():
        if detected.is_set() and interrupt is not ReadDeadlineExceeded:
            raise interrupt()
    try:
        with explicit_gate_wait(), request_scope(checkpoint=checkpoint):
            with pytest.raises(ManagedNetworkStopped) as caught:
                deadline = time.monotonic() + (.15 if interrupt is ReadDeadlineExceeded else 5)
                reader._get_once('artwork', 'https://www.pixiv.net/ajax/illust/1', deadline=deadline)
        assert caught.value.status_code == status
        assert shared.snapshot().status_code == status and not sends
        if status == 401:
            assert reader._verified_identity is None
    finally:
        reader.close()


@pytest.mark.parametrize('interrupt', [ReadDeadlineExceeded, BookmarkRefreshInterrupted])
def test_known_stop_pre_admission_is_transferred_despite_interruption(tmp_path, interrupt):
    _, shared, _, _ = generated_owners(tmp_path)
    def checkpoint():
        raise interrupt()
    stopped = ManagedNetworkStopped(429)
    with explicit_gate_wait(), request_scope(checkpoint=checkpoint), serial_get_wait(time.monotonic()+5, lambda: None):
        _trip_before_admission(shared.trip, stopped)
        with pytest.raises(_SerialGetNotSent):
            serial_get_checkpoint()
    assert shared.snapshot().status_code == 429


def test_known_stop_transfer_outlives_interruption_while_gate_contended(tmp_path, monkeypatch):
    from pixivvault_nicegui import managed_network_stop_gate
    local, shared, _, cookie = generated_owners(tmp_path)
    detected, held, release, done = Event(), Event(), Event(), Event()
    sends, outcome = [], []
    reader = create_shared_profile_reader(local, cookie, shared, transport=lambda *_: sends.append(True))
    reader._verified_identity = '55'
    local.gate.trip(429)
    original_check = local.gate._require_open_locked
    def detect():
        try:
            return original_check()
        except ManagedNetworkStopped:
            detected.set()
            raise
    monkeypatch.setattr(local.gate, '_require_open_locked', detect)
    original_trip = shared.trip
    def trip(status):
        assert held.wait(3)
        return original_trip(status)
    monkeypatch.setattr(shared, 'trip', trip)
    def holder():
        assert detected.wait(3)
        with managed_network_stop_gate._THREAD_LOCK:
            held.set()
            assert release.wait(4)
    def fetch():
        def checkpoint():
            if detected.is_set():
                raise BookmarkRefreshInterrupted()
        try:
            with explicit_gate_wait(), request_scope(checkpoint=checkpoint):
                reader._get_once('artwork', 'https://www.pixiv.net/ajax/illust/1', deadline=time.monotonic()+5)
        except BaseException as error:
            outcome.append(type(error))
        finally:
            done.set()
    first, second = Thread(target=holder), Thread(target=fetch)
    first.start()
    second.start()
    try:
        assert held.wait(3)
        assert not done.wait(.2)
        release.set()
        assert done.wait(3)
        assert outcome == [ManagedNetworkStopped] and not sends
        assert shared.snapshot().status_code == 429
    finally:
        release.set()
        first.join(5)
        second.join(5)
        reader.close()
    assert not first.is_alive() and not second.is_alive()
