from contextlib import closing
from time import monotonic
from types import SimpleNamespace
import sqlite3

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.legacy.database import Database
from pixivvault_nicegui.library_repository import ReadonlyLibraryRepository
from pixivvault_nicegui.pixiv_read_client import LivePixivReadClient
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.preferences_view import PreferencesView


def legacy_fixture(root):
    source = root / 'original'
    source.mkdir()
    images = root / 'images'
    images.mkdir()
    copies = root / 'copies'
    copies.mkdir()
    original = source / 'legacy.sqlite3'
    with closing(Database(original, sandbox_root=source)) as db:
        db.set_setting('download_interval', '5.0')
        db.conn.execute('PRAGMA journal_mode=DELETE')
    return original, dict(library_readonly_db=original, library_image_root=images,
                          preferences_root=root / 'preferences', legacy_copy_root=copies)


@pytest.mark.asyncio
async def test_legacy_interval_in_actual_preferences_controls_only_when_saved(tmp_path):
    original, options = legacy_fixture(tmp_path)
    for name, kwargs, expected in [
        ('legacy', options, '5.0'),
        ('fresh', {'preferences_root': tmp_path / 'fresh'}, '0.6'),
    ]:
        client = Client(ui.page('/_d5_interval_' + name))
        try:
            with closing(ApplicationServices(0, **kwargs)) as app, client:
                view = PreferencesView(app.preferences, enabled_keys={'download_interval'})
                view.open()
                dropdown = view.controls['download_interval']
                assert dropdown.value == expected
                assert '3.0' not in dropdown.options
                assert ('5.0' in dropdown.options) == (name == 'legacy')
                if name == 'legacy':
                    dropdown.set_value('1.0')
                    view.close_dialog()
                    assert app.preferences.get_setting('download_interval') == '1.0'
        finally:
            client.delete()
    with closing(ApplicationServices(0, **options)) as reopened:
        assert reopened.preferences.get_setting('download_interval') == '1.0'


def test_unreadable_optional_legacy_settings_do_not_abort_startup(tmp_path, monkeypatch):
    original, options = legacy_fixture(tmp_path)
    contents = original.read_bytes()
    def unreadable(self, keys):
        raise sqlite3.OperationalError('fixture: read failed')
    with monkeypatch.context() as fault:
        fault.setattr(ReadonlyLibraryRepository, 'settings_values', unreadable)
        with closing(ApplicationServices(0, **options)) as app:
            assert app.preferences.get_setting('download_interval') == '0.6'
    with closing(ApplicationServices(0, **options)) as app:
        assert app.preferences.get_setting('download_interval') == '5.0'
    assert original.read_bytes() == contents


def test_migrated_interval_reaches_normal_reader_for_api_and_saved_image(tmp_path):
    _, options = legacy_fixture(tmp_path)
    token = tmp_path / 'fixture.txt'
    token.write_text('# Netscape HTTP Cookie File\nwww.pixiv.net\tFALSE\t/\tTRUE\t\tgenerated\tfixture\n',
                     encoding='ascii')
    start = monotonic()
    elapsed = [0.0]
    sent = []
    def transport(request, *_):
        sent.append(elapsed[0])
        return b'fixture'
    with LivePixivReadClient(token, transport=transport) as reader:
        # Configure the actual reader via the application's documented fixture
        # injection; only the synthetic, in-memory transport is ever called.
        fixture = SimpleNamespace(set_request_admission=reader.set_request_admission, close=lambda: None)
        with closing(ApplicationServices(0, live_client=fixture, **options)) as app:
            admission = app._request_admission
            admission.clock = lambda: start + elapsed[0]
            admission.sleep = lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds)
            admission.jitter = lambda low, high: (low + high) / 2
            reader._get('home', 'https://www.pixiv.net/', deadline=start + 30)
            reader._get('home', 'https://www.pixiv.net/', deadline=start + 30)
            reader.get_image_bytes('https://i.pximg.net/fixture/example.png')
    assert sent == pytest.approx([0.0, 5.0, 10.0])


def test_native_identity_reader_uses_installed_interval(tmp_path, monkeypatch):
    from threading import Event
    from pixivvault_nicegui.bootstrap import _wire_followup
    from pixivvault_nicegui.native_profile import NativeProfileStore
    from pixivvault_nicegui.native_startup import NativeProfileBinding

    _, options = legacy_fixture(tmp_path)
    token = tmp_path / 'fixture.txt'
    token.write_text('# Netscape HTTP Cookie File\nwww.pixiv.net\tFALSE\t/\tTRUE\t\tgenerated\tfixture\n',
                     encoding='ascii')
    seen = []
    def fixture_identity(reader):
        admission = getattr(reader, '_request_admission', None)
        seen.append(admission.interval() if admission is not None else None)
        return '123'
    monkeypatch.setattr(LivePixivReadClient, 'require_identity', fixture_identity)
    with closing(ApplicationServices(0, **options)) as app, closing(
        NativeProfileBinding(NativeProfileStore(tmp_path / 'native'))
    ) as binding:
        _wire_followup(binding, app)
        binding._verify_auth_result(token, Event())
    assert seen == [5.0]
