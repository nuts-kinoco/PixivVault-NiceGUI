"""Synthetic scheduler reopen should render durable completed history."""
from types import SimpleNamespace
import pytest
from nicegui import Client,ui
from pixivvault_nicegui.ui.scheduler_view import SchedulerView

@pytest.mark.asyncio
async def test_open_renders_existing_history_without_waiting_for_timer():
    class Ledger:
        def snapshot(self):
            return SimpleNamespace(revision=1,interval_hours=24,startup_check=False,
                last_status='never',next_due_utc=None)
        def favourite_account(self):return None
        def favourites(self, account_id):return ()
        def claim_pending_notifications(self, *, owner):return ()
        def history(self):
            return [{'status':'saved','accepted':2,'deferred':0,'finished_utc':'generated'}]
    ledger=Ledger()
    services=SimpleNamespace(managed_scheduler=None, reconcile_managed_scheduler=lambda:None)
    def initialize():
        services.managed_scheduler = ledger
        return ledger
    services.enable_managed_scheduler = initialize
    client=Client(ui.page('/generated-fixloop2-history'))
    view=None
    try:
        with client:view=SchedulerView(services)
        await view.refresh()
        assert '最終実行: 完了' in view.history_label.text
        assert '受付 2件' in view.history_label.text
        ids = {element.props.get('data-testid') for element in client.elements.values()}
        assert not {'scheduler-open', 'scheduler-refresh'} & ids
    finally:
        if view:view.close()
        client.delete()
