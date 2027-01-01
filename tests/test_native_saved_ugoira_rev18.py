"""Retained ugoira after changing native storage; fixtures only."""
import asyncio
import sqlite3
import sys

import pytest

from pixivvault_nicegui.native_profile import ROOT_NAMES, STORAGE_FOLDER
from pixivvault_nicegui.native_profile_activation import NativeMediaStartup
from pixivvault_nicegui.native_saved_artworks import NativeSavedArtworks
from pixivvault_nicegui.native_saved_ugoira import RetainedUgoiraLibrary
from pixivvault_nicegui.ugoira_fixtures import build_ugoira_fixture
from pixivvault_nicegui.ugoira_practical import PracticalUgoiraJobs
from pixivvault_nicegui.services import ApplicationServices
from test_native_saved_artworks_rev18 import inventory, scope_for


def open_owner(parent):
    return PracticalUgoiraJobs(parent / STORAGE_FOLDER / ROOT_NAMES['ugoira_root'],
                               build_ugoira_fixture(), codec_python=sys.executable)


def save(owner, fmt):
    accepted = owner.enqueue_selection(owner.preview('123', '91', fmt), 'keep-' + fmt)
    with owner.jobs._condition:
        assert owner.jobs._condition.wait_for(
            lambda: (owner.jobs.retained_job(accepted.job_id).state in {'done', 'error'}
                     and owner.jobs._active is None), timeout=25)
    assert owner.jobs.retained_job(accepted.job_id).state == 'done'
    return accepted.job_id


@pytest.mark.parametrize('format_name', ['frames', 'gif'])
def test_previous_ugoira_is_read_without_a_writer_and_unchanged(tmp_path, monkeypatch, format_name):
    old, new = tmp_path / 'old', tmp_path / 'new'
    old.mkdir()
    new.mkdir()
    scope = scope_for(tmp_path / 'profile', old, new)
    owner = open_owner(old)
    try:
        job_id = save(owner, format_name)
        expected = owner.playback(owner.library()[0])
        assert owner.jobs.control(job_id, 'delete')
    finally:
        owner.close()
    before = inventory(old), inventory(new)
    def forbidden(*args, **kwargs):
        pytest.fail('historical read must not start a writer, codec, or worker')
    monkeypatch.setattr(PracticalUgoiraJobs, '__init__', forbidden)
    locations = NativeSavedArtworks(new, (old,), profile_scope=scope)
    for _ in range(2):
        historical = RetainedUgoiraLibrary(locations)
        rows = historical.library(None)
        assert len(rows) == 1
        assert rows[0]['spec']['output'] == format_name
        assert historical.playback(None, rows[0]) == expected
        assert historical.unavailable_count == 0
    startup = NativeMediaStartup(priority_limit=0)
    service = ApplicationServices(profile_root=tmp_path / 'profile', native_save_parent=new,
                                  previous_save_parents=(old,), managed_network_stop_scope=scope, _startup=startup)
    try:
        assert service.saved_ugoira_library() == ()
        with pytest.raises(ValueError):
            service.play_saved_ugoira(rows[0])

        async def verify():
            await startup._recover(service)
            await startup.drain_background()

        asyncio.run(verify())
        assert startup.background_done
        assert service.play_saved_ugoira(service.saved_ugoira_library()[0]) == expected
    finally:
        service.close()
    assert (inventory(old), inventory(new)) == before


def test_active_duplicate_wins_and_wrong_profile_rejects(tmp_path):
    old, new = tmp_path / 'old', tmp_path / 'new'
    old.mkdir()
    new.mkdir()
    scope = scope_for(tmp_path / 'profile', old, new)
    mismatch = scope_for(tmp_path / 'other-profile')
    previous = open_owner(old)
    active = open_owner(new)
    try:
        save(previous, 'frames')
        save(active, 'frames')
        active_row = active.library()[0]
    finally:
        previous.close()
    before = inventory(old)
    try:
        historical = RetainedUgoiraLibrary(NativeSavedArtworks(new, (old,), profile_scope=scope))
        assert historical.library(active) == (active_row,)
        assert historical.playback(active, active_row) == active.playback(active_row)
        denied = RetainedUgoiraLibrary(NativeSavedArtworks(None, (old,), profile_scope=mismatch))
        assert denied.library(None) == ()
        assert denied.unavailable_count == 1
        with pytest.raises(ValueError):
            denied.playback(None, active_row)
    finally:
        active.close()
    assert inventory(old) == before


def test_sidecar_rejected_without_sqlite_recovery_and_damage_counted(tmp_path):
    old = tmp_path / 'old'
    old.mkdir()
    scope = scope_for(tmp_path / 'profile', old)
    writer = open_owner(old)
    try:
        save(writer, 'frames')
        expected = writer.library()[0]
        root = writer.root
    finally:
        writer.close()
    sidecar = root / 'jobs.sqlite3-wal'
    sidecar.write_bytes(b'synthetic pending journal')
    before = inventory(old)
    historical = RetainedUgoiraLibrary(NativeSavedArtworks(None, (old,), profile_scope=scope))
    assert historical.library(None) == ()
    assert historical.unavailable_count == 1
    with pytest.raises(ValueError):
        historical.playback(None, expected)
    assert inventory(old) == before


def test_version_one_ledger_is_not_upgraded_by_reading(tmp_path):
    old = tmp_path / 'old'
    old.mkdir()
    scope = scope_for(tmp_path / 'profile', old)
    owner = open_owner(old)
    try:
        save(owner, 'frames')
        root = owner.root
        expected = owner.playback(owner.library()[0])
    finally:
        owner.close()
    conn = sqlite3.connect(root / 'jobs.sqlite3')
    try:
        conn.executescript('DROP TABLE job_history; PRAGMA user_version=1;')
    finally:
        conn.close()
    before = inventory(old)
    historical = RetainedUgoiraLibrary(NativeSavedArtworks(None, (old,), profile_scope=scope))
    assert historical.playback(None, historical.library(None)[0]) == expected
    assert inventory(old) == before
