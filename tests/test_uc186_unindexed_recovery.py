"""Offline reproduction of interruption between generation rename and index publication."""
from types import SimpleNamespace
import json
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from test_managed_downloads import Client, Context, record
from test_managed_quarantine import owned, plan_for, record as quarantine_record
from pixivvault_nicegui.managed_downloads import ManagedDownloadError, ManagedPixivDownloads
from pixivvault_nicegui.managed_download_requests import ManagedAuthorIntent
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected, InvalidPayload


def test_reuses_complete_unindexed_generation_after_restart(tmp_path, monkeypatch):
    client = Client()
    date = '2026-10-29T00:00:00Z'
    client.get_artwork_update_revision = lambda wid, aid: {
        'work_id': wid, 'author_id': aid, 'page_count': 2,
        'illustration_type': 0, 'update_date': date,
    }
    root = tmp_path / 'managed'
    runner = ManagedPixivDownloads(root, client, resolve_record=lambda wid: record())
    job = SimpleNamespace(kind='pixiv-illust', target_id='123', job_id='1' * 32)
    intent = ManagedAuthorIntent(record(), 'follow', date, None, 'new')
    with monkeypatch.context() as patch:
        def interrupted(*args, **kwargs):
            raise ManagedDownloadError('simulated interruption before index')
        patch.setattr(runner._generations, 'publish', interrupted)
        with pytest.raises(ManagedDownloadError):
            runner.run(job, Context(), intent=intent)
    original = next((root / 'generations').iterdir())
    assert runner._generations.current('123') is None
    runner.close()
    damaged = root / 'incomplete' / f"recovery-123-{'0' * 32}.json"
    damaged.write_bytes(b'x' * 4097)  # Rejected before the valid witness in sorted order.
    reopened = ManagedPixivDownloads(root, client, resolve_record=lambda wid: record())
    try:
        result = reopened.run(job, Context(), intent=intent)
        assert result == f'generations/{original.name}/receipt.json'
        assert client.count == 2
        assert len(list((root / 'generations').iterdir())) == 1
        assert reopened._generations.current('123')['relative_receipt'] == result
        assert damaged.stat().st_size == 4097
    finally:
        reopened.close()


def test_plain_download_recovers_unindexed_generation(tmp_path, monkeypatch):
    client = Client()
    client.get_artwork_update_revision = lambda wid, aid: {
        'work_id': wid, 'author_id': aid, 'page_count': 2,
        'illustration_type': 0, 'update_date': '2026-10-29T00:00:00Z',
    }
    root = tmp_path / 'managed'
    runner = ManagedPixivDownloads(root, client, resolve_record=lambda wid: record())
    job = SimpleNamespace(kind='pixiv-illust', target_id='123', job_id='2' * 32)
    with monkeypatch.context() as patch:
        def interrupted(*args, **kwargs):
            raise ManagedDownloadError('simulated interruption before index')
        patch.setattr(runner._generations, 'publish', interrupted)
        with pytest.raises(ManagedDownloadError):
            runner.run(job, Context())
    original = next((root / 'generations').iterdir())
    runner.close()
    reopened = ManagedPixivDownloads(root, client, resolve_record=lambda wid: record())
    try:
        assert reopened.run(job, Context()) == f'generations/{original.name}/receipt.json'
        assert client.count == 2
    finally:
        reopened.close()


def test_plain_download_still_works_if_revision_is_unavailable(tmp_path):
    client = Client()
    def no_revision(*args):
        raise InvalidPayload()
    client.get_artwork_update_revision = no_revision
    runner = ManagedPixivDownloads(tmp_path / 'managed', client, resolve_record=lambda wid: record())
    try:
        assert runner.run(SimpleNamespace(kind='pixiv-illust', target_id='123', job_id='4' * 32), Context())
        assert client.count == 2
    finally:
        runner.close()


@pytest.mark.parametrize('damage', ['owner', 'work', 'date', 'missing', 'modified', 'no_proof',
                                    'oversize', 'hardlink', 'directory'])
