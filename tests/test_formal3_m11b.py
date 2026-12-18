from datetime import datetime
from types import SimpleNamespace

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.ui.scheduler_view import SchedulerView


@pytest.mark.asyncio
@pytest.mark.parametrize(('stamp', 'status', 'expected'), [
    ('2026-03-04T12:34:56+00:00', 'saved',
     datetime.fromisoformat('2026-03-04T12:34:56+00:00').astimezone().strftime('%Y-%m-%d %H:%M')),
    (None, 'running', '実行中'),
    (None, 'saved', '完了日時なし'),
    ('invalid', 'saved', '確認できません'),
])
async def test_scheduler_history_formats_finished_time(stamp, status, expected):
    class Ledger:
        def snapshot(self):
            return SimpleNamespace(revision=1, interval_hours=24, startup_check=False,
                                   last_status='never', next_due_utc=None)
        def favourite_account(self): return None
        def favourites(self, account_id): return ()
        def claim_pending_notifications(self, *, owner): return ()
        def history(self):
            return [{'status': status, 'accepted': 2, 'deferred': 0, 'finished_utc': stamp}]

    ledger = Ledger()
    services = SimpleNamespace(managed_scheduler=ledger, reconcile_managed_scheduler=lambda: None,
                               enable_managed_scheduler=lambda: ledger)
    client = Client(ui.page('/formal3-m11b'))
    view = None
    try:
        with client:
            view = SchedulerView(services)
        await view.refresh()
        assert view.history_label.text.endswith(expected)
    finally:
        if view:
            view.close()
        client.delete()
