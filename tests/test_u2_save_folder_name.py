from nicegui import Client, ui
from pixivvault_nicegui.native_profile import NativeProfileStore
from pixivvault_nicegui.native_startup import NativeProfileBinding
from pixivvault_nicegui.ui.preferences_view import UNAVAILABLE_REASONS


def test_settings_and_guidance_use_original_folder_name(tmp_path):
    store = NativeProfileStore(tmp_path / 'profile')
    binding = NativeProfileBinding(store)
    client = Client(ui.page('/folder-name-regression'))
    try:
        with client:
            view = binding.create_view(allow_auth=False)
            view.open()
            labels = {getattr(node, 'text', '') for node in view.dialog.descendants()}
        assert '保存フォルダーの設定' in labels
        assert '保存フォルダーの設定' in UNAVAILABLE_REASONS['extension_bridge_enabled']
    finally:
        client.delete()
        binding.close()
        store.close()