def test_unverified_generation_is_preserved_and_not_adopted(tmp_path, monkeypatch, damage):
    client = Client()
    date = '2026-10-29T00:00:00Z'
    client.get_artwork_update_revision = lambda wid, aid: {
        'work_id': wid, 'author_id': aid, 'page_count': 2,
        'illustration_type': 0, 'update_date': date,
    }
    root = tmp_path / 'managed'
    job = SimpleNamespace(kind='pixiv-illust', target_id='123', job_id='3' * 32)
    intent = ManagedAuthorIntent(record(), 'follow', date, None, 'new')
    runner = ManagedPixivDownloads(root, client, resolve_record=lambda wid: record())
    with monkeypatch.context() as patch:
        def interrupted(*args, **kwargs):
            raise ManagedDownloadError('simulated interruption before index')
        patch.setattr(runner._generations, 'publish', interrupted)
        with pytest.raises(ManagedDownloadError):
            runner.run(job, Context(), intent=intent)
    original = next((root / 'generations').iterdir())
    proof_path = next((root / 'incomplete').glob('recovery-*.json'))
    if damage in ('owner', 'work', 'date'):
        proof = json.loads(proof_path.read_text(encoding='utf-8'))
        proof[{'owner': 'account', 'work': 'work_id', 'date': 'update_date'}[damage]] = '999'
        proof_path.write_text(json.dumps(proof), encoding='utf-8')
    elif damage == 'missing':
        (original / 'page-1.png').unlink()
    elif damage == 'modified':
        (original / 'page-1.png').write_bytes(b'corrupted')
    elif damage == 'oversize':
        proof_path.write_bytes(b'x' * 4097)
    elif damage == 'hardlink':
        proof_path.with_name('unrelated.json').hardlink_to(proof_path)
    elif damage == 'directory':
        proof_path.unlink()
        proof_path.mkdir()
    else:
        proof_path.unlink()
    runner.close()
    reopened = ManagedPixivDownloads(root, client, resolve_record=lambda wid: record())
    try:
        result = reopened.run(job, Context(), intent=intent)
        assert result != f'generations/{original.name}/receipt.json'
        assert original.is_dir()
        assert client.count == 4
        assert reopened._generations.current('123')['relative_receipt'] == result
    finally:
        reopened.close()


def test_concurrent_recovery_keeps_one_generation_and_one_index_entry(tmp_path, monkeypatch):
    date = '2026-10-29T00:00:00Z'
    def make_client():
        client = Client()
        client.get_artwork_update_revision = lambda wid, aid: {
            'work_id': wid, 'author_id': aid, 'page_count': 2,
            'illustration_type': 0, 'update_date': date,
        }
        return client
    root = tmp_path / 'managed'
    job = SimpleNamespace(kind='pixiv-illust', target_id='123', job_id='5' * 32)
    intent = ManagedAuthorIntent(record(), 'follow', date, None, 'new')
    first = ManagedPixivDownloads(root, make_client(), resolve_record=lambda wid: record())
    with monkeypatch.context() as patch:
        def interrupted(*args, **kwargs):
            raise ManagedDownloadError('simulated interruption before index')
        patch.setattr(first._generations, 'publish', interrupted)
        with pytest.raises(ManagedDownloadError):
            first.run(job, Context(), intent=intent)
    first.close()
    runners = [ManagedPixivDownloads(root, make_client(), resolve_record=lambda wid: record()) for _ in range(2)]
    barrier = Barrier(2)
    for runner in runners:
        original = runner._recover_unindexed_author
        def synchronized(*args, _original=original, **kwargs):
            barrier.wait(timeout=10)
            return _original(*args, **kwargs)
        monkeypatch.setattr(runner, '_recover_unindexed_author', synchronized)
    def attempt(runner):
        try:
            return runner.run(job, Context(), intent=intent)
        except ManagedDownloadError:
            return None
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, runners))
        assert sum(result is not None for result in results) >= 1
        assert len(list((root / 'generations').iterdir())) == 1
        assert len(runners[0]._generations.entries()) == 1
    finally:
        for runner in runners:
            runner.close()


