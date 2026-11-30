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
