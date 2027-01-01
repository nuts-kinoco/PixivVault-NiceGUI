import asyncio
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from pixivvault_nicegui.managed_novel_jobs import ManagedNovelJobs, NovelJobIntent
from pixivvault_nicegui.native_profile import STORAGE_FOLDER
from pixivvault_nicegui.native_profile_activation import NativeMediaStartup
from pixivvault_nicegui.native_saved_artworks import NativeSavedArtworks
from pixivvault_nicegui.native_saved_novels import RetainedNovelLibrary
from pixivvault_nicegui.novel_save_presentation import (
    build_novel_ui_fixture, FIXTURE_AUTHORS, NovelPresentationError, NovelSavePresentation,
)
from pixivvault_nicegui.services import ApplicationServices

from test_author_storage_20261219 import open_writer, wait_job
from test_native_saved_artworks_rev18 import inventory, scope_for


@pytest.mark.parametrize('startup_pending', [False, True])
def test_old_novel_both_readable_without_cookie_and_no_two_copies(tmp_path, startup_pending):
    profile, old, new = (tmp_path / name for name in ('profile','old','new'))
    old.mkdir()
    new.mkdir()
    scope = scope_for(profile, old, new)
    writer = open_writer(old)
    active_source = build_novel_ui_fixture()
    active_novel = ManagedNovelJobs(old / STORAGE_FOLDER / 'novels', active_source,
                                    author_storage=writer.author_storage)
    services = writer.author_storage.services
    services.novel_fixture_source, services.novel_jobs = active_source, active_novel
    try:
        wait_job(active_novel, active_novel.enqueue(NovelJobIntent('123', FIXTURE_AUTHORS['123'], 'BOTH'), 'one'))
        live = NovelSavePresentation(services)
        expected = live.read_saved(live.library()[0])
        with ZipFile(next(old.glob('*.zip'))) as archive:
            assert sorted(Path(n).suffix for n in archive.namelist()) == ['.epub', '.txt']
    finally:
        active_novel.close()
        writer.close()
    baseline = inventory(old)

    startup = NativeMediaStartup(priority_limit=0) if startup_pending else None
    service = ApplicationServices(profile_root=profile, native_save_parent=new, previous_save_parents=(old,),
                                  managed_network_stop_scope=scope, _startup=startup)
    try:
        assert service.novel_jobs is None and service.live_client is None
        assert 'novel' in service.saved_library_media()
        offline = NovelSavePresentation(service, library=True)
        if startup is not None:
            assert offline.library() == ()

            async def verify():
                await startup._recover(service)
                await startup.drain_background()

            asyncio.run(verify())
            assert startup.background_done
        entry, = offline.library()
        assert entry.source is not None
        assert entry.output_format == 'BOTH'
        assert offline.read_saved(entry) == expected
        assert offline.read_images(entry) == ()
    finally:
        service.close()

    new_source = build_novel_ui_fixture()
    new_writer = ManagedNovelJobs(new / STORAGE_FOLDER / 'novels', new_source)
    try:
        svc = SimpleNamespace(novel_jobs=new_writer, novel_fixture_source=new_source, closing=False,
            _retained_novels=RetainedNovelLibrary(NativeSavedArtworks(new, (old,), profile_scope=scope)))
        ready = NovelSavePresentation(svc)
        candidate = ready.preview('123', 'BOTH')
        assert candidate.saved == entry.saved
        assert candidate.intent.expected_relative_receipt is None
        with pytest.raises(NovelPresentationError):
            ready.enqueue(candidate, 'should-not-be-sent')
        assert new_writer.saved_entries() == ()
        assert new_writer.jobs.snapshot() == ()
    finally:
        new_writer.close()
    assert inventory(old) == baseline
