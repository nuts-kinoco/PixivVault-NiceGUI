"""原版の作者一覧・作者全ページ・タブ内ビューアを保つ合成ライブラリ。"""

from __future__ import annotations

import asyncio
import inspect
import json
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from logging import getLogger
from time import monotonic
from uuid import uuid4
from ..crash_evidence import record_library_cards, record_startup_phase
from .view_lifetime import register_view_cleanup, save_generation_retired

from nicegui import ui

from .action_controls import control_tooltip, notify_action, retry_button, secondary_button
from .management_dialog import focus_region

from ..bookmark_state import BOOKMARK_TIMEOUT_MESSAGE, BookmarkState, observe_bookmark_refresh
from ..bookmark_remote_adapter import positive_id
from ..desktop_integration import ExternalViewerError
from ..library_filters import LibraryFilters, normalize_tag
from ..library_media_registry import PinnedLibraryImages
from ..library_models import AuthorSummary, LibrarySnapshot, LibraryWork, PageRef
from ..library_state import LibraryState
from ..preferences import PreferencesError
from ..services import ApplicationServices
from ..state import GalleryState
from ..viewer_metadata import author_browse_available, pixiv_url
from .bookmark_view import BookmarkView, add_library_card_titles
from .card_grid import CardGrid, MoreCell
from .card_size_control import labeled_size_buttons, update_size_buttons
from .grid_layout import MAX_COLUMNS
from .display_time import format_local_date_or_time
from .viewer_controller import ViewerController


# Material image outline, matching the original Flet IMAGE_OUTLINED fallback.
_IMAGE_OUTLINE = 'M21 19V5c0-1.1-.9-2-2-2H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2zM5 5h14v14H5V5zm8.5 6.5-3 3.51-2-2.5L6 17h12l-4.5-5.5z'


class _SearchImages:
    """Client-owned remote pin, while local IDs keep their local provider."""
    def __init__(self, local, remote, remote_ids):
        self.local, self.remote, self.remote_ids = local, remote, frozenset(remote_ids)
        self.token = local.token

    def __getattr__(self, name):
        local_method = getattr(self.local, name)
        remote_method = getattr(self.remote, name)
        if not callable(local_method):
            return local_method
        def call(work_id, *args, **kwargs):
            method = remote_method if work_id in self.remote_ids else local_method
            return method(work_id, *args, **kwargs)
        return call

    def close(self):
        self.local.close()
        self.remote.close()


def format_capacity(value: int | None) -> str:
    if value is None:
        return "容量未計測"
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.0f} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    raise AssertionError("unreachable")


