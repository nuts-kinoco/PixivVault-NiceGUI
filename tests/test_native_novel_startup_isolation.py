"""Real Native storage checks with metadata and a minimal text payload."""
import asyncio
from contextlib import closing
from pathlib import Path
import hashlib
import json
from types import SimpleNamespace

import pytest

from pixivvault_nicegui.managed_novel_jobs import ManagedNovelJobs, NovelJobIntent
from pixivvault_nicegui.native_profile import ROOT_NAMES, STORAGE_FOLDER
from pixivvault_nicegui.native_profile_activation import NativeMediaStartup
from pixivvault_nicegui.native_saved_artworks import NativeSavedArtworks
from pixivvault_nicegui.native_saved_novels import RetainedNovelLibrary
from pixivvault_nicegui.novel_save_presentation import build_novel_ui_fixture, FIXTURE_AUTHORS
from test_author_storage_20261219 import wait_job
from test_h2_401_recovery import recovery
from test_native_saved_artworks_rev18 import inventory, scope_for


def _rewrite_receipt(path, change, *, match_ledger):
    receipt = json.loads(path.read_bytes())
    change(receipt)
    data = json.dumps(receipt, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode() + b'\n'
    path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    path.with_name('completion.json').write_bytes(json.dumps(
        {'schema': 1, 'generation': path.parent.name, 'receipt_sha256': digest},
        ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode() + b'\n')
    if match_ledger:
        journal_path = path.parents[3] / 'novel-journal.json'
        journal = json.loads(journal_path.read_bytes())
        next(iter(journal['active'].values()))['proof']['sha256'] = digest
        next(iter(journal['jobs'].values()))['pending']['sha256'] = digest
        journal_path.write_text(json.dumps(journal), encoding='utf-8')


def seed(root, case):
    if case == 'absent':
        return
    if case in ('empty_folder', 'legacy_layout', 'owner_unverified'):
        root.mkdir()
        if case == 'legacy_layout':
            folder = root / 'Fixture author(456)' / 'Fixture title(123)'
            folder.mkdir(parents=True)
            (folder / 'Fixture title(123).txt').write_text('fixture', encoding='utf-8-sig')
        if case == 'owner_unverified':
            (root / 'foreign-file').write_bytes(b'fixture')
        return
    with closing(ManagedNovelJobs(root, build_novel_ui_fixture())) as owner:
        if case == 'empty_initialized':
            return
        job = owner.enqueue(NovelJobIntent('123', FIXTURE_AUTHORS['123'], 'TXT'), 'local-fixture')
        wait_job(owner, job)
        receipt = root / 'exports' / owner.jobs.retained_job(job.job_id).result
        if case == 'one_of_two_missing':
            wait_job(owner, owner.enqueue(NovelJobIntent('124', FIXTURE_AUTHORS['124'], 'TXT'), 'local-second'))
    journal = root / 'novel-journal.json'
    if case == 'ledger_missing':
        journal.unlink()
    elif case == 'ledger_mismatch':
        journal.write_bytes(b'{"version":1}')
    elif case == 'receipt_mismatch':
        _rewrite_receipt(receipt, lambda item: item.update(schema=0), match_ledger=False)
    elif case == 'receipt_unsupported':
        _rewrite_receipt(receipt, lambda item: item.update(schema=0), match_ledger=True)
    elif case in {'body_missing', 'one_of_two_missing'}:
        receipt.with_name('novel.txt').unlink()
    elif case == 'schema2':
        receipt.with_name('novel.txt').rename(receipt.with_name('Fixture title(123).txt'))

        def to_bundle(item):
            item['schema'] = 2
            item['outputs'][0]['name'] = 'Fixture title(123).txt'
            item['metadata'] = {'title': 'Fixture title', 'author': 'Fixture author',
                                'chapters': ['123'], 'series_id': None}

        _rewrite_receipt(receipt, to_bundle, match_ledger=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(('case', 'reason', 'visible'), [
    ('absent', 'absent', 0), ('empty_folder', 'empty_folder', 0),
    ('empty_initialized', 'empty_initialized', 0), ('legacy_layout', 'legacy_layout', 0),
    ('owner_unverified', 'owner_unverified', 0), ('ledger_missing', 'ledger_missing', 0),
    ('ledger_mismatch', 'ledger_mismatch', 0), ('receipt_mismatch', 'receipt_mismatch', 0),
    ('receipt_unsupported', 'receipt_unsupported', 0), ('body_missing', 'body_missing', 0),
    ('schema1', 'verified', 1), ('schema2', 'verified', 1),
    ('permission', 'permission', 0), ('timeout', 'timeout', 0), ('changed', 'ledger_changed', 0),
])
async def test_current_readonly_novel_scope_does_not_block_settings(tmp_path, monkeypatch, case, reason, visible):
    from pixivvault_nicegui import native_saved_novels
    current, previous, profile = (tmp_path / name for name in ('current', 'previous', 'profile'))
    current.mkdir()
    previous.mkdir()
    scope = scope_for(profile, current, previous)
    root = current / STORAGE_FOLDER / ROOT_NAMES['novel_download_root']
    seed(root, case)
    if case == 'changed':
        original_reload = native_saved_novels._RetainedNovels._reload

        def changing(owner):
            original_reload(owner)
            if hasattr(owner, '_fixture_seen'):
                owner._journal['version'] = -1
            owner._fixture_seen = True

        monkeypatch.setattr(native_saved_novels._RetainedNovels, '_reload', changing)
    elif case in {'permission', 'timeout'}:
        from pixivvault_nicegui import managed_novel_jobs
        original = native_saved_novels._read_bounded

        def inaccessible(path, limit):
            if path.name == 'novel-journal.json':
                raise (PermissionError if case == 'permission' else TimeoutError)('private fixture value')
            return original(path, limit)

        monkeypatch.setattr(native_saved_novels, '_read_bounded', inaccessible)
        monkeypatch.setattr(managed_novel_jobs, '_read_bounded', inaccessible)

    before = inventory(current)
    startup = NativeMediaStartup(yield_seconds=0)
    history = NativeSavedArtworks(current, (previous,), profile_scope=scope)
    novels = RetainedNovelLibrary(history, startup)
    startup.background_steps.append(lambda: novels.startup_steps(None))
    services = SimpleNamespace(closing=False, media_startup=startup, _retained_novels=novels,
                               refresh_library_snapshot=lambda: asyncio.sleep(0))
    await startup._recover(services)
    await startup.drain_background()
    assert startup.background_done
    assert startup.settings_generation(services) is startup.media_verification
    assert novels.startup_results[current][reason] == 1
    assert len([entry for _, entries in novels.read_sources(None) for entry in entries]) == visible
    assert inventory(current) == before


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['legacy_layout', 'ledger_mismatch', 'body_missing', 'one_of_two_missing', 'stop-unmigrated'])
async def test_native_novel_writer_failure_keeps_profile_and_image_operations(tmp_path, recovery, case):
    from pixivvault_nicegui.lightweight_backup import collect_service_backup_targets
    from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateStorageError
    from pixivvault_nicegui.managed_network_stop_shared_transport import create_shared_profile_reader
    from pixivvault_nicegui.managed_network_stop_storage_binding import bind_new_native_storage, prepare_native_storage_binding
    from pixivvault_nicegui.native_profile import provision_storage
    from pixivvault_nicegui.services import ApplicationServices

    binding, scope, shared, cookie, _, _, _, wire = recovery
    current = tmp_path / 'current'
    current.mkdir()
    scope.shared_owner = shared
    snapshot = binding.store.update(save_parent=current, expected_revision=binding.store.snapshot().revision)
    binding.launch_snapshot = snapshot
    prepare_native_storage_binding(scope, current)
    provision_storage(snapshot, binding.store.root)
    bind_new_native_storage(scope, current)
    base = current / STORAGE_FOLDER
    novel_root = base / ROOT_NAMES['novel_download_root']
    seed(novel_root, case)
    if case == 'stop-unmigrated':
        (novel_root / '.pixivvault-network-stop.sqlite3.lock').write_bytes(b'isolated stop fixture')
    reader = create_shared_profile_reader(scope, cookie, shared.gate, transport=wire,
                                          shared_owner_check=shared._check_owner)
    startup = NativeMediaStartup(yield_seconds=0)
    options = dict(profile_root=binding.store.root, native_save_parent=current,
                   managed_network_stop_scope=scope, shared_network_stop_scope=shared, _startup=startup,
                   novel_fixture_root=novel_root, novel_fixture_source=build_novel_ui_fixture(),
                   preferences_root=base / ROOT_NAMES['preferences_root'],
                   pixiv_download_root=base / ROOT_NAMES['pixiv_download_root'], live_client=reader)
    if case == 'stop-unmigrated':
        with pytest.raises(ManagedNetworkGateStorageError):
            ApplicationServices(**options)
        return
    services = ApplicationServices(**options)
    services.native_profile = binding
    try:
        await startup._recover(services)
        await startup.drain_background()
        assert startup.settings_generation(services) is startup.media_verification
        assert services.novel_jobs is None and services.managed_downloads is not None
        from pixivvault_nicegui.novel_save_presentation import NovelSavePresentation
        view = NovelSavePresentation(services, library=True)
        assert [entry.work_id for entry in view.library()] == (['124'] if case == 'one_of_two_missing' else [])
        assert services.managed_downloads.author_storage.convert()
        assert services.lightweight_backup_available()
        targets, protected = collect_service_backup_targets(services)
        novel_targets=[t for t in targets if t.relpath.startswith('data/jobs/novels/')]
        if case=='one_of_two_missing':
            assert any(t.kind=='novel-body' and t.source.name=='novel.txt' for t in novel_targets)
        else:
            assert not novel_targets
        assert novel_root in protected
        assert services.novel_startup_notice()
        backup = tmp_path / 'backup'
        backup.mkdir()
        result = await asyncio.to_thread(services.create_lightweight_backup, backup)
        assert result.manifest_path.is_file()
        unit=result.path/'data/jobs/novels'
        assert (unit/'jobs.sqlite3').exists()==(case=='one_of_two_missing')
        if case=='one_of_two_missing':
            import shutil,hashlib,json
            from types import SimpleNamespace as NS
            from contextlib import closing
            from pixivvault_nicegui import lightweight_backup
            from pixivvault_nicegui.managed_novel_jobs import ManagedNovelJobs
            digest=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
            original=next((novel_root/'exports/outputs').glob('novel-124-*/novel.txt'))
            healthy=digest(original)
            # Copy ONLY the backup records into a fresh empty environment. In
            # particular, no separately-kept source body helps this recovery.
            for ordinal in (1,2):
                (body,)=unit.glob('exports/outputs/*/novel.txt')
                assert digest(body)==healthy
                fresh=tmp_path/f'restored-{ordinal}'/'novels';shutil.copytree(unit,fresh)
                with closing(ManagedNovelJobs(fresh,build_novel_ui_fixture())) as owned:
                    assert owned.current('123','TXT') is None
                    kept=owned.current('124','TXT');assert kept is not None and kept.work_id=='124'
                    assert digest(fresh/'exports'/Path(kept.relative_receipt).parent/'novel.txt')==healthy
                    assert {j.target_id for j in owned.jobs.snapshot()}=={'124:TXT'}
                    if ordinal==1:
                        next_dest=tmp_path/'second-backup';next_dest.mkdir()
                        fresh_backup=lightweight_backup.create_service_backup(NS(novel_jobs=owned,novel_fixture_root=fresh),next_dest)
                        assert lightweight_backup.verify_backup(fresh_backup.path)==fresh_backup
                        unit=fresh_backup.path/'data/jobs/novels'

        if case == 'one_of_two_missing':
            from threading import RLock
            from pixivvault_nicegui.native_lifecycle import NativeTrayBridge
            from pixivvault_nicegui.native_profile_activation import NativeProfileActivation
            from pixivvault_nicegui.services import _APP_KEY

            tray = object.__new__(NativeTrayBridge)
            tray.services = services
            tray.closed = tray._native_closed = False
            tray._exit_lock = RLock()
            services.tray = tray
            destination = tmp_path / 'next-save'
            destination.mkdir()
            activation = NativeProfileActivation(
                SimpleNamespace(state=SimpleNamespace(**{_APP_KEY: services})), binding, None)

            async def apply_selection(selected, previous, *, original, folder_selected):
                assert previous is services and original == snapshot and folder_selected
                assert selected.save_parent == destination
                return 'applied'

            activation._apply = apply_selection
            before = inventory(novel_root)
            try:
                result = await activation.save_folder(
                    lambda **changes: binding.store.update(save_parent=destination, previous_save_parents=(current,),
                                                           expected_revision=snapshot.revision, **changes),
                    destination=destination,
                )
            finally:
                services.tray = None
            assert result == 'applied' and binding.store.snapshot().save_parent == destination
            assert inventory(novel_root) == before
    finally:
        await asyncio.to_thread(services.close)
