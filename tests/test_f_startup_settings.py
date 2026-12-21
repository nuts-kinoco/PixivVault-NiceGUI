"""Metadata-only reproductions of the Native settings gate."""
import asyncio
from threading import Event
from types import SimpleNamespace

import pytest

from pixivvault_nicegui.managed_downloads import ManagedDownloadError
from pixivvault_nicegui.native_profile import ROOT_NAMES, STORAGE_FOLDER
from pixivvault_nicegui.native_profile_activation import NativeMediaStartup
from pixivvault_nicegui.native_saved_artworks import NativeSavedArtworks
from pixivvault_nicegui.native_saved_novels import RetainedNovelLibrary
from pixivvault_nicegui.native_saved_ugoira import RetainedUgoiraLibrary
from pixivvault_nicegui.saved_media_guard import CORRUPT, PENDING
from test_native_saved_artworks_rev18 import scope_for


@pytest.mark.asyncio
@pytest.mark.parametrize(('case', 'editable'), [
    ('empty', True), ('removed', True), ('no-media', True),
    ('novel-empty-directory', True), ('ugoira-empty-directory', True),
    ('old-novel-ledger-missing', True), ('old-ugoira-ledger-pending', True),
    ('active-novel-ledger-missing', False), ('active-ugoira-ledger-pending', False),
    ('old-permission', True), ('old-timeout', True),
    ('active-permission', False), ('active-timeout', False),
])
async def test_retained_results_are_local_to_their_root(tmp_path, monkeypatch, case, editable):
    from pixivvault_nicegui import native_saved_ugoira, native_saved_novels
    from pixivvault_nicegui.managed_ugoira import MARKER, _IDENTITY
    from pixivvault_nicegui.novel_storage import ROOT_MARKER, _MARKER
    current = tmp_path / 'current'
    current.mkdir()
    old = tmp_path / 'old'
    if case != 'removed':
        old.mkdir()
    scope = scope_for(tmp_path / 'profile', current, *((old,) if case not in {'empty', 'removed'} else ()))
    affected = current if case.startswith('active-') else old
    root = affected / STORAGE_FOLDER
    if 'novel' in case:
        path = root / ROOT_NAMES['novel_download_root']
        path.mkdir()
        if 'ledger' in case:
            (path / '.pixivvault-novel-jobs.json').write_bytes(native_saved_novels.JOBS_MARKER)
            (path / 'exports').mkdir()
            (path / 'exports' / ROOT_MARKER).write_bytes(_MARKER)
    if 'ugoira' in case:
        path = root / ROOT_NAMES['ugoira_root']
        path.mkdir()
        if 'ledger' in case:
            (path / MARKER).write_bytes(_IDENTITY)
            (path / 'jobs.sqlite3-wal').touch()
    if 'permission' in case or 'timeout' in case:
        exception = PermissionError if 'permission' in case else TimeoutError
        original = native_saved_ugoira.assert_native_saved_parent

        def check(parent, scope):
            if parent == affected:
                raise exception('private-path-placeholder')
            return original(parent, scope)

        monkeypatch.setattr(native_saved_ugoira, 'assert_native_saved_parent', check)
    startup = NativeMediaStartup(yield_seconds=0)
    locations = NativeSavedArtworks(current, (old,), profile_scope=scope)
    novels, ugoira = RetainedNovelLibrary(locations, startup), RetainedUgoiraLibrary(locations, startup)
    startup.background_steps.extend((lambda: novels.startup_steps(None), lambda: ugoira.startup_steps(None)))
    services = SimpleNamespace(closing=False, media_startup=startup, _retained_novels=novels,
                               _retained_ugoira=ugoira, refresh_library_snapshot=lambda: asyncio.sleep(0),
                               native_profile=SimpleNamespace(start_startup_auth_check=lambda: None))
    startup.start(services)
    await startup.drain(include_background=True)
    assert startup.ready and startup.background_done
    assert (startup.settings_generation(services) is not None) is editable
    assert startup.settings_block_reason(services) == (None if editable else 'current_media_unknown')


