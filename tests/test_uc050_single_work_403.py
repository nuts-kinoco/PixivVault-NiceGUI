import gzip
import io
import time
from contextlib import contextmanager
from email.message import Message
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request

import pytest
from PIL import Image

from pixivvault_nicegui import owned_https
from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui.job_failure import job_failure_text
from pixivvault_nicegui.job_service import JobService
from pixivvault_nicegui.managed_downloads import ManagedPixivDownloads
from pixivvault_nicegui.managed_network_stop_gate import (
    ManagedNetworkGateStorageError, ManagedNetworkStopped, _attach_gate_cleanup,
)
from pixivvault_nicegui.managed_network_stop_shared_scope import (
    SharedGetOutcomeUncertain, _LIVE_GET_LEASES, _PENDING_GET_BYTES,
)
from pixivvault_nicegui.managed_network_stop_shared_transport import create_shared_profile_reader
from pixivvault_nicegui.managed_novel_jobs import ManagedNovelJobs, NovelJobIntent, PinnedNovelSource
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected, TransportFailed, _read_response
from pixivvault_nicegui.preferences import RequestPreferences
from pixivvault_nicegui.request_policy import RequestRetryPolicy
from pixivvault_nicegui.ugoira_practical import PinnedUgoiraSource, PracticalUgoiraJobs, UgoiraSelection
from pixivvault_nicegui.ui.job_views import _failure_category
from pixivvault_nicegui.ui.request_status_view import retry_status_text
from stage5_generated_shared_owner import generated_shared_scope
from test_stage5_r1_shared_stop_transport import generated_owners


class ErrorOpener:
    def __init__(self, content_type, body):
        self.content_type, self.body = content_type, body

    def open(self, request, timeout):
        headers = Message()
        headers['Content-Type'] = self.content_type
        raise HTTPError(request.full_url, 403, '', headers, io.BytesIO(self.body))


@pytest.mark.parametrize('content_type,body,denied', [
    ('application/json; charset=utf-8', b'{"error":true}', True),
    ('text/html', b'{"error":true}', False),
    ('application/json', b'', False),
    ('application/json', b'{"error":false}', False),
    ('application/json', b'{', False),
])
def test_structured_error_requires_evidence(content_type, body, denied):
    from pixivvault_nicegui.request_policy import single_work_403_scope

    request = Request('https://www.pixiv.net/ajax/illust/1/pages')
    with single_work_403_scope(True), pytest.raises(HTTPStatusRejected) as caught:
        _read_response(ErrorOpener(content_type, body), request, 1, 65536, time.monotonic() + 5)
    assert caught.value.status_code == 403
    assert getattr(caught.value, 'single_work_denied', False) is denied

DENIED = b'{"error":true,"message":"fictional response detail"}'
PAGE = b'{"error":false,"body":[{"urls":{"original":"https://i.pximg.net/img-original/img/2026/12/11/01/02/03/124_p0.png"}}]}'


class WireFile(io.BufferedReader):
    def __init__(self, raw, on_body, *, interrupt_headers=False):
        super().__init__(io.BytesIO(raw))
        self.on_body = on_body
        self.interrupt_headers = interrupt_headers

    def readline(self, size=-1):
        if self.interrupt_headers and self.tell():
            raise ConnectionResetError('synthetic headers interrupted')
        return super().readline(size)

    def read1(self, size=-1):
        self.on_body()
        return super().read1(size)


class WireSocket:
    def __init__(self, wire):
        self.wire = wire

    def settimeout(self, timeout):
        pass

    def sendall(self, data):
        self.path = data.split(b' ', 2)[1].decode('ascii')

    def makefile(self, *_):
        return self.wire(self.path)

    def close(self):
        pass


