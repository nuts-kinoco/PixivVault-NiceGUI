"""Retain background failures for the settings safety gate."""
import socket
from types import SimpleNamespace

import pytest
import pytest_asyncio

from pixivvault_nicegui.native_profile_activation import NativeMediaStartup


def test_settled_unavailable_old_root_does_not_lock_repair_settings():
    startup = NativeMediaStartup()
    startup.ready = startup.background_done = True
    startup.media_verification.finish_initialization()
    services = SimpleNamespace(closing=False, media_startup=startup,
        _native_saved_artworks=SimpleNamespace(unavailable_count=1, startup_unreadable=()))
    assert startup.settings_generation(services) is startup.media_verification

    startup.background_failed = True
    assert startup.settings_generation(services) is None


@pytest_asyncio.fixture(autouse=True)
async def offline(monkeypatch):
    def deny(*args, **kwargs):
        raise AssertionError('unexpected network access')
    monkeypatch.setattr(socket, 'getaddrinfo', deny)
    monkeypatch.setattr(socket.socket, 'connect', deny)
    yield


@pytest.mark.asyncio
async def test_background_keeps_unreadable_results_for_settings_gate():
    startup = NativeMediaStartup(yield_seconds=0)
    startup.ready = True

    async def refresh():
        pass

    services = SimpleNamespace(
        closing=False,
        verify_managed_works_chunk=lambda *args, **kwargs: (1, ('damaged',), False),
        refresh_library_snapshot=refresh,
    )
    await startup._run_background(services, ('123',), ())
    assert startup.background_done
    assert startup.background_unreadable == ('damaged',)
