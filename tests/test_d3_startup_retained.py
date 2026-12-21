"""Startup must not publish old-location works before verifying their media."""
import socket

import pytest_asyncio

from pixivvault_nicegui.native_saved_artworks import NativeSavedArtworks, _RetainedArtworks
from test_native_saved_artworks_rev18 import inventory, save, scope_for
from test_author_storage_20261219 import open_writer


@pytest_asyncio.fixture(autouse=True)
async def offline(monkeypatch):
    def deny(*args, **kwargs):
        raise AssertionError('unexpected network access')
    monkeypatch.setattr(socket, 'getaddrinfo', deny)
    monkeypatch.setattr(socket.socket, 'connect', deny)
    yield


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
