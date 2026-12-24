"""Real stopped policy, no external network, visible discovery status."""
from concurrent.futures import CancelledError
from types import SimpleNamespace

import pytest

from pixivvault_nicegui import discovery_engine, discovery_learning
from pixivvault_nicegui.discovery_refill import DiscoveryRefill
from pixivvault_nicegui.learning_prefetch import LearningImagePrefetch
from pixivvault_nicegui.managed_network_stop_integration import ManagedNetworkStopIntegration
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected
from pixivvault_nicegui.remote_media import RemoteBookmarkImages
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.shared_image_cache import SharedImageCache
from pixivvault_nicegui.ui.learning_view import LearningView
from pixivvault_nicegui.ui.request_status_view import RequestStatusView
from test_display_recovery_batch import Clock
from test_gpuarb_remote_media import record
from test_managed_network_stop_integration import _cookie, _owned_root
from test_dots_rate_stop_paths import RevisionWire


@pytest.fixture
def reads(tmp_path):
    integration = ManagedNetworkStopIntegration(_owned_root(tmp_path))
    sends = []
    identity = RevisionWire(None)

    def wire(request, *args):
        if request.host == 'i.pximg.net':
            sends.append(429)
            raise HTTPStatusRejected(429)
        return identity(request, *args)

    reader = integration.create_reader(_cookie(tmp_path), transport=wire)
    policy = Clock().policy()
    reader.set_retry_policy(policy)
    try:
        yield reader, sends, policy
    finally:
        reader.close()


@pytest.mark.asyncio
async def test_prefetch_reports_stop_instead_of_falling_through_to_regular_image(reads):
    reader, sends, policy = reads
    client_calls = []

    class Images:
        def get_image_bytes(self, url):
            client_calls.append('thumbnail')
            return reader.get_image_bytes(url)

        def get_artwork_pages(self, _):
            client_calls.append('pages')
            return reader.get_artwork_pages('123')

    prefs = {'discovery_cache_limit_mode': 'count', 'discovery_cache_size_count': '5',
             'visual_preference_thumb_prefetch': '1'}
    preferences = SimpleNamespace(snapshot=lambda: SimpleNamespace(values=prefs))
    pin = RemoteBookmarkImages(Images(), (record('123'),))
    cache = SharedImageCache(max_bytes=4096)
    pin.configure_cache(cache)
    worker = LearningImagePrefetch(preferences, pin, thumbnail_observer=lambda: (lambda: True, None))
    worker.set_queue(('123',), thumbnail_candidates=('123',))
    try:
        result = await worker.run()
        assert policy._rate_stopped and sends == [429] * 3
        assert (result.status, client_calls) == ('process_rate_stopped', ['thumbnail'])
        assert not worker.active and not result.fetched
    finally:
        worker.close()
        pin.close()
        cache.close()


@pytest.mark.asyncio
async def test_acquisition_interrupts_remaining_sources_and_propagates_stop(reads, tmp_path, monkeypatch):
    reader, sends, policy = reads
    service = discovery_learning.DiscoveryLearningService(tmp_path / 'discovery', reader, following=())
    calls = []

    def first(*, client, **_):
        calls.append('first')
        client.get_image_bytes('https://i.pximg.net/generated.png')

    def other(**_):
        calls.append('other')
        return []

    monkeypatch.setattr(discovery_learning, 'SOURCES', ('first', 'other'))
    monkeypatch.setitem(discovery_engine.CANDIDATE_SOURCES, 'first', first)
    monkeypatch.setitem(discovery_engine.CANDIDATE_SOURCES, 'other', other)
    try:
        try:
            await service.fetch_candidates()
        except HTTPStatusRejected as stopped:
            assert stopped.process_rate_stopped
        else:
            assert policy._rate_stopped and sends == [429] * 3
            pytest.fail(f'process stop swallowed after {len(sends)} sends; sources: {calls}')
        assert policy._rate_stopped and sends == [429] * 3
        assert calls == ['first']
    finally:
        service.close()


