from types import SimpleNamespace

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.acquisition_stop import RemoteRateStopped
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateStorageError, ManagedNetworkStopped
from pixivvault_nicegui.ui.ugoira_view import UgoiraDownloadView


@pytest.mark.asyncio
@pytest.mark.parametrize('error, expected', [
    (ManagedNetworkStopped(403), 'アプリから解除できません'),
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
