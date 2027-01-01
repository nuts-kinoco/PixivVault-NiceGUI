"""Public settings entry, locked constant and directional error contract."""
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace as NS
import asyncio, time
import pytest
from nicegui import Client, core, ui
from pixivvault_nicegui import lightweight_backup as backup

@pytest.mark.asyncio
async def test_startup_shell_displays_effective_guide_not_default(tmp_path,monkeypatch):
    from pixivvault_nicegui.ui.shell import DemoShell
    from pixivvault_nicegui.services import ApplicationServices
    monkeypatch.setattr(core,'loop',asyncio.get_running_loop())
    early=tmp_path/'p-startup-preferences';client=Client(ui.page('/_startup_restore_guide'))
    with closing(ApplicationServices(preferences_root=early)) as s:
        shell=object.__new__(DemoShell)
        shell.closed=False;shell.services=s;shell._startup=NS();shell._startup_preferences_view=None
        shell._preferences_available=lambda:True;shell._settings_generation=lambda:None
        shell._settings_startup_reason=lambda *_:'pending';shell._sync_startup_preferences=lambda:None
        shell.apply_preferences=lambda *_:None;shell._settings_options=lambda:{}
        try:
            with client:
                shell.root=ui.column()
                shell.open_preferences()
                actual=[str(getattr(w,'text','')) for w in shell._startup_preferences_view.dialog.descendants()]
                assert '・data/preferences → '+str(early) in actual
        finally:client.delete()


@pytest.mark.asyncio
async def test_settings_guide_opens_when_saved_parent_ownership_is_lost(tmp_path, monkeypatch):
    from pixivvault_nicegui.native_profile import (
        NativeProfileStore, STORAGE_FOLDER, STORAGE_MARKER, provision_storage,
    )
    from pixivvault_nicegui.services import ApplicationServices
    from pixivvault_nicegui.ui.preferences_view import PreferencesView

    profile = tmp_path / 'profile'
    parent = tmp_path / 'save'
    parent.mkdir()
    with closing(NativeProfileStore(profile)) as store:
        snapshot = store.update(save_parent=parent, expected_revision=0)
        provision_storage(snapshot, profile, defer_default_model=True)
    early = tmp_path / 'profile-startup-preferences'
    destination = tmp_path / 'backups'
    destination.mkdir()
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    client = Client(ui.page('/_unavailable_restore_guide'))
    try:
        with closing(ApplicationServices(preferences_root=early)) as services, client:
            services._native_saved_artworks = NS(active_parent=parent, profile_scope=None)
            marker = parent / STORAGE_FOLDER / STORAGE_MARKER
            marker.rename(marker.with_suffix('.unavailable'))
            view = PreferencesView(services.preferences, backup_guide=lambda: backup.restore_guide_sections(services))
            view.open()
            assert view.dialog.value
            assert backup.restore_guide_sections(services) == backup.RESTORE_GUIDE_SECTIONS
            guide_text = {getattr(node, 'text', '') for node in view.backup_restore_guide.descendants()}
            assert '・data/preferences → PixivVault-NiceGUI/preferences' in guide_text
            with pytest.raises(backup.LightweightBackupError) as refused:
                services.create_lightweight_backup(destination)
            assert refused.value.code == 'verification_failed'
            assert not list(destination.iterdir())
    finally:
        client.delete()


@pytest.mark.skipif(__import__('os').name!='nt',reason='actual one-byte mandatory Windows lock')
def test_source_owned_locked_sentinel_can_be_portably_rebuilt(tmp_path):
    from pixivvault_nicegui.ugoira_practical import PracticalUgoiraJobs
    from pixivvault_nicegui.ugoira_fixtures import build_ugoira_fixture
    from pixivvault_nicegui.ugoira_storage import _owner_lock
    root=tmp_path/'ugoira';dest=tmp_path/'backups';dest.mkdir()
    with closing(PracticalUgoiraJobs(root,build_ugoira_fixture())) as owner:
        job=owner.enqueue_selection(owner.preview('123','91','frames'),'locked-constant')
        limit=time.monotonic()+5
        while time.monotonic()<limit and owner.jobs.retained_job(job.job_id).state not in ('done','error','stopped'):time.sleep(.01)
        assert owner.jobs.retained_job(job.job_id).state=='done'
        with _owner_lock(root/'media',create=False):
            saved=backup.create_service_backup(NS(ugoira=owner,ugoira_root=root),dest)
            assert backup.verify_backup(saved.path)==saved
            assert (saved.path/'data/jobs/ugoira/media/.writer.lock').read_bytes()==b'0'
    assert (root/'media/.writer.lock').read_bytes()==b'0'

