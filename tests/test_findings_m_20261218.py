import asyncio
import ctypes
import sys
from types import SimpleNamespace

from nicegui import Client, ui
import pytest

from pixivvault_nicegui import bootstrap
from pixivvault_nicegui.author_download import AuthorTarget
from pixivvault_nicegui.external_vault import VaultError
from pixivvault_nicegui.managed_network_stop_gate import ManagedNetworkGateBusy
from pixivvault_nicegui.premium_gate import ATTEMPT_STATE_UNAVAILABLE
from pixivvault_nicegui.ranking_source import RankingPage, RankingSource
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.managed_download_view import ManagedDownloadView
from pixivvault_nicegui.ui.network_stop_message import stop_message
from pixivvault_nicegui.ui.premium_gate_view import PremiumGateDialog, SETUP_REQUIREMENTS
from pixivvault_nicegui.ui.ranking_view import RankingView
from pixivvault_nicegui.ui.unified_download_view import UnifiedDownloadView

from test_library_view import library
from test_managed_download_view import FakeServices, record
from test_premium_authorization import Protection, TEST_PASSWORD, create, enable


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['bookmarks', 'authors', 'queue'])
async def test_direct_lookup_button_and_stale_click_follow_the_running_operation(monkeypatch, operation):
    services = FakeServices([record(1)])
    client = Client(ui.page('/_finding_m_direct_lookup'))
    entered, release = asyncio.Event(), asyncio.Event()
    lookup_ids = []

    async def paused(*args, **kwargs):
        entered.set()
        await release.wait()
        if operation == 'queue':
            return None
        raise OSError('fixture operation failed')

    async def lookup(work_id, **kwargs):
        lookup_ids.append(work_id)
        return record(int(work_id))

    services.lookup_managed_work_id = lookup
    services.remember_managed_work_id = lambda *args: None
    task = None
    try:
        with client:
            view = ManagedDownloadView(services)
            view.set_target_mode('bookmark')
            view.direct_input.set_value('2')
            assert view.direct_button.enabled
            if operation == 'bookmarks':
                monkeypatch.setattr(services, 'refresh_bookmark_cache', paused)
                action = view.refresh_bookmarks
            elif operation == 'authors':
                view.author_targets = (AuthorTarget('11', 'fixture author', 'id'),)
                services.snapshot_author_saved_works = paused
                action = view.fetch_author_differences
            else:
                view.select('1', True)
                monkeypatch.setattr(view, '_enqueue_accepted', paused)
                action = view.submit
            task = asyncio.create_task(action())
            await asyncio.wait_for(entered.wait(), 2)
            assert not view.direct_button.enabled
            event = SimpleNamespace(args={'epoch': str(view.epoch)})
            await view._lookup_event(event)
            assert '処理中' in view.notice.text and not lookup_ids
            release.set()
            await asyncio.wait_for(task, 2)
            assert view.direct_button.enabled
            await view._lookup_event(event)
            assert lookup_ids == ['2'] and '2' in view.records
            assert '作品を確認しました' in view.notice.text
    finally:
        release.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        client.delete()


@pytest.mark.asyncio
@pytest.mark.parametrize('stay_active', [True, False])
async def test_ranking_reobserves_busy_stop_only_in_the_same_visible_epoch(monkeypatch, stay_active):
    services = ApplicationServices(1)
    services.ranking_source = RankingSource(SimpleNamespace())
    client = Client(ui.page('/_finding_m_ranking'))
    observations = []

    def snapshot():
        observations.append('read')
        if len(observations) == 1:
            raise ManagedNetworkGateBusy('fixture contention')
        return SimpleNamespace(blocked=False, status_code=None)

    services.managed_network_stop = SimpleNamespace(gate=SimpleNamespace(snapshot=snapshot))
    view = None
    try:
        with client:
            view = RankingView(services)
            monkeypatch.setattr(view, '_schedule_hidden_refresh', lambda: None)
            view.page = RankingPage(view.query(), 1, (), False, 'fixture page')
            view._remember_ranking_stop(stop_message('network_stopped', 429))
            view._sync_ranking_stop()
            view.set_active(False)
            view.set_active(True)
            task = view._stop_observation_task
            for _ in range(100):
                if observations:
                    break
                await asyncio.sleep(0.001)
            assert len(observations) == 1 and not view.fetch_button.enabled
            if not stay_active:
                view.set_active(False)
            await asyncio.wait_for(task, 2)
            assert len(observations) == (2 if stay_active else 1)
            assert view.fetch_button.enabled is stay_active
            assert view.gallery.more_button.enabled is stay_active
            assert view._auto_task is None
    finally:
        if view is not None:
            view.close()
        client.delete()
        services.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(('mode', 'confirmation'), [('followed', 'ledger'), ('bookmark', 'event')])
