"""2. ブクマ・フォローの初期値有効化・保存済みオフ尊重・無効理由表示のテスト。"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

import pytest
from nicegui import Client, core, ui

from pixivvault_nicegui.models import Artwork
from pixivvault_nicegui.pixiv_read_client import LivePixivReadClient
from pixivvault_nicegui.preferences import PreferencesStore, SPEC_BY_KEY
from pixivvault_nicegui.ranking_source import RankingSource
from pixivvault_nicegui.recommendation_state import (
    EmptyRecommendationSource, RecommendationController, RecommendationGroup,
    RecommendationPreferences, RecommendationSnapshot, RecommendationWork)
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.card_context_menu import MenuEntry, build_context_menu
from pixivvault_nicegui.ui.learning_view import LearningView
from pixivvault_nicegui.ui.pixiv_action_buttons import (
    PixivActionButtons, pixiv_actions_unavailable_reason,
)
from pixivvault_nicegui.ui.ranking_view import RankingView
from pixivvault_nicegui.ui.recommend_view import RecommendView
from pixivvault_nicegui.ui.unfollowed_authors_view import UnfollowedAuthorsView
from test_ranking_source import Reader as RankingReader
from test_ranking_ui import Pin
from stage5_generated_shared_owner import generated_shared_scope


def _make_no_net_reader(tmp_path, name: str):
    calls = []
    stop_dir = tmp_path / f'stop_{name}'
    stop_dir.mkdir(parents=True, exist_ok=True)
    cookie_path = stop_dir / 'synthetic_cookies.txt'
    cookie_path.write_text(
        '# Netscape HTTP Cookie File\n'
        '.pixiv.net\tTRUE\t/\tTRUE\t4102444800\tPHPSESSID\t10001_synthetic\n',
        encoding='utf-8',
    )
    shared = generated_shared_scope(stop_dir)
    reader = shared.create_reader(
        cookie_path,
        transport=lambda *_args: calls.append('http') or b'{}',
    )
    return shared, reader, calls


class _NoNetLiveReader(LivePixivReadClient):
    """ユニットテスト用の軽量 LivePixivReadClient スタブ。"""
    def __init__(self, verified_account: str | None = '10001'):
        self._verified_identity = verified_account
        self._closed = False
        self.calls = []

    def require_identity(self):
        return self._verified_identity

    def close(self):
        self._closed = True


def test_pixiv_actions_enabled_default_is_on_and_saved_off_is_respected(tmp_path):
    assert SPEC_BY_KEY['pixiv_actions_enabled'].default == '1'

    # 1) 未保存の初期状態: preferences モードで pixiv_actions が有効になる（通信なし）
    prefs_dir = tmp_path / 'prefs_default'
    shared, reader, calls = _make_no_net_reader(tmp_path, 'default')
    services = ApplicationServices(
        1,
        preferences_root=prefs_dir,
        live_client=reader,
        pixiv_actions_mode='preferences',
        shared_network_stop_scope=shared,
    )
    try:
        assert services.preferences.get_setting('pixiv_actions_enabled') == '1'
        assert services.pixiv_actions is not None
        assert calls == []
    finally:
        services.close()

    # 2) 本人が明示的にオフ ('0') を保存していた場合: 尊重されて pixiv_actions は None
    prefs_off_dir = tmp_path / 'prefs_off'
    store = PreferencesStore(prefs_off_dir / 'preferences.sqlite3')
    store.set_setting('pixiv_actions_enabled', '0')
    store.close()

    shared_off, reader_off, calls_off = _make_no_net_reader(tmp_path, 'off')
    services_off = ApplicationServices(
        1,
        preferences_root=prefs_off_dir,
        live_client=reader_off,
        pixiv_actions_mode='preferences',
        shared_network_stop_scope=shared_off,
    )
    try:
        assert services_off.preferences.get_setting('pixiv_actions_enabled') == '0'
        assert services_off.pixiv_actions is None
        assert calls_off == []
    finally:
        services_off.close()

    # 3) readonly モードでは既定が '1' でも pixiv_actions は None のまま
    prefs_ro_dir = tmp_path / 'prefs_ro'
    shared_ro, reader_ro, calls_ro = _make_no_net_reader(tmp_path, 'ro')
    services_ro = ApplicationServices(
        1,
        preferences_root=prefs_ro_dir,
        live_client=reader_ro,
        pixiv_actions_mode='readonly',
        shared_network_stop_scope=shared_ro,
    )
    try:
        assert services_ro.pixiv_actions is None
        assert calls_ro == []
    finally:
        services_ro.close()


def test_unavailable_reason_distinguishes_causes(tmp_path):
    # readonly
    ro = NS(closing=False, pixiv_actions=None, pixiv_actions_mode='readonly',
            preferences=None, live_client=_NoNetLiveReader())
    assert '読取専用' in pixiv_actions_unavailable_reason(ro)

    # 明示オフ
    store = PreferencesStore(tmp_path / 'prefs.sqlite3')
    try:
        store.set_setting('pixiv_actions_enabled', '0')
        off = NS(closing=False, pixiv_actions=None, pixiv_actions_mode='preferences',
                 preferences=store, live_client=_NoNetLiveReader())
        assert 'オフ' in pixiv_actions_unavailable_reason(off)

        # 未接続（live_client なし）
        store.set_setting('pixiv_actions_enabled', '1')
        no_client = NS(closing=False, pixiv_actions=None, pixiv_actions_mode='preferences',
                       preferences=store, live_client=None)
        assert 'Cookie' in pixiv_actions_unavailable_reason(no_client) or '接続' in pixiv_actions_unavailable_reason(no_client)

        # オンだが操作サービスが利用できない
        unready = NS(closing=False, pixiv_actions=None, pixiv_actions_mode='preferences',
                     preferences=store, live_client=_NoNetLiveReader())
        assert pixiv_actions_unavailable_reason(unready) == 'Pixiv操作の準備ができていないため押せません。'
    finally:
        store.close()


@pytest.mark.asyncio
async def test_pixiv_action_buttons_show_disabled_reason_in_viewer_and_cards(tmp_path):
    store = PreferencesStore(tmp_path / 'prefs.sqlite3')
    store.set_setting('pixiv_actions_enabled', '0')
    services = NS(
        closing=False,
        pixiv_actions=None,
        pixiv_actions_mode='preferences',
        preferences=store,
        live_client=_NoNetLiveReader(),
    )
    client = Client(ui.page('/_test_action_btn_reason'))
    try:
        with client:
            controls = PixivActionButtons(services, prefix='test-viewer')
            controls.bind('12345', '67890', author_name='作者A')
            assert not controls.bookmark.enabled
            assert not controls.follow.enabled
            assert 'オフ' in controls.bookmark.props.get('data-disabled-reason', '')
            assert 'オフ' in controls.bookmark.props.get('title', '')
            assert 'オフ' in controls.follow.props.get('data-disabled-reason', '')
            assert 'オフ' in controls.follow.props.get('title', '')
            controls.close()
    finally:
        client.delete()
        store.close()


@pytest.mark.asyncio
async def test_ranking_and_recommend_context_menus_expose_disabled_reason(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = ApplicationServices(1)
    reader = RankingReader()
    services.ranking_source = RankingSource(reader)
    services.acquire_ranking_images = lambda records: Pin(records)
    prefs = RecommendationPreferences(tmp_path / 'rec_prefs')
    work = RecommendationWork('555', '作品555', '777', '作者777', tags=('風景',))
    services.recommendations = RecommendationController(EmptyRecommendationSource(), prefs)
    services.recommendations.refresh()

    client = Client(ui.page('/_test_ctx_disabled_reason'))
    try:
        with client:
            # ランキング右クリック
            ranking = RankingView(services)
            ranking.set_active(True)
            for _ in range(5):
                await asyncio.sleep(0)
            await ranking.load()
            card = ranking.gallery.cards['123']
            bm = next(item for item in card.data['menu'] if item['key'] == 'bookmark')
            assert bm['enabled'] is False
            assert bm.get('disabled_reason')
            ranking.close()

            # おすすめ右クリック（card_context_menu 経由）
            rec = RecommendView(services)
            _, entries = rec._card_menu_entries('certain', work, 0, {'writable': True})
            bm_entry = next(e for e in entries if e.key == 'bookmark')
            follow_entry = next(e for e in entries if e.key == 'follow')
            assert bm_entry.enabled is False and bm_entry.disabled_reason
            assert follow_entry.enabled is False and follow_entry.disabled_reason
            _, menu_items = build_context_menu(entries, testid='test-rec-menu')
            assert menu_items['bookmark'].props.get('data-disabled-reason') == bm_entry.disabled_reason
            assert menu_items['bookmark'].props.get('title') == bm_entry.disabled_reason
            assert menu_items['follow'].props.get('data-disabled-reason') == follow_entry.disabled_reason
            rec.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_learning_bookmark_button_explains_why_disabled(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'loop', asyncio.get_running_loop())
    services = ApplicationServices(1, learning_sandbox=tmp_path / 'learning')
    client = Client(ui.page('/_test_learning_bm_reason'))
    try:
        with client:
            view = LearningView(services)
            view.active = True
            view.state.ready = True
            view._update_buttons()
            assert not view.bookmark_button.enabled
            assert '読取専用' in view.bookmark_tip.text
            assert '読取専用' in view.bookmark_button.props.get('data-disabled-reason', '')
            assert '読取専用' in view.bookmark_button.props.get('title', '')
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.asyncio
async def test_unfollowed_authors_view_shows_reason_when_actions_unavailable(tmp_path):
    store = PreferencesStore(tmp_path / 'prefs.sqlite3')
    store.set_setting('pixiv_actions_enabled', '0')
    services = NS(
        closing=False,
        pixiv_actions=None,
        pixiv_actions_mode='preferences',
        preferences=store,
        live_client=_NoNetLiveReader(),
    )
    client = Client(ui.page('/_test_unfollowed_reason'))
    try:
        with client:
            view = UnfollowedAuthorsView(services)
            view.show()
            assert view.actions_hint.visible
            assert 'オフ' in view.actions_hint.text
            view.close()
    finally:
        client.delete()
        store.close()
