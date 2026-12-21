"""Startup must not publish old-location works before verifying their media."""
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from pixivvault_nicegui.native_profile_activation import NativeMediaStartup
from pixivvault_nicegui.native_saved_artworks import NativeSavedArtworks, _RetainedArtworks
from pixivvault_nicegui.saved_media_guard import VERIFIED
from test_native_saved_artworks_rev18 import inventory, save, scope_for
from test_author_storage_20261219 import open_writer


@pytest_asyncio.fixture(autouse=True)
async def offline(monkeypatch):
    def deny(*args, **kwargs):
        raise AssertionError('unexpected network access')
    monkeypatch.setattr(socket, 'getaddrinfo', deny)
    monkeypatch.setattr(socket.socket, 'connect', deny)
    yield


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['detached', 'old-writer-advanced'])
async def test_historical_background_fault_leaves_current_verification_usable(fault):
    old = Path('old-root')
    history = NativeSavedArtworks(Path('current-root'), (old,))
    startup = NativeMediaStartup(yield_seconds=0)
    startup.ready = True
    startup.media_verification.finish_initialization()
    current_proof = ('current-receipt', 'current-digest')

    def check_current(ids, **_):
        assert ids == ['123']
        startup.media_verification.mark('image', '123', VERIFIED, generation=current_proof)
        return 1, (), False

    def check_old_owner():
        if fault == 'detached':
            raise OSError('historical drive disconnected')

    class CurrentWriter:
        verify_works_batch = staticmethod(check_current)

    current = CurrentWriter()
    retained = object.__new__(_RetainedArtworks)
    retained.parent = old
    retained._media_verification = NativeMediaStartup().media_verification
    retained._generations = SimpleNamespace(state_snapshot=lambda: {'revision': 'after-old-write'})
    retained.assert_owned = check_old_owner
    retained.verify_works_batch = lambda ids, **_: (len(ids), (), False)
    history._readers[old] = retained
    history._startup_sources = ((current, SimpleNamespace(revision='current')),
                                (retained, SimpleNamespace(revision='before-old-write')))
    history._startup_work = {'123': [current, retained]}
    publications = []
    notices = []

    async def publish():
        publications.append('current')

    services = SimpleNamespace(closing=False, media_startup=startup,
        _native_saved_artworks=history, shared_log=SimpleNamespace(append=lambda text, **_: notices.append(text)),
        verify_managed_works_chunk=history.verify_startup_chunk,
        finish_retained_artwork_startup=history.finish_startup, refresh_library_snapshot=publish)
    await startup._run_background(services, ('123',), ())
    assert startup.background_done and startup.ready and not startup.failed
    assert startup.media_verification.is_verified_generation('image', '123', current_proof)
    assert old not in history._readers and history.unavailable_count == 1
    assert publications == ['current']
    assert startup.settings_generation(services) is startup.media_verification
    assert any('一部の旧保存先' in notice for notice in notices)


def test_retained_startup_defers_unverified_works(tmp_path, monkeypatch):
    old, current = tmp_path / 'old', tmp_path / 'current'
    old.mkdir()
    current.mkdir()
    scope = scope_for(tmp_path / 'profile', old, current)
    previous, writer = open_writer(old), open_writer(current)
    save(previous, '123')
    previous.close()
    before = inventory(old)
    verified = []
    original_receipt = _RetainedArtworks._receipt

    def observe_receipt(self, relative, **kwargs):
        if kwargs.get('verify_pages', True):
            verified.append(relative)
        return original_receipt(self, relative, **kwargs)

    monkeypatch.setattr(_RetainedArtworks, '_receipt', observe_receipt)
    history = NativeSavedArtworks(current, (old,), profile_scope=scope)
    try:
        snapshot, gallery, _, priority, deferred = history.build_startup(writer, priority_limit=0)
        try:
            assert not verified, 'old media was synchronously verified despite a zero priority limit'
            assert '123' not in {work.work_id for work in snapshot.works}
            assert '123' in deferred
            assert not priority
        finally:
            gallery.close()
        snapshot, gallery, _ = history.build(writer)
        try:
            assert not snapshot.works
            assert not verified
        finally:
            gallery.close()
        assert history.verify_startup_chunk(deferred) == (1, (), False)
        assert verified
        assert history.finish_startup()
        snapshot, gallery, _ = history.build(writer)
        try:
            assert {work.work_id for work in snapshot.works} == {'123'}
        finally:
            gallery.close()
        assert inventory(old) == before
    finally:
        writer.close()
