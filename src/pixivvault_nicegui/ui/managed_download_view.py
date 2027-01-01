"""Per-client managed Pixiv bookmark download selection."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import logging
import re
from threading import Event, Lock
from time import monotonic
from uuid import uuid4

from nicegui import ui
from .artwork_status import DETAIL_UNCONFIRMED
from .action_controls import primary_button, secondary_button

from .view_lifetime import register_view_cleanup
from ..bookmark_remote_adapter import RemoteBookmark
from ..download_estimate import EstimateSelection
from ..author_download import AuthorTarget, Difference, filter_authors, select_author
from ..author_target_selection import MAX_SELECTED_AUTHORS, visible_authors, select_many_authors
from ..managed_download_requests import ManagedAuthorIntent
from ..job_service import JobCancelled
from ..pixiv_read_client import (ReadDeadlineExceeded, AuthenticationMissing, CookieSourceRejected,
                                 ArtworkNotFound, ArtworkUnavailable, ArtworkUnsupported,
                                 ArtworkDetailUnconfirmed)
from .job_views import _accepted_call, _browser_event
from .download_status_details import DownloadStatusDetails
from .download_estimate import DownloadEstimatePanel
from .network_stop_message import refusal_kind, refusal_message


def _refusal_or(error, text):
    # A stop, a busy record or an unreadable one is not "check the ID / connection".
    return refusal_message(error) if refusal_kind(error) else text

BOOKMARK_REFRESH_TIMEOUT = 45.0  # Maximum time without a completed page or stage change.
_REFRESH_LABELS = {'lock': '開始待ち', 'identity': '認証確認', 'network': '一覧取得',
                   'local': '保存状態照合', 'catalog': '保存済みデータ検証',
                   'publish': '一覧反映', 'cache': '一覧保存'}


class BookmarkRefreshInterrupted(JobCancelled):
    pass


def _supported(record: object) -> bool:
    return (isinstance(record, RemoteBookmark)
            and record.kind == "illustration"
            and type(record.illustration_type) is int
            and record.illustration_type in (0, 1))


class ManagedDownloadView:
    """Bookmark cache is read-only; only explicit selections enter the managed queue."""

    def __init__(self, services, *, on_open_preferences=None):
        self.services = services
        self.client = ui.context.client
        self.active = True
        self.closed = False
        self.busy = False
        self.refreshing = False
        self._refresh_cancel = None
        self._refresh_wakeup = None
        self._refresh_stage = 'lock'
        self._refresh_stopping = False
        self.looking_up = False
        self.author_loading = False
        self.author_media_view = None
        self.unfollowed_view = None
        self.author_diff_rows = ()
        self.author_diff_revision = -1
        self.author_diff_shown = 50
        self.author_remote_absent = ()
        self.author_inventory_complete = True
        self._legacy_scan_operations: dict[str, str] = {}
        self.author_targets: tuple[AuthorTarget, ...] = ()
        self.author_revision = 0
        self.follow_render_generation = 0
        self.follow_authors: tuple[AuthorTarget, ...] = ()
        self._mirrored_favorite = None
        self.follow_query = ''
        self.follow_shown = 48
        self.author_chips_shown = 48
        self.follow_sort_key = 'follow_order'
        self.follow_descending = False
        self.follow_favorites_only = False
        # Original unified Flet starts in "フォロー中の作者" (followed).
        # Choosing a mode only changes the local UI; it never starts a GET.
        self.target_mode = 'author'
        self._render_pending = False
        self.epoch = 0
        self._owner = uuid4().hex  # Server-owned, never accepted from a browser payload.
        self.selection_revision = 0
        self._render_session = object()
        self._pending_enqueues: set[asyncio.Task] = set()
        self._owner_released = False
        self.query = ""
        self.shown = 50
        self.selected: dict[str, RemoteBookmark] = {}
        self._independent_selection: dict[str, RemoteBookmark] = {}
        self._ordinary_records: dict[str, RemoteBookmark] = {}
        self._author_records: dict[str, RemoteBookmark] = {}
        self._available_author_intents: dict[str, ManagedAuthorIntent | None] = {}
        # Explicit-ID candidates belong to this client, not the shared
        # bookmark listing seen by another browser tab or client.
        self._direct_records: dict[str, RemoteBookmark] = {}
        self._operations: dict[str, str] = {}
        self.records: dict[str, RemoteBookmark] = {}
        self._choices = {}
        self._choice_serials = {}
        self._choice_generations = {}
        self._load_cached()
        with ui.column().classes("pv-jobs-view w-full").props(
            "data-testid=managed-download-view data-active=true data-epoch=0 data-selection-revision=0 data-author-revision=0 data-target-mode=author"
        ) as self.root:
            with ui.row().classes('w-full items-center'):
                self.bookmark_mode_button = ui.button('マイブックマーク', color=None).classes('pv-managed-mode').props(
                    'flat no-caps data-testid=managed-download-mode-bookmark')
                self.bookmark_mode_button.on('click', lambda event: self._mode_event(event, 'bookmark'),
                    js_handler=f"() => emit({{epoch:document.getElementById('{self.root.html_id}').dataset.epoch}})")
                self.author_mode_button = ui.button('フォロー中の作者', color=None).classes('pv-managed-mode').props(
                    'flat no-caps data-testid=managed-download-mode-author')
                self.author_mode_button.on('click', lambda event: self._mode_event(event, 'author'),
                    js_handler=f"() => emit({{epoch:document.getElementById('{self.root.html_id}').dataset.epoch}})")
            with ui.row().classes("pv-toolbar"):
                ui.label("Pixivブックマークからダウンロード").classes("pv-library-heading")
                self.search_input = ui.input(placeholder="作品名・作者・IDで検索").props(
                    "outlined dense clearable debounce=200 data-testid=managed-download-search"
                ).classes("pv-search pv-management-input")
                self.search_input.props['aria-label'] = '作品名・作者・IDで検索'
                self.search_input.on("update:model-value", self._search_event,
                    js_handler=f"value => emit({{value,epoch:document.getElementById('{self.root.html_id}').dataset.epoch}})")
                self.counter = ui.label().classes("pv-counter").props("data-testid=managed-download-count")
            self.refresh_button = ui.button("ブックマーク更新", color=None).props(
                "flat no-caps data-testid=managed-download-refresh")
            self.refresh_button.on("click", self._refresh_event,
                js_handler=f"() => emit({{epoch:document.getElementById('{self.root.html_id}').dataset.epoch}})")
            self.unfollowed_button = ui.button('未フォロー作者を確認', on_click=self.open_unfollowed).props(
                'flat no-caps data-testid=managed-download-unfollowed')
            with ui.row().classes("w-full items-center"):
                self.direct_input = ui.input(placeholder="単一作品ID（数字）").props(
                    "outlined dense data-testid=managed-download-direct-id").classes("pv-search pv-management-input")
                self.direct_input.props['aria-label'] = '単一作品ID（数字）'
                self.direct_button = ui.button("IDから作品を確認", color=None).props(
                    "flat no-caps data-testid=managed-download-direct-lookup")
                self.direct_button.on("click", self._lookup_event,
                    js_handler=f"() => emit({{epoch:document.getElementById('{self.root.html_id}').dataset.epoch}})")
            ui.label("ブックマーク以外の作品もIDで確認できます。確認だけでは保存・登録しません。").classes("pv-subtitle")
            with ui.column().classes('w-full gap-1').props('data-testid=managed-download-author-panel') as self.author_panel:
                with ui.row().classes("w-full items-center"):
                    self.author_input = ui.input(placeholder="作者ID（作品IDではありません）").props(
                        "outlined dense data-testid=managed-download-author-id").classes("pv-search pv-management-input")
                    self.author_input.props['aria-label'] = '作者ID（作品IDではありません）'
                    self.author_add_button = ui.button("作者を選択", color=None).props(
                        "flat no-caps data-testid=managed-download-author-add")
                    self.author_add_button.on("click", self._author_add_event,
                        js_handler=f"() => emit({{epoch:document.getElementById('{self.root.html_id}').dataset.epoch}})")
                    self.author_fetch_button = ui.button("選択作者の差分を確認", color=None).props(
                        "flat no-caps data-testid=managed-download-author-fetch")
                    self.author_fetch_button.on("click", self._author_fetch_event,
                        js_handler=f"() => {{const d=document.getElementById('{self.root.html_id}').dataset;emit({{epoch:d.epoch,authorRevision:d.authorRevision}})}}")
                    self.author_scan_button = None
                    if getattr(self.services, 'legacy_author_bridge', None) is not None:
                        self.author_scan_button = ui.button('作品の欠落を確認', color=None).props(
                            'flat no-caps data-testid=managed-download-author-scan')
                        self.author_scan_button.on('click', self._author_scan_event,
                            js_handler=f"() => {{const d=document.getElementById('{self.root.html_id}').dataset;emit({{epoch:d.epoch,authorRevision:d.authorRevision}})}}")
                self.author_selected_label = ui.label("選択作者 0 件").props(
                    "data-testid=managed-download-author-selection")
                self.author_chips = ui.column().classes('w-full gap-1').props(
                    'data-testid=managed-download-author-targets')
                self.author_status_label = ui.label().props(
                    "data-testid=managed-download-author-status role=status")
                self.author_diff_list = ui.column().classes('w-full gap-1 pv-author-diff-list').props(
                    'data-testid=managed-download-author-differences')
                self.author_remote_absent_list = ui.column().classes('w-full gap-1 pv-author-remote-absent-list').props(
                    'data-testid=managed-download-remote-absent')
                with ui.row().classes('w-full items-center'):
                    self.follow_refresh_button = ui.button('フォロー作者一覧を取得', color=None).props(
                        'flat no-caps data-testid=managed-download-follow-refresh')
                    self.follow_refresh_button.on('click', self._follow_refresh_event,
                        js_handler=f"() => emit({{epoch:document.getElementById('{self.root.html_id}').dataset.epoch}})")
                    self.follow_search_input = ui.input(placeholder='フォロー作者名・作者IDで絞り込み').props(
                        'outlined dense clearable debounce=200 data-testid=managed-download-follow-search').classes(
                            'pv-management-input pv-management-follow-search')
                    self.follow_search_input.props['aria-label'] = 'フォロー作者名・作者IDで絞り込み'
                    self.follow_search_input.on('update:model-value', self._follow_search_event,
                        js_handler=f"value => emit({{value,epoch:document.getElementById('{self.root.html_id}').dataset.epoch}})")
                with ui.row().classes('w-full items-center'):
                    self.follow_sort = ui.select({'follow_order':'フォロー登録順','name':'名前順','id':'作者ID順'},
                        value=self.follow_sort_key, label='並び替え').props('dense outlined data-testid=managed-download-follow-sort')
                    self.follow_sort.on_value_change(lambda e: self._set_follow_sort(e.value))
                    self.follow_direction = ui.button(icon='arrow_upward', color=None).classes('pv-hit28').props(
                        'flat dense data-testid=managed-download-follow-direction')
                    self.follow_direction.props['aria-label'] = '昇順'
                    with self.follow_direction:
                        self.follow_direction_tooltip = ui.tooltip('昇順')
                    self.follow_direction.on_click(lambda: self._set_follow_direction(not self.follow_descending))
                    self.follow_star_filter = ui.button('☆のみ', color=None).classes('pv-managed-star-filter').props(
                        'flat no-caps data-testid=managed-download-follow-star-only')
                    self.follow_star_filter.on_click(self._toggle_follow_stars)
                with ui.row().classes('w-full items-center'):
                    self.follow_all_button = ui.button('絞り込み結果を全部選ぶ', color=None).props(
                        'flat no-caps data-testid=managed-download-follow-select-all')
                    self.follow_all_button.on_click(self._select_visible_follow)
                    self.follow_clear_button = ui.button('選択を全部外す', color=None).props(
                        'flat no-caps data-testid=managed-download-follow-clear')
                    self.follow_clear_button.on_click(self._clear_follow_selection)
                    self.follow_star_add_button = ui.button('☆を対象にする', color=None).props(
                        'flat no-caps data-testid=managed-download-follow-star-add')
                    self.follow_star_add_button.on_click(self._select_favorite_follow)
                self.follow_counter = ui.label().classes('pv-counter').props('data-testid=managed-download-follow-count')
                self.follow_list = ui.column().classes('w-full gap-1').props(
                    'data-testid=managed-download-follow-list')
            ui.label("ブックマーク取得はGETのみ。元DBは変更せず、保存先は設定済みの専用フォルダーです。").classes("pv-subtitle")
            with ui.row().classes("w-full items-center gap-2"):
                self.notice = ui.label().props("data-testid=managed-download-notice role=status")
                self.settings_button = secondary_button(
                    "設定を開く", on_open_preferences, outline=True,
                    testid="managed-download-open-settings")
                self.settings_button.set_visibility(
                    on_open_preferences is not None and services.managed_downloads is None)
            self.details = DownloadStatusDetails(self, managed=True)
            with ui.row().classes("pv-download-body w-full"):
                with ui.column().classes('pv-download-candidates').props(
                        'data-testid=managed-download-bookmark-panel') as self.bookmark_panel:
                    with ui.row().classes('w-full items-center'):
                        self.bookmark_all_button = ui.button('表示中を全部選ぶ', color=None).props(
                            'flat no-caps data-testid=managed-download-bookmark-select-all')
                        self.bookmark_all_button.on_click(self._select_visible_bookmarks)
                        self.bookmark_clear_button = ui.button('選択を全部外す', color=None).props(
                            'flat no-caps data-testid=managed-download-bookmark-clear')
                        self.bookmark_clear_button.on_click(self._clear_bookmark_selection)
                    self.list = ui.column().classes("pv-jobs-scroll pv-download-candidates")
                with ui.column().classes("pv-download-targets"):
                    self.selection_count = ui.label().props("data-testid=managed-download-selection")
                    self.targets = ui.column().classes("w-full gap-1")
                    self.estimate = DownloadEstimatePanel(services)
                    self.submit_button = primary_button("キューへ追加", testid="managed-download-submit")
                    self.submit_button.on("click", self._submit_event,
                        js_handler=f"() => {{const d=document.getElementById('{self.root.html_id}').dataset;emit({{epoch:d.epoch,selectionRevision:d.selectionRevision}})}}")
        if getattr(services, "author_media", None) is not None:
            from .author_media_view import AuthorMediaView
            with self.root:
                with ui.column().classes('w-full').props('data-testid=managed-download-all-media-panel') as self.author_media_slot:
                    self.author_media_view = AuthorMediaView(self)
        else:
            self.author_media_slot = None
        register_view_cleanup(self.client, self.close)
        self.render()
        self._sync_target_mode()

    def _load_cached(self):
        try:
            bookmark_candidates = getattr(self.services, "bookmark_download_candidates", None)
            candidates = (bookmark_candidates() if callable(bookmark_candidates)
                          else self.services.download_candidates())
        except Exception:
            return False
        self._ordinary_records = {r.work_id: r for r in candidates if _supported(r)}
        for wid, record in self._direct_records.items():
            self._ordinary_records.setdefault(wid, record)
        self.records = self._ordinary_records | self._author_records
        return True

    def _valid(self, epoch=None):
        return (self.active and not self.closed
                and (epoch is None or str(epoch) == str(self.epoch)))

    def _lookup_busy(self):
        return self.looking_up or self.refreshing or self.busy or self.author_loading

    def _sync_direct_button(self):
        if not self.closed:
            self.direct_button.set_enabled(self.active and not self._lookup_busy()
                                           and self.services.managed_downloads is not None)

    def _set_author_loading(self, loading):
        self.author_loading = loading
        self._sync_direct_button()

    def open_unfollowed(self):
        if not self._valid():return
        if self.unfollowed_view is None:
            from .unfollowed_authors_view import UnfollowedAuthorsView
            with self.client:self.unfollowed_view=UnfollowedAuthorsView(self.services)
        self.unfollowed_view.show()

    def _mode_event(self, event, mode):
        if self._valid() and _browser_event(event, epoch=self.epoch):
            self.set_target_mode(mode)

    def set_target_mode(self, mode):
        if not self._valid() or mode not in ('bookmark', 'author'):
            return False
        if mode != self.target_mode:
            # Mode transitions invalidate stale browser actions, but preserve
            # both sets of selections and their intended submission identities.
            self.epoch += 1
            self.root.props['data-epoch'] = str(self.epoch)
            self.target_mode = mode
            self._sync_target_mode()
            # These controls capture the epoch when their rows are rendered.
            self._render_author_targets()
            self._render_author_differences()
            self._render_follow_list()
        return True

    def _sync_target_mode(self):
        if self.unfollowed_view is not None:self.unfollowed_view.hide()
        self.root.props['data-target-mode'] = self.target_mode
        self.root.update()
        for name, button in (('bookmark', self.bookmark_mode_button),
                             ('author', self.author_mode_button)):
            button.props['data-selected'] = str(name == self.target_mode).lower()
            button.props.pop('color', None)
            button.update()
        self.bookmark_panel.set_visibility(self.target_mode == 'bookmark')
        self.author_panel.set_visibility(self.target_mode == 'author')
        if self.author_media_slot is not None:
            self.author_media_slot.set_visibility(self.target_mode == 'author')
        if self.author_media_view is not None:
            self.author_media_view.set_active(self.active and self.target_mode == 'author')
        self._render_estimate()

    def _render_estimate(self):
        if self.target_mode == 'author':
            selection = EstimateSelection(authors=tuple(author.user_id for author in self.author_targets),
                                          works=tuple(self.selected.values()), target_type='illust')
        else:
            selection = EstimateSelection(works=tuple(self.selected.values()), target_type='illust')
        self.estimate.update(selection)

    def _bump_selection(self):
        self.selection_revision += 1
        if not self.closed:
            self.root.props["data-selection-revision"] = str(self.selection_revision)
            self.root.update()

    def _search_event(self, event):
        if self._valid() and _browser_event(event, epoch=self.epoch):
            self.search(event.args.get("value"))

    def search(self, value):
        if not self._valid():
            return
        self.query = str(value or "").strip().casefold()
        self.shown = 50
        self.render()

    def _visible_bookmark_records(self):
        return tuple(r for r in self.records.values()
                     if self.query in f'{r.remote_id} {r.title} {r.author_name}'.casefold())

    def _select_visible_bookmarks(self):
        if not self._valid() or self.busy or self.author_loading:
            return False
        records = self._visible_bookmark_records()[:self.shown]
        pending = tuple(r for r in records if r.work_id not in self.selected)
        if len(self.selected) + len(pending) > 128:
            self.notice.set_text('一度にキューへ積める対象は128件までです。対象を減らしてください')
            return False
        for record in pending:
            self._select_record(record)
        if pending:
            self._bump_selection()
            self.render()
        self.notice.set_text(f'表示中から {len(pending)} 件を追加しました（対象 {len(self.selected)} 件）')
        return True

    def _clear_bookmark_selection(self):
        if not self._valid() or self.busy or self.author_loading:
            return False
        changed = bool(self.selected)
        author_work_ids = tuple(self._author_records)
        self._independent_selection.clear()
        if author_work_ids:
            self._forget_author_works(author_work_ids)
            self._discard_author_works(author_work_ids)
        self.selected.clear()
        self._operations.clear()
        if changed or author_work_ids:
            self._bump_selection()
            self.render()
        self.notice.set_text('作品の選択をすべて解除しました')
        return True

    def _invalidate_choice(self, work_id):
        generation = self._choice_generations.get(work_id, 0) + 1
        self._choice_generations[work_id] = generation
        choice = self._choices.get(work_id)
        if choice is not None:
            choice.props["data-row-generation"] = str(generation)
            choice.update()

    def _select_record(self, record):
        work_id = record.work_id
        ordinary = self._ordinary_records.get(work_id)
        if ordinary is not None or work_id not in self._author_records:
            record = ordinary if ordinary is not None else record
            self._independent_selection[work_id] = record
            self._available_author_intents.pop(work_id, None)
        self.selected[work_id] = record

    def select(self, work_id, checked, epoch=None, *, from_checkbox=False):
        if not self._valid(epoch) or self.busy or self.author_loading:
            return
        if checked:
            record = self.records.get(work_id)
            if record is None or not _supported(record):
                return
            if work_id in self.selected:
                return
            self._select_record(record)
        else:
            if work_id not in self.selected:
                return
            del self.selected[work_id]
            self._independent_selection.pop(work_id, None)
            self._operations.pop(work_id, None)
        if not from_checkbox:
            # Target-chip removal and other server-side updates invalidate
            # already emitted checkbox events for this same row.
            self._invalidate_choice(work_id)
        self._bump_selection()
        self._render_targets()
        # An old optimistic checkbox update can arrive after a newer selection
        # event, so always converge visible inputs to the accepted server state.
        self._sync_choices()

    def _sync_choices(self):
        for work_id, choice in self._choices.items():
            choice.set_value(work_id in self.selected)

    def _select_event(self, event, work_id, session):
        if (session is self._render_session and self._valid()
                and isinstance(event.args, dict)
                and _browser_event(event, epoch=self.epoch)
                and type(event.args.get("value")) is bool):
            # The browser owns the monotonic sequence per rendered checkbox.
            # A global selection revision would drop a second fast click on a
            # *different* row. The session protects old renders and the
            # sequence rejects older events from the same checkbox.
            serial = event.args.get("eventSerial")
            if (type(serial) is str and serial.isascii() and serial.isdecimal()
                    and 0 < int(serial) <= 1000000000
                    and int(serial) > self._choice_serials.get(work_id, 0)
                    and event.args.get("rowGeneration") == str(
                        self._choice_generations.get(work_id, 0))
                    and work_id in self._choices):
                self._choice_serials[work_id] = int(serial)
                self.select(work_id, event.args["value"], event.args["epoch"],
                            from_checkbox=True)
            else:
                self._sync_choices()
        elif session is self._render_session and self._valid():
            self._sync_choices()

    def _more_event(self, event, session):
        if (session is self._render_session and self._valid()
                and _browser_event(event, epoch=self.epoch)):
            self.shown += 50
            self.render()

    def render(self):
        if self.closed:
            return
        self._render_session = object()
        self._choice_serials = {}
        self._choice_generations = {}
        matches = self._visible_bookmark_records()
        self.list.clear()
        self._choices = {}
        with self.list:
            for record in matches[:self.shown]:
                with ui.row().classes("pv-download-item w-full items-center").props(
                    f"data-work-id={record.work_id} data-page-count={record.page_count} "
                    f"data-x-restrict={record.x_restrict} data-illustration-type={record.illustration_type}"):
                    choice = ui.checkbox(value=record.work_id in self.selected).props(
                        f"dense data-testid=managed-download-select aria-label={record.work_id}")
                    choice.props["data-event-serial"] = "0"
                    choice.props["data-row-generation"] = "0"
                    choice.on("update:model-value",
                        lambda e, wid=record.work_id, session=self._render_session:
                            self._select_event(e, wid, session),
                        js_handler=f"""value => {{const d=document.getElementById('{self.root.html_id}').dataset;
                            const c=document.getElementById('{choice.html_id}');if(!c)return;
                            const next=String(Number(c.dataset.eventSerial||'0')+1);
                            c.dataset.eventSerial=next;
                            emit({{value,epoch:d.epoch,eventSerial:next,
                                rowGeneration:c.dataset.rowGeneration,
                                selectionRevision:d.selectionRevision}})}}""")
                    choice.set_enabled(self.active and not self.busy)
                    self._choices[record.work_id] = choice
                    with ui.column().classes("gap-0 flex-1 min-w-0"):
                        title_label = ui.label(record.title).classes("pv-job-title")
                        title_label.props["title"] = record.title
                        ui.label(f"{record.author_name} · {record.remote_id}").classes("pv-subtitle")
                    ui.label(f"{record.page_count}頁").classes("pv-counter")
            if len(matches) > self.shown:
                button = ui.button("もっと見る", color=None).props(
                    "flat data-testid=managed-download-more")
                button.on("click", lambda e, session=self._render_session:
                    self._more_event(e, session),
                    js_handler=f"() => emit({{epoch:document.getElementById('{self.root.html_id}').dataset.epoch}})")
            if not matches:
                ui.label("条件に合う対応作品がありません").classes("pv-empty")
        self.counter.set_text(f"{min(len(matches), self.shown)} / {len(matches)} 件表示")
        self.bookmark_all_button.set_enabled(self.active and not self.busy and not self.author_loading)
        self.bookmark_clear_button.set_enabled(self.active and not self.busy and not self.author_loading)
        if self.services.managed_downloads is None:
            self.notice.set_text("管理ダウンロードは未設定です。専用保存先を指定してください。")
        self._render_targets()

    def _render_targets(self):
        self._sync_direct_button()
        self.selection_count.set_text(f"対象 {len(self.selected)} 件")
        self._render_estimate()
        if self.targets.default_slot.children:
            self.targets.clear()
        with self.targets:
            for record in self.selected.values():
                with ui.row().classes("w-full items-center"):
                    target_label = ui.label(record.title).classes("pv-job-title")
                    target_label.props["title"] = record.title
                    button = ui.button(icon="close", color=None).classes("pv-hit28").props("flat dense")
                    button.props["aria-label"] = "取り消す"
                    with button:
                        ui.tooltip("取り消す")
                    button.on("click", lambda e, wid=record.work_id: self._remove_target_event(e, wid),
                        js_handler=f"""() => {{const d=document.getElementById('{self.root.html_id}').dataset;
                            emit({{epoch:d.epoch,selectionRevision:d.selectionRevision}})}}""")
                    button.set_enabled(self.active and not self.busy)
        self.submit_button.set_enabled(bool(self.selected)
            and self.services.managed_downloads is not None
            and self.services.jobs is not None and self.active
            and not self.closed and not self.busy and not self.refreshing)
        self.details.refresh()

    def _remove_target_event(self, event, work_id):
        if (self._valid() and _browser_event(event, epoch=self.epoch,
                selection_revision=self.selection_revision)):
            self.select(work_id, False, event.args["epoch"])

    async def _refresh_event(self, event):
        if self._valid() and _browser_event(event, epoch=self.epoch):
            if self.refreshing:
                self.cancel_bookmark_refresh()
            else:
                await self.refresh_bookmarks(event.args["epoch"])

    def cancel_bookmark_refresh(self):
        if self._refresh_cancel is not None:
            self._refresh_cancel.set()
            self._refresh_stopping = True
            if not self.closed:
                self.refresh_button.set_text('中断中…')
                self.refresh_button.set_enabled(False)
        if self._refresh_wakeup is not None:
            self._refresh_wakeup.set()

    async def refresh_bookmarks(self, epoch=None):
        if not self._valid(epoch) or self.refreshing or self.busy or self.author_loading:
            return False
        self.refreshing = True
        self._refresh_stopping = False
        self._render_targets()
        self.refresh_button.set_text('更新を中断')
        self.refresh_button.set_enabled(self.active)
        issued_epoch = self.epoch
        cancelled, wakeup = Event(), asyncio.Event()
        self._refresh_cancel, self._refresh_wakeup = cancelled, wakeup
        self._refresh_stage = 'lock'
        loop = asyncio.get_running_loop()
        activity = asyncio.Event()
        activity_lock = Lock()
        last_progress = monotonic()
        pages_completed = 0
        waiting_for_lock = False
        def lock_waiting(waiting):
            nonlocal waiting_for_lock
            waiting_for_lock = waiting
        def checkpoint():
            if (cancelled.is_set() or not self._valid(issued_epoch)
                    or getattr(self.services, 'closing', False)):
                raise BookmarkRefreshInterrupted()
            with activity_lock:
                if monotonic() - last_progress >= BOOKMARK_REFRESH_TIMEOUT:
                    raise ReadDeadlineExceeded()
        checkpoint.lock_waiting = lock_waiting
        def progress(stage):
            nonlocal last_progress, pages_completed
            with activity_lock:
                if stage == 'page':
                    pages_completed += 1
                    last_progress = monotonic()
                elif stage != self._refresh_stage:
                    self._refresh_stage = stage
                    last_progress = monotonic()
                page_count = pages_completed
            def apply():
                if self._valid() and self._refresh_cancel is cancelled and self.refreshing and not cancelled.is_set():
                    label = _REFRESH_LABELS.get(self._refresh_stage, '処理中')
                    suffix = f'（{page_count}頁取得）' if self._refresh_stage == 'network' and page_count else ''
                    self.notice.set_text(f'ブックマーク更新中：{label}{suffix}')
            try:
                loop.call_soon_threadsafe(apply)
                loop.call_soon_threadsafe(activity.set)
            except RuntimeError:
                if not loop.is_closed():
                    raise
        checkpoint.page_progress = lambda: progress('page')
        method = getattr(self.services, 'refresh_bookmark_cache_with_progress', None)
        call = (method(checkpoint=checkpoint, progress=progress) if callable(method)
                else self.services.refresh_bookmark_cache())
        from ..request_policy import request_scope
        with request_scope(checkpoint=checkpoint, before_send=checkpoint):
            worker = asyncio.create_task(call)
        waiter = asyncio.create_task(wakeup.wait())
        activity_waiter = asyncio.create_task(activity.wait())
        def finished(task):
            if not task.cancelled():
                task.exception()
            if self._refresh_cancel is cancelled:
                self._refresh_cancel = self._refresh_wakeup = None
                self.refreshing = False
                self._refresh_stopping = False
                if not self.closed:
                    self.refresh_button.set_text('ブックマーク更新')
                    self.refresh_button.set_enabled(self.active and not self.busy and not self.author_loading)
                    self._render_targets()
        try:
            while True:
                with activity_lock:
                    remaining = max(0.0, BOOKMARK_REFRESH_TIMEOUT - (monotonic() - last_progress))
                done, _ = await asyncio.wait((worker, waiter, activity_waiter), timeout=remaining,
                                             return_when=asyncio.FIRST_COMPLETED)
                if worker in done or waiter in done:
                    break
                if activity_waiter in done:
                    activity.clear()
                    activity_waiter = asyncio.create_task(activity.wait())
                    continue
                with activity_lock:
                    if monotonic() - last_progress < BOOKMARK_REFRESH_TIMEOUT:
                        continue
                break
            if worker not in done:
                cancelled.set()
                self._refresh_stopping = True
                if not self.closed:
                    self.refresh_button.set_text('中断中…')
                    self.refresh_button.set_enabled(False)
                if waiting_for_lock:
                    worker.cancel()
                name = 'BookmarkRefreshInterrupted' if waiter in done else 'TimeoutError'
                logging.getLogger(__name__).warning('bookmark refresh stage=%s type=%s', self._refresh_stage, name)
                if not self.closed:
                    message = '中断を要求しました' if waiter in done else '進捗のない時間が上限に達したため中断を要求しました'
                    self.notice.set_text(f'{message}（{_REFRESH_LABELS.get(self._refresh_stage, "処理中")}・{name}）。以前の一覧を保持しています')
                worker.add_done_callback(finished)
                return False
            await worker
            if not self._valid(issued_epoch):
                return False
            if not self._load_cached():
                raise RuntimeError("cache unavailable")
            self.render()
            self.notice.set_text("ブックマークを更新しました")
            return True
        except asyncio.CancelledError:
            self.cancel_bookmark_refresh()
            if waiting_for_lock:
                worker.cancel()
            worker.add_done_callback(finished)
            raise
        except Exception as error:
            logging.getLogger(__name__).warning('bookmark refresh stage=%s type=%s',
                                               self._refresh_stage, type(error).__name__)
            if not self.closed:
                refusal = refusal_kind(error)
                if refusal:
                    self.notice.set_text(refusal_message(error) + ' 現在の表示は保持しています。')
                else:
                    reason = ('認証を確認してください' if isinstance(error, (AuthenticationMissing, CookieSourceRejected)) else
                              '更新を中断しました' if isinstance(error, BookmarkRefreshInterrupted) else
                              '更新の制限時間に達しました' if isinstance(error, ReadDeadlineExceeded) else '更新に失敗しました')
                    self.notice.set_text(f'{reason}（{_REFRESH_LABELS.get(self._refresh_stage, "処理中")}）。以前の一覧を保持しています。状態を確認してから更新してください。')
            return False
        finally:
            waiter.cancel()
            activity_waiter.cancel()
            if worker.done():
                finished(worker)

    async def _lookup_event(self, event):
        if self._valid() and _browser_event(event, epoch=self.epoch):
            await self.lookup_work_id(event.args["epoch"])

    async def _author_add_event(self, event):
        if (not self._valid() or self.author_loading or
                not _browser_event(event, epoch=self.epoch)):
            return
        raw = self.author_input.value
        if type(raw) is not str or not re.fullmatch(r'[1-9][0-9]{0,19}', raw):
            self.author_status_label.set_text('正しい作者IDを入力してください')
            return
        candidate = AuthorTarget(raw, f'ID {raw}', 'id')
        if len(self.author_targets) >= MAX_SELECTED_AUTHORS and not any(
                a.user_id == raw for a in self.author_targets):
            self.author_status_label.set_text('選択作者が読取上限に達しました')
            return
        reader = getattr(self.services, 'live_client', None)
        lookup = getattr(reader, 'get_author_artworks', None)
        if not callable(lookup):
            self.author_status_label.set_text(f'作者 {raw} を確認できません。接続設定を確認してください')
            return
        issued_epoch, issued_revision = self.epoch, self.author_revision
        self._set_author_loading(True)
        self.author_add_button.set_enabled(False)
        self.author_status_label.set_text(f'作者 {raw} を確認しています')
        try:
            save_read = getattr(self.services, '_run_save_read', None)
            if save_read is None:
                await asyncio.to_thread(lookup, raw)
            else:
                await save_read(reader, lookup, raw)
        except Exception as error:
            if self._valid(issued_epoch) and issued_revision == self.author_revision:
                self.author_status_label.set_text(_refusal_or(
                    error, f'作者 {raw} を確認できません。IDと接続状態を確認してください'))
            return
        finally:
            self._set_author_loading(False)
            if not self.closed:
                self.author_add_button.set_enabled(self.active)
        if not self._valid(issued_epoch) or issued_revision != self.author_revision:
            return
        self._set_author_targets(select_author(self.author_targets, candidate))
        self._render_author_targets()
        self._render_follow_list()
        self.author_status_label.set_text(f'作者 {raw} を選択しました')

    def _remove_author(self, user_id, epoch, revision):
        if not self._valid(epoch) or self.author_loading or self.busy or revision != self.author_revision:
            return
        if self._set_author_targets(tuple(a for a in self.author_targets if a.user_id != user_id)):
            self._render_author_targets()
            self._render_follow_list()

    def _set_author_targets(self, targets):
        if targets == self.author_targets:
            return False
        self.author_targets = targets
        self.author_revision += 1
        # An already accepted submit owns its targets until it finishes.
        if not self.busy and self._prune_author_works():
            self.render()
        self.author_status_label.set_text('')
        self._render_author_differences()
        self._render_remote_absent()
        return True

    def _prune_author_works(self):
        author_ids = frozenset(author.user_id for author in self.author_targets)
        retain = getattr(self.services, 'retain_managed_download_authors', None)
        if callable(retain):
            retain(self._owner, author_ids)
        dropped = tuple(wid for wid, record in self._author_records.items()
                        if record.author_id not in author_ids)
        if not dropped:
            return False
        self._discard_author_works(dropped)
        self._bump_selection()
        return True

    def _forget_author_works(self, work_ids):
        forget = getattr(self.services, 'forget_accepted_managed_author_batch', None)
        if callable(forget):
            forget(self._owner, work_ids)

    def _discard_author_works(self, work_ids):
        for work_id in work_ids:
            independent = self._independent_selection.get(work_id)
            if independent is None:
                self.selected.pop(work_id, None)
                self._operations.pop(work_id, None)
            else:
                self.selected[work_id] = independent
            self._available_author_intents.pop(work_id, None)
            self._author_records.pop(work_id, None)
            self.records.pop(work_id, None)
        self._load_cached()

    def _render_author_targets(self):
        if self.author_media_view is not None:
            self.author_media_view.render()
        self.root.props['data-author-revision'] = str(self.author_revision)
        self.root.update()
        self.author_selected_label.set_text(f'選択作者 {len(self.author_targets)} 件')
        self._render_estimate()
        self.author_fetch_button.set_enabled(self.active and bool(self.author_targets)
                                             and not self.author_loading)
        if self.author_scan_button is not None:
            self.author_scan_button.set_enabled(
                self.active and not self.author_loading and len(self.author_targets) == 1)
        if self.author_chips.default_slot.children:
            self.author_chips.clear()
        with self.author_chips:
            for author in self.author_targets[:self.author_chips_shown]:
                with ui.row().classes('w-full items-center'):
                    ui.label(f'{author.display_name} ({author.origin})').classes('pv-subtitle')
                    button = ui.button(icon='close', color=None).classes('pv-hit28').props(
                        'flat dense data-testid=managed-download-author-remove')
                    button.props['aria-label'] = '取り消す'
                    with button:
                        ui.tooltip('取り消す')
                    button.on('click', lambda _e, uid=author.user_id, epoch=self.epoch,
                              revision=self.author_revision: self._remove_author(uid, epoch, revision))
                    button.set_enabled(self.active and not self.author_loading and not self.busy)
            if len(self.author_targets) > self.author_chips_shown:
                ui.button('選択作者をもっと見る', color=None,
                    on_click=self._show_more_author_chips).props(
                    'flat dense no-caps data-testid=managed-download-author-chips-more')

    def _show_more_author_chips(self):
        if not self._valid() or self.author_loading:
            return False
        self.author_chips_shown += 48
        self._render_author_targets()
        return True

    def _render_author_differences(self):
        """All inspected classifications, including deferred legacy states."""
        if self.author_diff_list.default_slot.children:
            self.author_diff_list.clear()
        if self.author_diff_revision != self.author_revision:
            return
        titles = {
            Difference.NEW: '新規', Difference.UPDATED: '更新',
            Difference.RESTORED: '復帰', Difference.MISSING: '実物欠損',
            Difference.UNKNOWN: '判定保留', Difference.SKIPPED: '保存済み',
        }
        with self.author_diff_list:
            for work, state in self.author_diff_rows[:self.author_diff_shown]:
                with ui.row().classes('w-full items-center').props(
                        'data-testid=managed-download-author-difference'):
                    ui.label(f"{work.get('title') or '無題'} · {work['id']}").classes(
                        'pv-subtitle min-w-0 flex-1')
                    ui.label(titles[state] + (' · 旧失敗履歴' if work.get('legacy_failed') else '')).classes(
                        'pv-counter').props(f'data-difference={state.value}')
            if len(self.author_diff_rows) > self.author_diff_shown:
                button = ui.button('差分結果をもっと見る', color=None).props(
                    'flat no-caps data-testid=managed-download-author-difference-more')
                button.on('click', lambda e, epoch=self.epoch, revision=self.author_revision:
                          self._more_author_differences(epoch, revision))
                button.set_enabled(self.active and not self.author_loading)

    def _render_remote_absent(self):
        if self.author_remote_absent_list.default_slot.children:
            self.author_remote_absent_list.clear()
        if self.author_diff_revision != self.author_revision:
            return
        with self.author_remote_absent_list:
            for missing in self.author_remote_absent[:200]:
                label = ('Pixiv一覧から欠落・削除確定' if missing.status == 'confirmed'
                         else 'Pixiv一覧から欠落・確認待ち')
                with ui.row().classes('w-full items-center').props(
                        'data-testid=managed-download-remote-absent-row'):
                    ui.label(f'{missing.title} · {missing.work_id}').classes('pv-subtitle flex-1')
                    ui.label(f'{label}（連続{missing.streak}回）').classes('pv-counter').props(
                        f'data-absence-status={missing.status}')
            if len(self.author_remote_absent) > 200:
                ui.label(f'遠隔欠落の個別表示は200件まで（全{len(self.author_remote_absent)}件）').classes(
                    'pv-subtitle')

    def _more_author_differences(self, epoch, revision):
        if not self._valid(epoch) or revision != self.author_diff_revision:
            return
        self.author_diff_shown += 50
        self._render_author_differences()

    def _follow_search_event(self, event):
        if self._valid() and _browser_event(event, epoch=self.epoch):
            self.follow_query = str(event.args.get('value') or '').strip()
            self.follow_shown = 48
            self._render_follow_list()

    def _set_follow_sort(self, key):
        if not self._valid() or self.author_loading or key not in ('follow_order','name','id'):
            return False
        self.follow_sort_key = key
        self.follow_shown = 48
        self._render_follow_list()
        return True

    def _set_follow_direction(self, descending):
        if not self._valid() or self.author_loading or type(descending) is not bool:
            return False
        self.follow_descending = descending
        label = '降順' if descending else '昇順'
        self.follow_direction.props['icon'] = 'arrow_downward' if descending else 'arrow_upward'
        self.follow_direction.props['aria-label'] = label
        self.follow_direction.update()
        self.follow_direction_tooltip.set_text(label)
        self.follow_shown = 48
        self._render_follow_list()
        return True

    def _favorites_known(self):
        return bool(self.follow_authors) and all(
            a.is_favorite is not None for a in self.follow_authors)

    def _toggle_follow_stars(self):
        if not self._valid() or self.author_loading:
            return False
        if not self._favorites_known():
            self.author_status_label.set_text('☆情報は未取得です。フォロー作者一覧を同期してからお試しください')
            return False
        self.follow_favorites_only = not self.follow_favorites_only
        self.follow_shown = 48
        self._render_follow_list()
        return True

    def _select_follow_batch(self, candidates):
        if not self._valid() or self.author_loading or self.busy:
            return False
        try:
            updated = select_many_authors(self.author_targets, tuple(candidates))
        except ValueError:
            self.author_status_label.set_text('選択作者が読取上限に達しました。対象を絞ってください')
            return False
        added = len(updated) - len(self.author_targets)
        if added:
            self._set_author_targets(updated)
            self._render_author_targets()
            self._render_follow_list()
        self.author_status_label.set_text(f'作者 {added} 件を追加しました（選択 {len(self.author_targets)} 件）')
        return True

    def _select_visible_follow(self):
        return self._select_follow_batch(self._visible_follow_authors())

    def _select_favorite_follow(self):
        if not self._favorites_known():
            self.author_status_label.set_text('☆情報を確認できないため、一括選択できません')
            return False
        return self._select_follow_batch(tuple(a for a in self.follow_authors if a.is_favorite is True))

    def _clear_follow_selection(self):
        if not self._valid() or self.author_loading or self.busy:
            return False
        if self.author_targets:
            # Match the scope of "select filtered results", not only the rendered page.
            matching_ids = {author.user_id for author in self._visible_follow_authors()}
            kept = tuple(author for author in self.author_targets
                         if author.user_id not in matching_ids)
            removed = len(self.author_targets) - len(kept)
            if self._set_author_targets(kept):
                self._render_author_targets()
                self._render_follow_list()
                self.author_status_label.set_text(
                    f'作者 {removed} 件の選択を解除しました（選択 {len(kept)} 件）')
        return True

    def _visible_follow_authors(self):
        return visible_authors(self.follow_authors, query=self.follow_query,
            favorites_only=self.follow_favorites_only,
            sort_key=self.follow_sort_key, descending=self.follow_descending)

    def _follow_pick(self, uid, epoch, selected_revision):
        if (not self._valid(epoch) or self.author_loading or self.busy or
                self.follow_render_generation != selected_revision):
            return
        author = next((item for item in self.follow_authors if item.user_id == uid), None)
        if author is None:
            return
        if len(self.author_targets) >= MAX_SELECTED_AUTHORS and not any(
                a.user_id == uid for a in self.author_targets):
            return
        self._set_author_targets(select_author(self.author_targets, author))
        self._render_author_targets()
        # Selection mark repaint must not invalidate another quick click
        # from the same filtered author page.
        self._render_follow_list(invalidate=False)

    async def _toggle_author_favorite(self, uid, epoch, generation):
        if not self._valid(epoch) or self.author_loading or generation != self.follow_render_generation:
            return
        author = next((item for item in self.follow_authors if item.user_id == uid), None)
        if author is None or author.is_favorite is None:
            return
        self._set_author_loading(True)
        self._render_follow_list()
        try:
            if self._mirrored_favorite is not None:
                changed = self._mirrored_favorite(author)
            else:
                changed = await self.services.set_followed_author_favorite(
                    uid, owner=self._owner, account_id=author.account_id, expected=author.is_favorite,
                    favorite=not author.is_favorite)
            if not changed:
                raise RuntimeError('author favorite changed')
            if self._valid(epoch):
                self.follow_authors = tuple(replace(item, is_favorite=not author.is_favorite)
                                            if item.user_id == uid else item for item in self.follow_authors)
        except Exception:
            if self._valid(epoch):
                self.author_status_label.set_text('☆を保存できませんでした。作者一覧を更新し、保存先の空き容量と書き込み権限を確認してください')
        finally:
            self._set_author_loading(False)
            if not self.closed:
                self._render_follow_list()

    def _render_follow_list(self, *, invalidate=True):
        if self.closed:
            return
        matches = self._visible_follow_authors()
        if invalidate:
            self.follow_render_generation += 1
        favorites_known = self._favorites_known()
        self.follow_star_filter.set_enabled(self.active and not self.author_loading and favorites_known)
        self.follow_star_add_button.set_enabled(self.active and not self.author_loading and favorites_known)
        self.follow_star_filter.props['data-selected'] = str(self.follow_favorites_only).lower()
        self.follow_star_filter.props.pop('color', None)
        self.follow_star_filter.update()
        self.follow_direction.set_enabled(self.active and not self.author_loading)
        self.follow_sort.set_enabled(self.active and not self.author_loading)
        self.follow_all_button.set_enabled(self.active and not self.author_loading)
        self.follow_clear_button.set_enabled(self.active and not self.author_loading)
        self.follow_counter.set_text(f'作者 {min(len(matches), self.follow_shown)} / {len(matches)} 件表示 · 選択 {len(self.author_targets)} 件'
            + ('' if favorites_known or not self.follow_authors else ' · ☆情報未確認'))
        self.follow_list.clear()
        selected_ids = {item.user_id for item in self.author_targets}
        with self.follow_list:
            for author in matches[:self.follow_shown]:
                picked = author.user_id in selected_ids
                with ui.row().classes('items-center no-wrap'):
                    if author.is_favorite is not None:
                        star = ui.button(icon='star' if author.is_favorite else 'star_border', color=None).classes('pv-managed-star-btn pv-hit28').props(
                            'flat dense data-testid=managed-download-follow-star')
                        star.props['aria-label'] = '☆自動監視の切り替え'
                        star.props['aria-pressed'] = str(author.is_favorite).lower()
                        with star:
                            ui.tooltip('☆自動監視の切り替え')
                        star.on('click', lambda _e, uid=author.user_id, epoch=self.epoch,
                                generation=self.follow_render_generation: self._toggle_author_favorite(uid, epoch, generation))
                        star.set_enabled(self.active and not self.author_loading)
                    button = ui.button(f'{author.display_name} · {author.user_id}' + (' ✓' if picked else ''),
                        color=None).props('flat dense no-caps data-testid=managed-download-follow-select')
                    button.on('click', lambda _e, uid=author.user_id, epoch=self.epoch,
                              revision=self.follow_render_generation: self._follow_pick(uid, epoch, revision))
                    button.set_enabled(self.active and not self.author_loading)
            if len(matches) > self.follow_shown:
                generation = self.follow_render_generation
                ui.button('作者をもっと見る', color=None,
                    on_click=lambda _e, gen=generation: self._more_follow(gen)).props(
                    'flat dense data-testid=managed-download-follow-more')
            if not matches:
                ui.label('条件に合う作者は0件です').classes('pv-empty')

    def _more_follow(self, generation):
        if self._valid() and not self.author_loading and generation == self.follow_render_generation:
            self.follow_shown += 48
            self._render_follow_list()

    async def _follow_refresh_event(self, event):
        if self._valid() and _browser_event(event, epoch=self.epoch):
            await self.refresh_follow_authors(event.args['epoch'])

    async def refresh_follow_authors(self, epoch=None):
        if (not self._valid(epoch) or self.author_loading or self.busy or
                self.refreshing or self.looking_up):
            return False
        self._set_author_loading(True)
        issued_epoch = self.epoch
        self.follow_refresh_button.set_enabled(False)

        try:
            from ..request_policy import read_operation_owner
            with read_operation_owner(lambda: self._valid(issued_epoch)
                    and not getattr(self.services, 'closing', False),
                    cancelled=lambda: JobCancelled('follow author view changed')):
                authors = await self.services.followed_download_authors(owner=self._owner)
            if not self._valid(issued_epoch):
                return False
            self.follow_authors = tuple(authors)
            self._mirrored_favorite = None
            if self.follow_favorites_only and not self._favorites_known():
                self.follow_favorites_only = False
            self.follow_shown = 48
            self._render_follow_list()
            self.author_status_label.set_text(f'フォロー作者 {len(authors)} 件を取得しました')
            return True
        except Exception:
            if self._valid(issued_epoch):
                self.author_status_label.set_text('作者一覧を更新できませんでした。以前の選択は保持しています')
            return False
        finally:
            self._set_author_loading(False)
            if not self.closed:
                self.follow_refresh_button.set_enabled(self.active)
                if self.active:
                    self._render_follow_list()

    async def _author_fetch_event(self, event):
        payload = getattr(event, 'args', None)
        if (self._valid() and _browser_event(event, epoch=self.epoch)
                and type(payload) is dict and payload.get('authorRevision') == str(self.author_revision)):
            await self.fetch_author_differences(event.args['epoch'])

    async def _author_scan_event(self, event):
        payload = event.args if type(event.args) is dict else {}
        if (self._valid() and _browser_event(event, epoch=self.epoch)
                and payload.get('authorRevision') == str(self.author_revision)):
            await self.confirm_legacy_author_inventory(event.args['epoch'])

    async def confirm_legacy_author_inventory(self, epoch=None):
        """A separate explicit action records one proven complete remote scan."""
        if (not self._valid(epoch) or self.author_loading or self.busy
                or self.looking_up or self.refreshing
                or len(self.author_targets) != 1
                or getattr(self.services, 'legacy_author_bridge', None) is None):
            return False
        uid = self.author_targets[0].user_id
        issued_epoch, issued_revision = self.epoch, self.author_revision
        scan_id = self._legacy_scan_operations.setdefault(uid, uuid4().hex)
        self._set_author_loading(True)
        if self.author_scan_button is not None:
            self.author_scan_button.set_enabled(False)
        try:
            result = await self.services.confirm_legacy_author_inventory(
                uid, owner=self._owner, scan_id=scan_id)
            # A completed operation owns its durable scan receipt even when
            # the client changed tabs before the reply arrived. Its next
            # explicit click must therefore use a fresh scan ID.
            if self._legacy_scan_operations.get(uid) == scan_id:
                self._legacy_scan_operations.pop(uid, None)
            if not self._valid(issued_epoch) or issued_revision != self.author_revision:
                return False
            self.author_status_label.set_text(
                f'完全な作者一覧を照合しました。Pixivにない作品: 保留 {result.remote_missing_pending} 件・'
                f'削除確定 {result.remote_missing_confirmed} 件。差分確認で最新状態を表示します')
            return True
        except Exception as exc:
            # After a lost response, a retry with the old ID can legitimately
            # find a committed scan whose remote inventory has since changed.
            # Rotate that rejected ID so the next explicit click can re-scan.
            if 'scan ID replay differs' in str(exc):
                if self._legacy_scan_operations.get(uid) == scan_id:
                    self._legacy_scan_operations.pop(uid, None)
            if self._valid(issued_epoch) and issued_revision == self.author_revision:
                self.author_status_label.set_text(
                    '作者全件の確認が成立しませんでした。再実行できます')
            return False
        finally:
            self._set_author_loading(False)
            if not self.closed:
                self._render_author_targets()

    async def fetch_author_differences(self, epoch=None):
        """Select new/verified-updated works; unknown v1 generations stay untouched."""
        if (not self._valid(epoch) or self.author_loading or self.busy or self.looking_up
                or self.refreshing
                or self.services.managed_downloads is None or not self.author_targets):
            return False
        self._set_author_loading(True)
        issued_epoch = self.epoch
        issued_author_revision = self.author_revision
        self.author_fetch_button.set_enabled(False)
        self.author_add_button.set_enabled(False)
        added = 0
        updated = 0
        restored = 0
        missing = 0
        deferred = 0
        staged = {}
        staged_meta = {}
        classified = []
        classified_total = 0
        remote_absent = []
        old_failures = set()
        absent_pending = 0
        absent_confirmed = 0
        incomplete_authors = 0
        try:
            snapshot_fn = getattr(self.services, 'snapshot_author_saved_works', None)
            saved_snapshot = await snapshot_fn() if callable(snapshot_fn) else None
            pending_fn = getattr(self.services, 'pending_managed_author_work_ids', None)
            pending_ids = pending_fn() if callable(pending_fn) else frozenset()
            if not self._valid(issued_epoch) or issued_author_revision != self.author_revision:
                return False
            for author in self.author_targets:
                options = {'owner': self._owner, 'publish': False}
                if callable(snapshot_fn):
                    options['saved_snapshot'] = saved_snapshot
                try:
                    results = await self.services.lookup_managed_author(author.user_id, **options)
                except Exception as error:
                    if self._valid(issued_epoch) and issued_author_revision == self.author_revision:
                        self.author_status_label.set_text(_refusal_or(
                            error, f'作者 {author.user_id} の差分を取得できません。IDと接続状態を確認してください'))
                    return False
                if not self._valid(issued_epoch) or issued_author_revision != self.author_revision:
                    return False
                absent_pending += getattr(results, 'remote_missing_pending', 0)
                absent_confirmed += getattr(results, 'remote_missing_confirmed', 0)
                remote_absent.extend(getattr(results, 'remote_absent', ()))
                incomplete_authors += int(getattr(results, 'inventory_complete', True) is False)
                for work, classification in results:
                    classified_total += 1
                    if len(classified) < 2000:
                        classified.append((work, classification))
                    if work.get('legacy_failed'):
                        old_failures.add(work['id'])
                    rehydrate = (classification in (Difference.RESTORED, Difference.MISSING)
                                 and (work.get('legacy_diff_source') is True
                                      or bool(work.get('expected_receipt_sha256'))))
                    if classification not in (Difference.NEW, Difference.UPDATED) and not rehydrate:
                        deferred += 1
                        continue
                    if (classification is Difference.UPDATED and
                            not work.get('expected_receipt_sha256') and
                            work.get('legacy_diff_source') is not True):
                        deferred += 1
                        continue
                    wid = work['id']
                    if wid in staged:
                        continue
                    if wid in pending_ids and wid not in self.selected:
                        deferred += 1
                        continue
                    # An already checked ordinary/bookmark record may need
                    # upgrading to a verified UPDATED v2 author generation.
                    # Skipping it would silently enqueue a v1 intent and
                    # reuse the outdated completed receipt instead.
                    if (wid in self.selected and classification is not Difference.UPDATED
                            and not rehydrate):
                        continue
                    new_count = sum(key not in self.selected for key in staged)
                    if wid not in self.selected and new_count + len(self.selected) >= 128:
                        # Preview all results, but only stage one safe bounded
                        # queue batch at a time. A later preview can stage the
                        # remainder after completed receipts are visible.
                        deferred += 1
                        continue
                    record = await self.services.lookup_managed_work_id(
                        wid, owner=self._owner, publish=False)
                    if not self._valid(issued_epoch) or issued_author_revision != self.author_revision:
                        return False
                    if record.author_id != author.user_id or not _supported(record):
                        raise ValueError('author artwork identity changed')
                    if (work.get('page_count') is not None and work['page_count'] != record.page_count
                            or work.get('type') is not None and work['type'] != record.illustration_type):
                        raise ValueError('author artwork metadata changed')
                    staged[wid] = record
                    staged_meta[wid] = (work, classification, author.origin)
                    if classification is Difference.NEW:
                        added += 1
                    elif classification is Difference.UPDATED:
                        updated += 1
                    elif classification is Difference.RESTORED:
                        restored += 1
                    else:
                        missing += 1
            if not self._valid(issued_epoch) or issued_author_revision != self.author_revision:
                return False
            authorized = self.services.remember_managed_author_batch(
                self._owner, tuple(staged.values()))
            for record in authorized:
                work, classification, origin = staged_meta[record.work_id]
                date = work.get('update_date', '')
                next_intent = (ManagedAuthorIntent(
                    record, origin, date, work.get('expected_receipt_sha256'),
                    'updated' if work.get('expected_receipt_sha256') else 'new',
                    work.get('expected_relative_receipt'))
                    if type(date) is str else None)
                # Preserve the previously accepted operation for an identical
                # retry; rotate only if the frozen intent actually changes.
                # The latter prevents a failed v1 intent being replayed as v2.
                if self._available_author_intents.get(record.work_id) != next_intent:
                    self._operations.pop(record.work_id, None)
                self._author_records[record.work_id] = record
                self.selected[record.work_id] = record
                self._available_author_intents[record.work_id] = next_intent
            if added or updated or restored or missing:
                self._bump_selection()
            self.author_diff_rows = tuple(classified)
            self.author_remote_absent = tuple(remote_absent)
            self.author_inventory_complete = incomplete_authors == 0
            self.author_diff_revision = issued_author_revision
            self.author_diff_shown = 50
            self._load_cached()
            self.render()
            self._render_author_differences()
            self._render_remote_absent()
            self.author_status_label.set_text(
                f'新規 {added} 件・更新 {updated} 件・復帰 {restored} 件・実物欠損 {missing} 件を選択。'
                f'判定保留・対象外 {deferred} 件、旧失敗履歴 {len(old_failures)} 件。'
                + (f'保存済み・Pixiv一覧に見つからない作品: 保留 {absent_pending}・削除確定 {absent_confirmed} 件。'
                   if incomplete_authors == 0 else
                   f'全件一覧の確認不可 {incomplete_authors} 作者。作品の欠落判定は保留。')
                + (f' 表示 {len(classified)}/{classified_total} 件（表示上限）。'
                   if classified_total > len(classified) else '')
                + '保存は「キューへ追加」で開始します')
            return True
        except Exception as error:
            if self._valid(issued_epoch) and issued_author_revision == self.author_revision:
                self.author_status_label.set_text(_refusal_or(
                    error, DETAIL_UNCONFIRMED if isinstance(error, ArtworkDetailUnconfirmed) else
                    '作者差分の取得に失敗しました。保存済みデータは変更していません'))
            return False
        finally:
            self._set_author_loading(False)
            if not self.closed:
                self.author_add_button.set_enabled(self.active)
                self.author_fetch_button.set_enabled(self.active and bool(self.author_targets))
                if self.active:
                    self._render_author_targets()

    async def lookup_work_id(self, epoch=None):
        """GET metadata off-loop; never let late responses replace another view."""
        if not self._valid(epoch):
            return False
        if self._lookup_busy():
            self.notice.set_text("処理中です。完了してから作品IDを確認してください。")
            return False
        if self.services.managed_downloads is None:
            self.notice.set_text("管理ダウンロードは未設定です。専用保存先を指定してください。")
            return False
        raw = self.direct_input.value
        work_id = str(raw) if type(raw) is str else ""
        if not re.fullmatch(r"[1-9][0-9]{0,19}", work_id):
            self.notice.set_text("作品IDは先頭0のない数字（最大20桁）で指定してください")
            return False
        self.looking_up = True
        issued_epoch, original_query = self.epoch, self.query
        self._sync_direct_button()
        try:
            record = await self.services.lookup_managed_work_id(
                work_id, owner=self._owner, publish=False)
            if (not self._valid(issued_epoch) or self.query != original_query
                    or str(self.direct_input.value) != work_id):
                return False
            # Publish authorization only after this view accepts the async
            # result. Invalidated lookups must not leak into another client.
            self.services.remember_managed_work_id(self._owner, record)
            self._direct_records[work_id] = record
            if not self._load_cached() or work_id not in self.records:
                raise RuntimeError("lookup record unavailable")
            self.set_target_mode('bookmark')
            self.query = work_id
            self.shown = 50
            self.search_input.set_value(work_id)
            self.render()
            self.notice.set_text("作品を確認しました。チェックを付けてキューへ追加してください")
            return True
        except Exception as error:
            if (self._valid(issued_epoch) and self.query == original_query
                    and str(self.direct_input.value) == work_id):
                self.notice.set_text(_refusal_or(error,
                                     DETAIL_UNCONFIRMED if isinstance(error, ArtworkDetailUnconfirmed) else
                                     "作品が見つかりません、または閲覧できません。削除または非公開の可能性があります。"
                                     if isinstance(error, (ArtworkNotFound, ArtworkUnavailable)) and
                                     not isinstance(error, ArtworkUnsupported) else
                                     "作品情報を取得できませんでした。ID・対応形式・認証を確認してください"))
            return False
        finally:
            self.looking_up = False
            self._sync_direct_button()

    async def _submit_event(self, event):
        if (self._valid() and _browser_event(event, epoch=self.epoch,
                                           selection_revision=self.selection_revision)):
            await self.submit(event.args["epoch"])

    def _enqueue_owned(self, record, operation, intent=None):
        # The owner capability is captured by the server-side view, never
        # supplied by the browser event or inferred from the artwork ID.
        return self.services.enqueue_managed_download(intent or record, operation, owner=self._owner)

    def _release_owner_if_done(self):
        if (self.closed and not self.busy and not self._pending_enqueues
                and not self._owner_released):
            self._owner_released = True
            if hasattr(self.services, "release_managed_owner"):
                self.services.release_managed_owner(self._owner)

    def _accepted_finished(self, task):
        self._pending_enqueues.discard(task)
        if not task.cancelled():
            task.exception()  # Observe a rejected operation after client disconnect.
        self._release_owner_if_done()

    async def _enqueue_accepted(self, record, operation, intent=None):
        # The view may be deleted while a queued executor task has not yet
        # acquired the service lock. Keep its owner capability until that task
        # finishes rather than turning an accepted click into a false reject.
        # Preserve the existing three-argument accepted-call contract for
        # ordinary bookmark/direct-ID selections; author v2 adds a fourth
        # argument only when a frozen generation intent is actually present.
        call = (_accepted_call(self._enqueue_owned, record, operation)
                if intent is None else
                _accepted_call(self._enqueue_owned, record, operation, intent))
        task = asyncio.create_task(call)
        self._pending_enqueues.add(task)
        task.add_done_callback(self._accepted_finished)
        return await asyncio.shield(task)

    async def submit(self, epoch=None):
        if (not self._valid(epoch) or self.busy or self.refreshing or self.author_loading or not self.selected
                or self.services.managed_downloads is None or self.services.jobs is None):
            return False
        self.busy = True
        issued_epoch = self.epoch
        self._render_targets()
        self._render_author_targets()
        accepted = []
        failed = False
        try:
            for work_id, record in tuple(self.selected.items()):
                operation = self._operations.setdefault(work_id, uuid4().hex)
                try:
                    await self._enqueue_accepted(
                        record, operation, self._available_author_intents.get(work_id))
                except Exception:
                    failed = True
                    break
                accepted.append(work_id)
                self._operations.pop(work_id, None)
        finally:
            accepted_author = tuple(work_id for work_id in accepted
                                    if work_id in self._author_records)
            for work_id in accepted:
                self.selected.pop(work_id, None)
                self._independent_selection.pop(work_id, None)
                self._available_author_intents.pop(work_id, None)
                self._author_records.pop(work_id, None)
                self._direct_records.pop(work_id, None)
            if accepted_author:
                self._forget_author_works(accepted_author)
                self._load_cached()
            if accepted:
                self._bump_selection()
            self.busy = False
            self._release_owner_if_done()
            if not self.closed:
                self._prune_author_works()
                if self.active:
                    self.render()
                    self._render_author_targets()
                else:
                    self._render_pending = True
                if self._valid(issued_epoch):
                    self.notice.set_text(f"{len(accepted)}件をキューへ追加しました"
                        + ("。残りは追加できませんでした" if failed else ""))
        return not failed

    def set_active(self, active):
        if self.closed:
            return
        if self.active != bool(active):
            self.epoch += 1
        self.active = bool(active)
        if not self.active and self.refreshing:
            self.cancel_bookmark_refresh()
        if not self.active and self.unfollowed_view is not None:self.unfollowed_view.hide()
        if self.author_media_view is not None:
            self.author_media_view.set_active(self.active and self.target_mode == 'author')
        self.root.props["data-active"] = str(self.active).lower()
        self.root.props["data-epoch"] = str(self.epoch)
        self.root.update()
        self.details.set_active(self.active)
        if self.active and self._render_pending:
            self._render_pending = False
            self.render()
        self._render_targets()
        self.refresh_button.set_enabled(self.active and not self.busy and not self.author_loading and not self._refresh_stopping)
        self.author_add_button.set_enabled(self.active and not self.author_loading)
        self.author_fetch_button.set_enabled(self.active and bool(self.author_targets) and not self.author_loading)
        self.follow_refresh_button.set_enabled(self.active and not self.author_loading)
        self._render_author_targets()
        self._render_author_differences()
        self._render_remote_absent()
        self._render_follow_list()
        for choice in self._choices.values():
            choice.set_enabled(self.active and not self.busy)
        self._sync_choices()

    def close(self):
        if not self.closed:
            self.cancel_bookmark_refresh()
            self.closed = True
            self.estimate.close()
            self.details.close()
            if self.unfollowed_view is not None:self.unfollowed_view.close()
            if self.author_media_view is not None:
                self.author_media_view.close()
            self.active = False
            self.epoch += 1
            self._release_owner_if_done()
