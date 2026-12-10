import asyncio
from io import BytesIO
import json
import logging
import time
from threading import Event, Lock, Thread
from urllib.parse import parse_qs, urlsplit

from PIL import Image
import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui import following_sync, pixiv_read_client
from pixivvault_nicegui.following_sync import FollowingSyncStore
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui import following_sync_view, unfollowed_authors_view
from stage5_generated_shared_owner import generated_shared_scope


def _reader(tmp_path, transport):
    cookie = tmp_path / 'synthetic-cookie.txt'
    cookie.write_text('# Netscape HTTP Cookie File\n.pixiv.net\tTRUE\t/\tTRUE\t4102444800\tPHPSESSID\t55_fake\n',
                      encoding='ascii')
    scope = generated_shared_scope(tmp_path)
    reader = scope.create_reader(cookie, transport=transport)
    reader._verified_identity = '55'
    reader.verify_identity = lambda: '55'
    return reader, scope


def _work(wid, aid):
    return {
        'id': str(wid),
        'userId': str(aid),
        'title': 'synthetic',
        'userName': f'Author{aid}',
        'url': '',
        'illustType': 0,
        'pageCount': 1,
    }


def _png_bytes():
    buf = BytesIO()
    Image.new('RGB', (8, 8), 'blue').save(buf, format='PNG')
    return buf.getvalue()


_SYNTHETIC_PNG = _png_bytes()


def _work_with_thumb(wid, aid):
    item = _work(wid, aid)
    item['url'] = 'https://i.pximg.net/synthetic.jpg'
    return item


@pytest.mark.asyncio
async def test_unfollowed_real_page_crawl_keeps_progress_beyond_idle_and_operation_limits(tmp_path, monkeypatch):
    class Clock:
        def __init__(self):
            self.value = time.monotonic()
            self.lock = Lock()

        def now(self):
            with self.lock:
                return self.value

        def advance(self, seconds):
            with self.lock:
                self.value += seconds

    clock = Clock()
    calls = []

    def transport(request, timeout, *_):
        assert 0 < timeout <= 10
        url = urlsplit(request.full_url)
        params = parse_qs(url.query)
        offset = int(params['offset'][0])
        rest = params['rest'][0]
        calls.append((url.path, rest, offset))
        if url.netloc == 'i.pximg.net':
            return _SYNTHETIC_PNG
        if '/illusts/bookmarks' in url.path and rest == 'show' and offset < 960:
            clock.advance(7)
            page_idx = offset // 48
            works = [_work_with_thumb(offset + 1, 1000 + page_idx)]
            return json.dumps({'error': False, 'body': {'works': works}}).encode()
        if '/bookmarks' in url.path:
            return json.dumps({'error': False, 'body': {'works': []}}).encode()
        if '/following' in url.path and rest == 'show' and offset < 2000:
            clock.advance(7)
            page_idx = offset // 100
            # Follow even-indexed authors (1000, 1002, ...); odd-indexed remain unfollowed.
            users = [{'userId': str(1000 + page_idx * 2), 'userName': 'Followed'}] + [
                {'userId': str(50000 + offset + i), 'userName': 'Other'} for i in range(1, 100)
            ]
            return json.dumps({'error': False, 'body': {'users': users}}).encode()
        if '/following' in url.path:
            return json.dumps({'error': False, 'body': {'users': []}}).encode()
        raise AssertionError(f'unexpected URL {url.path}')

    reader, scope = _reader(tmp_path, transport)
    services = ApplicationServices(live_client=reader, shared_network_stop_scope=scope,
                                   pixiv_download_root=tmp_path / 'managed')
    monkeypatch.setattr(unfollowed_authors_view, 'monotonic', clock.now)

    class VirtualTime:
        monotonic = staticmethod(clock.now)

        def __getattr__(self, name):
            return getattr(time, name)

    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    monkeypatch.setattr(pixiv_read_client, 'time', VirtualTime())
    client = Client(ui.page('/uc55-unfollowed-progress'))
    try:
        with client:
            view = unfollowed_authors_view.UnfollowedAuthorsView(services)
            view.show()
            view.kind.set_value('illustration')
            view.visibility.set_value('show')
            start = clock.now()
            assert await asyncio.wait_for(view.refresh(), 5), view.notice.text
            assert clock.now() - start >= 280
            assert [a.author_id for a in view.authors] == [str(1000 + i) for i in range(1, 20, 2)]
            assert '10 人' in view.notice.text
            view.close()
    finally:
        client.delete()
        await asyncio.to_thread(services.close)


