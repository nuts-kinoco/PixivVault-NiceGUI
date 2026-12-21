"""Offline startup scheduling and cache contracts without artwork or images."""
from types import SimpleNamespace

import pytest

from pixivvault_nicegui.native_profile_activation import NativeMediaStartup
from pixivvault_nicegui.startup_verify_cache import build_receipt_cache_entry, receipt_cache_matches


@pytest.mark.asyncio
async def test_priority_finishes_before_deferred_chunks():
    items = tuple(object() for _ in range(5))
    priority = object()
    calls = []

    async def refresh(*, priority_limit):
        calls.append(('priority', priority_limit))
        return (priority,), items

    def verify(chunk, *, stop_check, flush):
        assert not stop_check()
        calls.append(('chunk', tuple(chunk), flush))
        return len(chunk), False, False

    async def refresh_all():
        calls.append(('publish',))

    services = SimpleNamespace(closing=False, native_profile=SimpleNamespace(start_startup_auth_check=lambda: None),
                               refresh_library_snapshot_startup=refresh, verify_managed_works_chunk=verify,
                               refresh_library_snapshot=refresh_all)
    startup = NativeMediaStartup(priority_limit=1, chunk_size=2, yield_seconds=0)
    startup.start(services)
    await startup.drain(include_background=True)
    assert startup.ready and startup.background_done and not startup.background_failed
    assert startup.priority_verified_ids == (priority,)
    assert startup.background_verified_count == 5
    assert calls == [('priority', 1), ('chunk', items[:2], False),
                     ('chunk', items[2:4], False), ('chunk', items[4:], True), ('publish',)]


@pytest.mark.asyncio
async def test_cancelled_background_does_not_run_deferred_chunks():
    async def refresh(*, priority_limit):
        return (), (object(),)

    def unexpected(*_args, **_kwargs):
        pytest.fail('cancelled background must not verify a deferred chunk')

    services = SimpleNamespace(closing=False, native_profile=SimpleNamespace(start_startup_auth_check=lambda: None),
                               refresh_library_snapshot_startup=refresh, verify_managed_works_chunk=unexpected)
    startup = NativeMediaStartup()
    startup.cancel_background()
    startup.start(services)
    await startup.drain(include_background=True)
    assert startup.failed and not startup.ready and startup.background_cancelled and not startup.background_done


@pytest.mark.parametrize('changed', ['digest', 'folder', 'files', 'bound', 'missing'])
def test_cache_only_hits_for_the_same_complete_receipt_snapshot(changed):
    digest = 'a' * 64
    folder = (10, (('entry', 1, 2, 3),))
    bound = (('bound', 4),)
    entry = build_receipt_cache_entry(receipt_sha256=digest, folder_sig=folder, bound_sig=bound)
    assert receipt_cache_matches(entry, receipt_sha256=digest, folder_sig=folder, bound_sig=bound)
    actual_digest = 'b' * 64 if changed == 'digest' else digest
    actual_folder = ((11, folder[1]) if changed == 'folder' else
                     (10, (('entry', 2, 2, 3),)) if changed == 'files' else
                     None if changed == 'missing' else folder)
    actual_bound = (('bound', 5),) if changed == 'bound' else bound
    assert not receipt_cache_matches(entry, receipt_sha256=actual_digest,
                                     folder_sig=actual_folder, bound_sig=actual_bound)
