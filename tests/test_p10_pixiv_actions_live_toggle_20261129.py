"""P10: Pixiv操作（ブクマ・フォロー）設定の再起動なし即時反映と安全性テスト。"""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.preferences import PreferencesStore
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.pixiv_action_buttons import PixivActionButtons
from pixivvault_nicegui.ui.pixiv_action_request import PixivActionRequest
from pixivvault_nicegui.ui.preferences_view import PreferencesView
from stage5_generated_shared_owner import generated_shared_scope


def _make_no_net_reader(tmp_path: Path, name: str):
    calls = []
    stop_dir = tmp_path / f'stop_{name}'
    stop_dir.mkdir(parents=True, exist_ok=True)
    cookie = stop_dir / f'{name}_cookies.txt'
    cookie.write_text(
        '# Netscape HTTP Cookie File\n'
        '.pixiv.net\tTRUE\t/\tTRUE\t4102444800\tPHPSESSID\t10001_synthetic\n',
        encoding='utf-8',
    )
    shared = generated_shared_scope(stop_dir)
    reader = shared.create_reader(
        cookie,
        transport=lambda *_args: calls.append('unexpected_network') or b'{}',
    )
    reader._verified_identity = '999999'
    return None, shared, reader, calls


def test_pixiv_actions_toggle_applies_without_restart_and_preserves_owner(tmp_path):
    prefs_dir = tmp_path / 'prefs'
    store = PreferencesStore(prefs_dir / 'preferences.sqlite3')
    store.set_setting('pixiv_actions_enabled', '0')
    store.close()

    _gate, shared, reader, calls = _make_no_net_reader(tmp_path, 'toggle')
    services = ApplicationServices(
        1,
        preferences_root=prefs_dir,
        live_client=reader,
        pixiv_actions_mode='preferences',
        shared_network_stop_scope=shared,
    )
    try:
        assert services.pixiv_actions is None

        # 0 -> 1: 再起動なしで有効化され、取得停止ゲートが接続される
        snap = services.preferences.snapshot()
        snap = services.preferences.update({'pixiv_actions_enabled': '1'}, expected_revision=snap.revision)
        services.apply_preferences(snap)
        owner = services.pixiv_actions
        assert owner is not None
        assert callable(owner._writer._post_admission)
        request = PixivActionRequest(services, lambda: True)
        assert not request.cancelled()

        # 1 -> 0: 無効化されるが、内部所有者は破棄・置換されない
        snap = services.preferences.update({'pixiv_actions_enabled': '0'}, expected_revision=snap.revision)
        services.apply_preferences(snap)
        assert services.pixiv_actions is None

        # 0 -> 1 再有効化: 同一の所有者インスタンスが復帰する（未確定台帳を失わない）
        snap = services.preferences.update({'pixiv_actions_enabled': '1'}, expected_revision=snap.revision)
        services.apply_preferences(snap)
        assert services.pixiv_actions is owner
        assert request.cancelled()

        # 再び 0 にしてから close() しても内部所有者が確実に閉じられる
        snap = services.preferences.update({'pixiv_actions_enabled': '0'}, expected_revision=snap.revision)
        services.apply_preferences(snap)
        assert services.pixiv_actions is None
        assert calls == []
    finally:
        services.close()

    assert owner._closing is True


def test_readonly_and_fixed_enabled_modes_ignore_preference_toggle(tmp_path):
    # readonly は ON にしても常に None
    ro_dir = tmp_path / 'prefs_ro'
    _g1, shared1, reader1, _ = _make_no_net_reader(tmp_path, 'ro')
    ro = ApplicationServices(
        1,
        preferences_root=ro_dir,
        live_client=reader1,
        pixiv_actions_mode='readonly',
        shared_network_stop_scope=shared1,
    )
    try:
        snap = ro.preferences.snapshot()
        snap = ro.preferences.update({'pixiv_actions_enabled': '1'}, expected_revision=snap.revision)
        ro.apply_preferences(snap)
        assert ro.pixiv_actions is None
    finally:
        ro.close()

    # enabled 固定は OFF にしても維持される
    en_dir = tmp_path / 'prefs_en'
    _g2, shared2, reader2, _ = _make_no_net_reader(tmp_path, 'en')
    en = ApplicationServices(
        1,
        preferences_root=en_dir,
        live_client=reader2,
        pixiv_actions_mode='enabled',
        shared_network_stop_scope=shared2,
    )
    try:
        owner = en.pixiv_actions
        assert owner is not None
        snap = en.preferences.snapshot()
        snap = en.preferences.update({'pixiv_actions_enabled': '0'}, expected_revision=snap.revision)
        en.apply_preferences(snap)
        assert en.pixiv_actions is owner
    finally:
        en.close()


