import pytest
from nicegui import Client, ui
from pixivvault_nicegui.ui.scheduler_view import SchedulerView
from test_w_account_separation_20261119 import A, X, resources, stars

@pytest.mark.asyncio
async def test_auth_after_global_edit_preserves_values_and_stars(tmp_path):
    with resources(tmp_path) as (_, store, ledger, reader, svc):
        client = Client(ui.page('/edit-before-confirm-regression'))
        try:
            with client:
                view = SchedulerView(svc)
            view._load(ledger)
            view.interval.set_value('6')
            store.sync(reader)
            store.set_favorite(A, X, True)
            view._load(ledger)
            assert view.interval.value == '6'
            assert view.authors.value == X
            assert A in view.account_label.text
            await view.save()
            assert ledger.snapshot().interval_hours == 6
            assert stars(store, A) == (X,)
        finally:
            view.close()
            client.delete()
