"""Offline optional revision probes: a missing witness isn't a rate stop."""

from types import SimpleNamespace

import pytest

from pixivvault_nicegui.managed_downloads import ManagedDownloadError, ManagedPixivDownloads
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected
from pixivvault_nicegui.request_policy import RequestRetryPolicy
from pixivvault_nicegui.ui.request_status_view import retry_status_text
from test_managed_downloads import Client, Context, Job, record


class RevisionClient(Client):
    """Real request policy over inert operations; distinguish calls from sends."""

    def __init__(self, status, probe):
        super().__init__()
        self.policy = RequestRetryPolicy(
            lambda: SimpleNamespace(retry_limit=1, rate_limit_wait_seconds=3))
        self.status = status
        self.probe = probe
        self.calls = []
        self.sends = []

    def _request(self, name, response):
        self.calls.append(name)

        def send():
            self.sends.append(name)
            if name == self.probe:
                raise HTTPStatusRejected(self.status)
            return response()

        return self.policy.execute(send, deadline=self.policy.clock() + 30)

    def get_artwork_update_revision(self, wid, aid):
        return self._request('before' if not self.count else 'staged', lambda: {
            'work_id': wid, 'author_id': aid, 'page_count': 2,
            'illustration_type': 0, 'update_date': '2026-10-29T00:00:00Z',
        })

    def get_artwork_original_pages(self, wid):
        return self._request('pages', lambda: Client.get_artwork_original_pages(self, wid))

    def get_image_bytes(self, url):
        return self._request('image', lambda: Client.get_image_bytes(self, url))


@pytest.mark.parametrize('probe', ['before', 'staged'])
def test_optional_revision_429_stops_before_next_call_or_publication(tmp_path, probe):
    client = RevisionClient(429, probe)
    writer = ManagedPixivDownloads(tmp_path / 'managed', client, resolve_record=lambda _: record())
    try:
        with pytest.raises(ManagedDownloadError) as caught:
            writer.run(Job(), Context())
        assert caught.value.reason_code == 'process_rate_stopped'
        message = retry_status_text(client.policy.progress_snapshot())
        expected = ['before'] if probe == 'before' else ['before', 'pages', 'image', 'image', 'staged']
        assert client.sends == expected
        assert client.calls == expected
        assert writer.saved_receipts() == ()
        assert not list(writer.generation_outputs.iterdir())
        assert not list(writer.incomplete.glob('recovery-*.json'))
        parts = sorted(writer.incomplete.glob('partial-*/page-*.png'))
        assert len(parts) == (2 if probe == 'staged' else 0)
        assert all(page.read_bytes() == client.payload for page in parts)
        # Same process, another explicit request: no transport or silent retry.
        with pytest.raises(HTTPStatusRejected) as blocked:
            client.get_artwork_original_pages('123')
        assert blocked.value.status_code == 429 and blocked.value.process_rate_stopped
        assert client.sends == expected
        assert retry_status_text(client.policy.progress_snapshot()) == message
        assert 'HTTP 429' in message and 'この起動中は停止' in message
        assert '手動' in message and '自動再送は行いません' in message
    finally:
        writer.close()


@pytest.mark.parametrize('probe', ['before', 'staged'])
@pytest.mark.parametrize('status', [403, 404])
def test_optional_non_rate_http_still_allows_verified_save(tmp_path, probe, status):
    client = RevisionClient(status, probe)
    writer = ManagedPixivDownloads(tmp_path / 'managed', client, resolve_record=lambda _: record())
    try:
        result = writer.run(Job(), Context())
        (relative, receipt, digest), = writer.saved_receipts()
        assert result == relative and receipt['page_count'] == 2
        expected = ['before', 'pages', 'image', 'image']
        if probe == 'staged':
            expected.append('staged')  # no second probe without a first revision
        assert client.calls == client.sends == expected
        assert client.count == 2
        assert all(writer.read_saved_page(relative, n, digest) == client.payload for n in range(2))
        assert not list(writer.incomplete.glob('recovery-*.json'))
        assert 'HTTP 429' not in retry_status_text(client.policy.progress_snapshot())
    finally:
        writer.close()


def test_required_page_404_remains_not_found(tmp_path):
    client = RevisionClient(404, 'pages')
    writer = ManagedPixivDownloads(tmp_path / 'managed', client, resolve_record=lambda _: record())
    try:
        with pytest.raises(ManagedDownloadError) as failure:
            writer.run(Job(), Context())
        assert failure.value.reason_code == 'http_not_found'
        assert client.sends == ['before', 'pages']
        assert writer.saved_receipts() == ()
    finally:
        writer.close()


def test_optional_revision_preserves_plain_429_without_policy_flag(tmp_path):
    client = Client()
    error = HTTPStatusRejected(429)

    def revision(*_):
        raise error

    client.get_artwork_update_revision = revision
    writer = ManagedPixivDownloads(tmp_path / 'managed', client, resolve_record=lambda _: record())
    try:
        with pytest.raises(HTTPStatusRejected) as blocked:
            writer._download_revision(record(), optional=True)
        assert blocked.value is error
        with pytest.raises(ManagedDownloadError) as caught:
            writer.run(Job(), Context())
        assert caught.value.reason_code == 'runner_failed'  # no confirmed process stop
        assert client.count == client.urls == 0
        assert writer.saved_receipts() == ()
    finally:
        writer.close()


@pytest.mark.parametrize('marker', ['cleanup_failed', 'gate_cleanup_errors'])
@pytest.mark.parametrize('probe', ['before', 'staged'])
def test_optional_probe_keeps_cleanup_failure_fatal(tmp_path, marker, probe):
    client = RevisionClient(404, None)
    original = client.get_artwork_update_revision

    def revision(*args):
        if ('before' if not client.count else 'staged') == probe:
            error = HTTPStatusRejected(404)
            setattr(error, marker, True if marker == 'cleanup_failed' else (OSError(),))
            raise error
        return original(*args)

    client.get_artwork_update_revision = revision
    writer = ManagedPixivDownloads(tmp_path / 'managed', client, resolve_record=lambda _: record())
    try:
        with pytest.raises(ManagedDownloadError) as caught:
            writer.run(Job(), Context())
        assert caught.value.reason_code == 'runner_failed'
        assert client.count == (2 if probe == 'staged' else 0)
        assert writer.saved_receipts() == ()
    finally:
        writer.close()


def test_optional_terminal_429_remains_a_process_stop_with_cleanup_failure(tmp_path):
    client = Client()

    def revision(*_):
        error = HTTPStatusRejected(429)
        error.process_rate_stopped = True
        error.cleanup_failed = True
        raise error

    client.get_artwork_update_revision = revision
    writer = ManagedPixivDownloads(tmp_path / 'managed', client, resolve_record=lambda _: record())
    try:
        with pytest.raises(ManagedDownloadError) as caught:
            writer.run(Job(), Context())
        assert caught.value.reason_code == 'process_rate_stopped'
        assert client.count == client.urls == 0 and writer.saved_receipts() == ()
    finally:
        writer.close()