@pytest.mark.asyncio
async def test_pixiv_action_buttons_react_immediately_to_live_toggle(tmp_path):
    prefs_dir = tmp_path / 'prefs_ui'
    store = PreferencesStore(prefs_dir / 'preferences.sqlite3')
    store.set_setting('pixiv_actions_enabled', '0')
    store.close()

    _gate, shared, reader, _ = _make_no_net_reader(tmp_path, 'ui')
    services = ApplicationServices(
        1,
        preferences_root=prefs_dir,
        live_client=reader,
        pixiv_actions_mode='preferences',
        shared_network_stop_scope=shared,
    )
    client = Client(ui.page('/_test_p10_live_toggle'))
    try:
        with client:
            controls = PixivActionButtons(services, prefix='p10-test')
            controls.bind('12345', '67890', author_name='作者A')
            assert not controls.bookmark.enabled
            assert not controls.follow.enabled

            # OFF -> ON 切替を即時反映
            from pixivvault_nicegui.ui.pixiv_action_buttons import refresh_client_pixiv_actions
            snap = services.preferences.snapshot()
            snap = services.preferences.update({'pixiv_actions_enabled': '1'}, expected_revision=snap.revision)
            services.apply_preferences(snap)
            refresh_client_pixiv_actions(services, client)
            assert controls.bookmark.enabled
            assert controls.follow.enabled

            # ON -> OFF 切替を即時反映
            snap = services.preferences.update({'pixiv_actions_enabled': '0'}, expected_revision=snap.revision)
            services.apply_preferences(snap)
            refresh_client_pixiv_actions(services, client)
            assert not controls.bookmark.enabled
            assert not controls.follow.enabled
            assert 'オフ' in controls.bookmark.props.get('data-disabled-reason', '')
            controls.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_pixiv_action_click_cancels_if_disabled_during_await(tmp_path):
    called_execute = []
    started = asyncio.Event()
    proceed = asyncio.Event()

    class SlowActions:
        cached_verified_account_id = None

        def state(self, *_args):
            return None

        def result(self, *_args):
            return None

        async def verify_account(self, *, cancelled=None):
            started.set()
            await proceed.wait()
            return '999999'

        async def execute(self, *_args, **_kwargs):
            called_execute.append(True)
            return NS(status='confirmed', remote_state=True, local_warning=False)

    actions = SlowActions()
    services = NS(closing=False, pixiv_actions=actions, pixiv_actions_mode='preferences', preferences=None)
    client = Client(ui.page('/_test_p10_cancel_await'))
    try:
        with client:
            controls = PixivActionButtons(services, prefix='p10-cancel')
            controls.bind('12345', '67890', author_name='作者A')
            token = controls.bookmark.props['data-action-token']
            task = asyncio.create_task(controls.click('bookmark', token))
            await started.wait()
            # await 途中で設定 OFF にされた
            services.pixiv_actions = None
            proceed.set()
            ok = await task
            assert ok is False
            assert called_execute == []
            controls.close()
    finally:
        client.delete()


@pytest.mark.asyncio
async def test_preferences_view_reports_immediate_application_for_pixiv_actions(tmp_path):
    store = PreferencesStore(tmp_path / 'prefs.sqlite3')
    changed = []
    client = Client(ui.page('/_test_p10_pref_view'))
    try:
        with client:
            view = PreferencesView(
                store,
                enabled_keys={'pixiv_actions_enabled'},
                pixiv_actions_mode='preferences',
                on_change=lambda snap: changed.append(snap.values['pixiv_actions_enabled']),
            )
            view.open()
            texts = [e.text for e in client.layout.descendants() if isinstance(getattr(e, 'text', None), str)]
            assert not any('次回起動' in t and 'Pixiv操作' in t for t in texts)
            view.controls['pixiv_actions_enabled'].value = '0'
            assert view.save() is True
            assert changed == ['0']
            assert '次回起動' not in view.status.text
            view.close()
    finally:
        client.delete()
        store.close()
