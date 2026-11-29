"""A queued API read gets a turn amid consecutive display requests."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock

import pytest

from pixivvault_nicegui.managed_network_stop_shared_transport import create_shared_profile_reader
from test_fix_notice_round7_20261122 import linked_owners


@pytest.mark.parametrize('profile_reader', [True, False])
def test_waiting_api_goes_before_new_cdn_participants(tmp_path, monkeypatch, profile_reader):
    local, shared, credential = linked_owners(tmp_path)
    first = 'https://i.pximg.net/generated/1.png'
    late = 'https://i.pximg.net/generated/2.png'
    api_url = 'https://www.pixiv.net/'
    first_sent, late_sent, api_entered, release_first = (Event() for _ in range(4))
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
    transport_class = type(reader._transport)
    dispatch = transport_class.__call__

    def tracked_dispatch(self, request, *args):
        if request.full_url == api_url:
            api_entered.set()
        return dispatch(self, request, *args)

    monkeypatch.setattr(transport_class, '__call__', tracked_dispatch)
    with reader, ThreadPoolExecutor(max_workers=3) as workers:
        early = workers.submit(reader.get_display_image_bytes, first)
        try:
            assert first_sent.wait(2)
            api = workers.submit(reader._get, 'home', api_url, deadline=10**12)
            assert api_entered.wait(2)
            trailing = workers.submit(reader.get_display_image_bytes, late)
            assert not late_sent.wait(.65)
        finally:
            release_first.set()
        assert early.result(5) == b'fixture'
        assert api.result(5) == b'fixture'
        assert trailing.result(5) == b'fixture'
    assert sent == [first, api_url, late]
    assert shared.preview_uncertain_get_recovery() is None
