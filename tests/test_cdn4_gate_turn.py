"""A queued API read gets a turn amid consecutive display requests."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock

import pytest

from cdn_turn_sync import observe_wait
from pixivvault_nicegui import managed_network_stop_gate as gates

from pixivvault_nicegui.managed_network_stop_shared_transport import create_shared_profile_reader
from test_fix_notice_round7_20261122 import linked_owners


@pytest.mark.parametrize('profile_reader', [True, False])
def test_waiting_api_goes_before_new_cdn_participants(tmp_path, monkeypatch, profile_reader):
    local, shared, credential = linked_owners(tmp_path)
    first = 'https://i.pximg.net/generated/1.png'
    late = 'https://i.pximg.net/generated/2.png'
    api_url = 'https://www.pixiv.net/'
    first_sent, late_sent, release_first = (Event() for _ in range(3))
    sent = []
    lock = Lock()

    def wire(request, *_):
        with lock:
            sent.append(request.full_url)
        if request.full_url == first:
            first_sent.set()
            assert release_first.wait(5)
        if request.full_url == late:
            late_sent.set()
        return b'fixture'

    reader = (create_shared_profile_reader(local, credential, shared.gate,
                                           shared_owner_check=shared._check_owner, transport=wire)
              if profile_reader else shared.create_reader(credential, transport=wire))
    serial_waiting = observe_wait(monkeypatch, gates._STOP_TURN, 'cdn4-serial')
    late_waiting = observe_wait(monkeypatch, reader._transport.cdn.changed, 'cdn4-display')
    with reader, ThreadPoolExecutor(2, thread_name_prefix='cdn4-display') as workers, \
            ThreadPoolExecutor(1, thread_name_prefix='cdn4-serial') as serial:
        early = workers.submit(reader.get_display_image_bytes, first)
        try:
            assert first_sent.wait(2)
            api = serial.submit(reader._get, 'home', api_url, deadline=10**12)
            assert serial_waiting.wait(3), 'API did not register a serial turn'
            trailing = workers.submit(reader.get_display_image_bytes, late)
            assert late_waiting.wait(3), 'late image did not wait behind the serial turn'
            assert not late_sent.is_set()
        finally:
            release_first.set()
        assert early.result(5) == b'fixture'
        assert api.result(5) == b'fixture'
        assert trailing.result(5) == b'fixture'
    assert sent == [first, api_url, late]
    assert shared.preview_uncertain_get_recovery() is None