async def test_download_band_waits_for_a_confirmed_outcome(monkeypatch, mode, confirmation):
    services = ApplicationServices(1)
    client = Client(ui.page('/_finding_m_download_outcome'))
    handle = SimpleNamespace(run_id='fixture-run', account_id='1')
    active = handle
    terminal = None
    reloads = []

    def read_run(run_id):
        assert run_id == handle.run_id
        if terminal is None:
            raise OSError('fixture ledger read failed')
        return SimpleNamespace(state=terminal, error_code='')

    view = None
    try:
        with client, monkeypatch.context() as patch:
            view = UnifiedDownloadView(services)
            view.mode = mode
            view.progress.kind = 'bookmarks' if mode == 'bookmark' else 'authors'
            patch.setattr(view, '_run_view_account', lambda: handle.account_id)
            patch.setattr(view, '_schedule_reload', lambda **kw: reloads.append(kw))
            patch.setattr(services, 'batch_runs', SimpleNamespace(
                active_run=lambda _: active, status=lambda _: ('running', ''),
                resumable_run=lambda _: None, ledger=SimpleNamespace(run=read_run),
            ))
            view._displayed_handle = handle
            view.sync_engine()
            assert view.band_state == 'running'
            active = None
            view.tick()
            assert view.band_state == 'unconfirmed'
            assert '結果を確認できていません' in view.band_status.text and not view.bar.visible
            view.tick()
            assert len(reloads) == 1 and view.band_state == 'unconfirmed'
            if confirmation == 'event':
                view._events.put({'event': 'run_end', 'handle': handle, 'outcome': 'stopped'})
            else:
                terminal = 'stopped'
            view.tick()
            assert view.band_state == 'stopped' and '停止しました' in view.band_status.text
    finally:
        if view is not None:
            view.close()
        client.delete()
        services.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['malformed', 'unreadable'])
async def test_premium_attempt_record_failure_stays_closed_without_a_countdown(tmp_path, monkeypatch, fault):
    now = [1000]
    vault, gate, transport = create(tmp_path / 'vault', Protection(), now)
    client = Client(ui.page('/_finding_m_attempts'))
    dialog = None
    try:
        if fault == 'malformed':
            vault.root.mkdir(exist_ok=True)
            (vault.root / 'premium-attempts.json').write_bytes(b'{invalid')
        else:
            path = gate._path

            def unreadable(name):
                if name == 'attempts.json':
                    raise PermissionError('fixture read denied')
                return path(name)

            monkeypatch.setattr(gate, '_path', unreadable)
        with client:
            dialog = PremiumGateDialog(gate, default_uid_path=tmp_path / 'missing.txt')
            for _ in range(2):
                await dialog.request_enable()
                assert '試行記録を確認できません' in dialog.notice.text
                assert dialog._notice_wait_task is None and not dialog.password_dialog.value
                assert not gate.status()['enabled']
                now[0] += 901
            with pytest.raises(VaultError, match=ATTEMPT_STATE_UNAVAILABLE):
                gate.authenticate(TEST_PASSWORD)
            assert not transport.calls
    finally:
        if dialog is not None:
            dialog.close()
        client.delete()
        gate.close()
        vault.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('save_fails', [False, True])
async def test_premium_off_reports_unconfirmed_connection_separately(tmp_path, monkeypatch, save_fails):
    vault, gate, transport = create(tmp_path / 'vault', Protection(), [1000])
    client = Client(ui.page('/_finding_m_premium_off'))
    dialog = None
    try:
        enable(gate, True)
        gate.initialize_vault('1', 'fixture-signing-key')

        def failed(*args):
            raise OSError('fixture I/O failure')

        with client, monkeypatch.context() as patch:
            patch.setattr(transport, 'clear_pending', failed, raising=False)
            if save_fails:
                patch.setattr(gate, '_write_protected', failed)
            dialog = PremiumGateDialog(gate, default_uid_path=tmp_path / 'missing.txt')
            await dialog.request_disable()
            assert '借用接続の終了を確認できません' in dialog.notice.text
            assert ('設定を保存できません' in dialog.notice.text) is save_fails
            assert not gate.status()['enabled'] and not vault.status()['open']
            assert (vault.root / 'premium-activation-state').read_bytes() == b'off\n'
            if not save_fails:
                assert gate._read_protected('activation.dpapi')['enabled'] is False
            assert not transport.calls
    finally:
        if dialog is not None:
            dialog.close()
        client.delete()
        gate.close()
        vault.close()


