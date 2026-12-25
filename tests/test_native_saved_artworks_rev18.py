"""Native profile histories with synthetic receipts and no network/desktop."""
from hashlib import sha256
from pathlib import Path
from zipfile import ZipFile

import pytest

from pixivvault_nicegui.fs_paths import logical_path
from pixivvault_nicegui.native_profile import (
    NativeProfileStore, previous_save_parents_after_change,
    STORAGE_FOLDER, STORAGE_IDENTITY, STORAGE_MARKER, _create_marker,
)
from pixivvault_nicegui.managed_network_stop_profile_scope import ManagedProfileNetworkStopScope
from pixivvault_nicegui.managed_network_stop_storage_binding import (
    bind_new_native_storage, prepare_native_storage_binding,
)
from pixivvault_nicegui.native_saved_artworks import NativeSavedArtworks
from pixivvault_nicegui.services import ApplicationServices

from test_author_storage_20261219 import Job, open_writer
from test_managed_downloads import Context, png, record


def inventory(folder):
    return {
        str(path.relative_to(folder)): (path.stat().st_mtime_ns, sha256(path.read_bytes()).hexdigest())
        for path in folder.rglob('*') if path.is_file()
    }


def save(writer, wid):
    return writer.run(Job(wid), Context())


def scope_for(profile, *destinations):
    store = NativeProfileStore(profile)
    store.close()
    scope = ManagedProfileNetworkStopScope(profile)
    for path in destinations:
        prepare_native_storage_binding(scope, path)
        _create_marker(path / STORAGE_FOLDER, STORAGE_MARKER, STORAGE_IDENTITY)
        bind_new_native_storage(scope, path)
    return scope


def test_profile_cas_history_restart_and_return_to_first(tmp_path):
    profile = tmp_path / 'profile'
    a, b, c = (tmp_path / letter for letter in 'abc')
    for path in (a, b, c):
        path.mkdir()
    store = NativeProfileStore(profile)
    state = store.update(expected_revision=0, save_parent=a)
    for destination, expected in ((b, (a,)), (c, (b, a)), (a, (c, b))):
        state = store.update(expected_revision=state.revision, save_parent=destination,
            previous_save_parents=previous_save_parents_after_change(state, destination))
        assert state.previous_save_parents == expected
    store.close()
    assert NativeProfileStore.peek(profile) == state
    reopened = NativeProfileStore(profile)
    assert reopened.snapshot() == state
    reopened.close()


def test_retained_zip_readback_exact_roots_and_offline_launch(tmp_path):
    old, middle, current, profile = (tmp_path / name for name in ('old','middle','current','profile'))
    for path in (old, middle, current):
        path.mkdir()
    scope = scope_for(profile, old, middle, current)
    first, second, latest = map(open_writer, (old, middle, current))
    save(first, '123')
    save(second, '124')
    save(latest, '125')
    # Archive-only artwork requires discovery and a checked member path.
    with ZipFile(old / 'archive(789).zip', 'w') as archive:
        archive.writestr('fixture(126).png', png())
    first.close()
    second.close()
    before = inventory(old), inventory(middle)
    history = NativeSavedArtworks(current, (middle, old), profile_scope=scope)
    snapshot, gallery, _ = history.build(latest)
    try:
        assert {entry.work_id for entry in snapshot.works} == {'123','124','125','126'}
        for wid, parent, name in [('123', old, 'tester(456).zip'), ('124', middle, 'tester(456).zip'),
                                  ('125', current, 'tester(456).zip'), ('126', old, 'archive(789).zip')]:
            assert gallery.get(wid, 0, 'thumb').data.startswith(b'\x89PNG')
            assert gallery.get(wid, 0, 'view').data.startswith(b'\x89PNG')
            assert gallery.get(wid, 0, 'original').data == png()
            assert logical_path(gallery.external_target(wid)) == parent / name
        assert history.reusable(record()) is not None
        assert latest._generations.current('123') is None
        assert latest.client.count == 2
    finally:
        gallery.close()
        latest.close()
    # Build a brand-new service without cookie/client/writer and load the same
    # current+older works through the normal library and image registry.
    services = ApplicationServices(profile_root=profile, native_save_parent=current,
                                   previous_save_parents=(middle, old), managed_network_stop_scope=scope)
    try:
        assert services.managed_downloads is None and services.live_client is None
        assert {entry.work_id for entry in services.library.works} == {'123','124','125','126'}
        assert services._managed_catalog_reader is not None
        services._publish_images(services.library, ())
        assert {entry.work_id for entry in services.library.works} == {'123','124','125','126'}
    finally:
        services.close()
    assert (inventory(old), inventory(middle)) == before


@pytest.mark.parametrize('native', [True, False])
@pytest.mark.parametrize('operation', ['serve', 'reuse'])
def test_changed_retained_page_after_publication(tmp_path, native, operation):
    from pixivvault_nicegui.local_media_adapter import MediaUnavailable

    old, current = tmp_path / 'old', tmp_path / 'current'
    old.mkdir()
    current.mkdir()
    scope = scope_for(tmp_path / 'profile', old, current)
    source = open_writer(old, native=native)
    try:
        relative = save(source, '123')
    finally:
        source.close()
    history = NativeSavedArtworks(current, (old,), profile_scope=scope)
    _, gallery, _ = history.build(None)
    try:
        assert history.reusable(record()) is not None
        changed = b'!' * len(png())
        if native:
            path = old / 'tester(456).zip'
            with ZipFile(path) as archive:
                names = archive.namelist()
            with ZipFile(path, 'w') as archive:
                for name in names:
                    archive.writestr(name, changed)
        else:
            (source.root / relative).with_name('page-1.png').write_bytes(changed)
        before = inventory(old)
        if operation == 'serve':
            with pytest.raises(MediaUnavailable):
                gallery.get('123', 0, 'view')
        else:
            assert history.reusable(record()) is None
        assert inventory(old) == before
    finally:
        gallery.close()


