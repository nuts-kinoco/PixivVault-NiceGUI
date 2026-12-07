"""REQUEST41 empty rows through the NiceGUI element tree, without a browser."""

from types import SimpleNamespace

import pytest
from nicegui import Client, ui

from pixivvault_nicegui.following_sync import FollowingSyncStore
from pixivvault_nicegui.recommendation_state import (
    CombinedRecommendationSource, DiscoveryRecommendationSource, RecommendationController,
    RecommendationPreferences, RecommendationSnapshot,
)
from pixivvault_nicegui.services import ApplicationServices
from pixivvault_nicegui.ui.library_view import LibraryView
from pixivvault_nicegui.ui.unified_download_view import UnifiedDownloadView
from test_x_ctx_recommend_20261118 import open_view


@pytest.mark.parametrize('size', ['1280x800', '1920x1080'])
@pytest.mark.parametrize('dark', [True, False], ids=['dark', 'light'])
async def test_u_s08_library_empty_guidance(size, dark):
    services = ApplicationServices(0)
    client = Client(ui.page(f'/_request45_library_{size}_{dark}'))
    try:
        with client:
            ui.dark_mode(dark)
            view = LibraryView(services)
            assert view.empty.visible
            assert 'ダウンロードタブから作品を保存すると、ここに作者ごとに並びます。' in view.empty.text
    finally:
        client.delete()
        services.close()


@pytest.mark.parametrize('dark', [True, False], ids=['1920x1080-dark', '1920x1080-light'])
async def test_u_s10_recommendation_empty_then_read_failure(tmp_path, dark):
    services = ApplicationServices(0)
    discovery = SimpleNamespace(recommendation_snapshot=lambda: dict(
        works=(), superlike_ids=frozenset(), judged_ids=frozenset()))
    source = DiscoveryRecommendationSource(discovery)
    if dark:
        # A readable frozen DB with no carryover rows is also a fresh shelf.
        legacy = SimpleNamespace(load=lambda: RecommendationSnapshot(
            unavailable=('certain', 'boosted', 'trend', 'trend_added')))
        source = CombinedRecommendationSource(legacy, source)
    services.recommendations = RecommendationController(source,
        RecommendationPreferences(tmp_path / 'prefs'), acquisition=object(), trend_provider=lambda: ())
    client = Client(ui.page(f'/_request45_recommend_{dark}'))
    try:
        with client:
            ui.dark_mode(dark)
            view = await open_view(services, on_navigate_to_learning=lambda: None)
            assert any(getattr(node, 'text', '') == 'おすすめの材料がまだありません'
                       for node in view.body.descendants())
            assert any(node.props.get('data-testid') == 'recommend-go-learning'
                       for node in view.body.descendants())
            assert '確認できない' not in view.notice.text

            def failed():
                raise OSError('synthetic local read failure')

            discovery.recommendation_snapshot = failed
            await view.refresh()
            assert '確認できません' in view.notice.text
            view.close()
    finally:
        client.delete()
        services.close()


@pytest.mark.parametrize('dark', [True, False], ids=['1920x1080-dark', '1920x1080-light'])
async def test_u_s01_download_distinguishes_synced_zero(tmp_path, dark):
    services = ApplicationServices(0)
    services.following_sync = FollowingSyncStore(tmp_path / 'following')
    client = Client(ui.page(f'/_request45_download_{dark}'))
    try:
        with client:
            ui.dark_mode(dark)
            view = UnifiedDownloadView(services)
            await view.reload()
            assert 'まだ取り込まれていません' in view._empty_author_row.text
            services.following_sync.sync(SimpleNamespace(require_identity=lambda: '99',
                get_following_users_detailed=lambda *_: ()))
            await view.reload()
            assert view.count_label.text == '0 / 0 人'
            assert view._empty_author_row is None
            def fail_snapshot():
                raise OSError('synthetic snapshot failure')
            services.unified_download_author_snapshot = fail_snapshot
            assert await view.reload() is False
            assert '読み込' in view.count_label.text
            assert view._empty_author_row is None
            view.close()
    finally:
        client.delete()
        services.close()
