from datetime import datetime, timezone

from pixivvault_nicegui.ui.request_status_view import retry_status_text
from pixivvault_nicegui.ui import scheduler_view
import pytest
from nicegui import Client, ui
import asyncio
from types import SimpleNamespace


@pytest.mark.asyncio
async def test_account_controls_follow_original_order(tmp_path):
    from pixivvault_nicegui.native_profile import NativeProfileStore
    from pixivvault_nicegui.preferences import PreferencesStore
    from pixivvault_nicegui.ui.native_profile_view import NativeProfileView
    from pixivvault_nicegui.ui.preferences_view import PreferencesView

    class Following:
        def deactivate(self): pass
        def build(self, **kwargs): ui.label('同期の試験')

    client = Client(ui.page('/_d2_r6'))
    try:
        with client:
            view = PreferencesView(PreferencesStore(tmp_path / 'settings'),
                native_profile=NativeProfileView(NativeProfileStore(tmp_path / 'profile')),
                following_sync=Following(), enabled_keys={'extension_bridge_enabled'})
            view.open()
            elements = list(client.elements.values())
            def position(testid):
                return next(i for i, element in enumerate(elements) if element.props.get('data-testid') == testid)
            sync = next(i for i, element in enumerate(elements) if getattr(element, 'text', None) == '同期の試験')
            assert position('native-profile-pick-cookie') < sync < position('native-profile-pick-folder')
            assert position('native-profile-pick-folder') < position('preference-extension_bridge_enabled') < position('native-gpu-section')
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_personal_ranking_unifies_tag_entry_and_local_search(tmp_path, monkeypatch):
    from nicegui import core
    from pixivvault_nicegui.ui.personal_ranking_view import PersonalRankingView
    from test_external_vault_ui import setup
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services, vault, transport, pins = setup(tmp_path)
    client = Client(ui.page('/_d2_r7'))
    view = None
    try:
        with client:
            view = PersonalRankingView(services)
            assert view.gallery.search_section.visible is False
            assert view.tag_chips in list(view.tags.parent_slot.parent.descendants())
            view.tags.set_value('sample')
            assert view.gallery.state.query == 'sample'
            view.add_tag('sample')
            assert view.selected_tags() == ('sample',)
    finally:
        if view is not None:
            view.close()
            if view._context_task is not None:
                await asyncio.gather(view._context_task, return_exceptions=True)
        client.delete()
        vault.close()
        services.close()


def test_cancelled_notices_are_grouped_with_count():
    records = [dict(phase='cancelled', attempt=1, limit=3, status=None) for _ in range(3)]
    text = retry_status_text(records, limit=None)
    assert text.count('取得または待機を中止しました') == 1
    assert '3 件' in text


def test_next_due_is_local_time_at_minute_precision():
    value = '2026-12-11T00:30:06.575179+00:00'
    expected = datetime.fromisoformat(value).astimezone().strftime('%Y-%m-%d %H:%M')
    assert scheduler_view.format_next_due(value) == expected
    assert scheduler_view.format_next_due(None) == '未設定'


@pytest.mark.asyncio
async def test_cancelled_count_in_request_status_view():
    from pixivvault_nicegui.ui.request_status_view import RequestStatusView
    records = [dict(phase='cancelled', attempt=1, limit=3, status=None, notice_id=i)
               for i in range(3)]
    client = Client(ui.page('/_d2_r9'))
    try:
        with client:
            view = RequestStatusView(SimpleNamespace(progress_snapshot=lambda: records))
            assert view.label.text.count('取得または待機を中止しました') == 1
            assert '3 件' in view.label.text
            view.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_scheduler_refresh_displays_local_next_due():
    value = '2026-12-11T00:30:06.575179+00:00'
    class Ledger:
        def snapshot(self):
            return SimpleNamespace(revision=1, interval_hours=24, startup_check=False,
                                   last_status='never', next_due_utc=value)
        def favourite_account(self): return None
        def favourites(self, account_id): return ()
        def claim_pending_notifications(self, *, owner): return ()
        def history(self): return []
    ledger = Ledger()
    services = SimpleNamespace(managed_scheduler=ledger, reconcile_managed_scheduler=lambda: None)
    client = Client(ui.page('/_d2_r10'))
    view = None
    try:
        with client:
            view = scheduler_view.SchedulerView(services)
        await view.refresh()
        assert '次回: ' + datetime.fromisoformat(value).astimezone().strftime('%Y-%m-%d %H:%M') in view.status.text
        assert '次回UTC' not in view.status.text
    finally:
        if view is not None:
            view.close()
        client.delete()
