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
            async def fail_import(value, snapshot):
                return 'storage'
            view.import_cookie = fail_import
            view.build(embedded=True)
            view.draft_parent = folder
            await view.choose_cookie()
            assert view.draft_parent == folder
    finally:
        client.delete()
        store.close()