@contextmanager
def session(tmp_path, monkeypatch, response, *, verified=True, shared_only=False):
    local, _, _, cookie = generated_owners(tmp_path)
    shared = generated_shared_scope(tmp_path)
    if shared_only:
        reader = shared.create_reader(cookie)
    else:
        reader = create_shared_profile_reader(local, cookie, shared.gate, shared_owner_check=shared._check_owner)
    reader._verified_identity = '55' if verified else None
    reader.set_retry_policy(RequestRetryPolicy(lambda: RequestPreferences(.6, 1, 5.0)))
    paths = []
    markers = []

    def wire(path):
        paths.append(urlsplit(path).path)
        status, content_type, body, extra = response(paths[-1])
        if status is None:
            return io.BufferedReader(io.BytesIO())
        size = extra.get('length', len(body))
        framing = (f'Transfer-Encoding: {extra["chunked"]}\r\n' if 'chunked' in extra else
                   f'Content-Length: {size}\r\n')
        if extra.get('close_delimited'):
            framing = ''
        headers = (f'HTTP/1.1 {status} Synthetic\r\nContent-Type: {content_type}\r\n'
                   f'{framing}Connection: close\r\n'
                   f'{extra.get("headers", "")}\r\n').encode('ascii')

        def on_body():
            lease, = (lease for (path, _), lease in _LIVE_GET_LEASES.items()
                      if path == shared.gate.inflight_path)
            markers.append(lease.header + lease.suffix)
            if extra.get('interrupt'):
                raise ConnectionResetError('synthetic body interrupted')

        if extra.get('truncate_headers'):
            headers = f'HTTP/1.1 {status} Synthetic\r\nX-Test: incomplete'.encode('ascii')
        return WireFile(headers + body, on_body, interrupt_headers=extra.get('interrupt_headers', False))

    def connect(connection):
        connection.auto_open = 0
        connection.sock = WireSocket(wire)

    monkeypatch.setattr(owned_https.OwnedHTTPSConnection, 'connect', connect)
    try:
        yield reader, local.gate, shared.gate, paths, markers
    finally:
        reader.close()


def get(reader, kind='pages', path='/ajax/illust/124/pages'):
    return reader._json(kind, 'https://www.pixiv.net' + path, deadline=time.monotonic() + 5)


def assert_blocked(local, shared):
    assert local.snapshot().status_code == shared.snapshot().status_code == 403
    assert shared.inflight_path.read_bytes() == _PENDING_GET_BYTES + b'3'


def test_owned_json_403_retains_identity_and_next_work_can_continue(tmp_path, monkeypatch):
    def response(path):
        return (403, 'application/json', DENIED, {}) if '/123/' in path else (200, 'application/json', PAGE, {})

    with session(tmp_path, monkeypatch, response) as (reader, local, shared, paths, markers):
        epoch = reader._auth_epoch
        with pytest.raises(HTTPStatusRejected) as rejected:
            get(reader, path='/ajax/illust/123/pages')
        assert rejected.value.single_work_denied is True
        assert 'fictional response detail' not in str(rejected.value)
        assert markers and set(markers) == {_PENDING_GET_BYTES + b'c'}
        assert reader._verified_identity == '55' and reader._auth_epoch == epoch
        assert not local.snapshot().blocked and not shared.snapshot().blocked
        assert not shared.inflight_path.exists()
        assert not retry_status_text(reader._retry_policy.progress_snapshot())
        assert get(reader)[0]['urls']['original'].endswith('124_p0.png')
        assert paths == ['/ajax/illust/123/pages', '/ajax/illust/124/pages']


@pytest.mark.parametrize('statuses', [(403, 403, 403), (403, 404, 403, 404, 403),
                                       (200, 403, 200, 403, 200, 403, 200, 403, 200, 403)])
def test_escalates_at_threshold_and_blocks_next_send(tmp_path, monkeypatch, statuses):
    replies = iter(statuses)

    def response(path):
        status = next(replies)
        return status, 'application/json', PAGE if status == 200 else DENIED, {}

    with session(tmp_path, monkeypatch, response) as (reader, local, shared, paths, _):
        for status in statuses[:-1]:
            if status == 200:
                assert get(reader)
            else:
                with pytest.raises(HTTPStatusRejected) as rejected:
                    get(reader)
                assert rejected.value.status_code == status
                assert rejected.value.single_work_denied is (status == 403)
        with pytest.raises(ManagedNetworkStopped) as stopped:
            get(reader)
        assert stopped.value.status_code == 403
        assert_blocked(local, shared)
        assert reader._verified_identity is None
        with pytest.raises(ManagedNetworkStopped):
            get(reader)
        assert len(paths) == len(statuses)