@pytest.mark.asyncio
async def test_unfollowed_each_completed_page_rearms_real_async_idle_timer(tmp_path, monkeypatch):
    def transport(request, *_):
        url = urlsplit(request.full_url)
        params = parse_qs(url.query)
        offset = int(params['offset'][0])
        rest = params['rest'][0]
        if url.netloc == 'i.pximg.net':
            return _SYNTHETIC_PNG
        if '/illusts/bookmarks' in url.path and rest == 'show' and offset < 144:
            time.sleep(0.08)
            works = [_work_with_thumb(offset + 1, 200 + offset)]
            return json.dumps({'error': False, 'body': {'works': works}}).encode()
        if '/bookmarks' in url.path:
            return json.dumps({'error': False, 'body': {'works': []}}).encode()
        if '/following' in url.path and rest == 'show' and offset < 300:
            time.sleep(0.08)
            users = [{'userId': str(80000 + offset + i), 'userName': 'Followed'} for i in range(100)]
            return json.dumps({'error': False, 'body': {'users': users}}).encode()
        if '/following' in url.path:
            return json.dumps({'error': False, 'body': {'users': []}}).encode()
        raise AssertionError(f'unexpected URL {url.path}')

    reader, scope = _reader(tmp_path, transport)
    services = ApplicationServices(live_client=reader, shared_network_stop_scope=scope,
                                   pixiv_download_root=tmp_path / 'managed')
    monkeypatch.setattr(unfollowed_authors_view, 'UNFOLLOWED_FETCH_TIMEOUT', 0.25)
    client = Client(ui.page('/uc55-unfollowed-real-idle'))
    try:
        with client:
            view = unfollowed_authors_view.UnfollowedAuthorsView(services)
            view.show()
            view.kind.set_value('illustration')
            view.visibility.set_value('show')
            start = time.monotonic()
            assert await asyncio.wait_for(view.refresh(), 5), view.notice.text
            assert time.monotonic() - start > 0.45
            assert len(view.authors) == 3
            view.close()
    finally:
        client.delete()
        await asyncio.to_thread(services.close)


@pytest.mark.asyncio
async def test_unfollowed_stalled_following_page_times_out_with_stderr_classification(tmp_path, monkeypatch, caplog):
    entered, release = Event(), Event()

    def transport(request, *_):
        url = urlsplit(request.full_url)
        params = parse_qs(url.query)
        offset = int(params['offset'][0])
        rest = params['rest'][0]
        if '/illusts/bookmarks' in url.path and rest == 'show' and offset == 0:
            return json.dumps({'error': False, 'body': {'works': [_work_with_thumb(1, 301)]}}).encode()
        if '/bookmarks' in url.path:
            return json.dumps({'error': False, 'body': {'works': []}}).encode()
        if '/following' in url.path and rest == 'show' and offset == 0:
            return json.dumps({'error': False, 'body': {
                'users': [{'userId': str(9000 + i), 'userName': 'Followed'} for i in range(100)]
            }}).encode()
        if '/following' in url.path:
            entered.set()
            assert release.wait(4)
            return json.dumps({'error': False, 'body': {'users': []}}).encode()
        raise AssertionError(f'unexpected URL {url.path}')

    reader, scope = _reader(tmp_path, transport)
    services = ApplicationServices(live_client=reader, shared_network_stop_scope=scope,
                                   pixiv_download_root=tmp_path / 'managed')
    monkeypatch.setattr(unfollowed_authors_view, 'UNFOLLOWED_FETCH_TIMEOUT', 0.15)
    client = Client(ui.page('/uc55-unfollowed-stalled'))
    try:
        with client, caplog.at_level(logging.WARNING):
            view = unfollowed_authors_view.UnfollowedAuthorsView(services)
            view.show()
            view.kind.set_value('illustration')
            view.visibility.set_value('show')
            task = asyncio.create_task(view.refresh())
            assert await asyncio.to_thread(entered.wait, 2)
            await asyncio.sleep(0.01)
            assert '頁取得' in view.notice.text
            assert not await asyncio.wait_for(task, 1)
            assert '時間' in view.notice.text
            assert 'フォロー一覧取得' in view.notice.text
            assert 'TimeoutError' in view.notice.text
            assert any('stage=following' in r.getMessage() and 'type=TimeoutError' in r.getMessage()
                       for r in caplog.records)
            release.set()
            for _ in range(100):
                if not view.busy:
                    break
                await asyncio.sleep(0.01)
            assert not view.busy
            view.close()
    finally:
        release.set()
        client.delete()
        await asyncio.to_thread(services.close)