@pytest.mark.asyncio
@pytest.mark.parametrize(('case', 'reason'), [
    ('cancelled', 'interrupted'), ('priority-timeout', 'timeout'), ('background-timeout', 'timeout'),
    ('background-incomplete', 'result_incomplete'), ('publication', 'publication_failed'),
    ('pending-after-background', 'result_incomplete'),
])
async def test_settings_gate_reports_the_failed_stage(case, reason):
    from pixivvault_nicegui.ui.shell import DemoShell

    startup = NativeMediaStartup(yield_seconds=0)

    async def priority(**_):
        if case == 'priority-timeout':
            raise TimeoutError('private-path-placeholder')
        if case == 'pending-after-background':
            startup.media_verification.mark('image', '123', PENDING, generation=('receipt', 'digest'))
        return (), ('123',)

    def verify(ids, **_):
        if case == 'background-timeout':
            raise TimeoutError('private-path-placeholder')
        return (0 if case == 'background-incomplete' else len(ids)), (), False

    async def publish():
        if case == 'publication':
            raise ManagedDownloadError('private-path-placeholder')

    services = SimpleNamespace(closing=False, media_startup=startup, refresh_library_snapshot_startup=priority,
                               verify_managed_works_chunk=verify, refresh_library_snapshot=publish,
                               native_profile=SimpleNamespace(start_startup_auth_check=lambda: None))
    if case == 'cancelled':
        startup.cancel_background()
    startup.start(services)
    await startup.drain(include_background=True)
    assert startup.settings_generation(services) is None
    assert startup.settings_block_reason(services) == reason
    message = DemoShell._settings_startup_reason(startup, services)
    assert '閲覧のみ' in message and '再起動' in message and 'private-path-placeholder' not in message


@pytest.mark.parametrize(('format_version', 'read_error'), [
    (0, None), (1, None), (1, PermissionError), (1, TimeoutError),
])
def test_old_receipt_and_missing_page_are_conclusive_damage(tmp_path, monkeypatch, format_version, read_error):
    import hashlib
    import json

    from pixivvault_nicegui.managed_downloads import ManagedPixivDownloads
    from pixivvault_nicegui.saved_media_guard import MediaVerificationState

    root = tmp_path
    work = '123'
    folder = root / 'outputs' / f'work-{work}-{"a" * 32}'
    folder.mkdir(parents=True)
    (root / 'generations').mkdir()
    path = folder / 'receipt.json'
    path.write_text(json.dumps({
        'version': format_version, 'source': 'pixiv-original', 'work_id': work, 'author_id': '456',
        'author_name': '', 'title': '', 'tags': [], 'created_at': '', 'saved_at': '2026-01-01T00:00:00+00:00',
        'illustration_type': 0, 'x_restrict': 0, 'page_count': 1,
        'files': [{'name': 'page-1.png', 'bytes': 1, 'sha256': 'b' * 64, 'format': 'png',
                   'width': 1, 'height': 1}],
    }), encoding='utf-8')
    relative = path.relative_to(root).as_posix()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    state = {'entries': {work: {'work_id': work, 'relative_receipt': relative, 'sha256': digest}},
             'revision': 'snapshot', 'exclusions': {}}
    instance = object.__new__(ManagedPixivDownloads)
    instance.root, instance.outputs, instance.generation_outputs = root, root / 'outputs', root / 'generations'
    instance._media_verification = MediaVerificationState()
    instance.legacy_quarantine = instance.author_storage = None
    instance.closed = False
    instance._generations = SimpleNamespace(state_snapshot=lambda: state, relocation_proofs=lambda **_: {})
    monkeypatch.setattr(instance, 'flush_verify_cache', lambda: None)
    if read_error is not None:
        from pixivvault_nicegui import managed_downloads

        def unavailable(*_args, **_kwargs):
            raise read_error('private-path-placeholder')

        monkeypatch.setattr(managed_downloads, '_read_bounded', unavailable)
        with pytest.raises(ManagedDownloadError) as raised:
            instance.catalog_snapshot_priority()
        assert raised.value.store_level
        assert raised.value.verification_timeout == (read_error is TimeoutError)
        assert not instance._media_verification.is_verified_generation('image', work, (relative, digest))
        return
    snapshot, priority, pending = instance.catalog_snapshot_priority()
    assert not priority and not pending and not snapshot.receipts
    assert len(snapshot.unreadable) == 1
    assert instance._media_verification.status('image', work, generation=(relative, digest)) == CORRUPT