@pytest.mark.parametrize('kind,path,verified,content_type,body', [
    ('pages', '/ajax/illust/124/pages', True, 'text/html', DENIED),
    ('pages', '/ajax/illust/124/pages', True, 'application/json', b''),
    ('pages', '/ajax/illust/124/pages', True, 'application/json', b'{"error":false}'),
    ('pages', '/ajax/illust/124/pages', True, 'application/json', b'{'),
    ('pages', '/ajax/illust/124/pages', False, 'application/json', DENIED),
    ('home', '/', True, 'application/json', DENIED),
    ('identity', '/ajax/user/extra', True, 'application/json', DENIED),
])
def test_unqualified_403_persists_both_gates(tmp_path, monkeypatch, kind, path, verified, content_type, body):
    with session(tmp_path, monkeypatch, lambda _: (403, content_type, body, {}),
                 verified=verified) as (reader, local, shared, paths, _):
        with pytest.raises(ManagedNetworkStopped) as stopped:
            get(reader, kind, path)
        assert stopped.value.status_code == 403
        assert_blocked(local, shared)
        assert paths == [path]


def test_cdn_json_403_persists_both_gates(tmp_path, monkeypatch):
    with session(tmp_path, monkeypatch, lambda _: (403, 'application/json', DENIED, {})) as (
            reader, local, shared, paths, _):
        with pytest.raises(ManagedNetworkStopped):
            reader.get_image_bytes('https://i.pximg.net/img-original/img/2026/12/11/01/02/03/124_p0.png')
        assert_blocked(local, shared)
        assert len(paths) == 1


def test_interrupted_403_body_preserves_deferred_marker(tmp_path, monkeypatch):
    with session(tmp_path, monkeypatch, lambda _: (403, 'application/json', DENIED, {'interrupt': True})) as (
            reader, local, shared, paths, markers):
        with pytest.raises(ManagedNetworkGateStorageError):
            get(reader)
        assert markers == [_PENDING_GET_BYTES + b'c']
        assert shared.inflight_path.read_bytes() == _PENDING_GET_BYTES + b'c'
        with pytest.raises(SharedGetOutcomeUncertain):
            generated_shared_scope(tmp_path).gate.snapshot()
        assert len(paths) == 1


@pytest.mark.parametrize('failure', ['interrupt_headers', 'truncate_headers'])
def test_interrupted_403_headers_preserve_deferred_marker(tmp_path, monkeypatch, failure):
    with session(tmp_path, monkeypatch, lambda _: (403, 'application/json', b'', {failure: True})) as (
            reader, _, shared, paths, _):
        with pytest.raises(SharedGetOutcomeUncertain):
            get(reader)
        assert shared.inflight_path.read_bytes() == _PENDING_GET_BYTES + b'c'
        with pytest.raises(SharedGetOutcomeUncertain):
            generated_shared_scope(tmp_path).gate.snapshot()
        assert len(paths) == 1


@pytest.mark.parametrize('coding, chunk_end, trailer, complete', [
    ('chunked', b'\r\n', b'\r\n', True),
    ('chunked', b'\r\n', b'', False),
    ('chunked', b'XX', b'\r\n', False),
    ('chunked ', b'\r\n', b'\r\n', True),
    ('chunked ', None, None, False),
])
def test_403_chunked_framing_requires_complete_delimiters(tmp_path, monkeypatch, coding, chunk_end, trailer, complete):
    body = DENIED if chunk_end is None else (
        f'{len(DENIED):x}\r\n'.encode('ascii') + DENIED + chunk_end + b'0\r\n' + trailer
    )
    with session(tmp_path, monkeypatch, lambda _: (403, 'application/json', body, {'chunked': coding})) as (
            reader, local, shared, paths, _):
        if complete:
            with pytest.raises(HTTPStatusRejected) as rejected:
                get(reader)
            assert rejected.value.single_work_denied
            assert not local.snapshot().blocked and not shared.snapshot().blocked
        else:
            with pytest.raises(SharedGetOutcomeUncertain):
                get(reader)
            assert shared.inflight_path.read_bytes() == _PENDING_GET_BYTES + b'c'
            with pytest.raises(SharedGetOutcomeUncertain):
                generated_shared_scope(tmp_path).gate.snapshot()
        assert len(paths) == 1


