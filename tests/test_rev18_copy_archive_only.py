"""Preserve non-ledger archive artwork when explicit copy switches the save root."""
from hashlib import sha256
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from pixivvault_nicegui.fs_paths import logical_path
from pixivvault_nicegui.native_profile import NativeProfileStore
from pixivvault_nicegui.native_profile_activation import NativeProfileActivation
from pixivvault_nicegui.native_saved_artworks import NativeSavedArtworks
from pixivvault_nicegui.services import _APP_KEY
from test_managed_downloads import png
from test_native_saved_artworks_rev18 import open_writer, save, scope_for


@pytest.mark.asyncio
async def test_verified_copy_preserves_uncopied_same_owner_archive_and_excludes_foreign(tmp_path, monkeypatch):
    old, new, foreign, profile = (tmp_path / name for name in ('old', 'new', 'foreign', 'profile'))
    for root in (old, new, foreign):
        root.mkdir()
    scope = scope_for(profile, old)
    scope_for(tmp_path / 'different-profile', foreign)
    store = NativeProfileStore(profile)
    original = store.update(expected_revision=0, save_parent=old, previous_save_parents=(foreign,))
    writer = open_writer(old)
    save(writer, '123')
    writer.close()
    archived = old / 'archive(789).zip'
    foreign_archive = foreign / 'archive(999).zip'
    for path, name in ((archived, 'independent(126).png'), (foreign_archive, 'other-owner(999).png')):
        with ZipFile(path, 'w') as archive:
            archive.writestr(name, png())
    before = sha256(archived.read_bytes()).hexdigest()
    foreign_before = sha256(foreign_archive.read_bytes()).hexdigest()
    original_lib, original_gallery, _ = NativeSavedArtworks(
        old, (foreign,), profile_scope=scope).build(None)
    try:
        assert {row.work_id for row in original_lib.works} == {'123', '126'}
        assert logical_path(original_gallery.external_target('126')) == archived
    finally:
        original_gallery.close()

    async def drain_profile_checks():
        return None

    binding = SimpleNamespace(store=store, managed_network_stop_scope=scope, _closed=False,
                              _applying_profile=False, reset_profile_reader=lambda: None,
                              launch_snapshot=original, drain_profile_checks=drain_profile_checks)
    previous = SimpleNamespace(jobs=None, closed=True)
    state = SimpleNamespace(**{_APP_KEY: previous})
    activation = NativeProfileActivation(SimpleNamespace(state=state), binding, {})
    applied = []

    async def capture(snapshot, prior, **kwargs):
        assert prior is previous and kwargs['moved'] is True
        applied.append(snapshot)
        return 'applied'

    monkeypatch.setattr(activation, '_apply', capture)
    try:
        result, message = await activation.move_storage(new, original.revision)
        assert result == 'applied', message
        assert len(applied) == 1 and store.snapshot() == applied[0]
        assert (new / 'tester(456).zip').is_file(), 'verified ledger copy actually happened'
        assert not (new / archived.name).exists(), 'copy scope must not silently broaden'
        assert sha256(archived.read_bytes()).hexdigest() == before
        history = NativeSavedArtworks(new, applied[0].previous_save_parents, profile_scope=scope)
        snapshot, gallery, _ = history.build(None)
        try:
            assert set(row.work_id for row in snapshot.works) == {'123', '126'}
            assert logical_path(gallery.external_target('123')) == new / 'tester(456).zip'
            assert logical_path(gallery.external_target('126')) == archived
            assert gallery.get('126', 0, 'original').data == png()
            assert sum(row.work_id == '123' for row in snapshot.works) == 1
            assert sha256(foreign_archive.read_bytes()).hexdigest() == foreign_before
        finally:
            gallery.close()
    finally:
        store.close()