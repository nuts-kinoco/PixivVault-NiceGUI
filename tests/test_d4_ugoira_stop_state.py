from types import SimpleNamespace

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.acquisition_stop import RemoteRateStopped
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateStorageError, ManagedNetworkStopped
from pixivvault_nicegui.ui.ugoira_view import UgoiraDownloadView


@pytest.mark.asyncio
async def test_ugoira_format_change_requires_fresh_preview():
    async def preview(wid, aid, fmt, **kwargs):
        return SimpleNamespace(saved=None, spec=dict(title='Work', author='Author', frames=[{'delay': 50}]))

    client = Client(ui.page('/_ugoira_format_change'))
    with client:
        view = UgoiraDownloadView(SimpleNamespace(preview_ugoira_save=preview), navigate=lambda _: None)
        try:
            view.work.set_value('123')
            await view.lookup()
            assert 'GIF' in view.preview.text and view.submit_button.enabled
            view.format.set_value('mp4')
            assert not view.preview.text and not view.submit_button.enabled
            assert view.selection is None and view.operation is None
            assert view.notice.text == '保存形式を変更しました。もう一度作品を確認してください'
            await view.lookup()
            assert 'MP4' in view.preview.text and view.submit_button.enabled
            assert '確認済み' in view.notice.text
        finally:
            view.close()
            client.delete()


@pytest.mark.asyncio
@pytest.mark.parametrize('error, expected', [
    (ManagedNetworkStopped(403), '選択したCookieの認証を確認'),
    (RemoteRateStopped(), '再起動が必要'),
    (ManagedNetworkGateStorageError(), '取得停止の記録を確認できません'),
])
async def test_ugoira_preview_explains_actual_stop_without_retry(error, expected):
    calls = []
    async def preview(*args, **kwargs):
        calls.append(args)
        raise error
    client = Client(ui.page('/_d4_ugoira_stop'))
    with client:
        view = UgoiraDownloadView(SimpleNamespace(preview_ugoira_save=preview), navigate=lambda _: None)
        try:
            await view.lookup()
            assert expected in view.notice.text
            assert '再試行' not in view.notice.text
            assert len(calls) == 1 and not view.submit_button.enabled
        finally:
            view.close()
            client.delete()