def test_close_delimited_403_cannot_prove_a_complete_body(tmp_path, monkeypatch):
    with session(tmp_path, monkeypatch, lambda _: (403, 'application/json', DENIED, {'close_delimited': True})) as (
            reader, _, shared, paths, _):
        with pytest.raises(SharedGetOutcomeUncertain):
            get(reader)
        assert shared.inflight_path.read_bytes() == _PENDING_GET_BYTES + b'c'
        assert len(paths) == 1


def wait_jobs(queue, states):
    with queue._condition:
        assert queue._condition.wait_for(
            lambda: all(job.state in {'done', 'error', 'paused', 'stopped'} for job in queue.snapshot()),
            timeout=10,
        ), queue.snapshot()
    jobs = {job.target_id: job for job in queue.snapshot()}
    assert {target: job.state for target, job in jobs.items()} == states, queue.snapshot()
    return jobs


@pytest.mark.parametrize('content_type', ['application/json', 'text/html'])
def test_managed_queue_records_403_and_honors_admission(tmp_path, monkeypatch, content_type):
    image = '/img-original/img/2026/12/11/01/02/03/124_p0.png'
    png = io.BytesIO()
    Image.new('RGB', (16, 16), (12, 24, 36)).save(png, 'PNG')

    def response(path):
        if path == '/':
            return 200, 'text/html', b'<meta id="meta-global-data" content="{&quot;userData&quot;:{&quot;id&quot;:&quot;55&quot;}}">', {}
        if path == '/ajax/user/extra':
            return 200, 'application/json', b'{"error":false,"body":{"id":"55"}}', {}
        if path == '/ajax/illust/123/pages':
            return 403, content_type, DENIED, {}
        if path == '/ajax/illust/124/pages':
            return 200, 'application/json', PAGE, {}
        assert path == image
        return 200, 'image/png', png.getvalue(), {}

    with session(tmp_path, monkeypatch, response, verified=False) as (reader, local, shared, paths, _):
        records = {wid: RemoteBookmark(wid, 'illustration', 'show', 'Generated', '24',
                                       'Generated Author', (), '', '2026-12-11', 1, 0, 0)
                   for wid in ('123', '124')}
        writer = ManagedPixivDownloads(tmp_path / 'managed', reader, resolve_record=records.get)
        scope = generated_shared_scope(tmp_path)
        queue = JobService(writer.run, storage=tmp_path / 'jobs.sqlite', dispatch_admission=scope.admit_job)
        try:
            queue.enqueue('pixiv-illust', '123', 'First', operation_id='first')
            queue.enqueue('pixiv-illust', '124', 'Second', operation_id='second')
            soft = content_type == 'application/json'
            jobs = wait_jobs(queue, {'123': 'error', '124': 'done' if soft else 'paused'})
            if soft:
                assert jobs['123'].error_code == 'http_forbidden'
                assert _failure_category(jobs['123']) == 'permission_age'
                message = job_failure_text(jobs['123'].error_code)
                assert 'HTTP 403' in message and 'fictional response detail' not in message
                assert (writer.root / jobs['124'].result).is_file()
                assert len(writer.saved_receipts()) == 1
                assert not local.snapshot().blocked and not shared.snapshot().blocked
                assert not retry_status_text(reader._retry_policy.progress_snapshot())
                assert paths[-2:] == ['/ajax/illust/124/pages', image]
            else:
                assert jobs['123'].error_code != 'http_forbidden'
                assert jobs['124'].error_code == 'admission_blocked'
                assert_blocked(local, shared)
                assert paths == ['/', '/ajax/user/extra', '/ajax/illust/123/pages']
        finally:
            queue.close()
            writer.close()