@pytest.mark.asyncio
async def test_first_premium_setup_shows_its_requirements_once(tmp_path, monkeypatch):
    vault, gate, transport = create(tmp_path / 'vault', Protection(), [1000])
    client = Client(ui.page('/_finding_m_setup'))
    dialog = None
    try:
        with client:
            dialog = PremiumGateDialog(gate, default_uid_path=tmp_path / 'missing.txt')
            steps = []

            async def submit_once_then_cancel():
                steps.append((dialog.setup_note.visible, dialog.dialog_error.text))
                dialog.password.set_value(TEST_PASSWORD)
                return len(steps) == 1

            monkeypatch.setattr(dialog, '_wait_password', submit_once_then_cancel)
            await dialog.request_enable()
            assert steps == [(True, ''), (False, SETUP_REQUIREMENTS)]
            assert not gate.status()['enabled'] and not vault.status()['initialized']
            assert not transport.calls
    finally:
        if dialog is not None:
            dialog.close()
        client.delete()
        gate.close()
        vault.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('remote', [False, True, 'overlay'])
async def test_library_provider_failure_keeps_previous_cards_state_and_viewer(library, monkeypatch, remote):
    view, services, client = library
    with client:
        view.open_author('demo-author-01')
        view.open_page('demo-0060', 0)
        view._image_loaded(SimpleNamespace(args=view._image_url))
        assert view.viewer.is_open
        old = (view.state, view._viewer_state, view._image_provider, view._rendered_source)
        old_pages = dict(view.page_cards)
        closed = []
        acquire_local = services.acquire_library_images

        def fail(*args):
            raise OSError('fixture image provider failed')

        def new_local():
            pin = acquire_local()
            close = pin.close

            def observe_close():
                closed.append(pin)
                close()

            monkeypatch.setattr(pin, 'close', observe_close)
            return pin

        with monkeypatch.context() as patch:
            if remote == 'overlay':
                patch.setattr(services, 'acquire_library_images', new_local)
                patch.setattr(services, 'library_sparse_snapshot', fail)
            elif remote:
                patch.setattr(view, 'search_scope', 'pixiv')
                patch.setattr(view, '_pixiv_records', (record(1),))
                patch.setattr(services, 'acquire_library_images', new_local)
                patch.setattr(services, 'acquire_recommendation_images', fail)
            else:
                patch.setattr(services, 'acquire_library_images', fail)
            view.reload()
            assert old == (view.state, view._viewer_state, view._image_provider, view._rendered_source)
            assert view.viewer.is_open
            assert old_pages == view.page_cards
            assert view.error_row.visible and view.refresh_error and not view.load_error
            assert len(closed) == int(bool(remote)) and view._image_provider not in closed
        view.reload()
        assert not view.error_row.visible and view.state is not old[0]


@pytest.mark.asyncio
async def test_library_provider_failure_does_not_clear_an_existing_load_error(library, monkeypatch):
    view, services, client = library

    def fail():
        raise OSError('fixture read failed')

    with client:
        with monkeypatch.context() as patch:
            patch.setattr(services, 'library_snapshot', fail)
            view.reload()
        assert view.load_error and not view.author_cards
        with monkeypatch.context() as patch:
            patch.setattr(services, 'acquire_library_images', fail)
            view.reload()
        assert view.load_error and view.error_row.visible and not view.authors_panel.visible
        view.reload()
        assert not view.load_error and view.authors_panel.visible and view.author_cards


@pytest.mark.parametrize('profile', ['relative-fixture-profile', None])
def test_invalid_implicit_exe_profile_uses_fixed_native_message(monkeypatch, profile):
    messages = []
    monkeypatch.setattr(sys, 'argv', ['PixivVault.exe'])
    monkeypatch.setattr(sys, 'platform', 'win32')
    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    if profile is None:
        monkeypatch.delenv('PIXIVVAULT_PROFILE_ROOT', raising=False)
        monkeypatch.delenv('LOCALAPPDATA', raising=False)
    else:
        monkeypatch.setenv('PIXIVVAULT_PROFILE_ROOT', profile)
    monkeypatch.setattr(ctypes, 'windll', SimpleNamespace(user32=SimpleNamespace(
        MessageBoxW=lambda *args: messages.append(args))), raising=False)
    assert bootstrap.main() == 2
    expected = ('起動設定の保存先を確認できません。' if profile is None
                else '起動設定の保存先には絶対パスが必要です。')
    assert messages == [(None, expected, 'PixivVault の起動設定', 0x10)]