@pytest.mark.asyncio
async def test_deferred_work_superseded_between_priority_and_background():
    startup = NativeMediaStartup(yield_seconds=0)
    startup.media_verification.mark('image', '123', PENDING, generation=('before', 'digest'))

    async def priority(**_):
        return (), ('123',)

    from pixivvault_nicegui.managed_downloads import ManagedPixivDownloads
    owner = object.__new__(ManagedPixivDownloads)
    owner.closed = False
    owner._media_verification = startup.media_verification
    owner._generations = SimpleNamespace(state_snapshot=lambda: {'entries': {}})
    owner.flush_verify_cache = lambda: None

    services = SimpleNamespace(closing=False, media_startup=startup, refresh_library_snapshot_startup=priority,
                               verify_managed_works_chunk=owner.verify_works_batch,
                               refresh_library_snapshot=lambda: asyncio.sleep(0),
                               native_profile=SimpleNamespace(start_startup_auth_check=lambda: None))
    startup.start(services)
    await startup.drain(include_background=True)
    assert startup.settings_generation(services) is not None
    assert not startup.media_verification.is_verified_generation('image', '123', ('before', 'digest'))


@pytest.mark.asyncio
async def test_slow_background_is_pending_until_the_check_returns():
    startup = NativeMediaStartup(yield_seconds=0)
    entered, release = Event(), Event()

    async def priority(**_):
        return (), ('123',)

    def verify(ids, **_):
        entered.set()
        assert release.wait(5)
        return len(ids), (), False

    services = SimpleNamespace(closing=False, media_startup=startup, refresh_library_snapshot_startup=priority,
                               verify_managed_works_chunk=verify, refresh_library_snapshot=lambda: asyncio.sleep(0),
                               native_profile=SimpleNamespace(start_startup_auth_check=lambda: None))
    startup.start(services)
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        assert startup.settings_block_reason(services) == 'verifying'
        assert startup.settings_generation(services) is None
    finally:
        release.set()
        await startup.drain(include_background=True)
    assert startup.settings_generation(services) is startup.media_verification


@pytest.mark.parametrize('case', ['missing-item', 'missing-owner', 'permission'])
def test_active_ugoira_checks_owner_before_classifying_missing_data(tmp_path, monkeypatch, case):
    from pixivvault_nicegui.job_service import JobSnapshot
    from pixivvault_nicegui.managed_ugoira import MARKER, _IDENTITY, ManagedUgoiraJobs

    owner = object.__new__(ManagedUgoiraJobs)
    owner.root = tmp_path
    owner.requests = tmp_path / 'requests'
    owner.requests.mkdir()
    if case != 'missing-owner':
        (tmp_path / MARKER).write_bytes(_IDENTITY)
    updates = []
    owner.jobs = SimpleNamespace(reconcile_completed=lambda *_, **kwargs: updates.append(kwargs))
    owner._try_cached_recover_done = lambda _: False
    owner._invalidate_ugoira_cache = lambda _: None
    job = JobSnapshot('a' * 32, 'ugoira-frames', 'b' * 64, '', state='done', result='fixture-receipt')
    if case == 'permission':
        def missing_read(*_):
            raise PermissionError('private-path-placeholder')

        monkeypatch.setattr(owner, '_load', missing_read)
    if case == 'missing-item':
        assert owner._recover_one_job(job) is False
        assert updates == [{'expected_result': job.result, 'valid': False}]
    else:
        with pytest.raises(PermissionError if case == 'permission' else FileNotFoundError):
            owner._recover_one_job(job)
        assert updates == []