def test_novel_queue_preserves_forbidden_code(tmp_path, monkeypatch):
    def response(path):
        if path == '/ajax/novel/123':
            return 403, 'application/json', DENIED, {}
        assert path == '/ajax/novel/124'
        return 200, 'application/json', (
            b'{"error":false,"body":{"id":"124","userId":"24","userName":"Author",'
            b'"title":"Novel","content":"Synthetic novel"}}'
        ), {}

    with session(tmp_path, monkeypatch, response) as (reader, local, shared, paths, _):
        owner = ManagedNovelJobs(tmp_path / 'novels', PinnedNovelSource(reader, {}))
        try:
            first = owner.enqueue(NovelJobIntent('123', '24'), 'first')
            second = owner.enqueue(NovelJobIntent('124', '24'), 'second')
            jobs = wait_jobs(owner.jobs, {first.target_id: 'error', second.target_id: 'done'})
            assert jobs[first.target_id].error_code == 'http_forbidden'
            assert not local.snapshot().blocked and not shared.snapshot().blocked
            assert paths == ['/ajax/novel/123', '/ajax/novel/124']
        finally:
            owner.close()


@pytest.mark.parametrize('denied_path', ['/ajax/illust/123', '/ajax/illust/123/ugoira_meta'])
def test_ugoira_queue_preserves_forbidden_code_from_metadata(tmp_path, monkeypatch, denied_path):
    def response(path):
        if path == denied_path:
            return 403, 'application/json', DENIED, {}
        if path == '/ajax/illust/123':
            return 200, 'application/json', (
                b'{"error":false,"body":{"id":"123","userId":"24","illustType":2,'
                b'"title":"Ugoira","userName":"Author"}}'
            ), {}
        pytest.fail(f'unexpected synthetic GET: {path}')

    with session(tmp_path, monkeypatch, response) as (reader, local, shared, paths, _):
        owner = PracticalUgoiraJobs(tmp_path / 'ugoira', PinnedUgoiraSource(reader))
        try:
            selection = UgoiraSelection(dict(
                version=2, work_id='123', author_id='24', output='frames', title='Ugoira',
                author='Author', frames=[{'file': '000000.png', 'delay': 100}], predecessor=None,
            ))
            queued = owner.enqueue_selection(selection, 'first')
            jobs = wait_jobs(owner.jobs, {queued.target_id: 'error'})
            assert jobs[queued.target_id].error_code == 'http_forbidden'
            assert not local.snapshot().blocked and not shared.snapshot().blocked
            assert paths == (['/ajax/illust/123'] if denied_path == '/ajax/illust/123' else
                             ['/ajax/illust/123', '/ajax/illust/123/ugoira_meta'])
        finally:
            owner.close()


@pytest.mark.parametrize('extra,body,expected', [
    ({'headers': 'Content-Encoding: gzip\r\n'}, gzip.compress(DENIED), 'individual'),
    ({'headers': 'Content-Encoding: gzip\r\n'}, gzip.compress(DENIED + b' ' * 65536), 'stop'),
    ({'headers': 'Content-Length: 10\r\n'}, DENIED, 'stop'),
    ({'length': len(DENIED) + 10}, DENIED, 'uncertain'),
    ({}, b'{"error":false,"error":true}', 'stop'),
])
def test_403_validates_body_framing_and_bounded_gzip(tmp_path, monkeypatch, extra, body, expected):
    with session(tmp_path, monkeypatch, lambda _: (403, 'application/problem+json', body, extra)) as (
            reader, local, shared, _, _):
        if expected == 'individual':
            with pytest.raises(HTTPStatusRejected) as rejected:
                get(reader)
            assert rejected.value.single_work_denied
            assert not shared.inflight_path.exists()
        elif expected == 'uncertain':
            with pytest.raises(SharedGetOutcomeUncertain):
                get(reader)
            assert shared.inflight_path.read_bytes() == _PENDING_GET_BYTES + b'c'
        else:
            with pytest.raises(ManagedNetworkStopped):
                get(reader)
            assert_blocked(local, shared)


def test_shared_commit_failure_during_escalation_still_stops_local(tmp_path, monkeypatch):
    with session(tmp_path, monkeypatch, lambda _: (403, 'application/json', DENIED, {})) as (
            reader, local, shared, paths, _):
        for _ in range(2):
            with pytest.raises(HTTPStatusRejected):
                get(reader)

        def fail_commit(status):
            assert status == 403
            raise ManagedNetworkGateStorageError('synthetic commit failure')

        with monkeypatch.context() as patch:
            patch.setattr(shared, '_trip_locked', fail_commit)
            with pytest.raises(ManagedNetworkGateStorageError):
                get(reader)
        assert shared.inflight_path.read_bytes() == _PENDING_GET_BYTES + b'3'
        assert local.snapshot().status_code == 403
        assert reader._verified_identity is None
        with pytest.raises(ManagedNetworkStopped):
            get(reader)
        assert len(paths) == 3


