"""Synthetic checks for managed bookmark download UI boundaries."""

import asyncio
from threading import Event
from types import SimpleNamespace

from nicegui import Client, ui
import pytest

from pixivvault_nicegui.bookmark_remote_adapter import RemoteBookmark
from pixivvault_nicegui.ui.managed_download_view import ManagedDownloadView
from pixivvault_nicegui.managed_network_stop_gate import (
    ManagedNetworkGateBusy, ManagedNetworkGateStorageError, ManagedNetworkStopped,
)
from pixivvault_nicegui.acquisition_stop import RemoteRateStopped
from pixivvault_nicegui.pixiv_read_client import HTTPStatusRejected


def record(index, illustration_type=0, kind="illustration"):
    return RemoteBookmark(str(index), kind, "show", f"作品 {index}", "11",
                          "架空作者", (), "https://i.pximg.net/a.jpg", "",
                          2, illustration_type, 0)


class FakeServices:
    def __init__(self, candidates):
        self.candidates = tuple(candidates)
        self.managed_downloads = object()
        self.jobs = object()
        self.accepted = []
        self.fail_refresh = False
        self.hold = None

    def download_candidates(self):
        return self.candidates

    async def refresh_bookmark_cache(self):
        if self.hold is not None:
            await self.hold.wait()
        if self.fail_refresh:
            raise RuntimeError("sensitive response")
        return (), ()

    def enqueue_managed_download(self, item, operation_id, *, owner=None):
        if item not in self.candidates:
            raise ValueError("candidate changed")
        self.accepted.append((item, operation_id))


@pytest.mark.asyncio
async def test_d3_estimate_tracks_latest_selection_without_fetching():
    services = FakeServices([record(1), record(2)])
    entered, release = Event(), Event()
    client = Client(ui.page('/_managed_d3_estimate'))
    try:
        with client:
            view = ManagedDownloadView(services)
            view.set_target_mode('bookmark')
            def labels():
                section = next((element for element in view.root.descendants()
                                if element.props.get('data-testid') == 'download-estimate'), None)
                return ([] if section is None else
                        [element.text for element in section.descendants()
                         if isinstance(element, ui.label) and element.visible])

            assert '実行前の見積り' in labels()
            calculate = view.estimate.estimator.calculate

            def delayed(selection, sources):
                if len(selection.works) == 2:
                    entered.set()
                    assert release.wait(2)
                return calculate(selection, sources)

            view.estimate.estimator.calculate = delayed
            view.select('1', True)
            view.select('2', True)
            assert await asyncio.to_thread(entered.wait, 2)
            view.select('1', False)
            assert '見積りを更新中…' in labels()
            release.set()
            async with asyncio.timeout(2):
                while '保存状態未確認 1 件' not in labels():
                    await asyncio.sleep(0.01)
            assert '新規の目安 約 0 件・約 0 枚（残りは実行時に確定）' in labels()
            assert '必要な容量の目安 不明' in labels()
            assert not any('通信回数' in label for label in labels())
            assert not services.accepted
            view.close()
    finally:
        release.set()
        client.delete()


@pytest.mark.asyncio
@pytest.mark.parametrize('error, expected', [
    (ManagedNetworkStopped(403), '選択したCookieの認証を確認'),
    (RemoteRateStopped(), '再起動が必要'),
    (ManagedNetworkGateStorageError(), '取得停止の記録を確認できません'),
])
async def test_refresh_stop_keeps_current_view_without_suggesting_update(error, expected):
    services = FakeServices([])
    calls = []
    async def stopped_refresh():
        calls.append(1)
        raise error
    services.refresh_bookmark_cache = stopped_refresh
    client = Client(ui.page('/_d4_managed_refresh_stop'))
    try:
        with client:
            view = ManagedDownloadView(services)
            assert not await view.refresh_bookmarks()
            assert expected in view.notice.text
            assert '更新してください' not in view.notice.text
            assert len(calls) == 1 and not view.records
    finally:
        client.delete()


