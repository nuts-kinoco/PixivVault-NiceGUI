from contextlib import closing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import json
import pytest
import sqlite3

from pixivvault_nicegui.legacy.database import Database
from pixivvault_nicegui.managed_downloads import ManagedPixivDownloads
from pixivvault_nicegui.managed_scheduler import ManagedScheduler
from pixivvault_nicegui.preferences import PreferencesStore
from pixivvault_nicegui.services import ApplicationServices


@pytest.fixture
def legacy(tmp_path):
    source = tmp_path / 'source'
    source.mkdir()
    path = source / 'pixiv_vault.db'
    images = tmp_path / 'images'
    images.mkdir()
    copies = tmp_path / 'copies'
    copies.mkdir()
    with closing(Database(path, sandbox_root=source)) as db:
        for key, value in {
            'auto_check_interval_hours': '48',
            'check_on_startup': '1',
            'api_retry_count': '05',
            'api_retry_wait': '30',
            'ranking_personal_tags': json.dumps([' cloud ', None, 'cloud', 'sea']),
            'ranking_personal_filters': json.dumps({
                'bookmark_min': 1000, 'date_preset': [], 'sort': 'date_desc',
                'tags_exclude': ['rain'],
            }),
            'ranking_personal_candidates_open': 'false',
        }.items():
            db.set_setting(key, value)
        db.conn.execute('PRAGMA journal_mode=DELETE')
    return path, images, copies


@pytest.mark.parametrize('previous_version', [None, 3])
def test_startup_keeps_legacy_retry_values_with_different_numeric_spelling(
    legacy, tmp_path, previous_version,
):
    path, images, copies = legacy
    before = path.read_bytes()
    prefs_root = tmp_path / 'preferences'
    prefs_file = prefs_root / 'preferences.sqlite3'
    if previous_version is not None:
        with closing(PreferencesStore(prefs_file)):
            pass
        with closing(sqlite3.connect(prefs_file)) as conn:
            conn.execute(f'PRAGMA user_version={previous_version}')
    with closing(ApplicationServices(
        0, library_readonly_db=path, library_image_root=images, legacy_copy_root=copies,
        preferences_root=prefs_root,
    )) as services:
        assert services._request_retry._settings() == (5, 30.0)
    assert path.read_bytes() == before


def test_normal_services_adopt_personal_ranking_settings(legacy, tmp_path):
    path, images, copies = legacy
    before = path.read_bytes()
    root = tmp_path / 'vault'
    root.mkdir()

    def open_services():
        return ApplicationServices(0, library_readonly_db=path, library_image_root=images,
                                   legacy_copy_root=copies, external_vault_root=root,
                                   external_vault_transport=SimpleNamespace())

    with closing(open_services()) as services:
        vault = services.external_vault
        saved = vault.ranking_preferences()
        assert saved['tags'] == ['cloud', 'sea']
        assert saved['filters']['bookmark_min'] == 1000
        assert saved['filters']['sort'] == 'date_desc'
        assert saved['filters']['date_preset'] == 'all'
        assert saved['filters']['tags_exclude'] == ['rain']
        assert saved['ranking_personal_candidates_open'] is False
        vault.save_ranking_preferences([], {'bookmark_min': 0})
    with closing(open_services()) as services:
        saved = services.external_vault.ranking_preferences()
        assert saved['tags'] == []
        assert saved['filters']['bookmark_min'] == 0
        assert saved['ranking_personal_candidates_open'] is False
    assert path.read_bytes() == before


@pytest.mark.parametrize('prior_schedule', ['none', 'default', 'explicitly-disabled'])
def test_normal_services_adopt_schedule_without_overwriting_local_selection(
    legacy, tmp_path, prior_schedule,
):
    path, images, copies = legacy
    before = path.read_bytes()
    managed = tmp_path / 'managed'
    managed.mkdir()
    reader = SimpleNamespace(close=lambda: None)
    if prior_schedule != 'none':
        with closing(ManagedPixivDownloads(managed, reader, resolve_record=lambda _: None)):
            pass
        with closing(ManagedScheduler(managed)) as schedule:
            if prior_schedule == 'explicitly-disabled':
                schedule.configure(interval_hours=0, startup_check=False, account_id=None,
                                   expected_revision=schedule.snapshot().revision,
                                   now=datetime.now(timezone.utc))

    def open_services():
        return ApplicationServices(
            0, library_readonly_db=path, library_image_root=images,
            legacy_copy_root=copies, pixiv_download_root=managed,
            following_sync_root=tmp_path / 'following',
            live_client=reader,
            scheduler_wait_for_auth=True,
        )

    started = datetime.now(timezone.utc)
    with closing(open_services()) as services:
        schedule = services.managed_scheduler
        state = schedule.snapshot()
        assert services.managed_schedule_runner._thread is None
        if prior_schedule == 'explicitly-disabled':
            assert (state.interval_hours, state.startup_check, state.next_due_utc) == (0, False, None)
        else:
            assert (state.interval_hours, state.startup_check) == (48, True)
            due = datetime.fromisoformat(state.next_due_utc)
            assert started + timedelta(hours=48, seconds=-1) <= due
    with closing(open_services()) as services:
        assert services.managed_scheduler.snapshot() == state
    assert path.read_bytes() == before
