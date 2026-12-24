from types import SimpleNamespace

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopped
from pixivvault_nicegui.ui.ugoira_view import UgoiraDownloadView


@pytest.mark.asyncio
@pytest.mark.parametrize('field', ['work', 'author'])
@pytest.mark.parametrize('saved', [False, True])
async def test_changed_input_replaces_confirmation_and_clears_selection(field, saved):
    async def preview(*args, **kwargs):
        return SimpleNamespace(saved=object() if saved else None,
                               spec=dict(title='Work', author='Author', frames=[{'delay': 50}]))

    client = Client(ui.page(f'/_uc0836_{field}_{saved}'))
    with client:
        view = UgoiraDownloadView(SimpleNamespace(preview_ugoira_save=preview), navigate=lambda _: None)
        try:
            view.work.set_value('123')
            view.author.set_value('456')
            await view.lookup()
            assert view.selection is not None and view.operation is not None
            getattr(view, field).set_value('789')
            assert view.selection is None and view.operation is None
            assert not view.preview.text and not view.submit_button.enabled
            assert view.notice.text == '入力を変更しました。もう一度作品を確認してください'
        finally:
            view.close()
            client.delete()


@pytest.mark.asyncio
@pytest.mark.parametrize('field', ['work', 'author'])
async def test_changed_input_preserves_stop_notice(field):
    calls = 0

    async def preview(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ManagedNetworkStopped(403)
        return SimpleNamespace(saved=None, spec=dict(title='Work', author='Author', frames=[{'delay': 50}]))

    client = Client(ui.page(f'/_uc0836_stop_{field}'))
    with client:
        view = UgoiraDownloadView(SimpleNamespace(preview_ugoira_save=preview), navigate=lambda _: None)
        try:
            view.work.set_value('123')
            view.author.set_value('456')
            await view.lookup()
            await view.lookup()
            stop_notice = view.notice.text
            assert '取得停止中' in stop_notice and view.selection is not None
            getattr(view, field).set_value('789')
            assert view.notice.text == stop_notice
            assert view.selection is None and not view.submit_button.enabled
        finally:
            view.close()
            client.delete()