@pytest.mark.asyncio
@pytest.mark.parametrize('failure_mode, expected_stage, expected_type, expected_status, expected_stop, expect_stopped_ui', [
    ('follow_401', 'following', 'ManagedNetworkStopped', 401, 401, True),
    ('bookmark_403', 'bookmarks', 'ManagedNetworkStopped', 403, 403, True),
    ('follow_429', 'following', 'HTTPStatusRejected', 429, None, True),
    ('prestopped_429', 'identity', 'ManagedNetworkStopped', 429, 429, True),
    ('follow_503', 'following', 'HTTPStatusRejected', 503, None, False),
    ('follow_bad_json', 'following', 'InvalidPayload', None, None, False),
])
async def test_unfollowed_failure_classifies_stage_type_status_and_preserves_stop_contract(
        tmp_path, caplog, failure_mode, expected_stage, expected_type, expected_status,
        expected_stop, expect_stopped_ui):
    calls = []

    def transport(request, *_):
        url = urlsplit(request.full_url)
        params = parse_qs(url.query)
        offset = int(params['offset'][0])
        rest = params['rest'][0]
        calls.append((url.path, rest, offset))
        if '/bookmarks' in url.path:
            if failure_mode == 'bookmark_403' and offset > 0:
                raise HTTPStatusRejected(403)
            if rest == 'show' and offset == 0:
                return json.dumps({'error': False, 'body': {'works': [_work_with_thumb(1, 401)]}}).encode()
            return json.dumps({'error': False, 'body': {'works': []}}).encode()
        if '/following' in url.path:
            if failure_mode == 'follow_401':
                raise HTTPStatusRejected(401)
            if failure_mode == 'follow_429':
                raise HTTPStatusRejected(429)
            if failure_mode == 'follow_503':
                raise HTTPStatusRejected(503)
            if failure_mode == 'follow_bad_json':
                return b'not-valid-json-secret-token'
        raise AssertionError(f'unexpected URL {url.path}')

    reader, scope = _reader(tmp_path, transport)
    if failure_mode == 'prestopped_429':
        try:
            with scope.gate.request():
                raise HTTPStatusRejected(429)
        except Exception:
            pass
    services = ApplicationServices(live_client=reader, shared_network_stop_scope=scope,
                                   pixiv_download_root=tmp_path / 'managed')
    if reader._retry_policy is not None and failure_mode == 'follow_429':
        now = [time.monotonic()]
        reader._retry_policy.clock = lambda: now[0]
        reader._retry_policy.sleep = lambda seconds: now.__setitem__(0, now[0] + seconds)
    client = Client(ui.page('/uc55-unfollowed-fail-' + failure_mode))
    try:
        with client, caplog.at_level(logging.WARNING):
            view = unfollowed_authors_view.UnfollowedAuthorsView(services)
            view.show()
            view.kind.set_value('illustration')
            view.visibility.set_value('show')
            assert not await asyncio.wait_for(view.refresh(), 5)
            assert view.authors == ()
            assert expected_type in view.notice.text
            assert '取得できません' in view.notice.text
            assert '55_fake' not in view.notice.text
            assert 'secret-token' not in view.notice.text
            expected_label = {
                'identity': '認証確認',
                'bookmarks': 'ブックマーク取得',
                'following': 'フォロー一覧取得',
            }[expected_stage]
            assert expected_label in view.notice.text
            if expected_stop is not None:
                assert scope.gate.snapshot().status_code == expected_stop
            else:
                assert scope.gate.snapshot().status_code is None
            if expect_stopped_ui:
                assert '停止' in view.notice.text
                # Follow-up attempt must be stopped before hitting wire transport again.
                prior_calls = len(calls)
                assert not await asyncio.wait_for(view.refresh(), 5)
                assert len(calls) == prior_calls
            assert any(f'stage={expected_stage}' in r.getMessage()
                       and f'type={expected_type}' in r.getMessage()
                       and f'status={expected_status}' in r.getMessage()
                       for r in caplog.records), [r.getMessage() for r in caplog.records]
            view.close()
    finally:
        client.delete()
        await asyncio.to_thread(services.close)