@pytest.mark.asyncio
@pytest.mark.parametrize('error, expected', [
    (ManagedNetworkStopped(403), '選択したCookieの認証を確認'),
    (ManagedNetworkStopped(429), '取得停止中です（アクセス制限）'),
    (RemoteRateStopped(), '再起動が必要'),
    (ManagedNetworkGateStorageError(), '取得停止の記録を確認できません'),
    (ManagedNetworkGateBusy(), '少し待って'),
    (HTTPStatusRejected(403, single_work_denied=True), 'IDと接続状態を確認してください'),
    (HTTPStatusRejected(429), 'IDと接続状態を確認してください'),
    (RuntimeError('private detail'), 'IDと接続状態を確認してください'),
])
async def test_author_add_refusal_preserves_selection(error, expected):
    services = FakeServices([])
    calls = []

    def lookup(user_id):
        calls.append(user_id)
        raise error

    services.live_client = SimpleNamespace(get_author_artworks=lookup)
    client = Client(ui.page('/_managed_author_refusal'))
    try:
        with client:
            view = ManagedDownloadView(services)
            view.author_input.value = '123'
            await view._author_add_event(SimpleNamespace(args={'epoch': str(view.epoch)}))
            assert calls == ['123'] and not view.author_targets and not services.accepted
            assert view.author_add_button.enabled and not view.author_loading
            assert expected in view.author_status_label.text
            assert 'private detail' not in view.author_status_label.text
            assert ('IDと接続状態' in view.author_status_label.text) == ('IDと接続状態' in expected)
            view.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_u01_default_matches_original_followed_author_mode_without_network():
    """Original Flet unified_download_tab.py defaults to followed authors."""
    services = FakeServices([record(1)])
    client = Client(ui.page("/_managed_u01_followed_default"))
    try:
        with client:
            view = ManagedDownloadView(services)
            assert view.target_mode == "author"
            assert view.root.props["data-target-mode"] == "author"
            assert view.author_mode_button.props["data-selected"] == "true"
            assert view.bookmark_mode_button.props["data-selected"] == "false"
            assert view.author_panel.visible is True
            assert view.bookmark_panel.visible is False
            assert not services.accepted
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_cached_candidates_filter_search_selection_and_submit():
    services = FakeServices([record(i) for i in range(1, 57)]
                            + [record(60, 2), record(61, None), record(62, kind="novel")])
    client = Client(ui.page("/_managed_unit"))
    try:
        with client:
            view = ManagedDownloadView(services)
            assert len(view.records) == 56
            assert len(view._choices) == 50
            assert "50 / 56" in view.counter.text
            view.select("1", True)
            pinned = view.selected["1"]
            view.search("作品 2")
            assert view.selected["1"] is pinned
            assert len(view._choices) == 11
            view.search("")
            assert await view.submit()
            assert services.accepted[0][0] is pinned
            assert not view.selected
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_refresh_failure_keeps_cache_and_late_result_does_not_replace_view():
    services = FakeServices([record(1)])
    client = Client(ui.page("/_managed_refresh"))
    try:
        with client:
            view = ManagedDownloadView(services)
            services.fail_refresh = True
            assert not await view.refresh_bookmarks()
            assert tuple(view.records) == ("1",)
            assert "以前の一覧" in view.notice.text
            services.fail_refresh = False
            services.hold = asyncio.Event()
            task = asyncio.create_task(view.refresh_bookmarks())
            await asyncio.sleep(0)
            view.set_active(False)
            services.candidates = (record(2),)
            services.hold.set()
            assert not await task
            assert tuple(view.records) == ("1",)
            view.set_active(True)
            assert await view.refresh_bookmarks()
            assert tuple(view.records) == ("2",)
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_two_clients_isolated_and_stale_selection_rejected():
    services = FakeServices([record(1)])
    one = Client(ui.page("/_managed_one"))
    two = Client(ui.page("/_managed_two"))
    try:
        with one:
            first = ManagedDownloadView(services)
            first.select("1", True)
            old_epoch = first.epoch
            old_revision = first.selection_revision
        with two:
            second = ManagedDownloadView(services)
            assert not second.selected
            second.select("1", True)
        with one:
            first.set_active(False)
            first.set_active(True)
            assert not await first.submit(old_epoch)
            assert first.selection_revision == old_revision
            assert first.selected
            assert not first._valid(old_epoch)
            first.close()
            assert not await first.submit()
        with two:
            assert await second.submit()
            assert len(services.accepted) == 1
    finally:
        one.delete()
        two.delete()


@pytest.mark.asyncio
async def test_pinned_record_change_rejected_without_silent_replacement():
    services = FakeServices([record(1)])
    client = Client(ui.page("/_managed_pin"))
    try:
        with client:
            view = ManagedDownloadView(services)
            view.select("1", True)
            services.candidates = (record(1, 1),)
            assert not await view.submit()
            assert view.selected["1"].illustration_type == 0
            assert not services.accepted
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_stale_browser_handlers_and_selection_revision_are_rejected():
    services = FakeServices([record(1), record(2)])
    client = Client(ui.page("/_managed_events"))
    try:
        with client:
            view = ManagedDownloadView(services)
            old_session = view._render_session
            event = SimpleNamespace(args={
                "value": True, "epoch": "0", "selectionRevision": "0"})
            view.select("2", True)
            view._select_event(event, "1", old_session)
            assert "1" not in view.selected
            view.render()
            assert old_session is not view._render_session
            view._select_event(SimpleNamespace(args={
                "value": True, "epoch": "0", "selectionRevision": "1"}),
                "1", old_session)
            assert "1" not in view.selected
            view.set_active(False)
            view._more_event(SimpleNamespace(args={"epoch": "0"}), view._render_session)
            assert view.shown == 50
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_concurrent_submit_is_single_accepted_operation():
    services = FakeServices([record(1)])
    client = Client(ui.page("/_managed_double"))
    gate = asyncio.Event()
    async def slow_accepted(fn, item, operation):
        await gate.wait()
        fn(item, operation)
    try:
        with client:
            view = ManagedDownloadView(services)
            view.select("1", True)
            from pixivvault_nicegui.ui import managed_download_view as module
            original = module._accepted_call
            module._accepted_call = slow_accepted
            try:
                task = asyncio.create_task(view.submit())
                await asyncio.sleep(0)
                assert not await view.submit()
                gate.set()
                assert await task
            finally:
                module._accepted_call = original
            assert len(services.accepted) == 1
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_accepted_submit_does_not_replace_a_new_visit_notice(monkeypatch):
    services = FakeServices([record(1)])
    client = Client(ui.page("/_managed_late_submit"))
    from pixivvault_nicegui.ui import managed_download_view as module
    gate = asyncio.Event()
    async def accepted(fn, item, operation):
        await gate.wait()
        fn(item, operation)
    monkeypatch.setattr(module, "_accepted_call", accepted)
    try:
        with client:
            view = ManagedDownloadView(services)
            view.select("1", True)
            task = asyncio.create_task(view.submit())
            await asyncio.sleep(0)
            view.set_active(False)
            view.notice.set_text("new visit status")
            gate.set()
            assert await task
            assert len(services.accepted) == 1 and not view.selected
            assert view.notice.text == "new visit status"
            view.set_active(True)
            assert view.selection_count.text == "対象 0 件"
            assert not view.submit_button.enabled
    finally:
        gate.set()
        client.delete()