def test_31_pages_survive_repeated_interrupted_publication(tmp_path, monkeypatch):
    client = Client()
    client.get_artwork_original_pages = lambda wid: tuple(f'https://i.pximg.net/{i}' for i in range(31))
    date = '2026-10-29T00:00:00Z'
    client.get_artwork_update_revision = lambda wid, aid: {
        'work_id': wid, 'author_id': aid, 'page_count': 31,
        'illustration_type': 0, 'update_date': date,
    }
    artwork = replace(record(), page_count=31)
    root = tmp_path / 'managed'
    job = SimpleNamespace(kind='pixiv-illust', target_id='123', job_id='6' * 32)
    for _ in range(2):
        runner = ManagedPixivDownloads(root, client, resolve_record=lambda wid: artwork)
        with monkeypatch.context() as patch:
            def interrupted(*args, **kwargs):
                raise ManagedDownloadError('simulated interruption before index')
            patch.setattr(runner._generations, 'publish', interrupted)
            with pytest.raises(ManagedDownloadError):
                runner.run(job, Context())
        runner.close()
    original, = (root / 'generations').iterdir()
    assert len(list(original.glob('page-*'))) == 31
    assert client.count == 31
    runner = ManagedPixivDownloads(root, client, resolve_record=lambda wid: artwork)
    try:
        assert runner.run(job, Context()) == f'generations/{original.name}/receipt.json'
        assert client.count == 31
        assert len(list((root / 'generations').iterdir())) == 1
    finally:
        runner.close()


def test_unindexed_generation_cannot_revive_new_exclusion(owned, monkeypatch):
    writer, source, client = owned
    date = '2026-10-29T00:00:00Z'
    client.get_artwork_update_revision = lambda wid, aid: {
        'work_id': wid, 'author_id': aid, 'page_count': 3,
        'illustration_type': 0, 'update_date': date,
    }
    active = writer._generations.current('123')
    intent = ManagedAuthorIntent(quarantine_record('123'), 'follow', date,
                                 active['sha256'], 'updated', active['relative_receipt'])
    job = SimpleNamespace(kind='pixiv-illust', target_id='123', job_id='7' * 32)
    with monkeypatch.context() as patch:
        def interrupted(*args, **kwargs):
            raise ManagedDownloadError('simulated interruption before index')
        patch.setattr(writer._generations, 'publish', interrupted)
        with pytest.raises(ManagedDownloadError):
            writer.run(job, Context(), intent=intent)
    orphan = set(writer.generation_outputs.iterdir()) - {(writer.root / active['relative_receipt']).parent}
    source.execute(plan_for(source, '123:2'), operation_id='8' * 32)
    before = len(client.images)
    result = writer.run(job, Context(), intent=intent)
    assert (writer.root / result).parent not in orphan
    assert all(not url.endswith('/1.png') for url in client.images[before:])
    assert writer.visible_source_pages('123') == (0, 2)


@pytest.mark.parametrize('probe', [1, 2])
@pytest.mark.parametrize('error', [InvalidPayload, lambda: HTTPStatusRejected(403)])
def test_plain_download_commits_without_witness_when_revision_probe_fails(tmp_path, probe, error):
    client = Client()
    calls = []

    def revision(wid, aid):
        calls.append(client.count)
        if len(calls) == probe:
            raise error()
        return {'work_id': wid, 'author_id': aid, 'page_count': 2,
                'illustration_type': 0, 'update_date': '2026-10-29T00:00:00Z'}

    client.get_artwork_update_revision = revision
    runner = ManagedPixivDownloads(tmp_path / 'managed', client, resolve_record=lambda wid: record())
    job = SimpleNamespace(kind='pixiv-illust', target_id='123', job_id='9' * 32)
    try:
        result = runner.run(job, Context())
        assert runner._generations.current('123')['relative_receipt'] == result
        assert calls == ([0] if probe == 1 else [0, 2])
        assert client.count == 2
        assert not list(runner.incomplete.glob('recovery-*.json'))
    finally:
        runner.close()