class LibraryView(ViewerController):
    def update_viewer(self, *, use_preload: bool = False) -> None:
        super().update_viewer(use_preload=use_preload)
        if self._viewer_state.viewer_open:
            self._sync_page_navigation()
        if self.subview == 'downloaded' and self._viewer_state.viewer_open:
            available = bool(positive_id(self._viewer_state.selected_artwork.author_id))
            self.viewer.author_button.set_enabled(available)
            self.viewer.context_items['author'].set_enabled(available)

    def _sync_page_navigation(self):
        super()._sync_page_navigation()
        art = self._viewer_state.selected_artwork
        if self.subview == 'downloaded' and art is not None and art.page_count == 1:
            pages, current = self._author_viewer_position()
            if current is not None and len(pages) > 1:
                self.viewer.set_navigation_labels('前の作品', '次の作品')

    def _author_viewer_position(self):
        if (self.subview != 'downloaded' or self._viewer_focus_page is None
                or self.state.selected_author_id is None or not self._viewer_state.viewer_open):
            return (), None
        pages = tuple(page for page in self.state._pages
                      if page.work.work_type != 'ugoira' or page.page_no == 0)
        key = (self._viewer_state.selected_id, self._viewer_state.selected_page)
        return pages, next((i for i, page in enumerate(pages) if page.key == key), None)

    def _viewer_reading_position(self):
        pages, index = self._author_viewer_position()
        if index is None:
            return None
        works = tuple(dict.fromkeys(page.work.work_id for page in pages))
        return (works.index(pages[index].work.work_id) + 1, len(works)) if len(works) > 1 else None

    def _page_navigation_edges(self, group):
        pages, index = self._author_viewer_position()
        if index is None:
            return super()._page_navigation_edges(group)
        anchor = self._viewer_state.selected_page
        return (len(pages) > 1, index + group[0] - anchor > 0,
                index + group[-1] - anchor + 1 < len(pages))

    def _local_adjacent_work(self, step):
        pages, index = self._author_viewer_position()
        if index is None:
            return ()
        indices = range(index + step, len(pages) if step > 0 else -1, step)
        adjacent = next((i for i in indices if pages[i].key[0] != pages[index].key[0]), None)
        if adjacent is None or not self._local_view_provider(self._viewer_provider(), pages[adjacent].key[0]):
            return ()
        return (pages[adjacent].key,)

    def _replace_author_viewer_work(self, artwork):
        pages = self.state._pages
        old = next((p.work for p in pages if p.work.work_id == artwork.work_id), None)
        if old is None:
            return
        work = replace(old, artwork=artwork, page_count_known=True)
        replacement = tuple(PageRef(work, n) for n in range(work.page_count))
        result = []
        for page in pages:
            if page.work.work_id != artwork.work_id:
                result.append(page)
            elif page.page_no == 0:
                result.extend(replacement)
        self.state._pages = tuple(result)
        self._viewer_state._by_id[artwork.work_id] = artwork

    def _author_transition_failed(self, message):
        # Retire the previous page request so its late load cannot erase this error.
        self._request_serial += 1
        self._image_token = None
        self._image_url = ''
        self._decoded_generation = self._decoded_identity = self._decoded_quality = None
        self.viewer_image.set_source('', retain_previous=False)
        self.viewer_image.props['aria-busy'] = 'false'
        self.viewer.root.props['data-viewer-pending'] = 'false'
        self.viewer.set_zoom_ready(False)
        self.viewer.download_button.set_enabled(False)
        self.viewer.set_status(message, error=True)
        self.dialog.open()

    async def _open_author_unknown(self, page, delta, request):
        provider, state, selection, serial = request
        def current():
            return (self._image_provider is provider and self.state is state
                    and self._viewer_state.viewer_open and not self._viewer_state.closed
                    and self._viewer_state.selected_id == selection[0]
                    and self._viewer_state.selected_page == selection[1]
                    and self._open_serial == serial and self._viewer_active
                    and self.subview == 'downloaded' and self._viewer_focus_page is not None)
        try:
            artwork = await asyncio.to_thread(provider.prepare_artwork, page.work.work_id)
            if not current():
                return
            if artwork.page_count <= 0:
                self._author_transition_failed('作品のページ情報が空でした。ライブラリを再読込して再試行してください。')
                return
            self._replace_author_viewer_work(artwork)
            super().open(artwork.work_id, artwork.page_count - 1 if delta < 0 else 0)
        except Exception as error:
            if current():
                from .network_stop_message import refusal_kind, refusal_message
                self._author_transition_failed(refusal_message(error) if refusal_kind(error) else
                    '作品のページ情報を取得できませんでした。通信状態を確認して再試行してください。')
        finally:
            if getattr(self, '_author_transition', None) is asyncio.current_task():
                self._author_transition = None

    def move_page(self, delta: int) -> None:
        pages, index = self._author_viewer_position()
        if index is None or delta not in (-1, 1):
            return super().move_page(delta)
        if (not self._viewer_active or self._viewer_state.closed or self._stage2_failure is not None
                or self._stage2_pin is None and self._stage2_task is not None
                or getattr(self, '_author_transition', None) is not None):
            return
        if self._defer_spread_turn(delta):
            return
        target = index + self._spread_step(delta)
        if not 0 <= target < len(pages):
            return
        page = pages[target]
        if page.work.work_id == self._viewer_state.selected_id:
            return super().move_page(delta)
        self._local_step = delta
        if not self._image_provider.can_open(page.work.work_id):
            self._author_transition_failed('画像を準備できませんでした。ライブラリを再読込してください')
            return
        if not self._uses_stage2(page.work.work_id) and self._image_provider.needs_metadata(page.work.work_id):
            request = (self._image_provider, self.state,
                       (self._viewer_state.selected_id, self._viewer_state.selected_page), self._open_serial)
            self.viewer.set_status('作品のページ情報を確認しています…')
            self._author_transition = asyncio.create_task(self._open_author_unknown(page, delta, request))
            return
        self._author_backward_open = (page.work.work_id, self._open_serial + 1) if delta < 0 else None
        super().open(page.work.work_id, page.page_no)

    def _stage2_author_pages_resolved(self, artwork):
        if self._author_viewer_position()[1] is None:
            return
        self._replace_author_viewer_work(artwork)
        if getattr(self, '_author_backward_open', None) == (artwork.work_id, self._open_serial):
            self._viewer_state.selected_page = artwork.page_count - 1
            self._author_backward_open = None

    def _show_stage2_failure(self, error, *, details_only=False, read=None):
        super()._show_stage2_failure(error, details_only=details_only, read=read)
        if (not details_only and self._author_viewer_position()[1] is not None
                and self.image_status.text == '作品の情報を取得できませんでした。'):
            self.viewer.set_status('作品の情報を取得できませんでした。通信状態を確認して再試行してください。', error=True)

    async def _open_author(self, event=None):
        if self.subview != 'downloaded':
            await super()._open_author(event)
            return
        art = self._viewer_state.selected_artwork
        if art is None or not self._viewer_active or not self._viewer_state.viewer_open:
            return
        if not positive_id(art.author_id):
            self._viewer_say('作者IDが不明なため操作できません。')
            return
        if self.state.selected_author_id == art.author_id:
            self.close_viewer()
            return
        if any(author.author_id == art.author_id for author in self.state.visible_authors):
            if self.state.selected_author_id is not None:
                self.close_author()
            self.open_author(art.author_id)
            return
        await self._open_author_art(art, saved_first=True)

    def __init__(self, services: ApplicationServices, *, card_size: str = "large",
                 on_size_change=None, on_premium_search=None, navigation_view=None,
                 opening_bookmarks=False, on_open_preferences=None) -> None:
        if navigation_view == 'downloaded':
            record_startup_phase('library_view_begin')
        self.services = services
        self.client = ui.context.client
        self._image_provider = services.acquire_library_images()
        from .partial_library_scope import PartialLibraryScope
        self._partial_scope = PartialLibraryScope(self)
        if isinstance(self._image_provider, PinnedLibraryImages):
            self._image_provider.reuse_list_thumbnails()
        self.active = True
        self.closed = False
        self.navigation_view = navigation_view
        self.subview = navigation_view or "downloaded"
        self.search_scope = 'library'
        self.pixiv_query = None
        self._requested_pixiv_query = None
        self.pixiv_error = False
        self.pixiv_loading = False
        self._pixiv_epoch = 0
        self._reload_after_viewer = False
        self._history_refresh_task = None
        self._history_only_after_viewer = False
        self._viewer_focus_page = None
        self._new_unread_ids = None
        self._new_unread_owner = None
        self._new_unread_enabled = False
        self._new_unread_seen_revision = -1
        self._new_unread_seen_verification = None
        self._new_unread_request = 0
        self._unread_tour = None
        self._unread_tour_owner = None
        self._unread_tour_epoch = 0
        self._retain_unread_origin_for = None
        self._ai_tags_epoch = None
        self._ai_tags_request = 0
        self._remote_retired = False
        self._pixiv_records = ()
        self._pixiv_works = ()
        self._pixiv_ai_dirty = False
        self.card_size = card_size
        self._on_size_change = on_size_change
        self._on_open_preferences = on_open_preferences
        self._external_retry_target = None
        self.filters = LibraryFilters()
        self.bookmark_state = None
        self._bookmark_snapshot_partial = False
        if navigation_view != "downloaded":
            self._record_bookmark_snapshot(services.bookmark_snapshot_token())
            cached_bookmarks = services.bookmark_remote_snapshot()
            bookmark_library = services.library_snapshot()
            self.bookmark_state = BookmarkState(
                local=services.bookmark_local_snapshot(),
                cached_remote=cached_bookmarks,
                known_artworks=(work.artwork for work in bookmark_library.works),
            )
            self._sync_bookmark_view_history()
            if opening_bookmarks:
                self._prefetch_bookmark_thumbnails(card.work_id for card in self.bookmark_state.visible_items)
            self.bookmark_state.fetch_failed = services.bookmark_cache_failed
            self.bookmark_state.loaded_at = services.bookmark_cache_fetched_at
        self.bookmarks = None
        self.state = LibraryState(LibrarySnapshot(()))
        self.author_cards = {}
        self.page_cards = {}
        # The standalone tab already projected this snapshot into its own
        # cards. A first activation can reuse it and build the viewer on open.
        self._rendered_source = (self._reload_source(bookmark_library, self._image_provider.token)
                                 if navigation_view == 'bookmarks' else None)
        self._viewer_state_key = None
        # Old cards may still have queued client events after a full reload.
        # LibraryState generation starts at zero again, so also compare identity.
        self._page_session = object()
        self._author_session = object()
        self._more_session = object()
        self.more_cell = None
        self.load_error = False
        self.refresh_error = False
        self._refresh_epoch = 0
        self._refreshing = False
        self._managed_save_seen = 0
        self._managed_save_failed = None
        self._capacity_busy = False
        self._legacy_capacity_busy = False
        self._legacy_lease = None
        self._capacity_epoch = 0
        self._legacy_restore_needed = True
        self._legacy_restore_request = None
        self._legacy_cached_ids = set()
        self._legacy_auto_attempted = set()
        self._legacy_auto_task = None
        self._search_capacity_delay = None
        self._managed_capacities = {}
        self._managed_capacity_failed = set()
        self._bookmark_refreshing = False
        self._bookmark_projection_pending = False
        self._bookmark_open_epoch = 0
        self._similar_origin_epoch = None
        self._resolved_bookmark_artwork = {}
        self._search_event_serial = 0
        self._zip_export_busy = False
        self._zip_export_epoch = uuid4().hex
        self.similarity = None

        with ui.column().classes("pv-library w-full").props(
            f"data-testid={'bookmark-host' if navigation_view == 'bookmarks' else 'library-view'} data-active=true"
        ) as self.root:
            with ui.element("div").classes("pv-library-toolbar") as toolbar:
                self.heading = ui.label("ライブラリ").classes("pv-library-heading").props(
                    'role=heading aria-level=2 tabindex=-1 data-pv-focus-heading data-testid=library-heading')

                if navigation_view is None:
                    with ui.row().classes("pv-library-subviews"):
                        self.downloaded_button = ui.button(
                            "DL済み", color=None, on_click=lambda: self.show_subview("downloaded")
                        ).props("flat dense no-caps data-testid=library-subview-downloaded"
                                ).classes("pv-library-subview-selected pv-hit28")
                        self.bookmarks_button = ui.button(
                            "マイブックマーク", color=None, on_click=lambda: self.show_subview("bookmarks")
                        ).classes('pv-hit28').props("flat dense no-caps data-testid=library-subview-bookmarks")
                self.search_input = ui.input(
                    placeholder="タイトル・作者・タグを検索",
                ).props("outlined dense clearable debounce=50 data-testid=library-search").classes(
                    "pv-library-search")
                self.search_input.props['aria-label'] = 'タイトル・作者・タグを検索'
                self._bind_search_input()
                self.pixiv_submit = ui.button('pixiv本体を検索', color=None, on_click=self.retry_pixiv_search).classes(
                    'pv-hit28').props('flat dense no-caps data-testid=library-search-pixiv')
                self.pixiv_submit.set_visibility(False)
                self.scope_library = ui.button('ライブラリのみ', color=None, on_click=lambda: self.set_search_scope('library')).classes('pv-hit28').props(
                    'flat dense no-caps data-testid=library-scope-local')
                self.scope_pixiv = ui.button('pixiv本体も含む', color=None, on_click=lambda: self.set_search_scope('pixiv')).classes('pv-hit28').props(
                    'flat dense no-caps data-testid=library-scope-pixiv')
                self.scope_pixiv.tooltip('pixiv本体も含む（未接続の場合は利用できません）')
                if on_premium_search is not None:
                    ui.button('人気順で探す…',on_click=lambda:on_premium_search(str(self.search_input.value or ''))).classes('pv-hit28').props(
                        'flat dense data-testid=library-premium-search')
                self.db_refresh_button = None
                if services.library_refresh_available:
                    self.db_refresh_button = ui.button(
                        "保存先更新" if services.managed_downloads is not None else "DB更新",
                        color=None, on_click=self.refresh_from_disk).classes('pv-hit28').props(
                        "flat dense no-caps data-testid=library-db-refresh")
                    self.db_refresh_button.tooltip('専用保存先と接続済みの旧ライブラリを再読込します。' if services.managed_downloads is not None else '接続済みの旧ライブラリを読み直します。')
                ui.element('div').classes('pv-library-toolbar-div').props('aria-hidden=true data-testid=library-toolbar-divider')
                self.sort_buttons = {}
                for key in ("view_count", "last_backup", "capacity"):
                    self.sort_buttons[key] = ui.button(
                        "", color=None, on_click=lambda _, value=key: self.sort(value),
                    ).classes('pv-hit28 pv-library-sort').props(f"flat dense no-caps data-testid=library-sort-{key}")
                with ui.row().classes("pv-library-sizes"):
                    self.size_buttons = labeled_size_buttons(self.change_size, prefix="library")
                    for size_button in self.size_buttons.values():
                        size_button.classes('pv-hit28')

            self.filter_now_host = ui.row().classes("pv-library-filter-now-host w-full")
            self.filter_now_host.set_visibility(False)

            with ui.row().classes("pv-library-error") as self.error_row:
                ui.label("ライブラリを読み込めませんでした").props("role=alert")
                ui.button("再読込", on_click=(self.refresh_from_disk
                    if services.library_refresh_available else self.reload)).props(
                    "flat data-testid=library-reload")

            self.recovery_notice=ui.label('').props('role=status data-testid=library-recovery-status')
            with ui.row().classes('w-full items-center'):
                self.saved_tag_status_label=ui.label('').props('role=status data-testid=library-saved-tag-status')
                self.saved_tag_pause_button=ui.button('一時停止',on_click=self._toggle_saved_tag_pause).props('flat dense no-caps data-testid=library-saved-tag-pause')
                self.saved_tag_pause_button.set_visibility(False)
            with ui.row().classes('pv-library-error') as self.pixiv_error_row:
                ui.label('pixiv本体の検索に失敗しました').props('role=alert')
                self.pixiv_retry = ui.button('再検索', on_click=self.retry_pixiv_search).props(
                    'flat dense data-testid=library-pixiv-retry')
            self.pixiv_error_row.set_visibility(False)
            with ui.row().classes('pv-alert-banner w-full items-center gap-2').props(
                'role=alert data-testid=library-external-viewer-alert'
            ) as self.external_viewer_banner:
                self.external_viewer_message = ui.label('').classes('pv-dialog-alert-message').props(
                    'data-testid=library-external-viewer-message')
                self.external_viewer_settings_button = secondary_button(
                    '外部ビューアを設定', self._open_external_viewer_settings,
                    icon='settings', testid='library-external-viewer-settings')
                self.external_viewer_retry_button = retry_button(
                    self.retry_external_open, testid='library-external-viewer-retry')
                secondary_button('閉じる', self._clear_external_viewer_notice,
                                 testid='library-external-viewer-dismiss')
            self.external_viewer_banner.set_visibility(False)
            with ui.column().classes("pv-library-panel w-full") as self.authors_panel:
                with ui.row().classes("pv-library-summary w-full"):
                    self.filter_toggle = ui.button("絞り込み ›").classes('pv-hit28').props(
                        "flat dense no-caps data-testid=library-filter-toggle")
                    self.capacity_button = ui.button("容量を再計測", on_click=self.measure_capacity).classes('pv-hit28').props("flat dense data-testid=library-capacity-measure")
                    control_tooltip(self.capacity_button, "表示中の作者（先頭50人まで）の容量を計測し直します")
                    self.capacity_status = ui.label("").props("role=status data-testid=library-capacity-status")
                    self.legacy_capacity_status = ui.label('').props('role=status data-testid=library-legacy-capacity-status')
                    self.legacy_auto_capacity_status = ui.label('').props('role=status data-testid=library-legacy-capacity-auto-status')
                    self.new_unread_filter = ui.checkbox('新着未読', on_change=self._new_unread_changed).props('data-testid=library-new-unread')
                    self.new_unread_filter.disable()
                    self.new_unread_button = ui.button('新着未読を巡回', on_click=self.start_new_unread_tour).classes('pv-hit28').props('flat dense no-caps data-testid=library-new-unread-tour')
                    self.new_unread_button.disable()
                    self.new_unread_button.props('data-pv-return-probe')
                    self.new_unread_button.on('blur', self._release_unread_tour_focus)
                    self.new_unread_button.on('pv-return-missed', self._release_unread_tour_focus)
                    with self.new_unread_button:
                        self.new_unread_tooltip = ui.tooltip('新しい未読保存作品はありません')
                        self.new_unread_tooltip.set_visibility(False)
                    ui.space()
                    self.author_counter = ui.label().classes("pv-counter").props(
                        "data-testid=library-author-count")
                self.empty = ui.label().classes("pv-empty").props("data-testid=library-empty")
                self.empty_clear = ui.button("条件をクリア", color=None, on_click=self.clear_empty_conditions).classes("pv-hit28 self-center").props("flat dense no-caps data-testid=library-empty-clear")
                self.empty_clear.set_visibility(False)
                with ui.element("div").classes("pv-gallery-scroll").props(
                    "data-testid=library-authors-scroll"
                ) as self.authors_scroll:
                    self.author_grid = CardGrid(self._on_author_grid_event).classes("pv-grid")
                    self.author_grid.props.update(layout='library-author', library_placeholder=_IMAGE_OUTLINE)
                    add_library_card_titles(self.author_grid, caption='.pv-library-card-title', action='作者を開く')
                    self.author_more_button = ui.button("もっと見る", on_click=self.more_authors).props(
                        "flat no-caps data-testid=library-author-more")
                self._remember_scroll(self.authors_scroll)

            with ui.column().classes("pv-library-panel pv-library-detail w-full").props(
                "data-testid=library-detail"
            ) as self.pages_panel:
                with ui.row().classes("pv-library-detail-header w-full"):
                    self.detail_back = ui.button("← 作者一覧", color=None).classes('pv-hit28').props(
                        "flat dense no-caps data-testid=library-back")
                    self.detail_title = ui.label().classes("pv-library-detail-title").props(
                        'role=heading aria-level=3 tabindex=-1 data-pv-focus-heading data-testid=library-detail-heading')
                    ui.button('作者ページ（保存済み／公開作品）', on_click=self.open_author_hub).classes(
                        'pv-hit28').props('flat dense no-caps data-testid=library-author-hub')
                    self.zip_export_button = ui.button('旧形式ZIPを書き出す', color=None).classes('pv-hit28').props(
                        'flat dense no-caps data-testid=library-legacy-zip-export')
                    self.zip_export_button.on('click', self._zip_export_event,
                        js_handler=f"() => {{const d=document.getElementById('{self.root.html_id}').dataset;emit({{epoch:d.zipExportEpoch}})}}")
                    detail_close = ui.button(icon="close", color=None).classes('pv-hit28').props(
                        "flat dense round aria-label=作者一覧へ戻る data-testid=library-detail-close")
                    control_tooltip(detail_close, "作者一覧へ戻る")
                self.zip_export_status = ui.label().classes('pv-subtitle').props(
                    'role=status data-testid=library-legacy-zip-status')
                self.unknown_note = ui.label().classes("pv-library-unknown").props(
                    "data-testid=library-unknown-pages")
                self.page_counter = ui.label().classes("pv-counter").props(
                    "data-testid=library-page-count")
                with ui.element("div").classes("pv-gallery-scroll").props(
                    "data-testid=library-pages-scroll"
                ) as self.pages_scroll:
                    self.page_grid = CardGrid(self._on_page_grid_event).classes("pv-grid")
                    self.page_grid.props.update(layout='library-page', library_placeholder=_IMAGE_OUTLINE)
                    add_library_card_titles(self.page_grid, caption='.pv-library-card-title', action='作品を開く')
                    self.more_cell = self.more_button = MoreCell(self.page_grid)
                self._remember_scroll(self.pages_scroll)

            self.pages_panel.on('keydown', js_handler=f"""event => {{
                if (event.key !== 'Escape' || event.isComposing || event.defaultPrevented ||
                    event.target.closest('[role=dialog], [role=menu], input, textarea, [contenteditable=true]')) return;
                const back = document.getElementById('{self.detail_back.html_id}');
                if (back && back.getClientRects().length) {{
                    event.preventDefault();
                    event.stopPropagation();
                    back.click();
                }}
            }}""")

            for button in (self.detail_back, detail_close):
                button.on('click', self._receive_author_return, js_handler=f"""() => {{
                    const root = document.getElementById('{self.root.html_id}');
                    const authors = document.getElementById('{self.authors_panel.html_id}');
                    const pages = document.getElementById('{self.pages_panel.html_id}');
                    if (root?.dataset.active !== 'true' || !authors || !pages ||
                        pages.classList.contains('hidden') || root.dataset.pvAuthorReturn !== undefined) return;
                    const generation = root.dataset.libraryGeneration;
                    if (window.did_handshake && window.socket?.connected) {{
                        // The existing author grid becomes interactive after its
                        // new server epoch arrives. Restore focus at that point.
                        authors.inert = true;
                        pages.dataset.pvFocusAfterUpdate = 'true';
                        root.dataset.pvAuthorReturn = generation;
                        const release = () => {{
                            settle.disconnect();
                            clearTimeout(deadline);
                            delete root.dataset.pvAuthorReturn;
                            delete pages.dataset.pvFocusAfterUpdate;
                            authors.inert = false;
                        }};
                        const settle = new MutationObserver(() => {{
                            if (root.dataset.libraryGeneration !== generation ||
                                root.dataset.authorReturnAck === generation ||
                                root.dataset.active !== 'true') release();
                        }});
                        // If the click was lost, show the detail and let the user retry.
                        const deadline = setTimeout(release, 1000);
                        settle.observe(root, {{attributes: true, attributeFilter:
                            ['data-library-generation', 'data-author-return-ack', 'data-active']}});
                    }}
                    emit(generation);
                }}""")

            if navigation_view != 'bookmarks':
                focus_region(self.authors_panel, self.detail_title)
                focus_region(self.pages_panel)
            toolbar.set_visibility(navigation_view != 'bookmarks')
            if self.bookmark_state is not None:
                self.bookmarks = BookmarkView(
                    self.bookmark_state,
                    on_refresh=self.refresh_bookmarks,
                    on_open=self.open_bookmark,
                    on_author=self._open_author_art,
                    on_enqueue=services.save_explicit_work if services.managed_downloads is not None else None,
                    queue_services=services,
                    on_similar=(self.search_bookmark_similar
                                if getattr(services,'similarity_source',None) is not None else None),
                    image_url=lambda work_id: self._image_provider.bookmark_url(work_id),
                    prefetch_images=self._prefetch_bookmark_thumbnails,
                    can_open=lambda work_id: self._image_provider.can_open(work_id),
                    card_urls=self._card_urls,
                    on_displayed_rows=lambda ids: getattr(services, 'persist_displayed_bookmark_rows', lambda *_: None)(
                        self._bookmark_snapshot_token, ids),
                    partial_snapshot=lambda: self._bookmark_snapshot_partial,
                    cache_persistence_unconfirmed=lambda: not services.bookmark_persistence_confirmed(
                        self._bookmark_snapshot_token),
                    with_filter_toggle=True,
                    standalone=navigation_view == "bookmarks",
                    on_size_change=self.change_size,
                )
                self.bookmarks.set_active(opening_bookmarks)
                self.bookmarks.render()
                if services.bookmark_cache_persist_failed:
                    self.bookmarks.persistence_status.set_text('ブックマーク一覧の保存を確認できません。')
                self.bookmarks.root.set_visibility(opening_bookmarks)

            from .library_filter_panel import LibraryFilterPanel
            with ui.row().classes("pv-library-body w-full no-wrap") as self.body:
                self.filter_panel = LibraryFilterPanel(
                    get_filters=lambda: self.filters, on_change=self.apply_filters,
                    can_edit=self._filters_editable, body=self.body, now_parent=self.filter_now_host,
                    get_authors=self._filter_authors)
                with self.filter_panel.root:
                    self.saved_tag_start = ui.button('保存作品のローカルAIタグ補完を開始',
                        on_click=self._open_saved_tag_settings).props('flat no-caps data-testid=library-saved-tag-start')
                    self.saved_tag_start.set_visibility(False)
                self.filter_content = ui.column().classes("pv-library-filter-content")
            for panel in (self.authors_panel, self.pages_panel):
                panel.move(self.filter_content)
            self.filter_panel.register_toggle(self.filter_toggle)
            if self.bookmarks is not None:
                self.bookmarks.root.move(self.filter_content)
                self.filter_panel.register_toggle(self.bookmarks.filter_toggle)

        self._init_viewer(services, GalleryState(()), self.root,
                          test_id='bookmark-viewer' if navigation_view == 'bookmarks' else 'library-viewer',
                          image_test_id='bookmark-viewer-image' if navigation_view == 'bookmarks' else 'library-viewer-image')
        if getattr(services,'similarity_source',None) is not None:
            from .similar_view import SimilarView
            from ..discovery_similarity import VerifiedSimilaritySearch
            self.similarity=SimilarView(
                services.similarity_source,self._open_similar,
                verified_search=VerifiedSimilaritySearch(services.similarity_source,
                    services.managed_downloads,self._projected_library_snapshot,
                    derived_tags=services.saved_tag_snapshot),
                image_url=self._similar_image_url,
                work_title=self._similar_title,
                analyze=(services.analyze_saved_for_similarity
                         if services.similarity_analysis_enabled else None),
                analysis_status=services.similarity_analysis_status if services.similarity_analysis_enabled else None,
                start_analysis=services.start_similarity_analysis if services.similarity_analysis_enabled else None,
                pause_analysis=services.pause_similarity_analysis if services.similarity_analysis_enabled else None,
                resume_analysis=services.resume_similarity_analysis if services.similarity_analysis_enabled else None,
                reset_analysis=services.reset_similarity_analysis if services.similarity_analysis_enabled else None,
                rescan_analysis=services.rescan_similarity_analysis if services.similarity_analysis_enabled else None)
        if hasattr(services, '_explicit_save_views'):
            services._explicit_save_views.add(self)
        register_view_cleanup(self.client, self.close)
        self.apply_card_size(card_size)
        if navigation_view == 'bookmarks':
            self.active = opening_bookmarks
            self._sync_panels()
        else:
            self.reload()
        self._sync_saved_tag_status()
        self._managed_refresh_timer = (ui.timer(1.0, self._refresh_after_managed_save)
                                       if services.managed_downloads is not None else None)
        if navigation_view != 'bookmarks':
            schedule = getattr(services, 'schedule_unread_initialization', None)
            if schedule is not None:schedule()

    @staticmethod
    def _unavailable(label: str, reason: str):
        button = ui.button(label, color=None).props("flat dense no-caps")
        button.disable()
        button.tooltip(reason)
        return button

    @staticmethod
    def _remember_scroll(element) -> None:
        element.on("scroll", js_handler="""(event) => {
            const node = event.target;
            if (node.getClientRects().length) node.__pvLibraryScroll = node.scrollTop;
        }""")
        if element.props.get('data-testid') == 'library-authors-scroll':
            element.on('wheel', js_handler="""event => {
                if (!event.cancelable || event.ctrlKey || event.metaKey || event.shiftKey ||
                    event.altKey || event.deltaX || !event.deltaY) return;
                const node = event.currentTarget;
                if (node.closest('.pv-library')?.dataset.active !== 'true') return;
                const unit = event.deltaMode === 1 ? parseFloat(getComputedStyle(node).lineHeight) || 16 :
                             event.deltaMode === 2 ? node.clientHeight : 1;
                const next = Math.max(0, Math.min(node.scrollHeight - node.clientHeight,
                                                node.scrollTop + event.deltaY * unit));
                if (next === node.scrollTop) return;
                event.preventDefault();
                node.scrollTop = next;
            }""")

    def _restore_scroll(self, element, *, reset: bool = False) -> None:
        if not self.client.has_socket_connection:
            return
        self.client.run_javascript(f"""requestAnimationFrame(() => {{
            const root = document.getElementById('{self.root.html_id}');
            const node = document.getElementById('{element.html_id}');
            if (!root || !node) return;
            if ({str(reset).lower()}) node.__pvLibraryScroll = 0;
            if (root.dataset.active === 'true' && node.getClientRects().length)
                node.scrollTop = node.__pvLibraryScroll || 0;
        }})""")

    def _sync_panels(self) -> None:
        self._sync_card_grids_active()
        if self.similarity is not None:self.similarity.set_active(self.active and not self.load_error)
        self._zip_export_epoch = uuid4().hex
        self.root.props['data-zip-export-epoch'] = self._zip_export_epoch
        self.zip_export_status.set_text('')
        selected = self.state.selected_author_id is not None
        self.root.props["data-library-generation"] = str(self.state.generation)
        downloaded = self.subview == "downloaded"
        self.capacity_button.set_enabled(
            downloaded and not selected and self.active and not self.closed and not self.load_error
            and not self._capacity_busy and not self._legacy_capacity_busy
            and (self.services.managed_downloads is not None
                 or getattr(self.services, 'legacy_capacity', None) is not None))
        self.authors_panel.set_visibility(downloaded and not selected and not self.load_error)
        self.pages_panel.set_visibility(downloaded and selected and not self.load_error)
        enabled = (bool(getattr(self.services, 'legacy_zip_export_available', False))
                   and downloaded and selected and self.active and not self.closed
                   and not self._zip_export_busy and not self.load_error)
        self.zip_export_button.set_visibility(
            bool(getattr(self.services, 'legacy_zip_export_available', False)))
        self.zip_export_button.set_enabled(enabled)
        self.zip_export_status.set_visibility(
            bool(getattr(self.services, 'legacy_zip_export_available', False)))
        self.error_row.set_visibility(self.refresh_error or (downloaded and self.load_error))
        self.filter_panel.set_subview(self.subview)
        self.search_input.set_visibility(downloaded)
        from ..premium_read import borrowed_ready
        try:
            ready = borrowed_ready(self.services.external_vault)
        except Exception:
            ready = False
        self.scope_library.set_visibility(downloaded)
        self.scope_pixiv.set_visibility(downloaded)
        self.scope_pixiv.set_enabled(ready)
        self._sync_pixiv_submit(ready)
        self.scope_library.props(f"aria-pressed={'true' if self.search_scope == 'library' else 'false'}")
        self.scope_pixiv.props(f"aria-pressed={'true' if self.search_scope == 'pixiv' else 'false'}")
        self.scope_library.classes(add='pv-library-subview-selected' if self.search_scope == 'library' else '',
                                   remove='' if self.search_scope == 'library' else 'pv-library-subview-selected')
        self.scope_pixiv.classes(add='pv-library-subview-selected' if self.search_scope == 'pixiv' else '',
                                 remove='' if self.search_scope == 'pixiv' else 'pv-library-subview-selected')
        self.scope_library.classes(add='pv-library-scope-selected' if self.search_scope == 'library' else '',
                                   remove='' if self.search_scope == 'library' else 'pv-library-scope-selected')
        self.scope_pixiv.classes(add='pv-library-scope-selected' if self.search_scope == 'pixiv' else '',
                                 remove='' if self.search_scope == 'pixiv' else 'pv-library-scope-selected')
        self.pixiv_error_row.set_visibility(downloaded and self.pixiv_error)
        if self.navigation_view is None:
            self.downloaded_button.classes(
                add="pv-library-subview-selected" if downloaded else "",
                remove="" if downloaded else "pv-library-subview-selected",
            )
            self.bookmarks_button.classes(
                add="pv-library-subview-selected" if not downloaded else "",
                remove="" if not downloaded else "pv-library-subview-selected",
            )
            self.downloaded_button.props(
                "aria-current=page" if downloaded else "aria-current=false")
            self.bookmarks_button.props(
                "aria-current=page" if not downloaded else "aria-current=false")
        for button in self.sort_buttons.values():
            button.set_visibility(downloaded)
        if self.bookmarks is not None:
            self.bookmarks.root.set_visibility(not downloaded)
            self.bookmarks.set_active(self.active and not downloaded)
        for key, button in self.sort_buttons.items():
            label = {"view_count":"閲覧数", "last_backup":"保存日", "capacity":"容量"}[key]
            direction = "↓" if self.state.sort_directions[key] else "↑"
            button.set_text(label + direction)
            button.props(f"aria-pressed={'true' if key == self.state.sort_key else 'false'}")

    async def _zip_export_event(self, event) -> None:
        args = getattr(event, 'args', None)
        if isinstance(args, dict) and args.get('epoch') == self._zip_export_epoch:
            await self.export_legacy_zip(self._zip_export_epoch)

    async def export_legacy_zip(self, epoch=None) -> bool:
        """Explicit author-local export, blocking disk work stays off UI loop."""
        author_id = self.state.selected_author_id
        if (self.closed or not self.active or self.load_error
                or self.subview != 'downloaded' or not author_id
                or self._zip_export_busy
                or not getattr(self.services, 'legacy_zip_export_available', False)
                or (epoch is not None and epoch != self._zip_export_epoch)):
            return False
        captured_epoch = self._zip_export_epoch
        self._zip_export_busy = True
        self.zip_export_button.set_enabled(False)
        self.zip_export_status.set_text('保存済みの全ページを検証してZIPを書き出しています')
        try:
            # A disconnected viewer cannot cancel an already accepted file
            # publication. The application owns the output until completion.
            await self.services.export_managed_author_zip(author_id)
        except Exception as error:
            if (not self.closed and self.active and
                    captured_epoch == self._zip_export_epoch):
                from ..legacy_zip_export import LegacyZipCorruptError, LegacyZipReplaceError
                from ..job_failure import job_failure_text
                # Only allow-listed fixed exception text: no path, title or
                # Pixiv response can enter the browser's status message.
                if isinstance(error, (LegacyZipCorruptError, LegacyZipReplaceError)):
                    message = job_failure_text(error.reason_code)
                    if error.exception_type:
                        message += f'（{error.exception_type}）'
                elif (type(error).__name__ == 'LegacyZipExportError' and
                        str(error) in ('legacy author ZIP already exported',
                                       'legacy ZIP already exists; refusing overwrite')):
                    message = 'この作者のZIPは出力済みです。既存ZIPへの上書きは行いません'
                else:
                    message = ('ZIPを書き出せませんでした。既存のZIPは変更していません。'
                               '保存先・サイズ上限・空き容量を確認してください')
                self.zip_export_status.set_text(message)
            return False
        else:
            if (not self.closed and self.active and
                    captured_epoch == self._zip_export_epoch):
                self.zip_export_status.set_text(
                    '保存先の作者ZIPを確認しました。元の管理画像は保持しています'
                    if getattr(getattr(self.services, 'managed_downloads', None), 'author_storage', None)
                    else '専用のZIP出力先に旧形式の作者ZIPを作成しました。元の管理画像は保持しています')
            return True
        finally:
            self._zip_export_busy = False
            if not self.closed:
                self.zip_export_button.set_enabled(
                    bool(getattr(self.services, 'legacy_zip_export_available', False))
                    and self.active and self.subview == 'downloaded'
                    and self.state.selected_author_id is not None)

    def _invalidate_capacity(self, *, clear_values=False):
        self._capacity_epoch += 1
        self._legacy_restore_needed = True
        if self._search_capacity_delay is not None:
            self._search_capacity_delay.cancel()
            self._search_capacity_delay = None
        self.capacity_status.set_text('')
        self.legacy_capacity_status.set_text('')
        self.legacy_auto_capacity_status.set_text('')
        if self._legacy_lease is not None:self._legacy_lease.cancel()
        if clear_values:
            self._managed_capacities.clear()
            self._managed_capacity_failed.clear()

    def _apply_legacy_capacities(self, state, values):
        capacities = dict(state.snapshot.author_capacities)
        changed = {aid: value for aid, value in values.items()
                   if aid not in capacities or capacities[aid] != value}
        if not changed:
            return
        capacities.update(changed)
        state.snapshot = LibrarySnapshot(state.snapshot.works, capacities, state.snapshot.author_names)
        state._all_authors = state.snapshot.authors
        state._by_author = {author.author_id: author for author in state._all_authors}
        state._refresh_matches()
        state._invalidate()
        self.render_authors(changed_author_ids=changed)
        self._sync_panels()

    def _legacy_current(self,state,generation,epoch):
        return (not self.closed and not getattr(self.services,'closing',False)
                and self.active and self.subview=='downloaded'
                and self.state is state and state.selected_author_id is None
                and state.generation==generation and self._capacity_epoch==epoch)

    def _schedule_legacy_capacity_restore(self):
        """Restore cached capacities before scheduling missing visible authors.

        Repeated activation shares the pending read. The separate sequential
        measurement worker retains the same lifetime and cancellation guards.
        """
        state=self.state
        if self._search_capacity_delay is not None or getattr(self.services,'closing',False):return
        if not self._legacy_restore_needed:
            self._schedule_unmeasured_capacity()
            return
        if (self.closed or not self.active
                or self.subview!='downloaded' or state.selected_author_id is not None
                or self.load_error or self._capacity_busy or self._legacy_capacity_busy
                or getattr(self.services,'legacy_capacity',None) is None):return
        # Restore the whole known author cache before sorting/filtering. The
        # first-50 limit belongs only to explicit disk measurement below.
        targets=tuple(author.author_id for author in state.snapshot.authors)
        request=(state,state.generation,self._capacity_epoch,targets)
        if request==self._legacy_restore_request:return
        from nicegui import background_tasks
        self._legacy_restore_request=request
        background_tasks.create(self._restore_legacy_capacities(*request))

    async def _restore_legacy_capacities(self,state,generation,epoch,targets):
        request=(state,generation,epoch,targets)
        service=getattr(self.services,'legacy_capacity',None)
        try:
            if (service is None or not self._legacy_current(state,generation,epoch)
                    or self.load_error or self._capacity_busy or self._legacy_capacity_busy):return
            values=await asyncio.to_thread(lambda:{aid:value for aid in targets
                for revision,value in (service.cached(aid),) if value is not None})
            if (self._legacy_current(state,generation,epoch) and not self.load_error
                    and not self._capacity_busy and not self._legacy_capacity_busy):
                self._apply_legacy_capacities(state,values)
                # The readonly legacy snapshot may already contain genuine
                # cache rows. Preserve them too; per-work size hints are not cache.
                self._legacy_cached_ids={aid for aid,value in state.snapshot.author_capacities.items()
                                         if value is not None}
                self._legacy_restore_needed=False
        except Exception:
            if self._legacy_current(state,generation,epoch):
                self.legacy_capacity_status.set_text('保存済みの容量を読み込めません。')
        finally:
            if self._legacy_restore_request==request:self._legacy_restore_request=None
            if not self._legacy_restore_needed:self._schedule_unmeasured_capacity()

    def _schedule_unmeasured_capacity(self):
        """One sequential worker for uncached visible authors, once per visit."""
        state=self.state
        service=getattr(self.services,'legacy_capacity',None)
        if (service is None or self.closed or getattr(self.services,'closing',False)
                or not self.active or self.subview!='downloaded'
                or self.load_error or state.selected_author_id is not None
                or self._search_capacity_delay is not None
                or self._legacy_restore_needed or self._legacy_auto_task is not None
                or self._legacy_capacity_busy or self._capacity_busy):return
        targets=tuple(a.author_id for a in state.visible_authors
                      if a.author_id not in self._legacy_cached_ids
                      and a.author_id not in self._legacy_auto_attempted)
        if not targets:return
        from nicegui import background_tasks
        self._legacy_capacity_busy=True
        self.capacity_button.disable()
        self._legacy_auto_task=background_tasks.create(self._measure_unmeasured_capacity(
            service,state,state.generation,self._capacity_epoch,targets,self._legacy_auto_attempted))

    async def _measure_unmeasured_capacity(self,service,state,generation,epoch,targets,attempted):
        from ..legacy_capacity import MeasurementLease
        completed=0;failed=0
        pending = {}
        publish = None
        loop = asyncio.get_running_loop()

        def current():
            return (self._legacy_current(state,generation,epoch) and not self.load_error
                    and getattr(self.services,'legacy_capacity',None) is service)

        def show_progress():
            if current():
                self.legacy_auto_capacity_status.set_text('未計測の作者保存先容量を確認しています…')

        def publish_cards():
            nonlocal publish, generation
            if publish is not None:
                publish.cancel()
                publish = None
            if pending and current():
                self._apply_legacy_capacities(state, pending)
                generation = state.generation
                self._legacy_cached_ids.update(pending)
                pending.clear()

        progress = loop.call_later(0.09, show_progress)
        try:
            for aid in targets:
                if not current():return
                lease=MeasurementLease();self._legacy_lease=lease
                try:
                    revision,cached=await asyncio.to_thread(service.cached,aid)
                    if not current():return
                    if cached is None:
                        values=await asyncio.to_thread(service.measure,(aid,))
                        if not current():return
                        # A failed author stays unmeasured. Never turn None into zero.
                        if values[aid] is None:
                            attempted.add(aid);failed+=1
                            continue
                        committed=await asyncio.to_thread(lease.publish,service.cache,values,{aid:revision})
                        if not current():return
                        if not committed:
                            # Another accepted measurement may have won the CAS.
                            _,cached=await asyncio.to_thread(service.cached,aid)
                            if not current():return
                            committed={} if cached is None else {aid:cached}
                    else:
                        committed={aid:cached}
                    attempted.add(aid)
                    if committed:
                        # Keep cache commits per author and coalesce full grid
                        # updates so wheel input can run between publications.
                        pending.update(committed)
                        if publish is None:
                            publish = loop.call_later(0.12, publish_cards)
                        completed+=1
                    else:failed+=1
                except Exception:
                    if not current():return
                    attempted.add(aid);failed+=1
                finally:
                    if self._legacy_lease is lease:self._legacy_lease=None
            if current():
                publish_cards()
                self.legacy_auto_capacity_status.set_text(
                    f'作者保存先 {completed}作者の容量を確認。未計測 {failed}作者。次回表示時に再試行します。'
                    if failed else '')
        finally:
            progress.cancel()
            if publish is not None:
                publish.cancel()
            self._legacy_auto_task=None
            self._legacy_capacity_busy=False
            if not self.closed:
                self._sync_panels()
                # An invalidation or appended page may have arrived while the
                # cancelled worker was draining. Never overlap disk measurements.
                self._schedule_legacy_capacity_restore()

    async def measure_capacity(self):
        owner = self.services.managed_downloads
        legacy = getattr(self.services, 'legacy_capacity', None)
        state = self.state
        generation, epoch = state.generation, self._capacity_epoch
        if (not self._legacy_current(state, generation, epoch) or self.load_error
                or self._capacity_busy or self._legacy_capacity_busy
                or (owner is None and legacy is None)):
            return
        targets = tuple(author.author_id for author in state.visible_authors[:50])
        if not targets:
            self.capacity_status.set_text('表示中の作者がいません。')
            self.legacy_capacity_status.set_text('')
            return
        self._capacity_busy = True
        self.capacity_button.disable()
        try:
            if owner is not None:
                await self._measure_managed_capacity(owner, targets, state, generation, epoch)
            if (legacy is not None and not self.load_error
                    and getattr(self.services, 'legacy_capacity', None) is legacy
                    and self._legacy_current(state, generation, epoch)):
                await self._measure_legacy_capacity(legacy, targets, state, generation, epoch)
        finally:
            self._capacity_busy = False
            if not self.closed:
                self._sync_panels()
                self._schedule_legacy_capacity_restore()

    async def _measure_legacy_capacity(self, service, targets, state, generation, epoch):
        from ..legacy_capacity import MeasurementLease
        lease = self._legacy_lease = MeasurementLease()
        self.legacy_capacity_status.set_text('作者保存先の容量を再計測しています…')
        try:
            revisions=await asyncio.to_thread(lambda:{aid:service.cached(aid)[0] for aid in targets})
            values=await asyncio.to_thread(service.measure,targets)
            if not self._legacy_current(state,generation,epoch):return
            committed=await asyncio.to_thread(lease.publish,service.cache,values,revisions)
            if not self._legacy_current(state,generation,epoch):return
            self._apply_legacy_capacities(state,committed)
            self.legacy_capacity_status.set_text(f'作者保存先 {len(committed)}作者を再計測。未計測 {len(targets)-len(committed)}作者。')
        except Exception:
            if self._legacy_current(state, generation, epoch):
                self.legacy_capacity_status.set_text('作者保存先の容量を確認できません。以前の値を保持します。')
        finally:
            if self._legacy_lease is lease:
                self._legacy_lease = None

    async def _measure_managed_capacity(self, owner, targets, state, generation, epoch):
        self.capacity_status.set_text('管理保存作品を再計測しています…')
        try:
            from ..managed_capacity import measure_managed_capacities
            values,failed,active=await asyncio.to_thread(measure_managed_capacities,owner,targets)
            current=await asyncio.to_thread(owner._generations.entries)
            if (self.closed or not self.active or self.subview!='downloaded' or self.state is not state
                    or state.generation!=generation or epoch!=self._capacity_epoch or current!=active):
                if not self.closed:self.capacity_status.set_text('')
                return
            self._managed_capacities.update(values)
            self._managed_capacity_failed.difference_update(targets)
            self._managed_capacity_failed.update(failed)
            self.render_authors()
            self._sync_panels()
            message = f'管理保存 {len(values)}作者を再計測。未計測 {len(targets)-len(values)}作者。'
            if failed:
                message += ' 一部の保存ページを確認できません。使用中などの原因を解消して再計測してください。'
            self.capacity_status.set_text(message)
        except Exception:
            if (not self.closed and self.active and self.subview=='downloaded' and self.state is state
                    and state.generation==generation and epoch==self._capacity_epoch):
                self._managed_capacity_failed.update(set(targets) & self._managed_capacities.keys())
                self.render_authors()
                self.capacity_status.set_text('管理保存の容量を確認できません。以前の表示を保持します。')
            elif not self.closed:self.capacity_status.set_text('')

    def _projected_library_snapshot(self):
        if self.navigation_view == 'bookmarks' and self._rendered_source is not None:
            return self._rendered_source[0]
        return self.state.snapshot

    def _filter_authors(self):
        snapshot = self._projected_library_snapshot()
        authors=dict(snapshot.author_names)
        for author in snapshot.authors:authors.setdefault(author.author_id,author.name)
        bookmark_state = getattr(self, 'bookmark_state', None)
        for card in bookmark_state.items if bookmark_state is not None else ():
            if card.artwork.author_id:
                authors.setdefault(card.artwork.author_id,card.artwork.author)
        return authors

    def _filters_editable(self) -> bool:
        viewer_state = getattr(self, "_viewer_state", None)
        return (not self.closed and self.active and
                not (viewer_state is not None and viewer_state.viewer_open))

    def _open_saved_tag_settings(self):
        callback = self._on_open_preferences
        if not callable(callback):
            return
        try:
            params = inspect.signature(callback).parameters
        except (TypeError, ValueError):
            params = {}
        if 'focus_key' in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
            callback(focus_key='local_saved_tag_backfill_enabled')
        else:
            callback()

    def _toggle_saved_tag_pause(self):
        if getattr(self.services, '_saved_tag_manual_paused', False):
            self.services.resume_saved_tag_backfill()
        else:
            self.services.pause_saved_tag_backfill()
        self._sync_saved_tag_status()

    def _sync_saved_tag_status(self):
        text = self.services.saved_tag_status()
        self.saved_tag_status_label.set_text(text)
        self.saved_tag_status_label.set_visibility(bool(text))
        preferences = getattr(self.services, 'preferences', None)
        enabled = preferences is not None and preferences.get_setting('local_saved_tag_backfill_enabled', '0') == '1'
        self.saved_tag_pause_button.set_visibility(enabled)
        self.saved_tag_pause_button.set_text('再開' if getattr(self.services, '_saved_tag_manual_paused', False) else '一時停止')

    def _schedule_ai_tag_refresh(self):
        self._ai_tags_request += 1
        request = self._ai_tags_request
        if not self.filters.include_ai_tags:
            self._ai_tags_epoch = None
            self.state.set_ai_tags({})
            self.filter_panel.set_ai_candidates({})
            self.saved_tag_start.set_visibility(False)
            return
        try:
            asyncio.get_running_loop().create_task(self._refresh_ai_tags(request, self.state))
        except RuntimeError:
            self._ai_tags_epoch = None

    async def _refresh_ai_tags(self, request, state):
        try:
            values, epoch = await asyncio.to_thread(self.services.saved_tag_snapshot_with_epoch)
        except Exception:
            values, epoch = None, None
        if (self.closed or self._save_generation_retired() or not self.active
                or request != self._ai_tags_request or self.state is not state
                or not self.filters.include_ai_tags):
            return
        if epoch is None or epoch != self.services.saved_tag_epoch():
            state.set_ai_tags({})
            self.filter_panel.set_ai_candidates({})
            self._ai_tags_epoch = None
            return
        self._ai_tags_epoch = epoch
        state.set_ai_tags(values)
        original_tags = (tag for author in state._all_authors for work in author.works for tag in work.artwork.tags)
        self.filter_panel.set_ai_candidates(values, original_tags)
        self.saved_tag_start.set_visibility(not values and callable(self._on_open_preferences))
        if not self._viewer_state.viewer_open:
            self.render_authors()

    async def _new_unread_changed(self, event):
        enabled = bool(event.value)
        if enabled:
            await self._refresh_new_unread()
            if not self.new_unread_filter.value:
                return
        if (self._new_unread_ids is None or self._new_unread_owner != self.services._unread_account()
                or not self._filters_editable()):
            self._new_unread_enabled = False
            self.new_unread_filter.set_value(False)
            if self.state.set_new_unread((), enabled=False):
                self.render_authors()
            return
        self._new_unread_enabled = enabled
        self.state.set_new_unread(self._new_unread_ids, enabled=enabled)
        self._clear_pages()
        self.render_authors()
        self._sync_panels()

    async def _refresh_new_unread(self):
        self._new_unread_request += 1
        request = self._new_unread_request
        owner = self.services._unread_account()
        try:
            values = await asyncio.to_thread(self.services.new_unread_snapshot)
        except Exception:
            values = None
        if (self.closed or self._save_generation_retired() or request != self._new_unread_request or
                owner != self.services._unread_account()):
            return
        if values is None:
            self._retain_unread_origin_for = None
            self._new_unread_ids = self._new_unread_owner = None
            self._new_unread_enabled = False
            if self.new_unread_filter.value:
                self.new_unread_filter.set_value(False)
            if self.new_unread_filter.text != '新着未読':
                self.new_unread_filter.set_text('新着未読')
            if self.new_unread_filter.enabled:
                self.new_unread_filter.disable()
            if self.new_unread_button.enabled:
                self.new_unread_button.disable()
            if self.new_unread_tooltip.visible:
                self.new_unread_tooltip.set_visibility(False)
            if self.state.set_new_unread((), enabled=False):
                self.render_authors()
            if owner is not None:
                self.services.schedule_unread_initialization()
            return
        self._new_unread_owner = owner
        self._new_unread_ids = tuple(values)
        count = len(values)
        label = f'新着未読（{count}件）'
        if self.new_unread_filter.text != label:
            self.new_unread_filter.set_text(label)
        if not self.new_unread_filter.enabled:
            self.new_unread_filter.enable()
        # The last viewed work can exhaust the unread list while its viewer is
        # still open. A natively disabled button cannot receive Esc return focus.
        if getattr(self, '_retain_unread_origin_for', None) != owner:
            self._retain_unread_origin_for = None
        if not count and self._unread_tour is not None and self._unread_tour_owner == owner:
            self._retain_unread_origin_for = owner
        button_enabled = count > 0 or (
            owner is not None and getattr(self, '_retain_unread_origin_for', None) == owner)
        if self.new_unread_button.enabled != button_enabled:
            self.new_unread_button.set_enabled(button_enabled)
        if self.new_unread_tooltip.visible != (count == 0):
            self.new_unread_tooltip.set_visibility(count == 0)
        if self._new_unread_enabled and not self._viewer_state.viewer_open:
            if self.state.set_new_unread(values, enabled=True):
                self.render_authors()

    def _release_unread_tour_focus(self):
        if self._unread_tour is None and getattr(self, '_retain_unread_origin_for', None) is not None:
            self._retain_unread_origin_for = None
            if not self._new_unread_ids:
                self.new_unread_button.disable()

    async def start_new_unread_tour(self):
        if self.closed or not self.active or self.subview != 'downloaded':
            return
        owner = self.services._unread_account()
        values = await asyncio.to_thread(self.services.new_unread_snapshot)
        if (not values or self.closed or not self.active or owner is None or
                owner != self.services._unread_account()):
            return
        values = tuple(wid for wid in values if self.state.snapshot.work_for_id(wid) is not None)
        if not values:
            return
        self._unread_tour = values
        self._unread_tour_owner = owner
        self._unread_tour_epoch += 1
        self._build_viewer_state()
        await self._open_unread_tour_work(values[0], self._unread_tour_epoch, first=True)

    async def _open_unread_tour_work(self, work_id, epoch, *, first=False):
        page = await asyncio.to_thread(self.services.verified_saved_first_page, work_id)
        if (page is None or self.closed or not self.active or epoch != self._unread_tour_epoch
                or self._unread_tour is None or work_id not in self._unread_tour
                or self._unread_tour_owner != self.services._unread_account()
                or (not first and not self._viewer_state.viewer_open)):
            return
        if self._saved_display_identity(work_id, page) is None:
            return
        super().open(work_id, page)

    def apply_filters(self, filters: LibraryFilters) -> bool:
        if not isinstance(filters, LibraryFilters):
            raise TypeError("filters must be LibraryFilters")
        if not self._filters_editable() or filters == self.filters:
            return False
        self._invalidate_capacity()
        if self.similarity is not None:self.similarity.invalidate()
        old_filters = self.filters
        self.filters = filters
        self._bookmark_open_epoch += 1
        self.state.set_filters(filters)
        self._schedule_ai_tag_refresh()
        if self.search_scope == 'pixiv' and old_filters.exclude_ai != filters.exclude_ai:
            self._pixiv_ai_dirty = True
            if self.subview == 'downloaded' and (
                    self.navigation_view is None or self.state.query.strip() == self._requested_pixiv_query):
                self._schedule_pixiv_search()
        bookmark_state = getattr(self, 'bookmark_state', None)
        if bookmark_state is not None:
            bookmark_state.set_filters(filters)
        self.close_viewer(restore_focus=False)
        self._clear_pages()
        self.render_authors()
        if self.bookmarks is not None:
            self.bookmarks.refresh(reset_controls=True)
        self._sync_panels()
        self._restore_scroll(self.authors_scroll, reset=True)
        self._schedule_legacy_capacity_restore()
        if self.bookmarks is not None and self.client.has_socket_connection:
            self.client.run_javascript(
                f"const node=document.getElementById('{self.bookmarks.scroll.html_id}');"
                "if(node){node.__pvBookmarkScroll=0;node.scrollTop=0;}")
        return True

    def show_subview(self, subview: str) -> None:
        if self.navigation_view is not None or self.closed or not self.active or subview not in {"downloaded", "bookmarks"}:
            return
        if subview == self.subview:
            return
        if self.subview == 'downloaded':
            self._pixiv_epoch += 1
        if self.similarity is not None:self.similarity.invalidate()
        self.close_viewer(restore_focus=False)
        self._bookmark_open_epoch += 1
        self._invalidate_capacity()
        self.subview = subview
        scope = getattr(self, '_partial_scope', None)
        if scope is not None:
            had = scope.adopted
            scope.enable(self.active and subview == 'downloaded')
            if had and subview != 'downloaded':
                self.reload(preserve=True)
        if subview == 'downloaded':self._legacy_auto_attempted=set()
        self._sync_panels()
        self._schedule_legacy_capacity_restore()
        if subview == "bookmarks":
            self._show_saved_bookmarks()
        elif self.search_scope == 'pixiv' and self.state.query and (self.pixiv_query is None or self._pixiv_ai_dirty):
            self._schedule_pixiv_search()

    def _sync_bookmark_view_history(self) -> bool:
        bookmark_state = getattr(self, 'bookmark_state', None)
        if bookmark_state is None:
            return False
        viewed_fn = getattr(self.services, 'viewed_work_ids', None)
        if viewed_fn is None:
            return False
        viewed_ids, authoritative = viewed_fn()
        return bookmark_state.set_view_history(viewed_ids, authoritative=authoritative)

    def _show_saved_bookmarks(self):
        self._sync_bookmark_view_history()
        self._adopt_service_bookmarks()
        if not self.bookmark_state.has_remote_cache and self.services.bookmark_auto_refresh_enabled():
            self.refresh_bookmarks(automatic=True)

    def _record_bookmark_snapshot(self, token):
        # Retained rows can outlive another view's shared publication. Keep
        # the displayed rows and their completeness label on the same token.
        self._bookmark_snapshot_token = token
        self._bookmark_snapshot_partial = bool(getattr(self.services, 'bookmark_snapshot_is_partial', False))

    def _adopt_service_bookmarks(self):
        remote = self.services.bookmark_remote_snapshot()
        fetched_at = self.services.bookmark_cache_fetched_at
        snapshot_token = self.services.bookmark_snapshot_token()
        if remote is not None and (self.bookmark_state.loaded_at != fetched_at
                                   or self._bookmark_snapshot_token is not snapshot_token
                                   or not self.bookmark_state.has_remote_cache):
            self._record_bookmark_snapshot(snapshot_token)
            self.bookmark_state.adopt_cache(remote, self.services.bookmark_local_snapshot(), fetched_at)
            self._refresh_bookmark_projection()
            if self._viewer_state.viewer_open and self.bookmarks is not None:
                self.bookmarks.refresh()

    def _refresh_bookmark_projection(self, *, refresh_local=False):
        self._sync_bookmark_view_history()
        if refresh_local:
            self.bookmark_state.replace_local(self.services.bookmark_local_snapshot())
        if self._viewer_state.viewer_open:
            self._bookmark_projection_pending = True
            return
        # An unchanged library can skip the reload. Publish the bookmark list once either way.
        if not refresh_local:
            self._sync_managed_bookmarks()
        self.reload(preserve=True, after_viewer=True, refresh_bookmark_view=False)
        if self.bookmarks is not None:
            self.bookmarks.refresh()
        self._acknowledge_managed_save()

    def close_viewer(self, *, restore_focus=True, apply_deferred=True):
        similar = getattr(self, 'similarity', None)
        suspended = similar is not None and similar.viewer_origin is not None
        similar_current = suspended and self._viewer_state.viewer_open and similar._valid()
        self._bookmark_open_epoch += 1
        # Closing this viewer alone must not retire its still-current result list.
        if similar_current and self._similar_origin_epoch is not None:
            self._similar_origin_epoch[0] = self._bookmark_open_epoch
        unread_tour = self._unread_tour is not None
        if unread_tour:
            # A pending mark-read can publish count=0 *after* this close.
            self._retain_unread_origin_for = self._unread_tour_owner if (
                restore_focus and self.active and not self.closed) else None
        self._unread_tour = None
        self._unread_tour_owner = None
        self._unread_tour_epoch += 1
        was_open = self._viewer_state.viewer_open
        returns_to_redraw = (was_open and restore_focus and self.active and not self.closed
                             and (self._bookmark_projection_pending
                                  or (apply_deferred and (self._remote_retired or self._reload_after_viewer))))
        page_key, self._viewer_focus_page = self._viewer_focus_page, None
        author = self.state.selected_author_id
        artwork = self._viewer_state.selected_artwork
        bookmark_id = artwork.work_id if artwork is not None and self.subview == 'bookmarks' else None
        focus_unread_origin = (was_open and unread_tour and restore_focus and self.active and not self.closed)
        # Let only one queued restore claim focus, including the exact result card.
        super().close_viewer(restore_focus=restore_focus and not (
            returns_to_redraw or focus_unread_origin or suspended))
        if getattr(self, 'bookmark_state', None) is not None and self._sync_bookmark_view_history() and self.subview == 'bookmarks':
            self._bookmark_projection_pending = True
        if self._bookmark_projection_pending and not self.closed and self.active:
            self._bookmark_projection_pending = False
            self._refresh_bookmark_projection()
        if apply_deferred and was_open and not self.closed and self.active:
            if self._remote_retired:
                self.set_search_scope('library')
            elif self._reload_after_viewer:
                self.reload(preserve=True, history_only=self._history_only_after_viewer)
        if suspended:
            key = similar.resume_from_viewer(restore_focus and similar_current)
            if key is not None:
                self.viewer.focus_after_close(similar.results, opener=self._page_opener(key, similar.results))
                return
        if focus_unread_origin and not self.closed and self.active:
            self.viewer.focus_after_close(
                self.new_unread_button,
                opener=f"document.getElementById({json.dumps(self.new_unread_button.html_id)})",
            )
        elif returns_to_redraw:
            self._focus_rebuilt_opener(page_key, author, bookmark_id)
        scope = getattr(self, '_partial_scope', None)
        if scope is not None:
            scope.resume()

    def _focus_rebuilt_opener(self, page_key, author, bookmark_id):
        if self.closed or not self.active:
            return
        if self.subview == 'bookmarks':
            target = self.bookmarks.heading
            grid = self.bookmarks.grid
            self.viewer.focus_after_close(target, opener=(
                f"[...(document.getElementById('{grid.html_id}')"
                "?.querySelectorAll('[data-testid=bookmark-card]') || [])]"
                f".find(card => card.dataset.workId === {json.dumps(bookmark_id)})"
                "?.querySelector('[data-testid=bookmark-open][tabindex=\"0\"]')"
            ))
            return
        elif self.state.selected_author_id is not None:
            card = self.page_cards.get(page_key)
            if card is not None and not card['disabled']:
                self.viewer.focus_after_close(self.page_grid, opener=self._page_opener(page_key))
                return
            target = self.detail_title
        else:
            if author in self.author_cards:
                self.viewer.focus_after_close(self.author_grid, opener=self._author_opener(author))
                return
            target = self.heading
        self.viewer.focus_after_close(target)

    def refresh_bookmarks(self, *, automatic=False) -> None:
        """Restore saved bookmarks automatically; fetch from Pixiv on request."""
        if self.closed or not self.active or self.subview != "bookmarks" or self._bookmark_refreshing:
            return
        if (self.services.live_client is None and self.services.library_repository is None
                and self.services.bookmark_remote_snapshot() is None):
            return
        epoch = self.bookmark_state.begin_fetch(silent=automatic and self.bookmark_state.has_remote_cache)
        if epoch is None:
            return
        if self.similarity is not None:self.similarity.invalidate()
        if self.services.library_repository is not None or self.services.live_client is not None:
            from nicegui import background_tasks
            self._bookmark_refreshing = True
            self.bookmarks.refresh()
            background_tasks.create(self._refresh_bookmarks_async(epoch, automatic=automatic))
            return
        try:
            remote = self.services.bookmark_remote_snapshot()
        except Exception:
            self.bookmark_state.complete_fetch(epoch, (), ok=False)
        else:
            if self.bookmark_state.complete_fetch(epoch, remote, ok=True):
                self._record_bookmark_snapshot(self.services.bookmark_snapshot_token())
        if self.bookmarks is not None:
            self.bookmarks.refresh()

    _bookmark_view_timeout = 180.0

    async def _refresh_bookmarks_async(self, epoch: int, *, automatic=False) -> None:
        from ..pixiv_read_client import ReadDeadlineExceeded, read_deadline_scope
        from ..request_policy import read_operation_owner, request_scope, ReadOperationCancelled

        def current():
            return (not self.closed and self.active and self.subview == 'bookmarks'
                    and not getattr(self.services, 'closing', False)
                    and self.bookmark_state.epoch == epoch)

        loop = asyncio.get_running_loop()

        def update_stage(stage):
            if (current() and self.bookmark_state.update_fetch_stage(epoch, stage)
                    and self.bookmarks is not None):
                self.bookmarks.refresh_fetch_stage()

        def observe(stage):
            # Service stages may originate on a worker. Do not let a late
            # callback from a timed-out/hidden view overwrite its next result.
            loop.call_soon_threadsafe(update_stage, stage)

        try:
            async with asyncio.timeout(self._bookmark_view_timeout):
                with (read_operation_owner(current) as checkpoint, request_scope(allow_retry=False),
                      observe_bookmark_refresh(observe),
                      read_deadline_scope(monotonic() + self._bookmark_view_timeout)):
                    if automatic:
                        update_stage('saved')
                        remote, local = await self.services.refresh_bookmark_cache(automatic=True)
                    else:
                        remote, local = await self.services.refresh_bookmark_cache()
                    checkpoint()
        except (TimeoutError, ReadDeadlineExceeded):
            accepted = self.bookmark_state.complete_fetch(
                epoch, (), ok=False, refusal_notice=BOOKMARK_TIMEOUT_MESSAGE)
        except ReadOperationCancelled:
            accepted = self.bookmark_state.cancel_fetch(epoch)
        except Exception as error:
            from .network_stop_message import refusal_kind, refusal_message
            notice = refusal_message(error) if refusal_kind(error) else None
            accepted = self.bookmark_state.complete_fetch(epoch, (), ok=False, refusal_notice=notice)
        else:
            if remote is None:
                accepted = self.bookmark_state.cancel_fetch(epoch)
                if accepted and not self.closed and self.bookmarks is not None:
                    with self.client:
                        self.bookmarks.refresh()
                return
            accepted = self.bookmark_state.complete_fetch(epoch, remote, ok=True)
            if accepted:
                self._record_bookmark_snapshot(self.services.bookmark_snapshot_token())
                self.bookmark_state.loaded_at = self.services.bookmark_cache_fetched_at
                self.bookmark_state.replace_local(local)
                if automatic:
                    self._refresh_bookmark_projection()
                else:
                    self.close_viewer(restore_focus=False)
                    self._bookmark_open_epoch += 1
                    self._resolved_bookmark_artwork.clear()
                    self.reload(preserve=True)
        finally:
            self._bookmark_refreshing = False
        if not accepted and not self.closed and self.active and self.subview == 'bookmarks':
            with self.client:
                self._adopt_service_bookmarks()
        if accepted and not self.closed and self.bookmarks is not None:
            with self.client:
                self.bookmarks.refresh()

    def _viewer_work_ids(self) -> tuple[str, ...]:
        if self._unread_tour is not None:
            return self._unread_tour
        if self.subview == 'bookmarks':
            return tuple(wid for wid, card in self.bookmarks.cards.items() if not card['disabled'])
        if self._viewer_focus_page is not None:
            return tuple(dict.fromkeys(wid for (wid, _), card in self.page_cards.items()
                                       if not card['disabled']))
        return ()

    def _viewer_display_only(self, work_id):
        work = self.state.snapshot.work_for_id(work_id)
        return bool(work and work.display_only_pages)

    def _sync_page_position(self):
        art = self._viewer_state.selected_artwork
        work = self.state.snapshot.work_for_id(art.work_id) if art is not None else None
        if work and work.display_only_pages:
            shown = tuple(work.display_only_pages[i] for i in self._shown_spread())
            self.viewer.set_page_position(shown, work.display_only_pages[-1] + 1,
                                          self._viewer_reading_position())
            return
        super()._sync_page_position()

    def _saved_display_identity(self, work_id, page):
        provider = self._image_provider
        try:
            if (self._stage2_pin is not None or not provider.shelf_is_current()
                    or not provider.shelf_can_open(work_id) or provider.is_remote_view(work_id)):
                return None
            identity = provider.source_page_identity(work_id, page)
            return identity if identity is not None and identity.work_id == work_id else None
        except (AttributeError, KeyError, OSError, ValueError, RuntimeError):
            return None

    def _load_displayed_ai_tags(self, identity):
        serial = self._open_serial
        page = self._viewer_state.selected_page
        async def load():
            try:
                values, epoch = await asyncio.to_thread(self.services.saved_tag_snapshot_with_epoch)
            except Exception:
                return
            if (epoch is None or self.closed or not self.active or self._open_serial != serial
                    or not self._viewer_state.viewer_open or self._viewer_state.selected_id != identity.work_id
                    or self._viewer_state.selected_page != page or self.services.saved_tag_epoch() != epoch
                    or self._saved_display_identity(identity.work_id, page) != identity):
                return
            self.viewer.set_ai_predictions(values.get(identity.work_id, ()))
        try:
            asyncio.get_running_loop().create_task(load())
        except RuntimeError:
            return

    def _open_viewer_work(self, work_id: str) -> None:
        if self._unread_tour is not None:
            self._unread_tour_epoch += 1
            asyncio.create_task(self._open_unread_tour_work(work_id, self._unread_tour_epoch))
            return
        if self.subview == 'bookmarks':
            self.open_bookmark(work_id)
        elif self._viewer_display_only(work_id):
            for (wid, page), card in self.page_cards.items():
                if wid == work_id and not card['disabled']:
                    self.open_page(wid, page)
                    break
        else:
            self.open_page(work_id, 0)

    def _build_viewer_state(self) -> None:
        # Local data wins for downloaded works; remote-only entries must also
        # exist in the viewer instead of being silently ignored on click.
        snapshot = self._projected_library_snapshot()
        bookmark_state = getattr(self, 'bookmark_state', None)
        bookmark_items = bookmark_state.items if bookmark_state is not None else ()
        resolved_key = tuple(sorted(self._resolved_bookmark_artwork.items()))
        provider = self._image_provider
        cached = self._viewer_state_key
        if (cached is not None and not self._viewer_state.closed
                and cached[0] is snapshot and cached[1] is bookmark_items
                and cached[2] == resolved_key and cached[3] is provider):
            return
        artwork = {work.work_id: work.artwork for work in snapshot.works}
        for card in bookmark_items:
            artwork.setdefault(card.work_id,
                provider.artwork_for(card.work_id) or
                self._resolved_bookmark_artwork.get(card.work_id, card.artwork))
        self._viewer_state.close()
        self._viewer_state = GalleryState(artwork.values())
        self._viewer_state_key = (snapshot, bookmark_items, resolved_key, provider)

    def open_bookmark(self, work_id: str) -> None:
        if (self.closed or not self.active or self.subview != "bookmarks"
                or work_id not in {card.work_id for card in self.bookmark_state.items}):
            return
        if not self._image_provider.can_open(work_id):
            return
        if not self._uses_stage2(work_id) and self._image_provider.needs_metadata(work_id):
            from nicegui import background_tasks
            self._bookmark_open_epoch += 1
            epoch, provider = self._bookmark_open_epoch, self._image_provider
            background_tasks.create(self._open_unknown_bookmark(work_id, epoch, provider))
            return
        self._bookmark_open_epoch += 1
        self._build_viewer_state()
        super().open(work_id, 0)

    async def _open_unknown_bookmark(self, work_id, epoch, provider):
        def current():
            return (not self.closed and self.active and self.subview == "bookmarks"
                    and epoch == self._bookmark_open_epoch and self._image_provider is provider
                    and work_id in self.bookmarks.cards)

        if not current():
            return
        try:
            artwork = await asyncio.to_thread(provider.prepare_artwork, work_id)
        except Exception:
            if current():
                self.bookmarks.message.set_text("作品情報を取得できませんでした。もう一度作品を選択してください")
                self.bookmarks.message.set_visibility(True)
            return
        if not current():
            return
        self._resolved_bookmark_artwork[work_id] = artwork
        with self.client:
            self._build_viewer_state()
            super().open(work_id, 0)

    def _sync_recovery_notice(self) -> None:
        parts = []
        legacy = getattr(self.services, 'legacy_quarantine', None)
        if legacy is not None:
            text = legacy.recovery_notice()
            if text:
                parts.append(text)
        managed_notice = getattr(self.services, 'managed_unreadable_notice', None)
        if callable(managed_notice):
            text = managed_notice()
            if text:
                parts.append(text)
        self.recovery_notice.set_text('。'.join(parts))

    def _reload_source(self, snapshot, local_token):
        return (snapshot, local_token, self.search_scope, self._pixiv_records, self._excluded_search_ids()
                if self.search_scope == 'pixiv' else ())

    def reload(self, *, preserve: bool = False, after_viewer: bool = False,
               refresh_bookmark_view: bool = True, history_only: bool = False, _projection=None) -> None:
        if self.closed or not self.active:
            return
        if after_viewer and self._viewer_state.viewer_open:
            self._history_only_after_viewer = history_only and (
                not self._reload_after_viewer or self._history_only_after_viewer)
            self._reload_after_viewer = True
            return
        scope = getattr(self, '_partial_scope', None)
        if _projection is None and preserve and scope is not None and scope.return_busy and scope.available():
            # On tab return the current full shelf cannot decide whether the
            # remembered author still exists. Resolve once with a fresh local pin.
            if scope.changed():
                scope.refresh()
            return
        if history_only and preserve and self.search_scope == 'library' and not self.load_error:
            self._reload_after_viewer = self._history_only_after_viewer = False
            self._queue_history_refresh()
            return
        if _projection is None and scope is not None and scope.adopted and scope.available():
            # Keep the private rows/reader together until the replacement
            # arrives. A past/ongoing global reload is not a new display.
            if scope.changed():
                scope.refresh()
            if scope.displayed_snapshot() is not self.state.snapshot:
                self._queue_history_refresh()
            if refresh_bookmark_view:
                if self._sync_managed_bookmarks() and self.bookmarks is not None:
                    self.bookmarks.refresh(reset_controls=not after_viewer)
                self._acknowledge_managed_save()
            return
        if _projection is None and preserve and self._rendered_source is not None and not self.load_error:
            try:
                current = self.services.acquire_library_images()
                try:
                    source = self._reload_source(self.services.library_snapshot(), current.token)
                finally:
                    current.close()
            except Exception:
                source = None  # Let the normal reload path report the read failure.
            if source == self._rendered_source:
                self._reload_after_viewer = False
                self._history_only_after_viewer = False
                self.refresh_error = False
                self.error_row.set_visibility(False)
                self._sync_recovery_notice()
                if self.search_scope == 'pixiv' and self.state.selected_author_id is None:
                    self.render_authors()
                if refresh_bookmark_view:
                    if self._sync_managed_bookmarks() and self.bookmarks is not None:
                        self.bookmarks.refresh(reset_controls=not after_viewer)
                    self._acknowledge_managed_save()
                return
        self._reload_after_viewer = False
        self._history_only_after_viewer = False
        previous_state = self.state
        saved_query = previous_state.query
        saved_sort = previous_state.sort_key
        saved_directions = dict(previous_state.sort_directions)
        saved_author = previous_state.selected_author_id
        saved_author_limit = previous_state.shown_author_count
        saved_page_limit = previous_state.shown_page_count
        initial_pin = None
        initial_token = None
        try:
            if _projection is None:
                base_snapshot = snapshot = self.services.library_snapshot()
            else:
                base_snapshot, snapshot = _projection[:2]
            apply_sparse = getattr(self.services, 'library_sparse_snapshot', None)
            if (self.navigation_view != 'bookmarks' and self.subview == 'downloaded'
                    and callable(apply_sparse)):
                # The service snapshot and all other views remain unchanged.
                try:
                    initial_pin = (_projection[2] if _projection is not None else
                                   self.services.acquire_library_images())
                    initial_token = getattr(initial_pin, "token", None)
                    snapshot, initial_pin = apply_sparse(snapshot, initial_pin)
                except Exception:
                    # This is a provider failure, not an empty or unreadable snapshot.
                    # Keep the previous cards, provider, and viewer until a load succeeds.
                    if initial_pin is not None:
                        initial_pin.close()
                    self.load_error = self.load_error or self._rendered_source is None
                    self.refresh_error = not self.load_error
                    self._sync_panels()
                    return
            if self.search_scope == 'pixiv' and self._pixiv_works:
                existing = {work.work_id for work in snapshot.works} | self._excluded_search_ids()
                snapshot = LibrarySnapshot(snapshot.works + tuple(
                    work for work in self._pixiv_works if work.work_id not in existing),
                    author_capacities=snapshot.author_capacities, author_names=snapshot.author_names)
            state = LibraryState(snapshot)
            state.set_filters(self.filters)
            state.set_new_unread(self._new_unread_ids or (), enabled=self._new_unread_enabled)
            if preserve:
                state.query = saved_query
                state.sort_key = saved_sort
                state.sort_directions.update(saved_directions)
                state._refresh_matches()
                while state.shown_author_count < saved_author_limit and state.has_more_authors:
                    state.load_more_authors()
                if saved_author is not None and state.open_author(saved_author, restore=True):
                    while state.shown_page_count < saved_page_limit and state.has_more_pages:
                        state.load_more_pages()
            viewer_state = (GalleryState(()) if self.navigation_view == 'bookmarks'
                            else GalleryState(work.artwork for work in snapshot.works))
        except Exception:
            # 読取失敗を「保存済み0件」へ置き換えない。例外内容を画面へ出さない。
            if initial_pin is not None:
                initial_pin.close()
            load_failed = True
            state = LibraryState(LibrarySnapshot(()))
            viewer_state = GalleryState(())
        else:
            load_failed = False
            local = None
            try:
                local = (initial_pin if initial_pin is not None else _projection[2] if _projection is not None
                         else self.services.acquire_library_images())
                provider = local
                if self.search_scope == 'pixiv' and self._pixiv_records:
                    local_ids = {w.work_id for w in base_snapshot.works} | self._excluded_search_ids()
                    remote_ids = {r.work_id for r in self._pixiv_records} - local_ids
                    remote = self.services.acquire_recommendation_images(self._pixiv_records)
                    provider = _SearchImages(local, remote, remote_ids)
            except Exception:
                if local is not None:
                    local.close()
                self.load_error = self.load_error or self._rendered_source is None
                self.refresh_error = not self.load_error
                self._sync_panels()
                return

        if self.similarity is not None:self.similarity.invalidate()
        self.filter_panel.invalidate()
        self._invalidate_capacity(clear_values=True)
        if self._viewer_state.viewer_open or self.viewer.is_open:
            self.close_viewer(restore_focus=False, apply_deferred=False)
        previous_state.close()
        self._viewer_state.close()
        self._bookmark_open_epoch += 1
        self._resolved_bookmark_artwork.clear()
        self.state = state
        self._ai_tags_epoch = None
        self._viewer_state = viewer_state
        self._viewer_state_key = None
        if load_failed:
            self._clear_pages()
            if self.author_grid.publish([]):
                self._author_session = object()
            self.author_cards.clear()
            self.load_error = True
            self._sync_panels()
            return
        bookmark_state = getattr(self, 'bookmark_state', None)
        if bookmark_state is not None:
            bookmark_state.replace_known(work.artwork for work in snapshot.works)
        self._sync_recovery_notice()
        previous = self._image_provider
        if isinstance(local, PinnedLibraryImages):
            local.reuse_list_thumbnails(previous.local if isinstance(previous, _SearchImages) else previous)
        if isinstance(provider, _SearchImages) and isinstance(provider.remote, PinnedLibraryImages):
            provider.remote.reuse_list_thumbnails(previous.remote if isinstance(previous, _SearchImages) else None)
        self._image_provider = provider
        self._accepted_partial_input = _projection[2] if _projection is not None else None
        self._rendered_source = self._reload_source(base_snapshot, _projection[3] if _projection is not None else initial_token or local.token)
        # A history refresh can update counts while leaving every page action
        # unchanged. Let CardGrid compare the new cards before retiring clicks.
        retained_detail = (_projection is not None and preserve and saved_author is not None
                           and state.selected_author_id == saved_author)
        if not retained_detail and (not history_only or not preserve or saved_author is None
                or state.selected_author_id != saved_author or previous.token != local.token):
            self._clear_pages()
        previous.close()
        if refresh_bookmark_view:
            self._sync_managed_bookmarks()
            if self.bookmarks is not None:
                self.bookmarks.refresh(reset_controls=not after_viewer)
        # The dedicated bookmark tab constructs its viewer state on open.
        if self.navigation_view == 'downloaded' and bookmark_state is None:
            # The validated gallery above already contains this entire projection.
            self._viewer_state_key = (snapshot, (), (), provider)
        elif self.navigation_view != 'bookmarks':
            self._build_viewer_state()
        self.load_error = False
        self.refresh_error = False
        self.search_input.set_value(state.query)
        self.render_authors()
        if state.selected_author is not None:
            self.render_pages()
        self._sync_panels()
        self._schedule_legacy_capacity_restore()
        if preserve:
            self._restore_scroll(self.pages_scroll if state.selected_author is not None else self.authors_scroll)
        if refresh_bookmark_view:
            self._acknowledge_managed_save()
        scope = getattr(self, '_partial_scope', None)
        if scope is not None and _projection is None:
            scope.adopted = False
            scope.discard()
            scope.refresh()

    def _sync_managed_bookmarks(self):
        bookmark_state = getattr(self, 'bookmark_state', None)
        if bookmark_state is None or self._managed_save_seen == self.services.managed_library_revision:
            return False
        bookmark_state.replace_local(self.services.bookmark_local_snapshot())
        return True

    def _acknowledge_managed_save(self):
        if not (self.load_error or self.refresh_error):
            self._managed_save_seen = self.services.managed_library_revision
            if self._managed_save_failed is not None and self._managed_save_failed <= self._managed_save_seen:
                self._managed_save_failed = None

    def _save_generation_retired(self):
        return save_generation_retired(self.services)

    def _stop_retired_refresh(self):
        if not self._save_generation_retired():
            return False
        if self._managed_refresh_timer is not None:
            self._managed_refresh_timer.cancel()
        return True

    async def _refresh_after_managed_save(self):
        scope = getattr(self, '_partial_scope', None)
        if scope is not None and scope.enabled:
            if not scope.available():
                scope.enable(False)
            elif scope.pending:
                scope.resume()
            elif scope.changed():
                scope.refresh()
        if self.closed or self._stop_retired_refresh() or not self.active or self._refreshing:
            return
        try:
            self._sync_saved_tag_status()
        except PreferencesError:
            # close() runs in a worker and may race the initial check.
            if not self._stop_retired_refresh():
                raise
            return
        if (self.filters.include_ai_tags and not self._viewer_state.viewer_open
                and self._ai_tags_epoch != self.services.saved_tag_epoch()):
            self._schedule_ai_tag_refresh()
        unread_revision = getattr(self.services, '_unread_revision', 0)
        from ..saved_media_guard import verification_state
        verification = verification_state(self.services.managed_downloads)
        try:
            verification_revision = verification.coverage('image')[0] if verification is not None else None
        except RuntimeError:
            verification_revision = None
        if (not self._viewer_state.viewer_open and
                (unread_revision != self._new_unread_seen_revision or
                 verification_revision != self._new_unread_seen_verification or
                 self._new_unread_owner != self.services._unread_account())):
            self._new_unread_seen_revision = unread_revision
            self._new_unread_seen_verification = verification_revision
            await self._refresh_new_unread()
            if self.closed or self._stop_retired_refresh() or not self.active:
                return
        revision = self.services.settled_managed_save_revision()
        if revision is not None and revision not in (self._managed_save_seen, self._managed_save_failed):
            deferred = self._bookmark_projection_pending or (
                self._reload_after_viewer and not self._history_only_after_viewer)
            if (self._viewer_state.viewer_open and deferred
                    and self.services.managed_library_revision >= revision):
                return
            await self._refresh_from_disk(managed_revision=revision)

    async def refresh_from_disk(self) -> None:
        await self._refresh_from_disk()

    async def _refresh_from_disk(self, *, managed_revision=None) -> None:
        if (self.closed or not self.active or self._refreshing or
                not self.services.library_refresh_available):
            return
        self._refresh_epoch += 1
        epoch = self._refresh_epoch
        state = self.state
        self._refreshing = True
        if self.db_refresh_button is not None:
            self.db_refresh_button.disable()
        try:
            if managed_revision is None:
                await self.services.refresh_library_snapshot()
            else:
                await self.services.refresh_library_snapshot(pending_only=True)
        except Exception:
            if (not self.closed and not self._save_generation_retired() and self.active
                    and self.state is state and epoch == self._refresh_epoch):
                self._managed_save_failed = managed_revision
                self.refresh_error = True
                self._sync_panels()
        else:
            if (not self.closed and not self._save_generation_retired() and self.active and self.state is state and
                    epoch == self._refresh_epoch):
                # Keep searches/selections made while disk I/O was in progress.
                # A full reload or tab leave still invalidates state/epoch ownership.
                published = self.services.managed_library_revision
                if managed_revision is not None and published < managed_revision:
                    return
                if getattr(self, 'bookmark_state', None) is not None:
                    self._refresh_bookmark_projection(refresh_local=True)
                else:
                    self.reload(preserve=True, after_viewer=True)
                if not self._viewer_state.viewer_open and (self.load_error or self.refresh_error):
                    self._managed_save_failed = published
        finally:
            if epoch == self._refresh_epoch:
                self._refreshing = False
                if self.db_refresh_button is not None and not self.closed:
                    self.db_refresh_button.enable()

    def _can_open_author_shelf(self, author: AuthorSummary) -> bool:
        pin = self._image_provider
        if isinstance(pin, _SearchImages):
            pin = pin.local
        can_open = getattr(pin, 'shelf_can_open', None)
        return bool(callable(can_open) and any(can_open(work.work_id) for work in author.works))

    def _author_card_target(self, author: AuthorSummary) -> tuple[LibraryWork, str]:
        representative = author.representative
        if self._new_unread_enabled:
            by_id = {work.work_id: work for work in author.works}
            representative = next((by_id[wid] for wid in self._new_unread_ids or () if wid in by_id), representative)
        source = self._image_provider.url(representative.work_id, 0, 'thumb')
        if source:
            return representative, source
        can_open = getattr(self._image_provider, 'can_open', None)
        fallback = None
        for work in sorted(author.works, key=lambda item: item.last_backup or '', reverse=True):
            if self._new_unread_enabled and work.work_id not in (self._new_unread_ids or ()):
                continue
            if work.work_id == representative.work_id:
                continue
            try:
                candidate = self._image_provider.url(work.work_id, 0, 'thumb')
            except (ValueError, RuntimeError):
                continue
            if not candidate:
                continue
            if not callable(can_open) or can_open(work.work_id):
                return work, candidate
            if fallback is None:
                fallback = (work, candidate)
        return fallback if fallback is not None else (representative, '')

    def _author_card_work(self, author: AuthorSummary) -> LibraryWork:
        card_rep = self.author_cards.get(author.author_id, {}).get('representative_id')
        works = getattr(author, 'works', (author.representative,))
        return next((item for item in works if item.work_id == card_rep), author.representative)

    def _saved_thumbnail(self, work_id: str) -> bool:

        pin = self._image_provider
        if isinstance(pin, _SearchImages):
            if work_id in pin.remote_ids:
                return False
            pin = pin.local
        return isinstance(pin, PinnedLibraryImages) and pin.is_saved_still_thumbnail(work_id)

    def _make_author_card(self, author: AuthorSummary) -> dict:
        author_id = author.author_id
        target, source = self._author_card_target(author)
        ai_match = False
        if self.filters.include_ai_tags:
            needle = self.state.query.strip().casefold()
            for work in author.works:
                if self._new_unread_enabled and work.work_id not in (self._new_unread_ids or ()):
                    continue
                predictions = self.state._ai_tags.get(work.work_id, ())
                originals = {normalize_tag(tag) for tag in work.artwork.tags}
                ai_names = tuple(name for name, _ in predictions if normalize_tag(name) not in originals)
                if (ai_names and self.filters.matches_artwork(work.artwork, author_id=work.author_id,
                        apply_unread=False, ai_tags=ai_names) and
                        (bool(self.filters.include & {normalize_tag(name) for name in ai_names}) or
                         bool(needle and any(needle in name.casefold() for name in ai_names)))):
                    ai_match = True
                    break
        menu = [
            dict(key='author', label='作者ページを開く', icon='person',
                 enabled=bool(author_id),
                 testid='library-author-open-remote'),
            dict(key='saved', label='保存先を開く', icon='folder_open',
                 enabled=getattr(self.services.desktop, 'launcher', None) is not None,
                 testid='library-author-open-saved'),
        ]
        if self.similarity is not None:
            menu.insert(1, dict(key='similar', label='似た絵を探す', icon='image_search', enabled=True,
                                testid='library-author-similar-open'))
        return dict(work_id=author_id, representative_id=target.work_id, title=author.name, ai_match=ai_match,
                    src=source, open_without_image=True,
                    saved_thumb=bool(source) and self._saved_thumbnail(target.work_id),
                    profile=pixiv_url(author_id, author=True),
                    work_count=(sum(work.work_id in (self._new_unread_ids or ()) for work in author.works)
                                if self._new_unread_enabled else author.work_count), view_count=author.view_count,
                    capacity=format_capacity(author.capacity_bytes),
                    managed=(('管理保存 ' + format_capacity(self._managed_capacities[author_id]) +
                              ('（前回値）' if author_id in self._managed_capacity_failed else ''))
                             if author_id in self._managed_capacities else
                             ('管理保存 容量未計測' if author_id in self._managed_capacity_failed else None)),
                    menu_id='library-author-similar-context', menu=menu)

    @contextmanager
    def _card_urls(self):
        from ..managed_download_catalog import managed_card_urls
        legacy = getattr(self.services, 'legacy_quarantine', None)
        with managed_card_urls(), getattr(legacy, 'card_urls', nullcontext)():
            yield

    async def _on_author_grid_event(self, event):
        await self._author_grid_event(event.args)

    async def _author_grid_event(self, args):
        if (self.closed or not self.active or self.subview != 'downloaded' or self.load_error
                or self.state.selected_author_id is not None or type(args) is not dict
                or type(args.get('epoch')) is not int or args['epoch'] != self.author_grid.render_epoch):
            return
        if self.filters.include_ai_tags and (self._ai_tags_epoch is None or
                                            self._ai_tags_epoch != self.services.saved_tag_epoch()):
            self.state.set_ai_tags({})
            self._schedule_ai_tag_refresh()
            self.render_authors()
            return
        author_id, action = args.get('work_id'), args.get('action')
        card = self.author_cards.get(author_id) if type(author_id) is str else None
        if card is None:
            return
        session = self._author_session
        if action == 'open':
            self.open_author(author_id, session)
        elif any(item['key'] == action and item['enabled'] for item in card['menu']):
            if action == 'author':
                self.open_author(author_id, session)
            elif action == 'similar':
                await self.search_similar_author(author_id, session)
            elif action == 'saved':
                author = next((item for item in self.state.visible_authors
                               if item.author_id == author_id), None)
                if author is not None:
                    await self.open_author_saved(author, session, None)

    def _prefetch_bookmark_thumbnails(self, work_ids):

        pin = self._image_provider
        if isinstance(pin, _SearchImages):
            pin = pin.local
        if isinstance(pin, PinnedLibraryImages):
            owner = (self, 'bookmarks')
            if work_ids is None:
                pin.registry.cancel_thumbnail_prefetch(owner)
            else:
                pin.prefetch_thumbnails(owner, work_ids, bookmark=True)

    def _sync_card_grids_active(self):
        scope = getattr(self, '_partial_scope', None)
        active = (self.active and not self.closed and self.subview == 'downloaded' and not self.load_error
                  and not (scope is not None and scope.return_busy))
        has_author = self.state.selected_author_id is not None
        for grid, enabled in ((self.author_grid, active and not has_author),
                              (self.page_grid, active and has_author)):
            if grid.set_active(enabled) and enabled and grid.props['cards']:
                grid.retry_failed_images()
        self._sync_thumbnail_prefetch()

    def _sync_thumbnail_prefetch(self):
        active = self.active and not self.closed and self.subview == 'downloaded' and not self.load_error
        has_author = self.state.selected_author_id is not None
        pin = self._image_provider
        if active and isinstance(pin, _SearchImages):
            front = (tuple(page.work.work_id for page in self.state.visible_pages) if has_author
                     else tuple(author.representative.work_id for author in self.state.visible_authors))
            pin.remote.prefetch_thumbnails(self, (wid for wid in front if wid in pin.remote_ids))
        else:
            cancel = getattr(self.services.images, 'cancel_thumbnail_prefetch', None)
            if cancel is not None:
                cancel(self)

    def _author_opener(self, author_id):
        return (f"[...(document.getElementById('{self.author_grid.html_id}')"
                f"?.querySelectorAll('[data-author-id]') || [])]"
                f".find(card => card.dataset.authorId === {json.dumps(author_id)})"
                "?.querySelector('[data-testid=library-author-open]')")

    async def open_author_saved(self,author,session,menu):
        provider=self._image_provider
        target = self._author_card_work(author)
        def current():
            return (self.active and not self.closed and self.subview=='downloaded'
                    and self._author_session is session and self._image_provider is provider
                    and self.author_cards.get(author.author_id, {}).get('representative_id')
                    == target.work_id)
        if not current():return
        if menu is not None:menu.close()
        write = self._history_writer_for_open()
        try:
            await self.services.open_external_saved(target.work_id,
                catalog_token=provider.token,author_id=author.author_id,is_current=current)
        except ExternalViewerError as error:
            if current():
                self._show_external_viewer_error(str(error), retry_target=('author', author, session))
        except Exception:
            if current():notify_action('保存場所を開けませんでした。',type='negative')
        else:
            self._clear_external_viewer_notice()
            await self._record_external_view(write, target.artwork)

    async def open_remote_author(self,author_id,session,menu=None):
        if not self.active or self.closed or session is not self._author_session:return
        author=next((a for a in self.state.visible_authors if a.author_id==author_id),None)
        if author is None:return
        if menu is not None:menu.close()
        public = author_browse_available(self.services, self._viewer_reader(), author_id)
        if public or self._can_open_author_shelf(author):
            artwork = replace(author.representative.artwork, author_id=author_id, author=author.name)
            await self._open_author_art(artwork, saved_first=not public)

    def render_authors(self, *, changed_author_ids=None) -> None:
        if self.navigation_view == 'bookmarks':
            return
        visible = self.state.visible_authors
        previous = self.author_cards
        with self._card_urls():
            self.author_cards = {
                author.author_id: (previous[author.author_id]
                                   if changed_author_ids is not None
                                   and author.author_id not in changed_author_ids
                                   and author.author_id in previous
                                   else self._make_author_card(author))
                for author in visible
            }
        if self.author_grid.publish(list(self.author_cards.values()),
                                    action_fields=('representative_id', 'src', 'profile', 'menu', 'open_without_image'),
                                    context=(self.state.query, self.state.filters, self.search_scope)):
            self._author_session = object()
        if self.navigation_view == 'downloaded' and self.search_scope == 'library':
            record_library_cards(self.author_cards)
        total = self.state.total_author_count
        matched = self.state.matched_author_count
        filtered = bool(self.state.query) or self.filters != LibraryFilters() or self._new_unread_enabled
        count = f"該当{matched} / 全{total}作者" if filtered else f"全{total}作者"
        if self.state.has_more_authors:
            count += f"（{self.state.shown_author_count}作者表示）"
        self.author_counter.set_text(count)
        if self.search_scope == 'pixiv' and self.pixiv_loading:
            self.empty.set_text('pixiv本体を検索中…')
        elif self.search_scope == 'pixiv' and self.pixiv_error:
            self.empty.set_text('pixiv本体の検索に失敗しました。再検索してください。')
        elif self._new_unread_enabled and self._new_unread_ids == ():
            self.empty.set_text('新着未読はありません（この機能を有効にした後に新しく保存した作品が表示されます）')
        else:
            self.empty.set_text("ダウンロード済みの作品がまだありません。"
                                "ダウンロードタブから作品を保存すると、ここに作者ごとに並びます。"
                                if not self.state.total_author_count
                                else "条件に合う作者がいません")
        self.empty.set_visibility(not visible)
        self.empty_clear.set_visibility(bool(not visible and self.state.total_author_count and not self.pixiv_loading and not self.pixiv_error))
        self.author_more_button.set_visibility(self.state.has_more_authors)
        startup = getattr(self.services, 'media_startup', None)
        if (self.navigation_view == 'downloaded' and self.search_scope == 'library'
                and getattr(startup, 'ready', False)):
            record_startup_phase('library_grid_final' if getattr(startup, 'background_done', False)
                                 else 'library_grid_early',
                                 count=len(self.state.snapshot.works), authors=total, visible=len(visible))

    def clear_empty_conditions(self) -> None:
        if not self._filters_editable():
            return
        self.filter_panel.clear()
        if self._new_unread_enabled:
            self.new_unread_filter.set_value(False)
        self.search_input.set_value("")
        self.search("")

    def more_authors(self) -> None:
        if (self.subview == "downloaded" and self.active and not self.closed
                and not self.load_error and self.state.load_more_authors()):
            self.render_authors()
            self._sync_thumbnail_prefetch()
            self._schedule_legacy_capacity_restore()

    def _clear_pages(self) -> None:
        self.page_cards.clear()
        if self.page_grid.publish([]):
            self._page_session = self._more_session = object()
        self.more_cell.set_visibility(False)

    def _make_page_card(self, page: PageRef) -> dict:
        work = page.work
        cover = getattr(self._image_provider, 'supports_novel_cover', None)
        variant = ('cover' if work.work_type == 'novel' and callable(cover)
                   and cover(work.work_id) else 'thumb')
        saved = format_local_date_or_time(work.last_backup)[:10] if work.last_backup else '保存日 不明'
        if saved == '不明':
            saved = '保存日 不明'
        count = work.artwork.bookmark_count
        partial_saved = bool(work.saved_source_pages)
        page_label = (work.saved_source_pages[page.page_no] + 1
                      if partial_saved else work.display_only_pages[page.page_no] + 1
                      if work.display_only_pages else page.legacy_page_no)
        source = self._image_provider.url(work.work_id, page.page_no, variant)
        saved_thumb = bool(source) and variant == 'thumb' and self._saved_thumbnail(work.work_id)
        can_external = (bool(source) and getattr(self.services, 'desktop', None) is not None
                        and self._image_provider.can_open_external(work.work_id))
        can_similar = bool(source) and self.similarity is not None and not work.display_only_pages
        from ..viewer_metadata import pixiv_url
        url = pixiv_url(work.work_id)
        menu_id = f'library-page-ctx-{work.work_id}-{page.page_no}'
        menu = [
            dict(key='similar', label='似た絵を探す', icon='image_search',
                 enabled=can_similar, href=None, testid=f'{menu_id}-similar'),
            dict(key='external', label='外部ビューアで開く', icon='open_in_new',
                 enabled=can_external, href=None, testid=f'{menu_id}-external'),
            dict(key='pixiv', label='pixivで作品ページを開く', icon='open_in_new',
                 enabled=url is not None, href=url, testid=f'{menu_id}-pixiv'),
        ]
        return dict(work_id=f'{work.work_id}/{page.page_no}', artwork_id=work.work_id,
                    page_no=page.page_no, title=work.artwork.title,
                    src=source,
                    saved_thumb=saved_thumb,
                    missing_label="この枚の画像は見つかりませんでした" if saved_thumb and page.page_no > 0 else None,
                    disabled=not source or not self._image_provider.can_open(work.work_id),
                    info=f'p.{page_label} ／ {"部分保存 ／ " if partial_saved else ""}{saved}',
                    partial_saved=partial_saved,
                    downloaded=(not work.display_only_pages and
                                work.work_id not in getattr(self._image_provider, 'remote_ids', ())),
                    count=f'★ {count:,}' if count is not None else None,
                    external=can_external,
                    similar=can_similar,
                    menu_id=menu_id,
                    menu=menu)

    async def _on_page_grid_event(self, event):
        await self._page_grid_event(event.args)

    async def _page_grid_event(self, args):
        if (self.closed or not self.active or self.subview != 'downloaded' or self.load_error
                or self.state.selected_author_id is None or type(args) is not dict
                or type(args.get('epoch')) is not int or args['epoch'] != self.page_grid.render_epoch):
            return
        key, action = args.get('work_id'), args.get('action')
        if action == 'more' and key is None:
            if self.more_cell.visible and self.more_button.enabled:
                self.more(self._more_session)
            return
        if type(key) is not str:
            return
        card = next((item for item in self.page_cards.values() if item['work_id'] == key), None)
        if card is None:
            return
        position = (card['artwork_id'], card['page_no'], self.state.generation, self._page_session)
        if action == 'open':
            self.open_page(*position)
        elif action == 'external' and card['external']:
            await self.open_external(*position)
        elif action == 'similar' and card['similar']:
            await self.search_similar(*position)

    def _page_opener(self, page_key, grid=None):
        work_id, page_no = page_key
        grid = self.page_grid if grid is None else grid
        return (f"[...(document.getElementById('{grid.html_id}')"
                f"?.querySelectorAll('[data-work-id][data-page-no]') || [])]"
                f".find(card => card.dataset.workId === {json.dumps(work_id)}"
                f" && card.dataset.pageNo === {json.dumps(str(page_no))})")

    async def open_external(self,work_id,page_no,generation,session):
        if (self.closed or not self.active or self.subview!='downloaded' or self.load_error
                or generation!=self.state.generation or session is not self._page_session
                or (work_id,page_no) not in self.page_cards or getattr(self,'_external_busy',False)
                or getattr(self.services,'desktop',None) is None
                or not self._image_provider.can_open_external(work_id)):return
        token=self._image_provider.token
        work = self.state.snapshot.work_for_id(work_id)
        write = self._history_writer_for_open()
        self._external_busy=True
        try:
            await self.services.open_external_saved(work_id,page_no+1,catalog_token=token)
        except ExternalViewerError as error:
            if not self.closed and self.active and generation==self.state.generation and session is self._page_session:
                self._show_external_viewer_error(str(error), retry_target=('page', work_id, page_no, generation, session))
        except Exception:
            if not self.closed and self.active and generation==self.state.generation and session is self._page_session:
                notify_action('保存場所を外部ビューアで開けませんでした。',type='negative')
        else:
            self._clear_external_viewer_notice()
            if work is not None:
                await self._record_external_view(write, work.artwork)
        finally:self._external_busy=False

    def _show_external_viewer_error(self, message: str, *, retry_target=None) -> None:
        banner = getattr(self, 'external_viewer_banner', None)
        if banner is None:
            notify_action(message, type='negative')
            return
        self._external_retry_target = retry_target
        self.external_viewer_message.set_text(message)
        has_settings = callable(getattr(self, '_on_open_preferences', None))
        self.external_viewer_settings_button.set_visibility(has_settings)
        self.external_viewer_settings_button.set_enabled(has_settings)
        self.external_viewer_retry_button.set_visibility(retry_target is not None)
        self.external_viewer_retry_button.set_enabled(retry_target is not None)
        banner.set_visibility(True)

    def _clear_external_viewer_notice(self) -> None:
        self._external_retry_target = None
        banner = getattr(self, 'external_viewer_banner', None)
        if banner is not None:
            banner.set_visibility(False)
            message = getattr(self, 'external_viewer_message', None)
            if message is not None:
                message.set_text('')

    def _open_external_viewer_settings(self) -> None:
        callback = getattr(self, '_on_open_preferences', None)
        if not callable(callback):
            return
        try:
            params = inspect.signature(callback).parameters
        except (TypeError, ValueError):
            params = {}
        if 'focus_key' in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
            callback(focus_key='external_viewer_path')
        else:
            callback()

    async def retry_external_open(self) -> None:
        target = getattr(self, '_external_retry_target', None)
        if target is None or self.closed or not self.active:
            return
        if target[0] == 'page':
            _, work_id, page_no, generation, session = target
            await self.open_external(work_id, page_no, generation, session)
        elif target[0] == 'author':
            _, author, session = target
            await self.open_author_saved(author, session, None)

    async def _record_external_view(self, write, artwork):
        if write is None:
            return
        try:
            await write(artwork, lambda: not getattr(self.services, 'closing', False))
        except Exception as error:
            getLogger(__name__).warning('External viewing history write failed (%s)', type(error).__name__)

    def _similar_work(self,work_id,page):
        work=self._projected_library_snapshot().work_for_id(work_id)
        if (work is None or type(page) is not int or not 1<=page<=work.page_count
                or not self._image_provider.can_open(work_id)):
            return None
        return work

    def _similar_image_url(self,work_id,page):
        return self._image_provider.url(work_id,page-1,'thumb') if self._similar_work(work_id,page) else None

    def _similar_title(self, work_id):
        work = self._projected_library_snapshot().work_for_id(work_id)
        return work.artwork.title if work is not None else ''

    async def search_similar_author(self,author_id,session,menu=None):
        provider=self._image_provider;epoch=[self._bookmark_open_epoch]
        def current():
            # History-only updates replace LibraryState. The author card session
            # survives them unless the grid retires its actions.
            return (not self.closed and self.active and not self.services.closing
                    and self.similarity is not None and not self.load_error
                    and self.subview=='downloaded'
                    and self.state.selected_author_id is None
                    and self._author_session is session and author_id in self.author_cards
                    and self._image_provider is provider and self._bookmark_open_epoch==epoch[0])
        if not current():return
        self._similar_origin_epoch=epoch
        author=next((item for item in self.state.visible_authors if item.author_id==author_id),None)
        if author is None:return
        if menu is not None:menu.close()
        representative=self._author_card_work(author)
        await self.similarity.show(representative.work_id,representative.artwork.title,1,
            query_candidates=tuple((work.work_id,work.artwork.title) for work in author.works),
            is_current=current)

    async def search_bookmark_similar(self,work_id):
        state=self.bookmark_state;session=self.bookmarks._session
        provider=self._image_provider;fetch_epoch=state.epoch;epoch=[self._bookmark_open_epoch]
        def current():
            return (not self.closed and self.active and not self.services.closing
                    and self.similarity is not None and not self.load_error
                    and self.subview=='bookmarks' and self.bookmark_state is state
                    and state.active and not state.closed and not state.loading
                    and state.epoch==fetch_epoch and self.bookmarks._session is session
                    and work_id in self.bookmarks.cards
                    and self._image_provider is provider and self._bookmark_open_epoch==epoch[0])
        if not current():return
        item=next((item for item in state.visible_items if item.work_id==work_id),None)
        if item is None:return
        self._similar_origin_epoch=epoch
        # An unsaved query is allowed to report its missing embedding. It must
        # never enter the remote bookmark-detail/image resolution path.
        await self.similarity.show(work_id,item.artwork.title,1,is_current=current)

    async def search_similar(self,work_id,page_no,generation,session):
        if (self.similarity is None or self.closed or not self.active or self.subview!='downloaded'
                or self.load_error or generation!=self.state.generation or session is not self._page_session
                or (work_id,page_no) not in self.page_cards):return
        work=self._similar_work(work_id,page_no+1)
        if work is None:return
        await self.similarity.show(work_id,work.artwork.title,page_no+1)

    def open_saved_work(self,work_id,page=1, *, keep_subview=False) -> bool:
        """Open an already available saved page; never resolves remote metadata."""
        if self.closed or not self.active or self.load_error:return False
        if self._similar_work(work_id,page) is None:return False
        if not keep_subview:self.show_subview('downloaded')
        self._viewer_focus_page = None
        self._build_viewer_state()
        super().open(work_id,page-1)
        return True

    def _open_similar(self,work_id,page):
        if self.closed or not self.active or self.similarity is None:return
        if self.open_saved_work(work_id,page,keep_subview=True) and self._viewer_state.viewer_open:
            self.similarity.suspend_for_viewer(work_id, page)
        else:
            self.similarity.notice.set_text('この保存画像を参照できません。ライブラリを更新してください。')

    def render_pages(self) -> None:
        author = self.state.selected_author
        if author is None:
            return
        cards = {}
        with self._card_urls():
            for page in self.state.visible_pages:
                previous = self.page_cards.get(page.key)
                data = self._make_page_card(page)
                cards[page.key] = previous if previous == data else data
        self.page_cards = cards
        if self.page_grid.publish(list(self.page_cards.values()),
                                   action_fields=('src', 'disabled', 'external', 'similar', 'menu')):
            self._page_session = self._more_session = object()
        self.more_cell.set_visibility(self.state.has_more_pages)
        detail_heading = (
            f"{author.name} の作品 "
            f"{sum(work.work_id in (self._new_unread_ids or ()) for work in author.works) if self._new_unread_enabled else author.work_count} 件"
            f"・画像 {self.state.total_page_count} 枚"
            + ('' if self._new_unread_enabled else '（絞り込みは作者一覧にのみ効きます）')
        )
        self.detail_title.set_text(detail_heading)
        self.detail_title.props['title'] = detail_heading
        self.unknown_note.set_text(
            f"うち{self.state.unknown_page_work_count}件はページ数が分からないため1枚だけ表示しています")
        self.unknown_note.set_visibility(bool(self.state.unknown_page_work_count))
        self.page_counter.set_text(
            f"{self.state.shown_page_count} / {self.state.total_page_count} 枚表示")

    def _bind_search_input(self) -> None:
        host_id = json.dumps(self.search_input.html_id)
        send = f"""const host = document.getElementById({host_id});
            if (!host) return;
            const serial = (host.__pvSearchSerial || 0) + 1;
            host.__pvSearchSerial = serial;
            emit({{value: current, serial}});"""
        self.search_input.on('update:model-value', self._search_input_changed, js_handler=f"""value => {{
            // Quasar can publish a debounced value after a later native key event.
            // Check the DOM after its render, including the null clear-button value.
            requestAnimationFrame(() => {{
                const item = document.getElementById({host_id});
                const input = item?.matches('input') ? item : item?.querySelector('input');
                const current = input?.value;
                if (typeof current !== 'string' || current !== (value ?? '')) return;
                {send}
            }});
        }}""")
        self.search_input.on('keydown.enter', self._submit_search, js_handler=f"""event => {{
            if (event.isComposing || event.keyCode === 229) return;
            const current = event.target?.value;
            if (typeof current !== 'string') return;
            {send}
        }}""")

    def _take_search_input(self, event) -> str | None:
        args = event.args
        if not isinstance(args, dict):
            return None
        value, serial = args.get('value'), args.get('serial')
        if not isinstance(value, str) or type(serial) is not int or serial <= self._search_event_serial:
            return None
        self._search_event_serial = serial
        return value

    def _search_input_changed(self, event) -> None:
        value = self._take_search_input(event)
        if value is not None:
            self.search(value)

    def _submit_search(self, event) -> None:
        value = self._take_search_input(event)
        if value is None:
            return
        previous = self.state.query
        self.search(value)
        if self.search_scope == 'pixiv' and (self.navigation_view is not None or self.state.query == previous):
            self.retry_pixiv_search()

    def search(self, value: str | None) -> None:
        if self.closed or not self.active or self.load_error or self.subview != "downloaded":
            return
        from ..viewer_metadata import work_id_from_pixiv_url
        query = value or ''
        if self.state.set_query(work_id_from_pixiv_url(query) or query):
            if self.search_scope == 'pixiv':
                if self.navigation_view is None:
                    self._schedule_pixiv_search()
                else:
                    self._pixiv_epoch += 1
                    self._pixiv_records = self._pixiv_works = ()
                    self._requested_pixiv_query = None
                    self.pixiv_error = self.pixiv_loading = False
                    self.pixiv_query = None
                    self.reload(preserve=True)
            self._invalidate_capacity()
            # Keep normal retirement after any viewer use, including a pending
            # request or focus callback. A never-used viewer needs no reset.
            if self._request_serial or self._viewer_state.viewer_open or self._bookmark_projection_pending:
                self.close_viewer(restore_focus=False)
            self._clear_pages()
            self.render_authors()
            self._sync_panels()
            self._restore_scroll(self.authors_scroll, reset=True)
            if getattr(self.services, 'legacy_capacity', None) is not None:
                # Coalesce searches without ignoring a concurrent cache write.
                self._search_capacity_delay = asyncio.get_running_loop().call_later(
                    0.8, self._resume_search_capacity)

    def _resume_search_capacity(self) -> None:
        self._search_capacity_delay = None
        self._schedule_legacy_capacity_restore()

    def set_search_scope(self, scope):
        from ..premium_read import borrowed_ready
        if self.closed or not self.active or scope not in ('library', 'pixiv'):
            return
        if scope == 'pixiv' and not borrowed_ready(self.services.external_vault):
            return
        if scope == self.search_scope:
            return
        if self.state.selected_author_id is not None:
            self.state.close_author()
        self.search_scope = scope
        self.search_input.props('debounce=200' if scope == 'pixiv' else 'debounce=50')
        self._remote_retired = False
        self._pixiv_epoch += 1
        self._pixiv_works = ()
        self._pixiv_records = ()
        self._requested_pixiv_query = None
        self.pixiv_query = None
        self.pixiv_error = False
        self.pixiv_loading = False
        self.pixiv_error_row.set_visibility(False)
        self.reload(preserve=True)
        listing = getattr(self, '_partial_scope', None)
        if listing is not None:
            listing.enable(self.active and scope == 'library')
        if scope == 'pixiv' and self.navigation_view is None:
            self._schedule_pixiv_search()

    def _excluded_search_ids(self):
        catalog = self.services.images.library
        pages = getattr(catalog, 'source_pages', {}) if catalog is not None else {}
        return {work_id for work_id, visible in pages.items() if not visible}

    def _sync_pixiv_submit(self, ready):
        query = self.state.query.strip()
        self.pixiv_submit.set_visibility(
            ready and self.active and not self.load_error and not self._remote_retired
            and self.navigation_view == 'downloaded' and self.subview == 'downloaded'
            and self.search_scope == 'pixiv' and not self.pixiv_loading and not self.pixiv_error
            and bool(query) and query != self._requested_pixiv_query)

    def refresh_search_scope(self):
        from ..premium_read import borrowed_ready
        if self.closed:
            return
        try:
            ready = borrowed_ready(self.services.external_vault)
        except Exception:
            ready = False
        if self.scope_pixiv.enabled != ready:
            self.scope_pixiv.set_enabled(ready)
        # A shell poll may change availability while the user is panning.
        # Retire the remote pin at once, keep a local image on screen, and
        # apply the scope change when the viewer closes.
        if not ready and self.search_scope == 'pixiv':
            self._retire_remote_images()
        if self._remote_retired and self.search_scope == 'pixiv' and not self._viewer_state.viewer_open:
            self.set_search_scope('library')
        self._sync_pixiv_submit(ready)

    def _retire_remote_images(self):
        if self._remote_retired:
            return
        self._remote_retired = True
        self._pixiv_epoch += 1
        self._pixiv_works = self._pixiv_records = ()
        provider = self._image_provider
        if not isinstance(provider, _SearchImages):
            return
        selected = self._viewer_state.selected_artwork if self._viewer_state.viewer_open else None
        provider.remote.close()
        if selected is not None and selected.work_id in provider.remote_ids:
            self.close_viewer(restore_focus=False)

    def retry_pixiv_search(self):
        if not self.closed and self.active and self.subview == 'downloaded' and self.search_scope == 'pixiv':
            self._schedule_pixiv_search()

    def _schedule_pixiv_search(self):
        if (self.closed or not self.active or self.subview != 'downloaded'
                or self.search_scope != 'pixiv' or self._remote_retired):
            return
        from nicegui import background_tasks
        self._pixiv_epoch += 1
        self._pixiv_ai_dirty = False
        epoch = self._pixiv_epoch
        self.pixiv_error = False
        self.pixiv_error_row.set_visibility(False)
        self.pixiv_query = None
        self._pixiv_works = ()
        self._pixiv_records = ()
        query = self.state.query.strip()
        self._requested_pixiv_query = query
        self.pixiv_submit.set_visibility(False)
        self.pixiv_loading = bool(query)
        self.reload(preserve=True)
        if not query:
            return
        filters = self.filters
        background_tasks.create(self._search_pixiv_async(epoch, query, filters))

    async def _search_pixiv_async(self, epoch, query, filters):
        from ..premium_read import borrowed_ready
        from ..personal_ranking import normalize_item
        from ..bookmark_remote_adapter import optional_bookmark_count
        from ..request_policy import check_read_gate, request_scope
        await asyncio.sleep(0)
        if self.closed or not self.active or self.subview != 'downloaded' or self.search_scope != 'pixiv' or epoch != self._pixiv_epoch:
            return
        def read():
            vault = self.services.external_vault

            def checkpoint():
                if (self.closed or not self.active or self.subview != 'downloaded' or self.search_scope != 'pixiv'
                        or epoch != self._pixiv_epoch or self.services.external_vault is not vault):
                    raise RuntimeError('stale search')

            with request_scope(checkpoint=checkpoint, before_send=checkpoint, wait_for_local_read_gate=True):
                checkpoint()
                if not borrowed_ready(vault):
                    raise RuntimeError('borrow unavailable')
                if self.services.managed_network_stop is not None:
                    check_read_gate(self.services.managed_network_stop.require_allowed, ensure_open=checkpoint)
                return vault.search(query, filters.bookmark_min, r18=filters.include_r18, exclude_ai=filters.exclude_ai)
        try:
            packet = await asyncio.to_thread(read)
            works, records = {}, {}
            for raw in packet['illusts']:
                row = normalize_item(raw)
                item = row['item']
                record = replace(item.record, created_at=row['create_date'],
                    bookmark_count=optional_bookmark_count(raw.get('total_bookmarks')))
                artwork = replace(record.as_artwork(), ai_type=item.ai_type)
                records.setdefault(record.work_id, record)
                works.setdefault(record.work_id, LibraryWork(artwork, record.author_id,
                    page_count_known=record.page_count_known,
                    work_type='ugoira' if record.illustration_type == 2 else 'illustration'))
        except Exception:
            if not self.closed and self.active and self.subview == 'downloaded' and self.search_scope == 'pixiv' and epoch == self._pixiv_epoch:
                self.pixiv_loading = False
                self.pixiv_error = True
                with self.client:
                    self.pixiv_error_row.set_visibility(True)
                    self.render_authors()
            return
        if self.closed or not self.active or self.subview != 'downloaded' or self.search_scope != 'pixiv' or epoch != self._pixiv_epoch:
            return
        try:
            still_ready = borrowed_ready(self.services.external_vault)
        except Exception:
            still_ready = False
        self.pixiv_loading = False
        if not still_ready:
            self.pixiv_error = True
            with self.client:
                self.pixiv_error_row.set_visibility(True)
                self.refresh_search_scope()
            return
        self.pixiv_query = query
        self._pixiv_works, self._pixiv_records = tuple(works.values()), tuple(records.values())
        with self.client:
            self.reload(preserve=True, after_viewer=True)

    def sort(self, key: str) -> None:
        if self.closed or not self.active or self.load_error or self.subview != "downloaded":
            return
        if self.state.select_sort(key):
            self._invalidate_capacity()
            self.close_viewer(restore_focus=False)
            self._clear_pages()
            self.render_authors()
            self._sync_panels()
            self._restore_scroll(self.authors_scroll, reset=True)
            self._schedule_legacy_capacity_restore()

    def open_author(self, author_id: str, session: object | None = None) -> None:
        if self.closed or not self.active or self.load_error or self.subview != "downloaded":
            return
        if session is not None and session is not self._author_session:
            return
        if self.state.open_author(author_id):
            self._clear_external_viewer_notice()
            self._invalidate_capacity()
            self.close_viewer(restore_focus=False)
            self._clear_pages()
            self.render_pages()
            self._sync_panels()
            self._restore_scroll(self.pages_scroll, reset=True)
            if self.client.has_socket_connection:
                self.client.run_javascript(f'''(() => {{
                    const detail = document.getElementById('{self.pages_panel.html_id}');
                    if (detail) detail.pvFocusOrigin = {self._author_opener(author_id)};
                    requestAnimationFrame(() => {{
                        const heading = document.getElementById('{self.detail_title.html_id}');
                        const authors = document.getElementById('{self.authors_panel.html_id}');
                        window.pvFocus.restore({{origin: heading, excluded: authors, retiring: true,
                            replaceFallback: authors}});
                    }});
                }})()''')

    def _receive_author_return(self, event) -> None:
        self.close_author(event)

    def close_author(self, event=None) -> None:
        if event is not None:
            generation = event.args
            if not (isinstance(generation, str) and 1 <= len(generation) <= 20
                    and generation.isascii() and generation.isdecimal()):
                return
            self.root.props['data-author-return-ack'] = generation
            if generation != str(self.state.generation):
                return
        if self.closed or not self.active or self.subview != "downloaded":
            return
        author_id = self.state.selected_author_id
        if not self.state.close_author():
            return
        self._clear_external_viewer_notice()
        if self._author_browser is not None:
            self._author_browser.hide()
        self.close_viewer(restore_focus=False)
        self._clear_pages()
        self._sync_panels()
        self._restore_scroll(self.authors_scroll)
        self._schedule_legacy_capacity_restore()
        if author_id in self.author_cards and self.client.has_socket_connection:
            self.client.run_javascript(f"""(() => {{
                const atViewport = window.pvFocus.viewportVersion();
                requestAnimationFrame(() => {{
                    const root = document.getElementById('{self.root.html_id}');
                    const detail = document.getElementById('{self.pages_panel.html_id}');
                    const authors = document.getElementById('{self.authors_scroll.html_id}');
                    const node = {self._author_opener(author_id)};
                    if (root?.dataset.active === 'true' &&
                        root.dataset.libraryGeneration === '{self.state.generation}')
                        window.pvFocus.restore({{origin: node, near: authors, atViewport,
                            excluded: detail, retiring: true, replaceFallback: detail}});
                }});
            }})()""")

    async def open_author_hub(self):
        if (not self.active or self.closed or self.subview != 'downloaded'
                or self.state.selected_author_id is None):
            return
        author = next((item for item in self.state.visible_authors
                       if item.author_id == self.state.selected_author_id), None)
        if author is not None:
            art = replace(author.representative.artwork, author_id=author.author_id)
            await self._open_author_art(art, saved_first=True)

    def open_page(self, work_id: str, page_no: int, generation: int | None = None,
                  session: object | None = None) -> None:
        if (self.closed or not self.active or self.load_error or self.subview != "downloaded" or
                (session is not None and session is not self._page_session) or
                (generation is not None and generation != self.state.generation)):
            return
        card = self.page_cards.get((work_id, page_no))
        if card is None or card.get('disabled'):
            return
        if not self._image_provider.can_open(work_id):
            return
        if self._viewer_focus_page is None or not self._viewer_state.viewer_open:
            self._viewer_focus_page = (work_id, page_no)
        super().open(work_id, page_no)

    def more(self, session: object | None = None) -> None:
        if (self.subview == "downloaded" and self.active and not self.closed and not self.load_error and
                (session is None or session is self._more_session) and
                self.state.load_more_pages()):
            self.render_pages()
            self._sync_thumbnail_prefetch()

    def change_size(self, size: str) -> None:
        if self.closed or not self.active:
            return
        if self._on_size_change is not None:
            self._on_size_change(size)
        else:
            self.apply_card_size(size)

    def apply_card_size(self, size: str) -> None:
        if size not in MAX_COLUMNS:
            raise ValueError("invalid card size")
        if self.closed:
            return
        self.card_size = size
        for grid in (self.author_grid, self.page_grid):
            grid.style(f"--pv-max-cols:{MAX_COLUMNS[size]}")
        if self.bookmarks is not None:
            self.bookmarks.apply_card_size(size)
        update_size_buttons(self.size_buttons, size)

    def _history_controls(self):
        state = self.state
        return (state.generation, state.query, state.filters, state.sort_key,
                tuple(state.sort_directions.items()), state.selected_author_id,
                state.shown_author_count, state.shown_page_count)

    def _displayed_history_snapshot(self):
        scope = getattr(self, '_partial_scope', None)
        return scope.displayed_snapshot() if scope is not None and scope.adopted else self.services.library_snapshot()

    def _queue_history_refresh(self):
        if self._history_refresh_task is None:
            self._history_refresh_task = asyncio.create_task(self._refresh_history_projection())

    async def _refresh_history_projection(self):
        from copy import copy

        try:
            while not self.closed and self.active and self.subview == 'downloaded':
                scope = getattr(self, '_partial_scope', None)
                if scope is not None and scope.return_busy:
                    return  # the returning pin will project the latest history
                if self._viewer_state.viewer_open:
                    self.reload(preserve=True, after_viewer=True, history_only=True)
                    return
                previous = self.state
                controls = self._history_controls()
                snapshot = self._displayed_history_snapshot()
                if snapshot is previous.snapshot:
                    return
                captured = copy(previous)
                captured.sort_directions = dict(previous.sort_directions)
                token = self._image_provider.token

                def project():
                    captured.snapshot = snapshot
                    captured._all_authors = snapshot.authors
                    captured._by_author = {a.author_id: a for a in captured._all_authors}
                    captured._refresh_matches()
                    selected = captured.selected_author_id
                    if selected is not None:
                        limit = captured._page_limit
                        captured._leave_detail()
                        if captured.open_author(selected, restore=True):
                            captured._page_limit = limit
                    changed = {a.author_id for a in captured.visible_authors
                               if previous._by_author.get(a.author_id) != a}
                    return captured, changed

                try:
                    updated, changed = await asyncio.to_thread(project)
                except Exception:
                    if not self.closed:
                        self.refresh_error = True
                        self.error_row.set_visibility(True)
                    return
                if self.closed or not self.active or self.subview != 'downloaded':
                    return
                if self.search_scope != 'library' or self._image_provider.token != token:
                    return
                if self._viewer_state.viewer_open:
                    self.reload(preserve=True, after_viewer=True, history_only=True)
                    return
                if (self.state is not previous or self._history_controls() != controls
                        or self._displayed_history_snapshot() is not snapshot):
                    continue
                with self.client:
                    self.state = updated
                    scope = getattr(self, '_partial_scope', None)
                    if scope is None or not scope.adopted:
                        self._rendered_source = self._reload_source(snapshot, token)
                    if previous.selected_author_id != updated.selected_author_id:
                        self._clear_pages()
                    self.render_authors(changed_author_ids=changed)
                    if updated.selected_author is not None:
                        self.render_pages()
                    self._sync_panels()
                    self.refresh_error = False
                    self.error_row.set_visibility(False)
                return
        finally:
            self._history_refresh_task = None

    def refresh_view_history(self):
        if self.closed:
            return
        if getattr(self, 'bookmark_state', None) is not None:
            changed = self._sync_bookmark_view_history()
            if changed and self.active and self.subview == 'bookmarks':
                if self._viewer_state.viewer_open:
                    self._bookmark_projection_pending = True
                elif getattr(self, 'bookmarks', None) is not None:
                    self.bookmarks.refresh()
        if self.active and self.subview == 'downloaded':
            self.reload(preserve=True, after_viewer=True, history_only=True)

    def explicit_save_refreshed(self):
        if not self.closed and self.active:
            with self.client:
                # This banner is independent of deferred viewer/scope redraws.
                self._sync_recovery_notice()
                if getattr(self, 'bookmark_state', None) is not None:
                    self._refresh_bookmark_projection(refresh_local=True)
                else:
                    self.reload(preserve=True, after_viewer=True)

    def set_active(self, active: bool) -> None:
        changed = self.active != bool(active)
        if changed:
            self._managed_save_failed = None
            if not active:
                self._clear_external_viewer_notice()
            self._pixiv_epoch += 1
            self._invalidate_capacity()
            self.filter_panel.invalidate()
            self._bookmark_open_epoch += 1
            self._refresh_epoch += 1
            self._refreshing = False
            if self.db_refresh_button is not None:
                self.db_refresh_button.enable()
        if bool(active) and not self.active:self._legacy_auto_attempted=set()
        self.active = bool(active)
        scope = getattr(self, '_partial_scope', None)
        if scope is not None:
            scope.enable(self.active)
        bookmark_reentry = active and changed and self.subview == 'bookmarks' and self.navigation_view == 'bookmarks'
        if bookmark_reentry:
            self.bookmark_state.replace_local(self.services.bookmark_local_snapshot())
            self._sync_bookmark_view_history()
            self._sync_managed_bookmarks()
            self.reload(preserve=True, after_viewer=True, refresh_bookmark_view=False)
            self._acknowledge_managed_save()
        if getattr(self, 'bookmarks', None) is not None:
            history_changed = (False if bookmark_reentry else
                               self._sync_bookmark_view_history() if self.active and self.subview == "bookmarks" else False)
            self.bookmarks.set_active(self.active and self.subview == "bookmarks")
            if history_changed and not changed:
                self.bookmarks.refresh()
        self._sync_card_grids_active()
        if active:
            if changed and not bookmark_reentry and (self.services.library_snapshot() is not self.state.snapshot
                            or self.services.managed_library_revision != self._managed_save_seen):
                self.reload(preserve=True, after_viewer=True)
            self.refresh_search_scope()
            if self._reload_after_viewer:
                self.reload(preserve=True, after_viewer=True, history_only=self._history_only_after_viewer)
        if changed:
            self._zip_export_epoch = uuid4().hex
            self.root.props['data-zip-export-epoch'] = self._zip_export_epoch
            self.zip_export_status.set_text('')
            self.zip_export_button.set_enabled(
                self.active and not self._zip_export_busy
                and self.state.selected_author_id is not None
                and bool(getattr(self.services, 'legacy_zip_export_available', False)))
            self.root.props["data-active"] = str(self.active).lower()
        if self._viewer_active != self.active:
            self.set_viewer_active(active)
        if self.similarity is not None:self.similarity.set_active(self.active and not self.load_error)
        if active:
            if self._bookmark_projection_pending and not self._viewer_state.viewer_open:
                self._bookmark_projection_pending = False
                self._refresh_bookmark_projection()
            if self.subview == 'bookmarks':
                self._show_saved_bookmarks()
            elif (self.search_scope == 'pixiv' and self.state.query
                  and (self.navigation_view is None or self.state.query.strip() == self._requested_pixiv_query)
                  and (self.pixiv_query is None or self._pixiv_ai_dirty)):
                self._schedule_pixiv_search()
            if changed:
                self._restore_scroll(self.pages_scroll if self.state.selected_author else self.authors_scroll)
            self._schedule_legacy_capacity_restore()

    def close(self) -> None:
        if self.closed:
            return
        self._invalidate_capacity()
        self.closed = True
        scope = getattr(self, '_partial_scope', None)
        if scope is not None:
            scope.close()
        if self._managed_refresh_timer is not None:
            self._managed_refresh_timer.cancel()
        self._pixiv_epoch += 1
        self.filter_panel.retire()
        if self.similarity is not None:self.similarity.close()
        self._bookmark_open_epoch += 1
        self._refresh_epoch += 1
        self.active = False
        self._sync_card_grids_active()
        self.state.close()
        if getattr(self, 'bookmarks', None) is not None:
            bookmark_state = getattr(self, 'bookmark_state', None)
            if bookmark_state is not None:
                bookmark_state.close()
            self.bookmarks.close()
        self._close_viewer_controller()
        self._viewer_state_key = None
        self._image_provider.close()
