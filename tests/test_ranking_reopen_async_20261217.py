import asyncio
import threading
import time
from types import SimpleNamespace

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkStopGate, _display_stop_turn
from pixivvault_nicegui.ranking_source import RankingPage, RankingSource
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.network_stop_message import stop_message
from pixivvault_nicegui.ui.ranking_view import RankingView


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['clear', 'blocked', 'stale'])
async def test_reopen_does_not_block_on_display_turn(tmp_path, monkeypatch, outcome):
    gate = ManagedNetworkStopGate(tmp_path / 'stop.sqlite')
    if outcome == 'blocked':
        gate.trip(403)
    services = ApplicationServices(1)
    services.ranking_source = RankingSource(SimpleNamespace())
    services.managed_network_stop = SimpleNamespace(gate=gate)
    services._pixiv_actions_stop_scopes = ()
    client = Client(ui.page('/_ranking_reopen_' + outcome))
    held, release = threading.Event(), threading.Event()

    def hold_display():
        with _display_stop_turn():
            held.set()
            release.wait(10)

    worker = threading.Thread(target=hold_display)
    view = None
    try:
        with client:
            view = RankingView(services)
            monkeypatch.setattr(view, '_schedule_hidden_refresh', lambda: None)
            view.active = True
            view.page = RankingPage(view.query(), 1, (), False, 'fixture page')
            previous = stop_message('network_stopped', 429)
            view._remember_ranking_stop(previous)
            view._sync_ranking_stop()
            worker.start()
            assert await asyncio.to_thread(held.wait, 5)
            start = time.monotonic()
            view.set_active(False)
            view.set_active(True)
            assert time.monotonic() - start < 0.2
            task = view._stop_observation_task
            await asyncio.sleep(0.05)
            assert not task.done()
            assert not view.fetch_button.enabled and not view.gallery.more_button.enabled
            if outcome == 'stale':
                view.set_active(False)
            release.set()
            await asyncio.wait_for(task, 5)
            if outcome == 'clear':
                assert view._ranking_stop_notice is None
                assert view.fetch_button.enabled and view.gallery.more_button.enabled
            elif outcome == 'blocked':
                assert view._ranking_stop_notice == stop_message('network_stopped', 403)
                assert view._ranking_stop_notice in view.notice.text
                assert not view.fetch_button.enabled and not view.gallery.more_button.enabled
            else:
                assert view._ranking_stop_notice == previous
                assert not view.fetch_button.enabled and not view.gallery.more_button.enabled
    finally:
        release.set()
        if worker.ident is not None:
            worker.join(timeout=5)
        if view is not None:
            view.close()
        client.delete()
        services.close()
