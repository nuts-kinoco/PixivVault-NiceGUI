import pytest
from nicegui import Client, ui
from pixivvault_nicegui.native_profile import NativeProfileStore
from pixivvault_nicegui.ui.native_profile_view import NativeProfileView

@pytest.mark.asyncio
async def test_failed_cookie_import_keeps_unsaved_folder(tmp_path):
    store = NativeProfileStore(tmp_path / 'profile')
    folder = tmp_path / 'selected'
    folder.mkdir()
    cookie = tmp_path / 'fake-cookie.txt'
    cookie.write_text('fixture', encoding='utf-8')
    client = Client(ui.page('/_settings_cookie_failure'))
    try:
        with client:
            view = NativeProfileView(store, pick_file=lambda: cookie)
            async def fail_import(value, snapshot, *, on_saved, save_parent):
                assert save_parent == folder
                return 'storage'
            view.import_cookie = fail_import
            view.build(embedded=True)
            view.draft_parent = folder
            await view.choose_cookie()
            assert view.draft_parent == folder
    finally:
        client.delete()
        store.close()

@pytest.mark.asyncio
async def test_settings_has_one_close_action_and_conflict_only_reload(tmp_path, monkeypatch):
    from pixivvault_nicegui.preferences import PreferencesStore
    from pixivvault_nicegui.ui.preferences_view import PreferencesView

    store = PreferencesStore(tmp_path / 'preferences.sqlite3')
    client = Client(ui.page('/_settings_actions'))
    try:
        with client:
            view = PreferencesView(store, enabled_keys={'meta_backfill_enabled'})
            view.open()
            controls = {node.props.get('data-testid'): node for node in client.elements.values()}
            assert 'preferences-save' not in controls
            assert not controls['preferences-reload'].visible
            field = view.controls['meta_backfill_enabled']
            field.value = '0'
            update = store.update

            def fail(*args, **kwargs):
                raise OSError('fixture write failure')

            monkeypatch.setattr(store, 'update', fail)
            view.close_dialog()
            assert view.opened and field.value == '0'
            assert not controls['preferences-reload'].visible

            monkeypatch.setattr(store, 'update', update)
            store.set_setting('embed_auto_on_download', '0')
            view.close_dialog()
            assert view.opened and field.value == '0'
            assert controls['preferences-reload'].visible
            view.open()
            assert view.controls['meta_backfill_enabled'].value == '1'
            assert not view.reload_button.visible
            view.controls['meta_backfill_enabled'].value = '0'
            view.close_dialog()
            assert not view.opened and store.get_setting('meta_backfill_enabled') == '0'
    finally:
        client.delete()
        store.close()

@pytest.mark.asyncio
async def test_folder_selection_is_saved_without_committing_other_drafts(tmp_path):
    store = NativeProfileStore(tmp_path / 'profile')
    folder = tmp_path / 'selected'
    folder.mkdir()
    client = Client(ui.page('/_settings_folder_immediate'))
    try:
        with client:
            view = NativeProfileView(store, pick_folder=lambda: folder)
            async def activate(persist):
                return 'restart' if persist() is not None else 'save_failed'
            view.save_profile_settings = activate
            view.import_cookie = lambda *_: None
            view.open()
            view.provider_select.value = 'cpu'
            await view.choose_folder()
            assert store.snapshot().save_parent == folder
            assert store.snapshot().similarity_provider == 'auto'
            assert view.provider_select.value == 'cpu'
            assert view.snapshot == store.snapshot()
            controls = {node.props.get('data-testid'): node for node in client.elements.values()}
            assert not {'native-profile-save', 'native-profile-cancel', 'native-profile-auth-check'} & controls.keys()
            assert 'native-profile-close' in controls
    finally:
        client.delete()
        store.close()
