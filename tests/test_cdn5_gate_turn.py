"""Real owned-reader assembly with generated credentials and offline wires."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import subprocess
import sys
from threading import Event
from time import monotonic

import pytest

from pixivvault_nicegui.cookie_expiry_refresh import CookieExpiryCoordinator
from pixivvault_nicegui.managed_network_stop_write import write_admission
from pixivvault_nicegui.native_profile import NativeProfileStore
from pixivvault_nicegui.preferences import RequestPreferences
from pixivvault_nicegui.request_policy import RequestRetryPolicy
from test_fix_notice_round7_20261122 import linked_owners
from test_fix_notice_round9_20261122 import guarded_reader


FIRST = 'https://i.pximg.net/generated/1.png'
LATE = 'https://i.pximg.net/generated/2.png'
SAVED = 'https://i.pximg.net/generated/3.png'
HOME = 'https://www.pixiv.net/'
IDENTITY = b'''<meta id="meta-global-data" content='{"userData":{"id":"55"}}'>'''


@pytest.mark.parametrize('operation', ('api', 'write-permission', 'save', 'auth', 'other-reader'))
def test_healthy_display_batch_yields_to_waiting_operation(tmp_path, monkeypatch, operation):
    local, shared, credential = linked_owners(tmp_path)
    first_sent, release, queued, late_sent = (Event() for _ in range(4))
    order = []

    def wire(request, *_):
        address = request.full_url
        order.append(address)
        if address == FIRST:
            first_sent.set()
            assert release.wait(6)
        if address == LATE:
            late_sent.set()
        if address == HOME:
            return IDENTITY
        if address.endswith('/ajax/user/extra'):
            return b'{"error":false,"body":{"userId":"55"}}'
        return b'fixture'

    with ExitStack() as resources:
        store = NativeProfileStore(local.root)
        resources.callback(store.close)
        coordinator = CookieExpiryCoordinator(store, None)
        resources.callback(coordinator.close)
        reader = resources.enter_context(guarded_reader(local, shared, credential, wire))
        other = resources.enter_context(guarded_reader(local, shared, credential, wire))
        coordinator.register(reader)
        coordinator.register(other)
        policy = RequestRetryPolicy(lambda: RequestPreferences(0, 3, 5))
        reader.set_retry_policy(policy)
        other.set_retry_policy(policy)
        pool = resources.enter_context(ThreadPoolExecutor(max_workers=3))

        def contender():
            queued.set()
            if operation == 'write-permission':
                with write_admission(reader, local, shared):
                    order.append('write permitted')
                return True
            if operation == 'save':
                return reader.get_image_bytes(SAVED)
            if operation == 'auth':
                return reader.verify_identity()
            connection = other if operation == 'other-reader' else reader
            return connection._get('home', HOME, deadline=monotonic() + 15)

        first = pool.submit(reader.get_display_image_bytes, FIRST)
        try:
            assert first_sent.wait(3)
            if operation == 'api':
                # Shrink the wire budget after the first image has entered.
                # The queued API spends its wire budget only after admission.
                from pixivvault_nicegui import pixiv_read_client
                monkeypatch.setattr(pixiv_read_client, 'MAX_REQUEST_SECONDS', .5)
            waiting = pool.submit(contender)
            assert queued.wait(3)
            # Keep the first response held beyond the ordinary 0.5s lock limit.
            assert not Event().wait(.7)
            late = pool.submit(reader.get_display_image_bytes, LATE)
            assert not late_sent.wait(.15)
            assert not waiting.done()
        finally:
            release.set()
        assert first.result(5) == b'fixture'
        expected = {'write-permission': True, 'save': b'fixture', 'auth': '55'}
        assert waiting.result(5) == expected.get(operation, IDENTITY)
        assert late.result(5) == b'fixture'

    assert order[0] == FIRST
    assert order[1] == {'write-permission': 'write permitted', 'save': SAVED}.get(operation, HOME)
    assert shared.preview_uncertain_get_recovery() is None


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows product file-lock wait')
@pytest.mark.parametrize('open_during_batch', [False, True])
def test_other_process_sends_after_the_live_batch(tmp_path, open_during_batch):
    local, shared, credential = linked_owners(tmp_path)
    first_sent, release = Event(), Event()

    def wire(*_):
        first_sent.set()
        assert release.wait(10)
        return b'fixture'

    script = '''
from pathlib import Path
import sys
from time import monotonic
from pixivvault_nicegui.managed_network_stop_shared_scope import ManagedUserNetworkStopScope
from pixivvault_nicegui.managed_network_stop_profile_scope import ManagedProfileNetworkStopScope
from pixivvault_nicegui.native_profile import NativeProfileStore
from pixivvault_nicegui.cookie_expiry_refresh import CookieExpiryCoordinator
from pixivvault_nicegui.managed_network_stop_shared_transport import create_shared_profile_reader
from contextlib import closing

profile, owner, cookie = map(Path, sys.argv[1:4])
open_during_batch = sys.argv[4] == 'during'
def await_batch():
    print('ready', flush=True)
    sys.stdin.readline()
    print('queued', flush=True)
if open_during_batch:
    await_batch()
local = ManagedProfileNetworkStopScope(profile)
shared = ManagedUserNetworkStopScope(owner)
local.shared_owner = shared
with closing(NativeProfileStore(profile)) as store:
    with create_shared_profile_reader(local, cookie, shared.gate, shared_owner_check=shared._check_owner,
                                      transport=lambda *_: b'fixture') as reader:
        coordinator = CookieExpiryCoordinator(store, None)
        coordinator.register(reader)
        if not open_during_batch:
            await_batch()
        assert reader._get('home', 'https://www.pixiv.net/', deadline=monotonic() + 15) == b'fixture'
        print('sent', flush=True)
'''
    with guarded_reader(local, shared, credential, wire) as reader, ThreadPoolExecutor(3) as pool:
        store = NativeProfileStore(local.root)
        try:
            coordinator = CookieExpiryCoordinator(store, None)
            coordinator.register(reader)
            child_args = [sys.executable, '-B', '-c', script, str(local.root), str(shared.root),
                          str(credential), 'during' if open_during_batch else 'before']
            with subprocess.Popen(child_args, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  creationflags=subprocess.CREATE_NO_WINDOW) as child:
                try:
                    assert pool.submit(child.stdout.readline).result(10).strip() == b'ready'
                    image = pool.submit(reader.get_display_image_bytes, FIRST)
                    assert first_sent.wait(3)
                    child.stdin.write(b'go\n')
                    child.stdin.flush()
                    assert pool.submit(child.stdout.readline).result(5).strip() == b'queued'
                    assert not Event().wait(.7)
                    assert child.poll() is None
                    release.set()
                    assert image.result(5) == b'fixture'
                    assert pool.submit(child.stdout.readline).result(5).strip() == b'sent'
                    assert child.wait(5) == 0
                finally:
                    release.set()
                    if child.poll() is None:
                        child.kill()
                        child.wait(5)
        finally:
            store.close()
