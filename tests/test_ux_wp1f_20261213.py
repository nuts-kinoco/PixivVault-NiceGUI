import asyncio
from types import SimpleNamespace

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.preferences import PreferencesStore, SPEC_BY_KEY
from pixivvault_nicegui.ui.preferences_view import PreferencesView
from pixivvault_nicegui.ui.viewer_backup_view import ViewerBackupView


@pytest.mark.asyncio
async def test_backup_loading_and_empty_are_distinct():
    gate = asyncio.Event()

    async def rows():
        await gate.wait()
        return (), ()

    client = Client(ui.page('/_wp1f_backup'))
    try:
        with client:
            view = ViewerBackupView(SimpleNamespace(recent_viewer_backups=rows))
            view.active = True
            task = asyncio.create_task(view.refresh())
            await asyncio.sleep(0)
            assert view.status.text == 'バックアップ一覧を読み込んでいます…'
            gate.set()
            await task
            assert view.status.text == 'まだバックアップ済みの作者がありません。'
            view.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_backup_drops_stale_tiles_if_refresh_on_return_fails(monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    rows = [{'author_id': '91', 'author_name': 'Artist', 'thumbnail': '', 'manifest': 'receipt'}]
    opened = []

    async def load():
        if not rows:
            raise OSError('fixture read failure')
        return tuple(rows), ()

    async def open_backup(manifest):
        opened.append(manifest)

    client = Client(ui.page('/_backup_return_failure'))
    try:
        with client:
            view = ViewerBackupView(SimpleNamespace(recent_viewer_backups=load, desktop=object(),
                                                    open_viewer_backup=open_backup))
            listener = next(item.handler for item in view.grid._event_listeners.values())

            def tile_event():
                return SimpleNamespace(args={'author_id': '91', 'revision': view.grid.props['revision']})

            view.active = True
            await view.refresh()
            stale_event = tile_event()
            await listener(stale_event)
            assert opened == ['receipt']
            rows.clear()
            view.set_active(False)
            view.set_active(True)
            async with asyncio.timeout(2):
                while view.status.text != '直近バックアップ履歴を確認できません。':
                    await asyncio.sleep(0.01)
            await listener(stale_event)
            assert opened == ['receipt']
            assert not view.grid.props['tiles']
            view.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_preferences_labels_and_clear_button(tmp_path):
    assert SPEC_BY_KEY['nana7mi_shaft_refresh_interval_hours'].label == '借用アカウント自動更新間隔'
    client = Client(ui.page('/_wp1f_preferences'))
    try:
        with client:
            view = PreferencesView(PreferencesStore(tmp_path / 'prefs.sqlite3'),
                                   enabled_keys={'external_viewer_path'})
            view.open()
            control = view.controls['external_viewer_path']
            assert not view.external_viewer_clear_button.enabled
            control.set_value('C:/sample/viewer.exe')
            assert view.external_viewer_clear_button.enabled
            control.set_value('')
            assert not view.external_viewer_clear_button.enabled
            view.close_dialog()
    finally:
        client.delete()
