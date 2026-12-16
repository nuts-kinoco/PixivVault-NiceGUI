from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from io import BytesIO
import asyncio
import sqlite3
from threading import Event, Lock

from nicegui import Client, ui
from PIL import Image
import pytest

from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui import managed_network_stop_public_cdn as public_cdn
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected
from pixivvault_nicegui.preferences import PreferencesError, PreferencesStore, SPEC_BY_KEY
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.preferences_view import PreferencesView
from test_fix_notice_round7_20261122 import linked_owners
from test_fix_notice_round9_20261122 import guarded_reader
from test_external_vault import FixtureCrypto, FixtureTransport


KEY = 'display_image_concurrency'


def test_own_and_borrowed_cdn_share_one_live_limit_after_service_rebuild(tmp_path):
    local, shared, credential = linked_owners(tmp_path)
    previous = None
    for limit in (9, 10):
        with guarded_reader(local, shared, credential, lambda *_: b'fixture') as reader:
            with closing(ApplicationServices(
                live_client=reader, preferences_root=tmp_path / 'preferences',
                managed_network_stop_scope=local, shared_network_stop_scope=shared,
                external_vault_root=tmp_path / 'vault', external_vault_crypto=FixtureCrypto(),
                external_vault_transport=FixtureTransport(), _previous_services=previous,
            )) as services:
                assert services._display_image_concurrency.limit == limit - 1
                services.preferences.set_setting(KEY, str(limit))
                services.apply_preferences()
                own = reader._transport.cdn
                public = services._public_images._transport.cdn
                assert own.concurrency is public.concurrency is services._display_image_concurrency
                assert own.concurrency.limit == limit
                previous = services


@pytest.mark.parametrize('status', (None, 401, 403, 429))
def test_own_and_borrowed_cdn_drain_or_stop_without_a_second_send(tmp_path, monkeypatch, status):
    local, shared, credential = linked_owners(tmp_path)
    own_sent, public_batch, release = Event(), Event(), Event()
    sent = []

    def wire(request, *_):
        sent.append(request.full_url)
        if len(sent) == 1:
            own_sent.set()
            assert release.wait(5)
            if status is not None:
                raise HTTPStatusRejected(status)
        return b'fixture'

    parallel = public_cdn.ParallelCdnRequests

    class FakePublicWire(parallel):
        def __init__(self, adapter, transport, shared_gate, **options):
            super().__init__(adapter, wire, shared_gate, **options)

        def _start_batch(self):
            exchange = super()._start_batch()
            public_batch.set()
            return exchange

    monkeypatch.setattr(public_cdn, 'ParallelCdnRequests', FakePublicWire)
    own_url = 'https://i.pximg.net/generated/own.png'
    public_url = 'https://i.pximg.net/generated/public.png'
    with guarded_reader(local, shared, credential, wire) as reader, closing(ApplicationServices(
        live_client=reader, managed_network_stop_scope=local, shared_network_stop_scope=shared,
        external_vault_root=tmp_path / 'vault', external_vault_crypto=FixtureCrypto(),
        external_vault_transport=FixtureTransport(), preferences_root=tmp_path / 'preferences',
    )) as services, ThreadPoolExecutor(2) as workers:
        first = workers.submit(reader.get_display_image_bytes, own_url)
        try:
            assert own_sent.wait(5)
            second = workers.submit(services._public_images.get_display_image_bytes, public_url)
            assert public_batch.wait(5)
            assert sent == [own_url]
        finally:
            release.set()
        if status is None:
            assert first.result(5) == second.result(5) == b'fixture'
            assert sent == [own_url, public_url]
            assert shared.preview_uncertain_get_recovery() is None
        else:
            for result in (first, second):
                with pytest.raises(ManagedNetworkStopped) as stopped:
                    result.result(5)
                assert stopped.value.status_code == status
            assert sent == [own_url]
        assert services._display_image_concurrency.sending == 0