def test_unknown_and_corrupt_old_locations_never_become_valid_proofs(tmp_path):
    a, b, c = (tmp_path / name for name in ('a','b','c'))
    a.mkdir()
    b.mkdir()
    scope = scope_for(tmp_path / 'profile', a, b)
    source = open_writer(a)
    save(source, '123')
    source.close()
    bad_file = a / 'tester(456).zip'
    bad_file.write_bytes(b'unreadable archive')
    history = NativeSavedArtworks(b, (c, a), profile_scope=scope)
    snapshot, gallery, _ = history.build(None)
    try:
        assert snapshot.works == ()
        assert history.unavailable_count == 1  # Only c is an unavailable location.
        assert [(item.work_id, item.reason) for item in gallery.unreadable_works] == [
            ('123', 'ページ破損')]
        assert history.reusable(record()) is None
    finally:
        gallery.close()
    assert not c.exists()
    assert bad_file.read_bytes() == b'unreadable archive'

def test_owned_but_different_profile_never_enters_viewer_or_dedupe(tmp_path):
    own, foreign = tmp_path / 'own', tmp_path / 'foreign'
    own.mkdir()
    foreign.mkdir()
    scope = scope_for(tmp_path / 'profile', own)
    scope_for(tmp_path / 'different-profile', foreign)
    first, unrelated = open_writer(own), open_writer(foreign)
    save(first, '124')
    save(unrelated, '123')
    first.close()
    unrelated.close()
    before = inventory(foreign)
    history = NativeSavedArtworks(own, (foreign,), profile_scope=scope)
    snapshot, gallery, _ = history.build(None)
    try:
        assert {entry.work_id for entry in snapshot.works} == {'124'}
        assert history.unavailable_count == 1
        assert history.reusable(record()) is None
    finally:
        gallery.close()
    assert inventory(foreign) == before

def test_automatic_republish_does_not_rescan_archives_and_disconnected_owner_is_rejected(tmp_path, monkeypatch):
    from dataclasses import replace
    from pixivvault_nicegui import author_zip_catalog
    from pixivvault_nicegui.local_media_adapter import MediaUnavailable

    profile, old, current, missing = (tmp_path / name for name in ('profile','old','current','missing'))
    old.mkdir()
    current.mkdir()
    scope = scope_for(profile, old, current)
    before = open_writer(old)
    live = open_writer(current)
    save(before, '123')
    save(live, '124')
    before.close()
    history = NativeSavedArtworks(current, (old, missing), profile_scope=scope)
    _, past_catalog, _ = history.build(live)
    discovery = author_zip_catalog.discover
    parents = []
    def observe(storage, excluded):
        parents.append(logical_path(storage.parent))
        return discovery(storage, excluded)
    monkeypatch.setattr(author_zip_catalog, 'discover', observe)
    snapshot, catalog, _ = history.build(live, refresh_retained=False)
    try:
        assert {entry.work_id for entry in snapshot.works} == {'123','124'}
        assert parents == [current]
        assert history.reusable(replace(record(), remote_id='125')) is None
        detached = tmp_path / 'old-detached'
        old.rename(detached)
        with pytest.raises(MediaUnavailable):
            past_catalog.get('123', 0, 'original')
        snapshot, unavailable, _ = history.build(live, refresh_retained=False)
        assert {entry.work_id for entry in snapshot.works} == {'124'}
        unavailable.close()
        detached.rename(old)
        snapshot, returned, _ = history.build(live)
        assert {entry.work_id for entry in snapshot.works} == {'123','124'}
        assert returned.get('123', 0, 'original').data == png()
        returned.close()
    finally:
        past_catalog.close()
        catalog.close()
        live.close()

def test_the_external_viewer_can_open_the_pinned_old_archive_only(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from pixivvault_nicegui.desktop_integration import DesktopActionRejected, DesktopIntegration

    profile, old, active = (tmp_path / name for name in ('profile','old','new'))
    old.mkdir()
    active.mkdir()
    scope = scope_for(profile, old, active)
    writer = open_writer(old)
    save(writer, '123')
    writer.close()
    history = NativeSavedArtworks(active, (old,), profile_scope=scope)
    _, catalog, _ = history.build(None)
    opened = []
    desktop = DesktopIntegration(allowed_roots=(active,), launcher=SimpleNamespace(open_default=opened.append))
    monkeypatch.setattr(desktop, '_resolve_external_viewer', lambda: None)
    monkeypatch.setattr(desktop, '_honeyview', lambda: None)
    old_zip = logical_path(catalog.external_target('123'))
    foreign = old / 'foreign.zip'
    foreign.write_bytes(b'not a verified selection')
    try:
        with pytest.raises(DesktopActionRejected):
            desktop.open_saved(old_zip)
        desktop.open_saved(old_zip, retained_selection=(catalog._writer, '123'))
        with pytest.raises(DesktopActionRejected):
            desktop.open_saved(foreign, retained_selection=(catalog._writer, '123'))
        assert opened == [old_zip]
    finally:
        catalog.close()