def test_stopped_refill_explains_restart_not_immediate_retry(reads):
    reader, sends, policy = reads
    with pytest.raises(HTTPStatusRejected):
        reader.get_image_bytes('https://i.pximg.net/generated.png')
    assert sends == [429] * 3 and policy._rate_stopped
    messages = []
    view = LearningView.__new__(LearningView)
    view.services = ApplicationServices.__new__(ApplicationServices)
    view.services._request_retry = policy
    view.discovery = object()
    view.active = True
    view._refill = DiscoveryRefill(armed=True, active=True, last_failed=True)
    view.refill_status = SimpleNamespace(set_text=messages.append)
    view._render_candidate_status = view._sync_refill_notice = lambda: None
    view._remaining_candidates = lambda: 0
    view._render_refill_status()
    assert '再起動' in messages[-1] and '30秒' not in messages[-1]
    assert view._refill.delay(0, 0) is None


@pytest.mark.asyncio
async def test_empty_discovery_card_cannot_offer_immediate_retry(tmp_path, monkeypatch):
    from z_learning_support_20261118 import open_discovery_view

    view, services, _, cleanup = await open_discovery_view(tmp_path, monkeypatch, count=0)
    try:
        view._refill.arm(view._refill_clock())
        services.process_rate_stopped = True
        with view.client:
            view._render_refill_status()
        assert view.candidate_status_stage.visible
        assert '再起動' in view.candidate_status_body.text
        assert not view.candidate_status_retry.visible and not view.fetch_button.visible
        assert not view.candidate_status_spinner.visible
    finally:
        await cleanup()


@pytest.mark.asyncio
async def test_cancelled_learning_request_does_not_offer_retry_during_process_stop(
        tmp_path, monkeypatch, reads):
    from z_learning_support_20261118 import open_discovery_view

    reader, sends, policy = reads
    view, services, _, cleanup = await open_discovery_view(tmp_path, monkeypatch, count=0)

    def cancel():
        raise CancelledError()

    try:
        with view.client:
            with pytest.raises(CancelledError):
                policy.execute(cancel, deadline=policy.clock() + 30)
            header = RequestStatusView(policy, compact=True)
            try:
                assert 'もう一度' in header.label.text
                with pytest.raises(HTTPStatusRejected):
                    reader.get_image_bytes('https://i.pximg.net/generated.png')
                assert policy._rate_stopped and sends == [429] * 3
                services.process_rate_stopped = policy._rate_stopped
                view._refill.arm(view._refill_clock())
                view._render_refill_status()
                header.refresh()
                assert '再起動' in view.candidate_status_body.text
                assert not view.candidate_status_retry.visible
                assert 'アクセス制限' in header.label.text and header.restart_guidance.visible
                assert 'HTTP 429' in header.stop_reason.text
                assert header.progress.visible and '中止しました' in header.progress.text
                assert 'もう一度' not in header.progress.text
                assert '再起動' in header.progress.text
                header.dismiss()
                assert '中止しました' in header.label.text and 'もう一度' not in header.label.text
                with pytest.raises(HTTPStatusRejected):
                    reader.get_image_bytes('https://i.pximg.net/generated.png')
                assert sends == [429] * 3
            finally:
                header.close()
    finally:
        await cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize('status', [401, 403, 429])
async def test_durable_stop_does_not_turn_cancellation_into_process_restart(
        tmp_path, monkeypatch, status):
    from z_learning_support_20261118 import open_discovery_view

    view, _, _, cleanup = await open_discovery_view(tmp_path, monkeypatch, count=0)
    records = [dict(phase='cancelled', status=None, attempt=1, limit=3, notice_id=1),
               dict(phase='stopped', status=status, attempt=1, limit=3, notice_id=2,
                    stop_cause='durable_gate')]
    try:
        with view.client:
            header = RequestStatusView(SimpleNamespace(progress_snapshot=lambda: records), compact=True)
            try:
                assert f'HTTP {status}' in header.stop_reason.text and not header.restart_guidance.visible
                assert 'もう一度' in header.progress.text and '再起動' not in header.progress.text
            finally:
                header.close()
    finally:
        await cleanup()