def test_owned_403_cleanup_failure_denies_relaxation(tmp_path, monkeypatch):
    close = WireSocket.close

    def fail_close(sock):
        close(sock)
        # Fail once on the wire socket, so the fixture can release it later.
        if not getattr(sock, 'close_failed', False):
            sock.close_failed = True
            raise OSError('synthetic close failure')

    with session(tmp_path, monkeypatch, lambda _: (403, 'application/json', DENIED, {})) as (
            reader, local, shared, paths, _):
        with monkeypatch.context() as patch:
            patch.setattr(WireSocket, 'close', fail_close)
            with pytest.raises(ManagedNetworkStopped):
                get(reader)
        assert local.snapshot().status_code == shared.snapshot().status_code == 403
        assert len(paths) == 1


def test_late_shared_gate_cleanup_stops_both_owners(tmp_path, monkeypatch):
    with session(tmp_path, monkeypatch, lambda _: (403, 'application/json', DENIED, {})) as (
            reader, local, shared, paths, _):
        request = shared.request

        @contextmanager
        def fail_after_shared_decision():
            try:
                with request():
                    yield
            except HTTPStatusRejected as error:
                assert error.single_work_denied
                _attach_gate_cleanup(error, ManagedNetworkGateStorageError('synthetic unlock failure'))
                raise

        monkeypatch.setattr(shared, 'request', fail_after_shared_decision)
        with pytest.raises(ManagedNetworkStopped):
            get(reader)
        assert local.snapshot().status_code == shared.snapshot().status_code == 403
        assert len(paths) == 1


@pytest.mark.parametrize('later', [200, None])
def test_old_denials_expire_from_the_last_ten_gets(tmp_path, monkeypatch, later):
    statuses = (403, 200, 403, 200, 403, 200, 403, *([later] * 10), 403)
    replies = iter(statuses)

    def response(_):
        status = next(replies)
        return status, 'application/json', PAGE if status == 200 else DENIED, {}

    with session(tmp_path, monkeypatch, response) as (reader, local, shared, paths, _):
        for status in statuses:
            if status == 200:
                assert get(reader)
            elif status is None:
                with pytest.raises(TransportFailed):
                    get(reader)
            else:
                with pytest.raises(HTTPStatusRejected):
                    get(reader)
        assert not local.snapshot().blocked and not shared.snapshot().blocked
        assert len(paths) == len(statuses)


def test_sealed_shared_reader_keeps_individual_denials_and_persists_escalation(tmp_path, monkeypatch):
    with session(tmp_path, monkeypatch, lambda _: (403, 'application/json', DENIED, {}),
                 shared_only=True) as (reader, _, shared, paths, _):
        for _ in range(2):
            with pytest.raises(HTTPStatusRejected) as rejected:
                get(reader)
            assert rejected.value.single_work_denied
            assert not shared.snapshot().blocked
        with pytest.raises(ManagedNetworkStopped):
            get(reader)
        assert shared.snapshot().status_code == 403
        assert shared.inflight_path.read_bytes() == _PENDING_GET_BYTES + b'3'
        assert reader._verified_identity is None
        assert len(paths) == 3


def test_borrowed_pixiv_transport_cannot_supply_403_proof(tmp_path):
    local, _, _, cookie = generated_owners(tmp_path)
    shared = generated_shared_scope(tmp_path)

    def borrowed_transport(*_):
        raise HTTPStatusRejected(403, single_work_denied=True)

    reader = create_shared_profile_reader(local, cookie, shared.gate,
                                          shared_owner_check=shared._check_owner,
                                          transport=borrowed_transport)
    try:
        reader._verified_identity = '55'
        with pytest.raises(ManagedNetworkStopped):
            get(reader)
        assert_blocked(local.gate, shared.gate)
    finally:
        reader.close()
