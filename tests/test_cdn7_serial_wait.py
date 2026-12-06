"""Serial reads may lose their authority while queued behind public images."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import json
import subprocess
import sys
from threading import Event, current_thread
from time import monotonic
from urllib.parse import urlsplit

import pytest

from cdn_turn_sync import observe_wait
from read_test_clock import ReadClock

from pixivvault_nicegui import managed_network_stop_gate as gates
from pixivvault_nicegui.cookie_expiry_refresh import CookieExpiryCoordinator
from pixivvault_nicegui.job_service import JobContext, JobService
from pixivvault_nicegui.managed_network_stop_write import write_admission
from pixivvault_nicegui.managed_network_stop_shared_transport import create_shared_draft_auth_reader
from pixivvault_nicegui.media_parity_policy import parse_ugoira_manifest
from pixivvault_nicegui.native_profile import NativeProfileStore
from pixivvault_nicegui.pixiv_actions import ActionCancelled, ActionTimedOut, PixivActions
from pixivvault_nicegui.pixiv_read_client import (
    ClientClosed, ReadDeadlineExceeded, _PooledConnectionLost, _READ_DEADLINE, read_deadline_scope,
)
from pixivvault_nicegui.pixiv_write_client import PixivWriteClient, WriteHTTPResponse, WriteIntent
from pixivvault_nicegui.preferences import RequestPreferences
from pixivvault_nicegui.request_policy import RequestRetryPolicy, job_request_runner, request_scope
from test_cdn5_gate_turn import FIRST, HOME, IDENTITY, LATE, SAVED
from test_fix_notice_round7_20261122 import linked_owners
from test_fix_notice_round9_20261122 import guarded_reader


class Cancelled(RuntimeError):
    pass


def observe_serial_wait(monkeypatch, prefix):
    return observe_wait(monkeypatch, gates._STOP_TURN, prefix)


@pytest.mark.parametrize('operation', ('api', 'html', 'identity', 'draft-auth', 'csrf', 'saved', 'ugoira',
                                      'shared-only', 'local-only', 'other-reader'))
@pytest.mark.parametrize('mode', ('cancel', 'deadline', 'close', 'healthy'))
def test_serial_get_revalidates_after_cdn_wait(tmp_path, monkeypatch, operation, mode):
    local, shared, credential = linked_owners(tmp_path)
    entered, release, cancelled = (Event() for _ in range(3))
    late_finished = Event()
    sent = []

    def wire(request, *_):
        address = request.full_url
        sent.append(address)
        if address == FIRST:
            entered.set()
            assert release.wait(7)
        elif address == HOME:
            if operation == 'csrf':
                return IDENTITY + b'<meta name="csrf-token" content="synthetic-fixture-csrf-1234567890">'
            return IDENTITY
        elif 'ranking.php' in address:
            return b'{"contents":[]}'
        elif address.endswith('/ajax/user/extra'):
            return b'{"error":false,"body":{"userId":"55"}}'
        return b'fixture'

    queued = observe_serial_wait(monkeypatch, 'serial-contender')
    clock = ReadClock(monkeypatch) if mode == 'deadline' else None
    now = clock.monotonic if clock is not None else monotonic
    with ExitStack() as resources:
        store = NativeProfileStore(local.root)
        resources.callback(store.close)
        coordinator = CookieExpiryCoordinator(store, None)
        resources.callback(coordinator.close)
        display = resources.enter_context(guarded_reader(local, shared, credential, wire))
        coordinator.register(display)
        if operation == 'shared-only':
            candidate = shared.create_reader(credential, transport=wire)
        elif operation == 'local-only':
            candidate = local.create_reader(credential, transport=wire)
        elif operation == 'draft-auth':
            candidate = create_shared_draft_auth_reader(local, credential, shared)
            candidate._transport.transport = wire
        else:
            candidate = guarded_reader(local, shared, credential, wire)
        reader = resources.enter_context(candidate)
        policy = RequestRetryPolicy(lambda: RequestPreferences(0, 3, 5), clock=now)
        reader.set_retry_policy(policy)
        if mode == 'healthy' and operation in ('identity', 'draft-auth'):
            get_json = reader._json

            def read_extra_after_display(*args, **kwargs):
                # The home GET has returned and no second GET has queued yet.
                assert late_finished.wait(5), 'late image did not finish between identity GETs'
                return get_json(*args, **kwargs)

            monkeypatch.setattr(reader, '_json', read_extra_after_display)
        if operation in ('api', 'ugoira'):
            reader._verified_identity = '55'
        if operation == 'csrf':
            # Use the writer's actual preflight GET. Another test covers POST.
            writer = PixivWriteClient(reader, transport=lambda *_: pytest.fail('unexpected POST'))
            resources.callback(writer.close)

        def checkpoint():
            if cancelled.is_set():
                raise Cancelled()

        def read_late_image():
            result = display.get_display_image_bytes(LATE)
            late_finished.set()
            return result

        def read(deadline):
            with request_scope(checkpoint=checkpoint), read_deadline_scope(deadline):
                if operation == 'api':
                    return reader.get_ranking()
                if operation in ('identity', 'draft-auth'):
                    return reader.verify_identity()
                if operation == 'csrf':
                    return writer._csrf_token('55')
                if operation == 'saved':
                    return reader.get_image_bytes(SAVED)
                if operation == 'ugoira':
                    manifest = parse_ugoira_manifest({
                        'originalSrc': 'https://i.pximg.net/img-zip-ugoira/offline/1_ugoira.zip',
                        'frames': [{'file': '000000.jpg', 'delay': 100}], 'work_id': '1'}, work_id='1')
                    return reader.get_ugoira_archive(manifest)
                return reader._get('home', HOME, deadline=deadline)

        image_pool = resources.enter_context(ThreadPoolExecutor(2))
        serial_pool = resources.enter_context(ThreadPoolExecutor(1, thread_name_prefix='serial-contender'))
        held = image_pool.submit(display.get_display_image_bytes, FIRST)
        try:
            assert entered.wait(3)
            deadline = now() + (1.0 if mode == 'deadline' else 20)
            work = serial_pool.submit(read, deadline)
            assert queued.wait(3), 'serial contender did not enter the CDN condition wait'
            if mode == 'cancel':
                cancelled.set()
            elif mode == 'deadline':
                clock.advance_to(deadline)
            elif mode == 'close':
                reader.close()
            elif mode == 'healthy':
                late = image_pool.submit(read_late_image)
            if mode != 'healthy':
                expected = {'cancel': Cancelled, 'close': ClientClosed, 'deadline': ReadDeadlineExceeded}
                with pytest.raises(expected[mode]):
                    work.result(3)
        finally:
            release.set()
        assert held.result(5) == b'fixture'
        if mode == 'healthy':
            result = work.result(5)
            assert late.result(5) == b'fixture'
            if operation in ('identity', 'draft-auth'):
                assert result == '55'
                assert sent == [FIRST, HOME, LATE, HOME + 'ajax/user/extra']
            else:
                assert len(sent) == 3
                assert sent[0] == FIRST and sent[-1] == LATE
        else:
            assert sent == [FIRST]
            assert not policy._records
            assert display.get_display_image_bytes(LATE) == b'fixture'
        assert not gates._serial_stop_pending()
        assert not local.gate.snapshot().blocked
        assert shared.preview_uncertain_get_recovery() is None


@pytest.mark.parametrize('paired', (False, True))
@pytest.mark.parametrize('mode', ('cancel', 'deadline', 'close', 'send-permission'))
def test_final_get_checkpoint_runs_inside_owned_gate_after_generation(tmp_path, monkeypatch, paired, mode):
    local, shared, credential = linked_owners(tmp_path)
    reached, release, cancelled = Event(), Event(), Event()
    sent = []
    kind = 'home'
    clock = ReadClock(monkeypatch) if mode == 'deadline' else None
    now = clock.monotonic if clock is not None else monotonic
    create = (lambda wire: guarded_reader(local, shared, credential, wire)) if paired else (
        lambda wire: shared.create_reader(credential, transport=wire))
    with create(lambda *_: sent.append(HOME)) as reader, ThreadPoolExecutor(1) as pool:
        adapter = reader._transport if paired else reader._transport.transport
        require_generation = type(adapter)._require_generation

        def require(self, *revisions):
            require_generation(self, *revisions)
            if self is adapter:
                reached.set()
                assert release.wait(6)

        def checkpoint():
            if cancelled.is_set():
                raise Cancelled()

        def contender(deadline):
            guards = {'before_send': checkpoint} if mode == 'send-permission' else {'checkpoint': checkpoint}
            with request_scope(**guards):
                return reader._get(kind, HOME, deadline=deadline)

        monkeypatch.setattr(type(adapter), '_require_generation', require)
        deadline = now() + (1 if mode == 'deadline' else 20)
        read = pool.submit(contender, deadline)
        try:
            assert reached.wait(3)
            assert shared.gate.inflight_path.is_file()
            if mode in ('cancel', 'send-permission'):
                cancelled.set()
            elif mode == 'close':
                reader.close()
            else:
                clock.advance_to(deadline)
        finally:
            release.set()
        expected = {'cancel': Cancelled, 'send-permission': Cancelled,
                    'close': ClientClosed, 'deadline': ReadDeadlineExceeded}
        with pytest.raises(expected[mode]):
            read.result(5)
    assert not sent
    assert not local.gate.snapshot().blocked
    assert shared.preview_uncertain_get_recovery() is None
    assert not gates._serial_stop_pending()


@pytest.mark.parametrize('operation', ('home', 'saved', 'ugoira'))
@pytest.mark.parametrize('pause_point', ('waiting', 'after-generation'))
def test_paused_job_releases_the_cdn_turn_until_explicit_resume(tmp_path, monkeypatch, operation, pause_point):
    local, shared, credential = linked_owners(tmp_path)
    entered, release, paused = Event(), Event(), Event()
    checked, finish_check = Event(), Event()
    queued = observe_serial_wait(monkeypatch, 'pixivvault-jobs')
    sent = []

    def wire(request, *_):
        sent.append(request.full_url)
        if request.full_url == FIRST:
            entered.set()
            assert release.wait(6)
        return b'fixture'

    original = JobContext.checkpoint

    def checkpoint(context):
        if context._state() == 'paused':
            paused.set()
        original(context)

    monkeypatch.setattr(JobContext, 'checkpoint', checkpoint)
    with guarded_reader(local, shared, credential, wire) as reader, ThreadPoolExecutor(2) as pool:
        policy = RequestRetryPolicy(lambda: RequestPreferences(0, 3, 5))
        reader.set_retry_policy(policy)
        reader._verified_identity = '55'
        transport = type(reader._transport)
        original_generation = transport._require_generation

        def generation(self, *revisions):
            original_generation(self, *revisions)
            if pause_point == 'after-generation' and current_thread().name == 'pixivvault-jobs':
                checked.set()
                assert finish_check.wait(6)

        monkeypatch.setattr(transport, '_require_generation', generation)
        manifest = parse_ugoira_manifest({
            'originalSrc': 'https://i.pximg.net/img-zip-ugoira/offline/1_ugoira.zip',
            'frames': [{'file': '000000.jpg', 'delay': 100}], 'work_id': '1'}, work_id='1')

        def run(_job, _context):
            if operation == 'saved':
                body = reader.get_image_bytes(SAVED)
            elif operation == 'ugoira':
                body = reader.get_ugoira_archive(manifest)
            else:
                body = reader._get('home', HOME, deadline=monotonic() + 20)
            assert body == b'fixture'
            return 'success'

        service = JobService(job_request_runner(run))
        try:
            first = pool.submit(reader.get_display_image_bytes, FIRST)
            assert entered.wait(3)
            job = service.enqueue('fixture', 'attempt')
            assert queued.wait(3)
            if pause_point == 'after-generation':
                release.set()
                assert checked.wait(4)
                assert shared.gate.inflight_path.is_file()
            assert service.control(job.job_id, 'pause')
            finish_check.set()
            assert paused.wait(3)
            release.set()
            assert first.result(4) == b'fixture'
            assert pool.submit(reader.get_display_image_bytes, LATE).result(4) == b'fixture'
            assert sent == [FIRST, LATE]
            assert service.snapshot()[0].state == 'paused'
            assert not policy._records
            assert shared.preview_uncertain_get_recovery() is None
            assert service.control(job.job_id, 'resume')
            with service._condition:
                assert service._condition.wait_for(lambda: service.snapshot()[0].state == 'done', 5)
            expected = {'home': HOME, 'saved': SAVED, 'ugoira': manifest.archive_url}
            assert sent == [FIRST, LATE, expected[operation]]
        finally:
            release.set()
            finish_check.set()
            service.close()


@pytest.mark.parametrize('mode', ('cancel', 'deadline', 'close', 'healthy'))
def test_fresh_reconnect_rechecks_after_waiting_for_display(tmp_path, monkeypatch, mode):
    from pixivvault_nicegui.request_policy import _FRESH_GET

    local, shared, credential = linked_owners(tmp_path)
    release_image, image_entered, reconnect, allow_reconnect, cancelled = (Event() for _ in range(5))
    sent = []
    queued = observe_serial_wait(monkeypatch, 'serial-contender')
    clock = ReadClock(monkeypatch) if mode == 'deadline' else None
    now = clock.monotonic if clock is not None else monotonic

    def wire(request, *_):
        sent.append((request.full_url, _FRESH_GET.get()))
        if request.full_url == FIRST:
            image_entered.set()
            assert release_image.wait(8)
        elif request.full_url == HOME and not _FRESH_GET.get():
            raise _PooledConnectionLost()
        return b'fixture'

    with guarded_reader(local, shared, credential, wire) as reader, \
            guarded_reader(local, shared, credential, wire) as display, ThreadPoolExecutor(2) as images, \
            ThreadPoolExecutor(1, thread_name_prefix='serial-contender') as reads:
        reader.set_retry_policy(RequestRetryPolicy(lambda: RequestPreferences(0, 3, 5), clock=now))
        cls = type(reader._transport)
        call = cls.__call__

        def block_fresh(transport, request, *args):
            if _FRESH_GET.get() and request.full_url == HOME:
                reconnect.set()
                assert allow_reconnect.wait(5)
            return call(transport, request, *args)

        def contender(deadline):
            def checkpoint():
                if cancelled.is_set():
                    raise Cancelled()
            with request_scope(checkpoint=checkpoint):
                return reader._get('home', HOME, deadline=deadline)

        monkeypatch.setattr(cls, '__call__', block_fresh)
        deadline = now() + (2 if mode == 'deadline' else 20)
        work = reads.submit(contender, deadline)
        try:
            assert reconnect.wait(3)
            first = images.submit(display.get_display_image_bytes, FIRST)
            assert image_entered.wait(3)
            allow_reconnect.set()
            assert queued.wait(3)
            if mode == 'cancel':
                cancelled.set()
                with pytest.raises(Cancelled):
                    work.result(4)
            elif mode == 'deadline':
                clock.advance_to(deadline)
                with pytest.raises(ReadDeadlineExceeded):
                    work.result(4)
            elif mode == 'close':
                reader.close()
                with pytest.raises(ClientClosed):
                    work.result(4)
            else:
                late = images.submit(display.get_display_image_bytes, LATE)
        finally:
            allow_reconnect.set()
            release_image.set()
        assert first.result(5) == b'fixture'
        if mode == 'healthy':
            assert work.result(5) == late.result(5) == b'fixture'
            assert sent == [(HOME, False), (FIRST, False), (HOME, True), (LATE, False)]
        else:
            assert sent == [(HOME, False), (FIRST, False)]
        assert not reader._retry_policy._records
        assert shared.preview_uncertain_get_recovery() is None
        assert not gates._serial_stop_pending()


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ('follow', 'bookmark_add'))
@pytest.mark.parametrize('mode', ('cancel', 'deadline', 'healthy'))
async def test_real_writer_rechecks_mark_dispatch_after_cdn_wait(tmp_path, monkeypatch, action, mode):
    local, shared, credential = linked_owners(tmp_path)
    preflight_done, allow_admission, image_sent, release, cancelled = (Event() for _ in range(5))
    marked, posts, order, deadline = [], [], [], []
    queued = observe_serial_wait(monkeypatch, 'pixiv-actions')
    if mode == 'deadline':
        from pixivvault_nicegui import pixiv_actions, pixiv_write_client

        clock = ReadClock(monkeypatch, pixiv_actions, pixiv_write_client)

    def wire(request, *_):
        path = urlsplit(request.full_url).path
        if request.full_url in (FIRST, LATE):
            order.append(request.full_url)
            if request.full_url == FIRST:
                image_sent.set()
                assert release.wait(10)
            return b'fixture'
        if path == '/':
            return IDENTITY + b'<meta name="csrf-token" content="synthetic-fixture-csrf-1234567890">'
        if path.endswith('/extra'):
            body = {'userId': '55'}
        elif path.endswith('/following'):
            body = {'users': [{'userId': '81', 'userName': 'Author'}]
                    if posts and 'rest=show' in request.full_url and 'offset=0&' in request.full_url else []}
        else:
            body = {'id': '81', 'userId': '91', 'bookmarkData': None, 'tags': {'tags': []},
                    'pageCount': 1, 'title': 'Work', 'userName': 'Author', 'illustType': 0}
        return json.dumps({'error': False, 'body': body}).encode()

    def post(request, *_):
        assert request.get_method() == 'POST'
        posts.append(urlsplit(request.full_url).path)
        order.append('POST')
        return WriteHTTPResponse(200, b'{"error":false,"body":{"bookmarkId":"101"}}')

    with guarded_reader(local, shared, credential, wire) as reader, ThreadPoolExecutor(2) as pool:
        writer = PixivWriteClient(reader, transport=post)

        @contextmanager
        def admit():
            deadline.append(_READ_DEADLINE.get())
            preflight_done.set()
            assert allow_admission.wait(6)
            with write_admission(reader, local, shared):
                yield

        writer._post_admission = admit
        actions = PixivActions(reader, writer=writer)
        original = actions._mark_dispatch

        def mark(control):
            marked.append(control)
            return original(control)

        monkeypatch.setattr(actions, '_mark_dispatch', mark)
        task = asyncio.create_task(actions.execute(
            WriteIntent(f'synthetic-{action}-{mode}', '55', '81', action,
                        author_id='81' if action == 'follow' else '91'),
            cancelled=cancelled.is_set, timeout=4 if mode == 'deadline' else 20))
        try:
            assert await asyncio.to_thread(preflight_done.wait, 5)
            first = pool.submit(reader.get_display_image_bytes, FIRST)
            assert await asyncio.to_thread(image_sent.wait, 3)
            allow_admission.set()
            assert await asyncio.to_thread(queued.wait, 3)
            if mode == 'cancel':
                cancelled.set()
            elif mode == 'deadline':
                clock.advance_to(deadline[0])
            else:
                late = pool.submit(reader.get_display_image_bytes, LATE)
            assert not marked and not posts
            release.set()
            assert first.result(5) == b'fixture'
            result = await asyncio.wait_for(task, 8)
            assert len(marked) == 1
            if mode == 'healthy':
                assert late.result(5) == b'fixture'
                assert order == [FIRST, 'POST', LATE]
                assert len(posts) == 1
                assert result.status in ('confirmed', 'observed')
            else:
                expected = ActionCancelled if mode == 'cancel' else ActionTimedOut
                assert type(marked[0].dispatch_error) is expected
                assert result.reason == expected.code
                assert not posts
                assert order == [FIRST]
                assert not marked[0].dispatched
                assert result.write_result.reason == 'preflight_not_sent'
            assert not writer._pending_ops and not writer._pending_targets and not writer._blocked
            assert shared.preview_uncertain_get_recovery() is None
            assert not gates._serial_stop_pending()
        finally:
            allow_admission.set()
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            actions.close()


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows STOP byte lock')
@pytest.mark.parametrize('mode', ('cancel', 'deadline', 'close', 'healthy'))
def test_cross_process_get_revalidates_after_the_cdn_byte_lock(tmp_path, mode):
    local, shared, credential = linked_owners(tmp_path)
    held, release = Event(), Event()
    script = r'''
from pathlib import Path
import sys
from threading import Event, Thread
from time import monotonic, time
from types import SimpleNamespace
from pixivvault_nicegui import managed_network_stop_gate as gates, pixiv_read_client, request_policy
from pixivvault_nicegui.managed_network_stop_profile_scope import ManagedProfileNetworkStopScope
from pixivvault_nicegui.managed_network_stop_shared_scope import ManagedUserNetworkStopScope
from pixivvault_nicegui.managed_network_stop_shared_transport import create_shared_profile_reader
from pixivvault_nicegui.pixiv_read_client import ClientClosed, ReadDeadlineExceeded
from pixivvault_nicegui.preferences import RequestPreferences
from pixivvault_nicegui.request_policy import RequestRetryPolicy, request_scope

class Cancelled(RuntimeError):
    pass

root, owner, cookie = map(Path, sys.argv[1:4])
mode = sys.argv[4]
local, shared = ManagedProfileNetworkStopScope(root), ManagedUserNetworkStopScope(owner)
local.shared_owner = shared
observed, cancelled = Event(), Event()
byte_lock = gates._set_cdn_turn_byte

def wait_probe(stream, offset, **options):
    value = byte_lock(stream, offset, **options)
    if offset == 1 << 30 and options['lock'] and not value and not observed.is_set():
        observed.set()
        print('waiting', flush=True)
    return value

def checkpoint():
    if cancelled.is_set():
        raise Cancelled()

def wire(*_):
    print('sent', flush=True)
    return b'fixture'

gates._set_cdn_turn_byte = wait_probe
with create_shared_profile_reader(local, cookie, shared.gate, transport=wire,
                                  shared_owner_check=shared._check_owner) as reader:
    print('ready', flush=True)
    assert sys.stdin.readline().strip() == 'start'
    now = monotonic
    if mode == 'deadline':
        logical = [monotonic()]
        clock = SimpleNamespace(monotonic=lambda: logical[0], time=time)
        pixiv_read_client.time = request_policy.time = clock
        now = clock.monotonic
    deadline = now() + (2 if mode == 'deadline' else 20)
    policy = RequestRetryPolicy(lambda: RequestPreferences(0, 3, 5), clock=now)
    reader.set_retry_policy(policy)

    def control():
        command = sys.stdin.readline().strip()
        if command == 'cancel':
            cancelled.set()
        elif command == 'deadline':
            logical[0] = deadline
        elif command == 'close':
            reader.close()
    watcher = Thread(target=control)
    watcher.start()
    try:
        with request_scope(checkpoint=checkpoint):
            assert reader._get('home', 'https://www.pixiv.net/', deadline=deadline) == b'fixture'
    except (Cancelled, ReadDeadlineExceeded, ClientClosed) as error:
        assert type(error) is {'cancel': Cancelled, 'deadline': ReadDeadlineExceeded, 'close': ClientClosed}[mode]
        print('refused', flush=True)
    else:
        assert mode == 'healthy'
    assert not policy._records
    assert not gates._serial_stop_pending()
    watcher.join(5)
    assert not watcher.is_alive()
'''

    def wire(*_):
        held.set()
        assert release.wait(10)
        return b'fixture'

    args = (sys.executable, '-B', '-c', script, str(local.root), str(shared.root), str(credential), mode)
    with guarded_reader(local, shared, credential, wire) as reader, ThreadPoolExecutor(2) as pool, \
            subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             creationflags=subprocess.CREATE_NO_WINDOW) as child:
        def line():
            return pool.submit(child.stdout.readline).result(6).strip()

        def signal(message):
            child.stdin.write(message + b'\n')
            child.stdin.flush()

        try:
            assert line() == b'ready'
            first = pool.submit(reader.get_display_image_bytes, FIRST)
            assert held.wait(3)
            signal(b'start')
            assert line() == b'waiting'
            signal(mode.encode('ascii'))
            if mode == 'healthy':
                release.set()
                assert line() == b'sent'
            else:
                assert line() == b'refused'
            assert child.wait(7) == 0, child.stderr.read().decode(errors='replace')
            assert child.stdout.read() == b''
        finally:
            release.set()
            if child.poll() is None:
                child.kill()
                child.wait(5)
        assert first.result(5) == b'fixture'
        assert shared.preview_uncertain_get_recovery() is None
        assert not gates._serial_stop_pending()
