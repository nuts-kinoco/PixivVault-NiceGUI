from threading import RLock
from types import SimpleNamespace as NS

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.desktop_integration import DesktopActionRejected
from pixivvault_nicegui.saved_folders import open_saved_folder, saved_folder_choices
from pixivvault_nicegui.ui.saved_folder_button import SavedFolderButton


@pytest.mark.asyncio
async def test_shared_folder_opens_directly_and_revalidates_every_owner(tmp_path):
    launches = []
    services = NS(closing=False, closed=False, _close_lock=RLock(),
                  managed_downloads=NS(root=tmp_path), novel_jobs=NS(root=tmp_path),
                  desktop=NS(launcher=object(), open_saved=launches.append))
    services.saved_folder_choices = lambda: saved_folder_choices(services)

    async def open_choice(choice, *, is_current):
        return await open_saved_folder(services, choice, is_current=is_current)

    services.open_saved_folder = open_choice
    client = Client(ui.page('/_shared_saved_folder'))
    try:
        with client:
            view = SavedFolderButton(services)
            stale_choice = view.choices[0]
            await view._clicked(NS(client=client, args={'token': view.token}))
            assert launches == [tmp_path] and not view.menu.value

            services.novel_jobs = NS(root=tmp_path)
            with pytest.raises(DesktopActionRejected):
                await open_saved_folder(services, stale_choice)
            assert launches == [tmp_path]

            services.novel_jobs.root = tmp_path / 'another'
            view.refresh()
            await view._clicked(NS(client=client, args={'token': view.token}))
            assert view.menu.value and launches == [tmp_path]
    finally:
        client.delete()
