from contextlib import closing
from types import SimpleNamespace
import sqlite3

import pytest

from pixivvault_nicegui.legacy.database import Database
from pixivvault_nicegui.preferences import PreferencesStore
from pixivvault_nicegui.services import ApplicationServices


def test_normal_services_seed_supported_general_preferences_once(tmp_path):
    source = tmp_path / 'original'
    source.mkdir()
    original = source / 'legacy.sqlite3'
    images = tmp_path / 'images'
    images.mkdir()
    with closing(Database(original, sandbox_root=source)) as legacy:
        for key, value in {
            'novel_save_format': 'both',
            'download_interval': '0.4',
            'enable_notifications': '0',
            'grid_card_size_mode': 'small',
            'zip_all_after_download': '1',
            'api_retry_count': 'invalid',
            'pixiv_actions_enabled': '0',
            'save_path': str(tmp_path / 'unselected'),
        }.items():
            legacy.set_setting(key, value)
        legacy.conn.execute('PRAGMA journal_mode=DELETE')
    baseline = original.read_bytes()
    prefs_root = tmp_path / 'preferences'
    copies = tmp_path / 'copies'
    copies.mkdir()
    with closing(PreferencesStore(prefs_root / 'preferences.sqlite3')) as local:
        local.update({'zip_all_after_download': '0'}, expected_revision=local.snapshot().revision)

    def open_services():
        return ApplicationServices(0, library_readonly_db=original, library_image_root=images,
                                   preferences_root=prefs_root, legacy_copy_root=copies)

    with closing(open_services()) as first:
        prefs = first.preferences
        expected = prefs.snapshot()
        assert expected.values['novel_save_format'] == 'both'
        assert expected.values['download_interval'] == '0.4'
        assert expected.values['enable_notifications'] == '0'
        assert expected.values['grid_card_size_mode'] == 'small'
        assert expected.values['zip_all_after_download'] == '0'
        assert expected.values['api_retry_count'] == '3'
        assert expected.values['pixiv_actions_enabled'] == '1'
        assert not (tmp_path / 'unselected').exists()
        prefs.update({'novel_save_format': 'txt'}, expected_revision=expected.revision)

    with closing(open_services()) as second:
        assert second.preferences.get_setting('novel_save_format') == 'txt'
        assert second.preferences.get_setting('download_interval') == '0.4'
    assert original.read_bytes() == baseline
    assert sorted(path.name for path in source.iterdir()) == [original.name]


@pytest.mark.asyncio
async def test_discovery_reopens_with_new_owned_copy_of_same_legacy_db(tmp_path):
    source = tmp_path / 'original'
    source.mkdir()
    original = source / 'legacy.sqlite3'
    with closing(Database(original, sandbox_root=source)) as legacy:
        legacy.set_setting('discovery_search_mode', 'safe')
        legacy.record_discovery_judgment('123', 'like', tags=['cloud'])
    baseline = original.read_bytes()
    images = tmp_path / 'images'
    copies = tmp_path / 'copies'
    images.mkdir()
    copies.mkdir()

    def open_services(db):
        return ApplicationServices(
            1, library_readonly_db=db, library_image_root=images,
            live_client=SimpleNamespace(close=lambda: None),
            discovery_root=tmp_path / 'discovery', legacy_copy_root=copies,
        )

    with closing(open_services(original)) as first:
        old_copy = first.library_readonly_db
        settings = await first.discovery.settings_snapshot()
        assert settings.values['discovery_search_mode'] == 'safe'

    with closing(open_services(original)) as second:
        assert second.library_readonly_db != old_copy
        assert (await second.discovery.settings_snapshot()).values == settings.values

    changed = source / 'changed.sqlite3'
    changed.write_bytes(baseline)
    with closing(sqlite3.connect(changed)) as connection, connection:
        connection.execute("UPDATE settings SET value='r18' WHERE key='discovery_search_mode'")
    with closing(open_services(changed)) as other:
        with pytest.raises(ValueError, match='already seeded from another source'):
            await other.discovery.settings_snapshot()

    assert original.read_bytes() == baseline
    with closing(sqlite3.connect(tmp_path / 'discovery' / 'learning.sqlite3')) as learned:
        assert learned.execute('SELECT count(*) FROM discovery_swipe_history').fetchone() == (1,)


@pytest.mark.parametrize('legacy_value,canonical', [
    ('3.0', '3.0'), ('5.0', '5.0'), ('3', '3.0'), ('5', '5.0'),
    ('0.1', '0.3'), ('2.25', '2.25'), ('6.0', '6.0'),
    ('invalid', '0.6'), ('nan', '0.6'), ('0.4', '0.4'),
])
@pytest.mark.parametrize('already_migrated', [False, True])
def test_download_interval_survives_migration_and_reaches_request_pacing(
    tmp_path, legacy_value, canonical, already_migrated,
):
    source = tmp_path / 'original'
    source.mkdir()
    original = source / 'legacy.sqlite3'
    with closing(Database(original, sandbox_root=source)) as legacy:
        legacy.set_setting('download_interval', legacy_value)
        legacy.conn.execute('PRAGMA journal_mode=DELETE')
    baseline = original.read_bytes()
    prefs_root, copies, images = (
        tmp_path / 'preferences', tmp_path / 'copies', tmp_path / 'images'
    )
    copies.mkdir()
    images.mkdir()
    prefs_file = prefs_root / 'preferences.sqlite3'
    if already_migrated:
        with closing(PreferencesStore(prefs_file)) as prefs:
            prefs.set_setting('novel_save_format', 'txt')
            if legacy_value == '0.4':
                # This supported value was already imported under version 2.
                prefs.set_setting('download_interval', legacy_value)
        with closing(sqlite3.connect(prefs_file)) as conn:
            conn.execute('PRAGMA user_version=2')
    for _ in range(2):
        with closing(ApplicationServices(
            0, library_readonly_db=original, library_image_root=images,
            preferences_root=prefs_root, legacy_copy_root=copies,
        )) as services:
            from pixivvault_nicegui.preferences import RequestPreferences, download_interval_choices
            prefs = services.preferences
            assert prefs.get_setting('download_interval') == canonical
            assert canonical in download_interval_choices(canonical)
            gate = services._request_admission
            now = [10.0]
            gate.clock = lambda: now[0]
            gate.sleep = lambda seconds: now.__setitem__(0, now[0] + seconds)
            gate.jitter = lambda low, high: (low + high) / 2
            gate(40.0)
            gate(40.0)
            assert now[0] == pytest.approx(10.0 + float(canonical))
            gate.wait_for_saved_image(40.0)
            assert now[0] == pytest.approx(10.0 + 2 * float(canonical))
            assert RequestPreferences.from_store(prefs).interval_seconds == float(canonical)
            if already_migrated:
                assert prefs.get_setting('novel_save_format') == 'txt'
    assert original.read_bytes() == baseline


def test_v2_download_interval_backfill_never_overwrites_explicit_value(tmp_path):
    path = tmp_path / 'preferences.sqlite3'
    with closing(PreferencesStore(path)) as prefs:
        prefs.set_setting('download_interval', '0.6')
        revision = prefs.snapshot().revision
    with closing(sqlite3.connect(path)) as conn:
        conn.execute('PRAGMA user_version=2')
    with closing(PreferencesStore(path, legacy_settings={'download_interval': '5.0'})) as prefs:
        assert prefs.get_setting('download_interval') == '0.6'
        assert prefs.snapshot().revision == revision
