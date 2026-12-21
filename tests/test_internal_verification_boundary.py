"""Pending startup checks must not strand internal, proof-checked maintenance."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from pixivvault_nicegui.author_storage import AuthorStorage
from pixivvault_nicegui.duplicate_inspection import ManagedDuplicateInspection
from pixivvault_nicegui.managed_downloads import ManagedPixivDownloads
from pixivvault_nicegui.managed_download_requests import ManagedAuthorIntent
from pixivvault_nicegui.saved_media_guard import MediaVerificationPending, MediaVerificationState, PENDING
from test_managed_quarantine import Client, Context, owned, plan_for, record  # noqa: F401


def pending(writer, item):
    writer._media_verification = MediaVerificationState()
    writer._media_verification.mark('image', item.work_id, PENDING,
                                    generation=(item.relative_receipt, item.receipt_sha256))


def test_pending_move_restore_completes_without_stranding_operation(owned):
    writer, source, _ = owned
    plan = plan_for(source, '123:2')
    item = plan.items[0]
    path = writer.root / item.relative_receipt.rsplit('/', 1)[0] / 'page-2.png'
    original = path.read_bytes()
    result = source.execute(plan, operation_id='a' * 32, mode='move', confirmed_move=True)
    pending(writer, item)
    with pytest.raises(MediaVerificationPending):
        writer.read_saved_page(item.relative_receipt, 1, item.receipt_sha256)
    writer.quarantine.restore(result.operation_id, expected_revision=result.state_revision)
    state = writer._generations.state_snapshot()
    assert state['operations'][result.operation_id]['state'] == 'restored'
    assert path.read_bytes() == original
    assert writer.visible_source_pages('123') == (0, 1, 2)


def test_restore_preflight_failure_leaves_retryable_state(owned, monkeypatch):
    writer, source, _ = owned
    plan = plan_for(source, '123:2')
    result = source.execute(plan, operation_id='d' * 32, mode='move', confirmed_move=True)
    pending(writer, plan.items[0])
    original = writer._receipt_for_internal_proof
    monkeypatch.setattr(writer, '_receipt_for_internal_proof', lambda *_a, **_kw: (_ for _ in ()).throw(OSError('test')))
    with pytest.raises(OSError):
        writer.quarantine.restore(result.operation_id, expected_revision=result.state_revision)
    state = writer._generations.state_snapshot()
    assert state['operations'][result.operation_id]['state'] == 'moved'
    monkeypatch.setattr(writer, '_receipt_for_internal_proof', original)
    writer.quarantine.restore(result.operation_id, expected_revision=state['revision'])
    assert writer._generations.state_snapshot()['operations'][result.operation_id]['state'] == 'restored'


def test_already_restoring_operation_can_resume_while_pending(owned):
    writer, source, _ = owned
    plan = plan_for(source, '123:2')
    result = source.execute(plan, operation_id='f' * 32, mode='move', confirmed_move=True)
    state = writer._generations.transition_quarantine(result.operation_id,
                                                       expected_revision=result.state_revision,
                                                       state='restoring')
    pending(writer, plan.items[0])
    writer.quarantine.restore(result.operation_id, expected_revision=state['revision'])
    assert writer._generations.state_snapshot()['operations'][result.operation_id]['state'] == 'restored'


def test_pending_capacity_checks_owned_bytes_without_exposing_page(owned):
    writer, source, _ = owned
    item = plan_for(source, '123:2').items[0]
    pending(writer, item)
    aid, size = writer.measure_active_receipt_bytes(item.relative_receipt, item.receipt_sha256)
    assert aid == item.author_id and size > 0
    with pytest.raises(MediaVerificationPending):
        writer.read_saved_page(item.relative_receipt, 1, item.receipt_sha256)


def test_pending_internal_capacity_still_rejects_changed_bytes(owned):
    writer, source, _ = owned
    item = plan_for(source, '123:2').items[0]
    path = writer.root / item.relative_receipt.rsplit('/', 1)[0] / 'page-2.png'
    pending(writer, item)
    path.write_bytes(b'changed')
    with pytest.raises(ValueError):
        writer.measure_active_receipt_bytes(item.relative_receipt, item.receipt_sha256)


def test_pending_excluded_page_can_be_reused_in_save_without_fetch(owned):
    writer, source, client = owned
    plan = plan_for(source, '123:2')
    item = plan.items[0]
    path = writer.root / item.relative_receipt.rsplit('/', 1)[0] / 'page-2.png'
    original = path.read_bytes()
    source.execute(plan, operation_id='b' * 32)
    calls = tuple(client.images)
    pending(writer, item)
    assert writer._read_saved_page_proof(item.relative_receipt, 1, item.receipt_sha256) == original
    assert tuple(client.images) == calls
    with pytest.raises(MediaVerificationPending):
        writer.read_saved_page(item.relative_receipt, 1, item.receipt_sha256)


def test_pending_excluded_page_is_reused_by_actual_author_update(tmp_path, monkeypatch):
    client = Client()
    writer = ManagedPixivDownloads(tmp_path / 'managed', client, resolve_record=record)
    source = ManagedDuplicateInspection(writer)
    date = '2026-12-22T00:00:00Z'
    monkeypatch.setattr(writer, '_download_revision', lambda *_a, **_kw: date)
    job = SimpleNamespace(kind='pixiv-illust', target_id='123', job_id='a' * 32)
    try:
        initial = ManagedAuthorIntent(record('123'), 'id', date, None, 'new')
        relative = writer.run(job, Context(), intent=initial)
        writer.run(SimpleNamespace(kind='pixiv-illust', target_id='124'), Context())
        _, _, digest, *_ = writer.verified_saved_receipt('123')
        source.execute(plan_for(source, '123:2'), operation_id='e' * 32)
        original = writer._read_saved_page_proof
        checked = []
        def during_update(rel, page, proof):
            writer._media_verification = MediaVerificationState()
            writer._media_verification.mark('image', '123', PENDING, generation=(rel, proof))
            checked.append(page)
            return original(rel, page, proof)
        monkeypatch.setattr(writer, '_read_saved_page_proof', during_update)
        before = len(client.images)
        update = ManagedAuthorIntent(record('123'), 'id', date, digest, 'updated', relative)
        writer.run(SimpleNamespace(kind='pixiv-illust', target_id='123', job_id='b' * 32), Context(), intent=update)
        assert checked == [1]
        assert not any(url.endswith('/1.png') for url in client.images[before:])
        assert writer.visible_source_pages('123') == (0, 2)
    finally:
        source.close()
        writer.close()


def test_pending_quarantine_listing_keeps_metadata(owned):
    writer, source, _ = owned
    plan = plan_for(source, '123:2')
    item = plan.items[0]
    source.execute(plan, operation_id='c' * 32)
    pending(writer, item)
    listing = writer.quarantine.list_entries()
    assert [(work.work_id, work.title) for work in listing.works] == [('123', 'Synthetic 123')]
    with pytest.raises(MediaVerificationPending):
        writer.read_saved_page(item.relative_receipt, 1, item.receipt_sha256)


def test_pending_author_zip_ownership_uses_receipt_proof(owned):
    writer, source, _ = owned
    item = plan_for(source, '123:2').items[0]
    relative, receipt, digest, *_ = writer.verified_saved_receipt('123')
    names = [f'member-{i}' for i in range(len(receipt['files']))]
    index = {digest: ('author.zip', names)}
    known = {name.casefold(): [(name, page['bytes'], page['sha256'])]
             for name, page in zip(names, receipt['files'])}
    storage = AuthorStorage.__new__(AuthorStorage)
    storage.writer = writer
    storage.services = SimpleNamespace(novel_jobs=None, ugoira=None)
    storage._viewer_pages = lambda: ()
    pending(writer, item)
    assert storage._proven_archive(Path('author.zip'), index, known, receipt['author_id'])
    known[names[0].casefold()] = [(names[0], receipt['files'][0]['bytes'], '0' * 64)]
    assert not storage._proven_archive(Path('author.zip'), index, known, receipt['author_id'])
    with pytest.raises(MediaVerificationPending):
        writer.read_saved_page(relative, 1, digest)