@pytest.mark.asyncio
async def test_unfollowed_waits_for_transient_gate_contention(tmp_path):
    from pixivvault_nicegui import managed_network_stop_gate

    def transport(request, *_):
        url = urlsplit(request.full_url)
        params = parse_qs(url.query)
        offset = int(params['offset'][0])
        if url.netloc == 'i.pximg.net':
            return _SYNTHETIC_PNG
        if '/bookmarks' in url.path and offset == 0:
            return json.dumps({'error': False, 'body': {'works': [_work_with_thumb(1, 501)]}}).encode()
        if '/bookmarks' in url.path:
            return json.dumps({'error': False, 'body': {'works': []}}).encode()
        if '/following' in url.path:
            return json.dumps({'error': False, 'body': {'users': []}}).encode()
        raise AssertionError(f'unexpected URL {url.path}')

    reader, scope = _reader(tmp_path, transport)
    services = ApplicationServices(live_client=reader, shared_network_stop_scope=scope,
                                   pixiv_download_root=tmp_path / 'managed')
    locked, release = Event(), Event()

    def hold_gate():
        with managed_network_stop_gate._THREAD_LOCK:
            locked.set()
            release.wait(2.0)

    holder = Thread(target=hold_gate, daemon=True)
    holder.start()
    assert locked.wait(2.0)

    client = Client(ui.page('/uc55-unfollowed-gate-wait'))
    try:
        with client:
            view = unfollowed_authors_view.UnfollowedAuthorsView(services)
            view.show()
            view.kind.set_value('illustration')
            view.visibility.set_value('show')
            task = asyncio.create_task(view.refresh())
            # Exceed _THREAD_LOCK_TIMEOUT_SECONDS (0.5s) to prove explicit_gate_wait is active.
            await asyncio.sleep(0.75)
            release.set()
            assert await asyncio.wait_for(task, 5), view.notice.text
            assert [a.author_id for a in view.authors] == ['501']
            view.close()
    finally:
        release.set()
        holder.join(timeout=2.0)
        client.delete()
        await asyncio.to_thread(services.close)


@pytest.mark.asyncio
async def test_following_sync_keeps_progress_beyond_timeout_and_classifies_failures(tmp_path, monkeypatch, caplog):
    class Clock:
        def __init__(self):
            self.value = time.monotonic()
            self.lock = Lock()

        def now(self):
            with self.lock:
                return self.value

        def advance(self, seconds):
            with self.lock:
                self.value += seconds

    clock = Clock()
    mode = {'fail': None}

    def transport(request, timeout, *_):
        url = urlsplit(request.full_url)
        params = parse_qs(url.query)
        offset = int(params['offset'][0])
        rest = params['rest'][0]
        if mode['fail'] == '401' and offset > 0:
            raise HTTPStatusRejected(401)
        if '/following' in url.path and rest == 'show' and offset < 2000:
            clock.advance(7)
            users = [{'userId': str(7000 + offset + i), 'userName': f'U{offset + i}'} for i in range(100)]
            return json.dumps({'error': False, 'body': {'users': users}}).encode()
        return json.dumps({'error': False, 'body': {'users': []}}).encode()

    reader, scope = _reader(tmp_path, transport)
    store = FollowingSyncStore(tmp_path / 'following-sync')
    services = ApplicationServices(live_client=reader, shared_network_stop_scope=scope,
                                   pixiv_download_root=tmp_path / 'managed')
    services.following_sync = store

    class VirtualTime:
        monotonic = staticmethod(clock.now)

        def __getattr__(self, name):
            return getattr(time, name)

    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    monkeypatch.setattr(pixiv_read_client, 'time', VirtualTime())
    monkeypatch.setattr(following_sync, 'time', VirtualTime())
    monkeypatch.setattr(following_sync_view, 'time', VirtualTime())
    client = Client(ui.page('/uc55-following-sync-progress'))
    try:
        with client, caplog.at_level(logging.WARNING):
            view = following_sync_view.FollowingSyncView(services, timeout=45.0)
            view.build(embedded=True)
            start = clock.now()
            assert await asyncio.wait_for(view.sync_now(), 5), view._message
            assert clock.now() - start >= 140
            assert len(store.snapshot('55').following) == 2000

            mode['fail'] = '401'
            assert not await asyncio.wait_for(view.sync_now(), 5)
            assert scope.gate.snapshot().status_code == 401
            assert len(store.snapshot('55').following) == 2000
            assert 'ManagedNetworkStopped' in view._message
            assert any('following sync stage=following' in r.getMessage()
                       and 'type=ManagedNetworkStopped' in r.getMessage()
                       and 'status=401' in r.getMessage()
                       for r in caplog.records), [r.getMessage() for r in caplog.records]
            view.close()
    finally:
        services.following_sync = None
        store.close()
        client.delete()
        await asyncio.to_thread(services.close)