@pytest.mark.parametrize('corrupt', ('7', '11', 'broken', b'10'))
def test_bad_saved_concurrency_uses_default_and_can_be_replaced(tmp_path, corrupt):
    path = tmp_path / 'preferences.sqlite3'
    with closing(PreferencesStore(path)) as store:
        assert store.get_setting(KEY) == '8'
        with pytest.raises(PreferencesError):
            store.set_setting(KEY, '11')
    with closing(sqlite3.connect(path)) as database, database:
        database.execute("INSERT INTO preferences_values VALUES (?, ?)", (KEY, corrupt))
    with closing(PreferencesStore(path)) as store:
        assert store.get_setting(KEY) == '8'
        store.set_setting(KEY, '9')
    with closing(PreferencesStore(path)) as store:
        assert store.get_setting(KEY) == '9'


@pytest.mark.asyncio
async def test_saved_setting_resizes_running_prefetch_without_restarting(tmp_path):
    local, shared, credential = linked_owners(tmp_path)
    payload = BytesIO()
    Image.new('RGB', (32, 32)).save(payload, format='PNG')
    records = tuple(
        RemoteBookmark(str(wid), 'illustration', 'show', str(wid), '55', '', (),
                       f'https://i.pximg.net/generated/{wid}.png', '', 1, 0, 0)
        for wid in range(1, 17))
    releases = {record.work_id: Event() for record in records}
    waves = {count: Event() for count in (8, 10, 11)}
    completed = {count: Event() for count in (2, 3)}
    started, finished = [], []
    lock = Lock()

    def wire(request, *_):
        wid = request.full_url.rsplit('/', 1)[-1].removesuffix('.png')
        with lock:
            started.append(wid)
            if len(started) in waves:
                waves[len(started)].set()
        assert releases[wid].wait(15)
        with lock:
            finished.append(wid)
            if len(finished) in completed:
                completed[len(finished)].set()
        return payload.getvalue()

    with guarded_reader(local, shared, credential, wire) as reader, closing(ApplicationServices(
            live_client=reader, preferences_root=tmp_path / 'preferences',
            managed_network_stop_scope=local, shared_network_stop_scope=shared)) as services, ExitStack() as cleanup:
        client = Client(ui.page('/display-image-concurrency-test'))
        cleanup.callback(client.delete)
        with client:
            view = PreferencesView(services.preferences, enabled_keys=services.preference_consumers(),
                                   on_change=services.apply_preferences)
            view.open()
            control = view.controls[KEY]
            assert control.enabled and control.value == '8'
            assert tuple(control.options) == SPEC_BY_KEY[KEY].choices == ('8', '9', '10')
            assert control.options == {'8': '8（推奨）', '9': '9（自己責任）', '10': '10（自己責任）'}
            pin = services.acquire_ranking_images(records)
            try:
                pin.prefetch_thumbnails(object(), (record.work_id for record in records))
                assert await asyncio.to_thread(waves[8].wait, 5)
                with ThreadPoolExecutor(1) as browser:
                    try:
                        same_image = browser.submit(pin.get, started[0], 0, 'thumb')
                        control.set_value('10')
                        assert view.save() and services.preferences.get_setting(KEY) == '10'
                        assert await asyncio.to_thread(waves[10].wait, 5)
                        control.set_value('8')
                        assert view.save() and services.preferences.get_setting(KEY) == '8'
                        assert not await asyncio.to_thread(waves[11].wait, .15)
                        releases[started[0]].set()
                        releases[started[1]].set()
                        assert await asyncio.to_thread(completed[2].wait, 5)
                        assert not await asyncio.to_thread(waves[11].wait, .15)
                        releases[started[2]].set()
                        assert await asyncio.to_thread(completed[3].wait, 5)
                        assert await asyncio.to_thread(waves[11].wait, 5)
                        assert same_image.result(5).media_type == 'image/png'
                    finally:
                        for release in releases.values():
                            release.set()
                prefetch = services.images._thumbnail_prefetch
                with prefetch.lock:
                    workers = tuple(prefetch.workers)
                await asyncio.gather(*(asyncio.wrap_future(worker) for worker in workers))
                assert Counter(started) == {wid: 1 for wid in releases}
                assert prefetch._running == 0
                assert shared.preview_uncertain_get_recovery() is None
            finally:
                for release in releases.values():
                    release.set()
                pin.close()
                view.close()
