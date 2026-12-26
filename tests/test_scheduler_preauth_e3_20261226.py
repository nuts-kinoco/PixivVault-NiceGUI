import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest
from nicegui import Client, ui

from account_test_support import schedule_owner
from pixivvault_nicegui.favourites import FavouriteBook
from pixivvault_nicegui.following_sync import FollowingSyncStore
from pixivvault_nicegui.managed_scheduler import ManagedScheduler
from pixivvault_nicegui.ui.scheduler_view import SchedulerView
from test_v_dl_priority_20261117 import ACCOUNT, Reader, sync


@pytest.mark.asyncio
@pytest.mark.parametrize('trigger', ['none', 'startup', 'overdue'])
async def test_preauth_edit_survives_auth_and_timer_revision(tmp_path, trigger):
    following = FollowingSyncStore(tmp_path / 'following')
    (tmp_path / 'schedule').mkdir()
    ledger = ManagedScheduler(tmp_path / 'schedule')
    client = Client(ui.page('/preauth-' + trigger))
    try:
        sync(following, 5)
        book = FavouriteBook(following, scheduler=ledger)
        ledger.attach_favourites(book)
        book.set('1001', True, account_id=ACCOUNT)
        now = datetime.now(timezone.utc)
        ledger.configure(interval_hours=24, startup_check=trigger == 'startup',
                         expected_revision=ledger.snapshot().revision, now=now - timedelta(days=2),
                         account_id=schedule_owner(ledger, ACCOUNT))
        reader = NS(_verified_identity=None)
        services = NS(managed_scheduler=ledger, live_client=reader,
                      managed_schedule_runner=NS(settings_changed=lambda: None))
        with client:
            view = SchedulerView(services)
        view._load(ledger)
        view.interval.set_value('12')
        view._mark_settings_dirty()
        reader._verified_identity = ACCOUNT
        view._load(ledger)
        if trigger != 'none':
            slot = ledger._claim_due(now + timedelta(days=2), startup=trigger == 'startup')
            assert slot is not None
            ledger._complete(slot, succeeded=True)
        if trigger in ('startup', 'overdue'):
            await asyncio.sleep(7.1)
        # The periodic refresh observes the changed schedule revision.
        view._load(ledger)
        await view.save()
        assert ledger.snapshot().interval_hours == 12
        assert ledger.favourites(ACCOUNT) == ('1001',)
        view.close()
    finally:
        client.delete()
        ledger.close()
        following.close()


@pytest.mark.asyncio
async def test_first_follow_sync_after_preauth_edit(tmp_path):
    following = FollowingSyncStore(tmp_path / 'following')
    (tmp_path / 'schedule').mkdir()
    ledger = ManagedScheduler(tmp_path / 'schedule')
    client = Client(ui.page('/preauth-first-sync'))
    try:
        book = FavouriteBook(following, scheduler=ledger)
        ledger.attach_favourites(book)
        reader = NS(_verified_identity=None)
        services = NS(managed_scheduler=ledger, live_client=reader,
                      managed_schedule_runner=NS(settings_changed=lambda: None))
        with client:
            view = SchedulerView(services)
        view._load(ledger)
        view.interval.set_value('12')
        view._mark_settings_dirty()
        sync(following, 5)
        book.set('1001', True, account_id=ACCOUNT)
        reader._verified_identity = ACCOUNT
        view._load(ledger)
        await view.save()
        assert ledger.snapshot().interval_hours == 12
        assert book.ids(ACCOUNT) == ('1001',)
        view.close()
    finally:
        client.delete()
        ledger.close()
        following.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('change_before_auth', [True, False])
async def test_preauth_edit_rejects_another_edit_after_auth(tmp_path, change_before_auth):
    following = FollowingSyncStore(tmp_path / 'following')
    (tmp_path / 'schedule').mkdir()
    ledger = ManagedScheduler(tmp_path / 'schedule')
    client = Client(ui.page('/preauth-conflict'))
    try:
        sync(following, 5)
        ledger.attach_favourites(FavouriteBook(following, scheduler=ledger))
        reader = NS(_verified_identity=None)
        services = NS(managed_scheduler=ledger, live_client=reader,
                      managed_schedule_runner=NS(settings_changed=lambda: None))
        with client:
            view = SchedulerView(services)
        view._load(ledger)
        view.interval.set_value('12')
        view._mark_settings_dirty()
        if not change_before_auth:
            reader._verified_identity = ACCOUNT
            view._load(ledger)
        ledger.configure(interval_hours=6, startup_check=False,
                         expected_revision=ledger.snapshot().revision,
                         now=datetime.now(timezone.utc), account_id=schedule_owner(ledger, ACCOUNT))
        reader._verified_identity = ACCOUNT
        view._load(ledger)
        await view.save()
        assert ledger.snapshot().interval_hours == 6
        assert view._settings_dirty
        view.close()
    finally:
        client.delete()
        ledger.close()
        following.close()


@pytest.mark.asyncio
async def test_preauth_account_switch_never_copies_stars(tmp_path):
    following = FollowingSyncStore(tmp_path / 'following')
    (tmp_path / 'schedule').mkdir()
    ledger = ManagedScheduler(tmp_path / 'schedule')
    client = Client(ui.page('/preauth-account-switch'))
    try:
        sync(following, 5)
        book = FavouriteBook(following, scheduler=ledger)
        ledger.attach_favourites(book)
        book.set('1001', True, account_id=ACCOUNT)
        reader = NS(_verified_identity=None)
        services = NS(managed_scheduler=ledger, live_client=reader,
                      managed_schedule_runner=NS(settings_changed=lambda: None))
        with client:
            view = SchedulerView(services)
        view._load(ledger)
        view.interval.set_value('12')
        view._mark_settings_dirty()
        reader._verified_identity = ACCOUNT
        view._load(ledger)
        assert view.authors.value == '1001'
        class OtherReader(Reader):
            def require_identity(self):
                return '56'
        following.sync(OtherReader(5))
        book.set('1002', True, account_id='56')
        reader._verified_identity = '56'
        view._load(ledger)
        await view.save()
        assert book.ids('56') == ('1002',)
        assert ledger.snapshot().interval_hours != 12
        view.close()
    finally:
        client.delete()
        ledger.close()
        following.close()


@pytest.mark.asyncio
async def test_unreadable_stars_before_auth_still_require_reload(tmp_path, monkeypatch):
    following = FollowingSyncStore(tmp_path / 'following')
    (tmp_path / 'schedule').mkdir()
    ledger = ManagedScheduler(tmp_path / 'schedule')
    client = Client(ui.page('/preauth-unreadable'))
    try:
        sync(following, 5)
        book = FavouriteBook(following, scheduler=ledger)
        ledger.attach_favourites(book)
        book.set('1001', True, account_id=ACCOUNT)
        reader = NS(_verified_identity=None)
        services = NS(managed_scheduler=ledger, live_client=reader,
                      managed_schedule_runner=NS(settings_changed=lambda: None))
        with client:
            view = SchedulerView(services)
        original = ledger.favourites
        with monkeypatch.context() as patch:
            def unreadable(*args, **kwargs):
                raise RuntimeError('unreadable')
            patch.setattr(ledger, 'favourites', unreadable)
            view._load(ledger)
            view.interval.set_value('12')
            view._mark_settings_dirty()
        reader._verified_identity = ACCOUNT
        view._load(ledger)
        await view.save()
        assert ledger.snapshot().interval_hours != 12
        assert original(ACCOUNT) == ('1001',)
        view.close()
    finally:
        client.delete()
        ledger.close()
        following.close()