def test_source_open_error_is_distinct_from_backup_destination(tmp_path,monkeypatch):
    from pixivvault_nicegui.lightweight_backup import BackupTarget
    src=tmp_path/'record.json';src.write_text('{}');dest=tmp_path/'backups';dest.mkdir()
    def refuse_reads(path,mode='r',*a,**kw):
        if path.name==src.name and mode=='rb':
            raise PermissionError(13,'synthetic source unavailable')
        return original(path,mode,*a,**kw)
    original=Path.open
    with monkeypatch.context() as m:
        m.setattr(Path,'open',refuse_reads)
        with pytest.raises(backup.LightweightBackupError) as err:
            backup.create_lightweight_backup([BackupTarget('jobs',src,'data/jobs/x/record.json','json')],dest)
    assert err.value.code=='source_permission' and '元' in str(err.value)
    assert not backup.list_valid_backups(dest)


def test_unknown_or_corrupt_unlocked_owner_byte_is_not_normalized(tmp_path):
    from pixivvault_nicegui.ugoira_storage import UgoiraFrameStore,portable_guard_value,UgoiraStorageError,_owner_lock
    root=tmp_path/'media';store=UgoiraFrameStore(root);store._prepare_root()
    with _owner_lock(root):
        assert portable_guard_value(root/'.writer.lock')==b'0'
    guard=root/'.writer.lock';guard.write_bytes(b'X')
    with pytest.raises(UgoiraStorageError):portable_guard_value(guard)
    assert guard.read_bytes()==b'X'

def test_destination_permission_is_not_source_permission(tmp_path,monkeypatch):
    from pixivvault_nicegui.lightweight_backup import BackupTarget
    src=tmp_path/'source.json';src.write_text('{}');dest=tmp_path/'backups';dest.mkdir()
    original=Path.open
    def refuse_writes(path,mode='r',*a,**kw):
        if path.name=='writer.json' and 'w' in mode:
            raise PermissionError(13,'synthetic destination unavailable')
        return original(path,mode,*a,**kw)
    with monkeypatch.context() as m:
        m.setattr(Path,'open',refuse_writes)
        with pytest.raises(backup.LightweightBackupError) as err:
            backup.create_lightweight_backup([BackupTarget('jobs',src,'data/jobs/x/writer.json','json')],dest)
    assert err.value.code=='permission' and '保存先' in str(err.value)
    assert not backup.list_valid_backups(dest)


@pytest.mark.parametrize('fmt',['TXT','EPUB','BOTH'])
def test_pinned_retained_body_formats_and_unrelated_files(tmp_path,fmt):
    import hashlib,shutil,json
    from pixivvault_nicegui.managed_novel_jobs import ManagedNovelJobs,NovelJobIntent
    from pixivvault_nicegui.novel_save_presentation import build_novel_ui_fixture,FIXTURE_AUTHORS
    from test_author_storage_20261219 import wait_job
    root=tmp_path/'novels';dest=tmp_path/'backup';dest.mkdir()
    with closing(ManagedNovelJobs(root,build_novel_ui_fixture())) as owner:
        job=owner.enqueue(NovelJobIntent('124',FIXTURE_AUTHORS['124'],fmt),'portable-' +fmt)
        wait_job(owner,job);doc=owner.current('124',fmt);assert doc
        junk=root/'exports'/Path(doc.relative_receipt).parent/'private-unused.epub'
        # An unknown file beside another work must not enter through an extension wildcard.
        extra=root/'exports'/'outputs'/'other';extra.mkdir();(extra/junk.name).write_bytes(b'unrelated')
        shim=NS(read_sources=lambda _:[(owner,(doc,))]);svc=NS(
            novel_fixture_root=root,_novel_writer_unavailable=True,_retained_novels=shim)
        b=backup.create_service_backup(svc,dest);assert backup.verify_backup(b.path)==b
        unit=b.path/'data/jobs/novels'; paths=[v['path'] for v in json.loads(b.manifest_path.read_bytes())['files']]
        assert not any('private-unused' in name for name in paths)
        for name in doc.output_names:
            assert (unit/'exports'/Path(doc.relative_receipt).parent/name).read_bytes()==(root/'exports'/Path(doc.relative_receipt).parent/name).read_bytes()
        finished=tmp_path/'fresh';shutil.copytree(unit,finished)
    with closing(ManagedNovelJobs(finished,build_novel_ui_fixture())) as restored:
        assert restored.current('124',fmt).receipt_sha256==doc.receipt_sha256
        assert restored.jobs.retained_job(job.job_id).job_id==job.job_id
