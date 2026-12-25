"""Per-client download/queue/failed views over application-owned jobs."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import math
import re
from threading import Event
from .view_lifetime import register_view_cleanup
from .shared_log_view import render_log_entries

from uuid import uuid4

from nicegui import ui

from ..job_service import UNFINISHED, job_created_order
from ..media_jobs import MediaJobs
from ..job_failure import job_failure_text
from ..failed_records_state import CATEGORIES, classify_reason, _csv_safe
from .action_controls import danger_button, dialog_actions, dialog_card, primary_button, secondary_button
from .download_status_details import DownloadStatusDetails
from .management_dialog import focus_after_dialog, managed_dialog


LABELS = {"queued": "待機中", "running": "実行中", "paused": "一時停止",
          "stopping": "停止処理中", "done": "完了", "error": "エラー", "stopped": "停止"}
JOB_ICONS = {
    "queued": "schedule", "running": "autorenew", "paused": "pause",
    "stopping": "pause", "error": "warning", "stopped": "o_stop_circle",
    "done": "check_circle_outline",
}
ACTION_LABELS = {"pause": "一時停止", "resume": "再開", "stop": "停止",
                 "delete": "削除", "retry": "再試行"}
ACTION_ICONS = {"pause": "pause", "resume": "play_arrow", "stop": "stop",
                "delete": "delete_outline", "retry": "refresh"}
ACTION_STATES = {"pause": {"queued", "running"}, "resume": {"paused"},
                 "stop": {"queued", "running", "paused"}, "retry": {"error"},
                 "delete": set(LABELS)}
ORDER_ACTIONS = ("move_up", "move_down")
ORDER_LABELS = {"move_up": "前へ移す", "move_down": "後ろへ移す"}
ORDER_ICONS = {"move_up": "arrow_upward", "move_down": "arrow_downward"}
ORDER_BOUNDARY_REASONS = {
    "move_up": "待機中の先頭のため前へ移せません",
    "move_down": "待機中の末尾のため後ろへ移せません",
}


def _failure_category(job):
    category = {
        'http_not_found': 'not_found', 'http_forbidden': 'permission_age',
        'operation_timeout': 'communication',
        'read_deadline': 'communication', 'read_response_rejected': 'communication',
        'permission_denied': 'save_dest', 'disk_full': 'save_dest',
        'storage_capacity': 'save_dest', 'novel_storage_io': 'save_dest',
        'target_exists_conflict': 'save_dest',
        'image_format_invalid': 'format', 'image_size_limit': 'format',
        'ugoira_mp4_failed': 'format', 'response_too_large': 'format', 'ugoira_response_too_large': 'format',
    }.get(job.error_code)
    return category or classify_reason(job_failure_text(job.error_code))


def _novel_identity(job):
    if job.kind.startswith("ugoira-"):
        return job.title or "うごイラ", "うごイラ保存ジョブ"
    if job.kind == "novel-export" and (match := re.fullmatch(r"([1-9][0-9]{0,19}):(TXT|EPUB|BOTH)(?::series:[a-f0-9]{16})?", job.target_id)):
        category = "小説シリーズ" if ":series:" in job.target_id else "小説"
        return f"{category} {match.group(1)}", f"{category} · {match.group(2)} · ID {match.group(1)}"
    return job.title or job.target_id, job.target_id


def _job_selection_name(job, title):
    # A late author label can replace the work title for several distinct
    # rows. Say the existing visible work/target ID, without exposing an
    # opaque job key or an arbitrary target path.
    target = job.target_id
    if job.kind == "novel-export":
        _, visible_details = _novel_identity(job)
        if visible_details != target:
            return f"ジョブを選択：{title}（{visible_details}）"
    if isinstance(target, str) and re.fullmatch(r'[1-9][0-9]{0,19}', target) and title != target:
        kind = "作品ID" if job.kind == "pixiv-illust" else "対象ID"
        return f"ジョブを選択：{title}（{kind} {target}）"
    return f"ジョブを選択：{title}"


def _accepted_author_id(services, job):
    """Project only a bound, immutable accepted Pixiv author ID; never infer it.

    The UI must not join an unrelated demo Artwork on work_id, or inspect
    storage/Cookies to fill a missing identity. Unavailable/mismatched intents
    deliberately leave the author seat empty.
    """
    if job.kind != "pixiv-illust":
        return ""
    records = getattr(services, "_managed_job_records", None)
    if not isinstance(records, dict):
        return ""
    from ..bookmark_remote_adapter import RemoteBookmark
    from ..managed_download_requests import ManagedAuthorIntent
    accepted = records.get(job.job_id)
    record = accepted.record if isinstance(accepted, ManagedAuthorIntent) else accepted
    if (not isinstance(record, RemoteBookmark) or record.kind != "illustration"
            or record.work_id != job.target_id or record.title != job.title
            or type(record.author_id) is not str
            or re.fullmatch(r"[1-9][0-9]{0,19}", record.author_id) is None):
        return ""
    return record.author_id

def _event_number(payload, key, expected):
    value = payload.get(key)
    return (type(value) is str and value.isascii() and value.isdecimal()
            and value == str(expected))


def _browser_event(event, *, epoch, selection_revision=None, view_generation=None):
    data = getattr(event, "args", None)
    if not isinstance(data, dict) or not _event_number(data, "epoch", epoch):
        return False
    if selection_revision is not None and not _event_number(data, "selectionRevision", selection_revision):
        return False
    if view_generation is not None and not _event_number(data, "viewGeneration", view_generation):
        return False
    return True


async def _accepted_call(function, *args, **kwargs):
    # Closing a client must not cancel a mutation that the app already accepted.
    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
    return await asyncio.shield(task)


class DownloadView:
    def __init__(self, services, *, on_open_preferences=None):
        self.services = services
        self.client = ui.context.client
        self.active, self.closed, self.busy = True, False, False
        self.epoch = 0
        self.selection_revision = 0
        self._render_session = object()
        self.query = ""
        self.shown = 50
        self.selected = set()
        self._operations = {}
        self.setup = getattr(services, 'profile_root', None) is not None
        self.artworks = {item.work_id: item for item in services.artworks}
        self._choices = {}
        with ui.column().classes("pv-jobs-view w-full").props("data-testid=download-view data-active=true") as self.root:
            with ui.row().classes("pv-toolbar"):
                ui.label("ダウンロード").classes("pv-library-heading")
                self.search_input = ui.input(placeholder="作品名・作者・IDで絞り込む").props(
                    "outlined dense clearable debounce=200 data-testid=download-search").classes("pv-search")
                self.search_input.props["aria-label"] = "ダウンロード候補を検索"
                self.search_input.on("update:model-value", self._search_event,
                    js_handler=f"value => emit({{value, epoch:document.getElementById('{self.root.html_id}').dataset.epoch}})")
                self.counter = ui.label().classes("pv-counter").props("data-testid=download-count")
            if self.setup:
                self.search_input.set_visibility(False)
                ui.label('設定でCookieファイルを選択してください。認証後、作者を選ぶか、'
                         '「作品単位で選ぶ」から作品IDを指定できます。').classes('pv-subtitle')
            else:
                ui.label("架空画像の全ページを専用フォルダーへ保存します").classes("pv-subtitle")
            with ui.row().classes("w-full items-center gap-2"):
                self.notice = ui.label().props("data-testid=download-notice role=status")
                self.settings_button = secondary_button(
                    "設定を開く", on_open_preferences, outline=True,
                    testid="download-open-settings")
                self.settings_button.set_visibility(
                    on_open_preferences is not None and services.jobs is None)
            self.details = DownloadStatusDetails(self, managed=False)
            with ui.row().classes("pv-download-body w-full"):
                self.list = ui.column().classes("pv-jobs-scroll pv-download-candidates").props("data-testid=download-candidates")
                with ui.column().classes("pv-download-targets"):
                    self.selection_count = ui.label().props("data-testid=download-selection")
                    self.targets = ui.column().classes("w-full gap-1")
                    self.submit_button = primary_button("キューへ追加", testid="download-submit")
                    self.submit_button.on("click", self._submit_event,
                        js_handler=f"() => {{const d=document.getElementById('{self.root.html_id}').dataset;emit({{epoch:d.epoch,selectionRevision:d.selectionRevision}})}}")
                    ui.label("保存先のファイルはキューの削除では消えません").classes("pv-subtitle")
        self.root.props["data-epoch"] = str(self.epoch)
        self.root.props["data-selection-revision"] = str(self.selection_revision)
        register_view_cleanup(self.client, self.close)
        self.render()

    def _valid(self, epoch=None):
        return (self.active and not self.closed and (epoch is None or str(epoch) == str(self.epoch)))

    def _search_event(self, event):
        if self._valid() and _browser_event(event, epoch=self.epoch):
            self.search(event.args.get("value"))

    def search(self, text):
        if not self._valid():
            return
        self.query = str(text or "").strip().casefold()
        self.shown = 50
        self.render()

    def select(self, work_id, selected, epoch=None):
        if not self._valid(epoch) or self.busy or work_id not in self.artworks:
            return
        if (work_id in self.selected) == bool(selected):
            return
        if selected:
            self.selected.add(work_id)
        else:
            self.selected.discard(work_id)
        self._bump_selection()
        self._render_targets()

    def _bump_selection(self):
        self.selection_revision += 1
        if not self.closed:
            self.root.props["data-selection-revision"] = str(self.selection_revision)
            self.root.update()

    def _select_event(self, event, work_id, session=None):
        if session is not None and session is not self._render_session:
            return
        data = event.args
        if self._valid() and _browser_event(event, epoch=self.epoch) and type(data.get("value")) is bool:
            self.select(work_id, data.get("value") is True, data.get("epoch"))

    def _more_event(self, event, session):
        if (session is self._render_session and self._valid()
                and _browser_event(event, epoch=self.epoch)):
            self._more(event.args["epoch"])

    def _more(self, epoch):
        if self._valid(epoch):
            self.shown += 50
            self.render()

    def render(self):
        if self.closed:
            return
        self._render_session = object()
        matching = [item for item in self.artworks.values() if self.query in
                    f"{item.work_id} {item.title} {item.author}".casefold()]
        self.list.clear()
        self._choices = {}
        with self.list:
            for art in matching[:self.shown]:
                with ui.row().classes("pv-download-item w-full items-center").props(f"data-work-id={art.work_id}"):
                    choice = ui.checkbox(value=art.work_id in self.selected).props(
                        f"dense data-testid=download-select aria-label={art.work_id}")
                    choice.on("update:model-value", lambda e, wid=art.work_id, session=self._render_session:
                              self._select_event(e, wid, session),
                        js_handler=f"value => emit({{value,epoch:document.getElementById('{self.root.html_id}').dataset.epoch}})")
                    choice.set_enabled(not self.busy and self.active)
                    self._choices[art.work_id] = choice
                    with ui.column().classes("gap-0 flex-1 min-w-0"):
                        title_label = ui.label(art.title).classes("pv-job-title")
                        title_label.props["title"] = art.title
                        ui.label(f"{art.author} · {art.work_id}").classes("pv-subtitle")
                    ui.label(f"{art.page_count}頁").classes("pv-counter")
            if len(matching) > self.shown:
                more = ui.button("もっと見る", color=None).props("flat data-testid=download-more")
                more.on("click", lambda event, session=self._render_session: self._more_event(event, session),
                        js_handler=f"() => emit({{epoch:document.getElementById('{self.root.html_id}').dataset.epoch}})")
            if self.setup:
                ui.label('フォロー中の作者がまだ取り込まれていません。認証後、設定の'
                         '「フォロー中リストの同期」で「Pixivから同期」を押してください。').classes("pv-empty")
            elif not matching:
                ui.label("条件に合う作品がありません").classes("pv-empty")
        self.counter.set_text(f"{min(self.shown, len(matching))} / {len(matching)} 件表示")
        if self.setup:
            self.notice.set_text("保存先は設定で確認・変更できます。")
        elif self.services.jobs is None:
            self.notice.set_text("保存先未指定です。専用フォルダーを指定して起動すると保存試験を利用できます。")
        self._render_targets()

    def _render_targets(self):
        self.selection_count.set_text(f"対象 {len(self.selected)} 件")
        self.targets.clear()
        with self.targets:
            for item in self.artworks.values():
                if item.work_id in self.selected:
                    target_label = ui.label(item.title).classes("pv-job-title")
                    target_label.props["title"] = item.title
        self.submit_button.set_enabled(bool(self.selected) and self.services.jobs is not None
                                       and not self.busy and self.active and not self.closed)
        self.details.refresh()

    async def _submit_event(self, event):
        if self._valid() and _browser_event(event, epoch=self.epoch,
                selection_revision=self.selection_revision):
            await self.submit(event.args.get("epoch"))

    async def submit(self, epoch=None):
        if not self._valid(epoch) or self.busy or self.services.jobs is None or not self.selected:
            return False
        self.busy = True
        self._render_targets()
        accepted = []
        failed = False
        try:
            targets = tuple(item for item in self.artworks.values() if item.work_id in self.selected)
            for item in targets:
                operation = self._operations.setdefault(item.work_id, uuid4().hex)
                await _accepted_call(self.services.jobs.enqueue, "demo", item.work_id,
                                     title=item.title, operation_id=operation)
                accepted.append(item.work_id)
                self._operations.pop(item.work_id, None)
        except Exception:
            failed = True
        finally:
            self.selected.difference_update(accepted)
            if accepted:
                self._bump_selection()
            self.busy = False
            if not self.closed:
                self.notice.set_text(f"{len(accepted)}件をキューへ追加しました" +
                                     ("。残りは追加できませんでした" if failed else ""))
                self.render()
        return not failed

    def set_active(self, active):
        if self.closed:
            return
        if self.active != bool(active):
            self.epoch += 1
        self.active = bool(active)
        self.root.props["data-active"] = str(self.active).lower()
        self.root.props["data-epoch"] = str(self.epoch)
        self.root.update()
        self.details.set_active(self.active)
        # A tab roundtrip only changes activation identity. Preserve the list
        # elements and their browser scroll position.
        self._render_targets()
        for checkbox in self._choices.values():
            checkbox.set_enabled(self.active and not self.busy)

    def close(self):
        if not self.closed:
            self.closed = True
            self.active = False
            self.epoch += 1
            self.details.close()


class QueueView:
    PAGE_SIZE = 8
    REFRESH_INTERVAL_SECONDS = 2.0

    @property
    def _visible_jobs(self):
        return getattr(self.services, 'visible_save_jobs', self.services.jobs)

    def __init__(self, services, *, failed_only=False, alongside_legacy=False, on_failed_count=None):
        from .failed_records_view import CSS as FAILURE_CSS
        ui.add_css(FAILURE_CSS)
        self.services = services
        self.client = ui.context.client
        self.failed_only = failed_only
        self.alongside_legacy = alongside_legacy
        self._on_failed_count = on_failed_count
        self._has_failed_content = False
        self.prefix = "failed" if failed_only else "queue"
        if alongside_legacy:
            self.prefix = "managed-failed"
        self.active, self.closed = True, False
        self.epoch = 0
        self.query = ""
        self.filter = "error" if failed_only else "all"
        self.failure_category = 'all'
        self.page = 0
        self.selected = set()
        self.selection_revision = 0
        self.view_generation = 0
        self.selection_mode = False
        self.bulk_busy = False
        self._failure_confirming = False
        self.busy = set()
        self.rows = {}
        self._rows_signature = None
        self._latest = ()
        self._managed_job_author_names = {}
        self._managed_job_author_ids = {}
        self._log_expanded = False
        self._log_signature = None
        with ui.column().classes("pv-jobs-view pv-queue-view w-full").props(
            f"data-testid={self.prefix}-view data-active=true data-epoch=0 data-selection-revision=0 data-view-generation=0") as self.root:
            with ui.row().classes("pv-toolbar"):
                if failed_only:
                    ui.label("失敗リスト").classes("pv-library-heading")
                    # 元 gui.py:4406 の「リスト更新」。ジョブ台帳を読み直すだけで通信しない。
                    self.refresh_button = ui.button(icon="refresh", color=None).props(
                        "flat dense aria-label=リスト更新 data-testid=failed-refresh")
                    self.refresh_button.tooltip("リスト更新")
                    self.refresh_button.on_click(lambda: self.refresh())
                else:
                    with ui.column().classes("gap-0 pv-focus-ring").props(
                            'tabindex=0 role=button aria-label=ログ表示切替 data-testid=queue-heading') as self.queue_heading:
                        ui.label("現在のジョブ（アプリ連携）").classes("pv-library-heading pv-serif-heading")
                        ui.label(f"{int(self.REFRESH_INTERVAL_SECONDS)}秒毎に自動更新").classes("pv-subtitle")
                        ui.label('一覧かタイトルのダブルクリックでログと切替').classes('pv-subtitle')
                    self.queue_heading.on('dblclick', self.toggle_log)
                    self.queue_heading.on('keydown', self.toggle_log,
                        js_handler="e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); emit(); } }")
                    self.log_toggle = secondary_button('ログを隠す', self.toggle_log, testid='queue-log-toggle')
                self.search_input = ui.input(placeholder="タイトル・IDで検索" if failed_only else "作者名・作品IDで絞り込む").props(
                    f"outlined dense clearable debounce=200 data-testid={self.prefix}-search").classes("pv-search")
                self.search_input.props["aria-label"] = (
                    "失敗したジョブを検索" if failed_only else "ダウンロードキューを検索")
                self.search_input.on("update:model-value", self._search_event,
                    js_handler=f"value => emit({{value,epoch:document.getElementById('{self.root.html_id}').dataset.epoch}})")
                self.counter = ui.label().classes("pv-counter").props(f"data-testid={self.prefix}-count")
            self.chips = {}
            self.chip_counts = {}
            self.failure_categories = {}
            self.failure_category_counts = {}
            if failed_only:
                with ui.row().classes('pv-job-chips'):
                    for category, label in [('all', 'すべて'), *((key, label) for key, label, _ in CATEGORIES)]:
                        button = ui.button(color=None).props(
                            f'flat dense no-caps data-testid={self.prefix}-category-{category}').classes('pv-failure-chip')
                        with button, ui.element('div').classes('pv-failure-chip-text'):
                            ui.label(label).classes('inline')
                            self.failure_category_counts[category] = ui.label().classes('pv-failure-chip-count')
                        button.on('click', lambda e, category=category: self._failure_event(e, lambda: self.select_failure_category(category)),
                                  js_handler=self._failure_event_js())
                        self.failure_categories[category] = button
                with ui.row().classes('items-center'):
                    self.failure_retry_all = ui.button('表示中の失敗を再試行').props(
                        f'flat data-testid={self.prefix}-retry-all')
                    self.failure_export = ui.button('表示中の失敗をCSV出力').props(
                        f'flat data-testid={self.prefix}-export')
                    self.failure_clear = ui.button('管理ジョブの失敗を全件クリア').props(
                        f'flat data-testid={self.prefix}-clear')
                    for button, callback in ((self.failure_retry_all, self.retry_failures),
                                             (self.failure_export, self.export_failures),
                                             (self.failure_clear, self.confirm_clear_failures)):
                        button.on('click', lambda e, callback=callback: self._failure_event(e, callback),
                                  js_handler=self._failure_event_js())
            if not failed_only:
                with ui.row().classes("pv-job-chips"):
                    for state, label in {"all": "すべて", **LABELS}.items():
                        button = ui.button(color=None).props(f"flat dense no-caps data-testid=queue-filter-{state}").classes('pv-queue-state-chip')
                        with button, ui.element('div').classes('pv-failure-chip-text'):
                            ui.label(label).classes('inline')
                            self.chip_counts[state] = ui.label().classes('pv-failure-chip-count')
                        button.on("click", lambda e, state=state: self._filter_event(e, state),
                            js_handler=f"() => emit({{epoch:document.getElementById('{self.root.html_id}').dataset.epoch}})")
                        self.chips[state] = button
                with ui.row().classes("w-full items-center gap-2") as self.selection_toolbar:
                    self.select_mode_button = ui.button("選ぶ", icon="checklist", color=None).classes('pv-focus-ring').props("outline data-testid=queue-select-mode")
                    self.select_mode_button.props["aria-label"] = "選ぶ"
                    with self.select_mode_button:
                        ui.tooltip("選ぶ")
                    self.select_all_button = ui.button("この絞り込みの全件を選ぶ", color=None).props("flat data-testid=queue-select-all")
                    self.bulk_delete_button = ui.button("まとめて削除", icon="delete_outline", color=None).props("flat data-testid=queue-bulk-delete")
                    self.bulk_delete_button.on("click", self._bulk_delete_event,
                        js_handler=f"() => {{const d=document.getElementById('{self.root.html_id}').dataset;emit({{epoch:d.epoch,selectionRevision:d.selectionRevision,viewGeneration:d.viewGeneration}})}}")
                    self.selection_count = ui.label().props("data-testid=queue-selection-count")
                    self.bulk_buttons = {}
                    for action in ("pause", "resume", "stop"):
                        button = ui.button(ACTION_LABELS[action], icon=ACTION_ICONS[action], color=None).props(
                            f"flat data-testid=queue-bulk-{action}")
                        button.on("click", lambda e, action=action: self._bulk_event(e, action),
                            js_handler=f"() => {{const d=document.getElementById('{self.root.html_id}').dataset;emit({{epoch:d.epoch,selectionRevision:d.selectionRevision,viewGeneration:d.viewGeneration}})}}")
                        self.bulk_buttons[action] = button
                    self.select_clear_button = ui.button(icon="close", color=None).classes("pv-hit28 ml-auto").props("flat dense round data-testid=queue-select-clear")
                    self.select_clear_button.props["aria-label"] = "選択モードを終了"
                    with self.select_clear_button:
                        ui.tooltip("選択モードを終了")
                    for button, callback in ((self.select_mode_button, self.enter_selection),
                                             (self.select_all_button, self.select_all_filtered),
                                             (self.select_clear_button, self.exit_selection)):
                        button.on("click", lambda e, callback=callback: self._selection_event(e, callback),
                            js_handler=f"() => {{const d=document.getElementById('{self.root.html_id}').dataset;emit({{epoch:d.epoch,selectionRevision:d.selectionRevision,viewGeneration:d.viewGeneration}})}}")
            self.notice = ui.label().classes("pv-subtitle").props(f"data-testid={self.prefix}-notice role=status")
            self.export_notice = ui.label().classes("pv-subtitle").props(f"data-testid={self.prefix}-export-status role=status")
            self.retained_list=ui.column().props(f"data-testid={self.prefix}-retained-exports")
            self._retained_signature=None
            self.list = ui.column().classes("pv-jobs-scroll w-full gap-0").props(f"data-testid={self.prefix}-list")
            if not failed_only:
                self.list.on('dblclick', self.toggle_log,
                    js_handler="e => { if (!e.target.closest('button, input, [role=checkbox], a')) emit(); }")
            with ui.row().classes("w-full items-center justify-end") as self.pager:
                self.previous = ui.button(icon="chevron_left", color=None).classes("pv-hit28").props(f"flat dense data-testid={self.prefix}-previous")
                self.previous.props["aria-label"] = "前のページ"
                with self.previous:
                    ui.tooltip("前のページ")
                self.previous.on("click", lambda e: self._page_event(e, -1),
                    js_handler=f"() => emit({{epoch:document.getElementById('{self.root.html_id}').dataset.epoch}})")
                self.page_label = ui.label().props(f"data-testid={self.prefix}-page")
                self.next = ui.button(icon="chevron_right", color=None).classes("pv-hit28").props(f"flat dense data-testid={self.prefix}-next")
                self.next.props["aria-label"] = "次のページ"
                with self.next:
                    ui.tooltip("次のページ")
                self.next.on("click", lambda e: self._page_event(e, 1),
                    js_handler=f"() => emit({{epoch:document.getElementById('{self.root.html_id}').dataset.epoch}})")
            if not failed_only:
                with ui.row().classes('items-center gap-2').props('data-testid=queue-log-heading') as self.log_heading:
                    ui.icon('list_alt').classes('text-primary')
                    ui.label('ダウンロードキューログ').classes('pv-library-heading pv-serif-heading')
                    ui.label('拡張機能連携のDLはここにのみ表示').classes('pv-subtitle')
                self.log_container = ui.column().classes('pv-queue-log w-full gap-0').props('data-testid=queue-log')
        # Match the original Flet's interruptible 2-second snapshot ticker.
        # The explicit refresh below is the one immediate initial snapshot;
        # the timer starts with its first delayed tick to avoid a duplicate.
        self.timer = ui.timer(self.REFRESH_INTERVAL_SECONDS, self.refresh, immediate=False)
        register_view_cleanup(self.client, self.close)
        self.refresh()

    def _valid(self, epoch=None):
        return self.active and not self.closed and (epoch is None or str(epoch) == str(self.epoch))

    def toggle_log(self, *_):
        if self._valid() and not self.failed_only:
            self._log_expanded = not self._log_expanded
            self.log_heading.set_visibility(not self._log_expanded)
            self.log_container.set_visibility(not self._log_expanded)
            self.log_toggle.set_text('ログを表示' if self._log_expanded else 'ログを隠す')
            if not self._log_expanded:
                self._scroll_log_to_end()

    def _refresh_log(self):
        log = getattr(self.services, 'queue_log', None)
        entries = log.snapshot() if log is not None else ()
        if entries == self._log_signature:
            return
        self._log_signature = entries
        render_log_entries(self.log_container, entries)
        self._scroll_log_to_end()

    def _scroll_log_to_end(self):
        from nicegui import core
        if core.loop is not None:
            self.client.run_javascript(f"requestAnimationFrame(() => requestAnimationFrame(() => {{ const e=document.getElementById('{self.log_container.html_id}'); if(e) e.scrollTop=e.scrollHeight; }}))")

    def _search_event(self, event):
        if self._valid() and _browser_event(event, epoch=self.epoch):
            self.search(event.args.get("value"))

    def search(self, text):
        if self._valid():
            self._bump_selection()
            self._bump_view()
            self.query = str(text or "").strip().casefold()
            self.page = 0
            self.refresh()

    def _clear_search(self):
        if self._valid():
            self.search_input.set_value('')
            self.search('')

    def _filter_event(self, event, state):
        if self._valid() and _browser_event(event, epoch=self.epoch):
            self.set_filter(state)

    def set_filter(self, state):
        if not self._valid() or state not in {"all", *LABELS} or self.failed_only:
            return
        self._bump_selection()
        self._bump_view()
        self.filter = state
        self.page = 0
        self.refresh()

    def _page_event(self, event, delta):
        if self._valid() and _browser_event(event, epoch=self.epoch):
            self.move_page(delta)

    def move_page(self, delta):
        if self._valid() and delta in {-1, 1}:
            self._bump_selection()
            self._bump_view()
            self.page = max(0, self.page + delta)
            self.refresh()

    def _bump_selection(self):
        self.selection_revision += 1
        if not self.closed:
            self.root.props["data-selection-revision"] = str(self.selection_revision)
            self.root.update()

    def _bump_view(self):
        self.view_generation += 1
        if not self.closed:
            self.root.props["data-view-generation"] = str(self.view_generation)
            self.root.update()

    def _selection_valid(self, epoch, revision):
        return self._valid(epoch) and str(revision) == str(self.selection_revision)

    def _selection_event(self, event, callback):
        if self._valid() and _browser_event(event, epoch=self.epoch,
                selection_revision=self.selection_revision, view_generation=self.view_generation):
            callback()

    def enter_selection(self):
        if self._valid() and not self.failed_only and not self.bulk_busy:
            self._bump_selection()
            self.selection_mode = True
            self.selected.clear()
            self.refresh()

    def exit_selection(self):
        if self._valid() and not self.bulk_busy:
            self._bump_selection()
            self.selection_mode = False
            self.selected.clear()
            self.refresh()

    def select_job(self, job_id, selected, epoch=None, selection_revision=None, view_generation=None):
        if (not self._valid(epoch) or not self.selection_mode or self.bulk_busy
                or (selection_revision is not None and not self._selection_valid(epoch, selection_revision))
                or (view_generation is not None and str(view_generation) != str(self.view_generation))
                or job_id not in {job.job_id for job in self._matching()}):
            return False
        self._bump_selection()
        if selected:
            self.selected.add(job_id)
        else:
            self.selected.discard(job_id)
        self.refresh()
        return True

    def _select_job_event(self, event, job_id):
        if (self._valid() and _browser_event(event, epoch=self.epoch,
                selection_revision=self.selection_revision, view_generation=self.view_generation)
                and type(event.args.get("value")) is bool):
            self.select_job(job_id, event.args.get("value") is True, event.args.get("epoch"),
                            event.args.get("selectionRevision"), event.args.get("viewGeneration"))

    def _toggle_row_event(self, event, job_id):
        """Flet Q01: row body toggles selection, never action buttons/checkbox.

        A rendered row's click may arrive after filter/page/selection changes.
        The same client epoch, selection revision and view generation required
        for checkbox updates must also fence this wider hit target.
        """
        if (not self.failed_only and self.selection_mode and not self.bulk_busy
                and self._valid()
                and _browser_event(event, epoch=self.epoch,
                                   selection_revision=self.selection_revision,
                                   view_generation=self.view_generation)):
            self.select_job(job_id, job_id not in self.selected,
                            event.args["epoch"], event.args["selectionRevision"],
                            event.args["viewGeneration"])

    def select_all_filtered(self):
        if not self._valid() or not self.selection_mode or self.bulk_busy:
            return
        self._bump_selection()
        self.selected.update(job.job_id for job in self._matching())
        self.refresh()

    def _matching(self):
        authors = {item.work_id: item.author for item in self.services.artworks}
        managed_authors = self._managed_job_author_names
        jobs = [
            job for job in self._latest
            if (self.filter == "all" or job.state == self.filter)
            and (not self.failed_only or self.failure_category == 'all'
                 or _failure_category(job) == self.failure_category)
            and self.query in (
                f"{job.title} {job.target_id} "
                f"{managed_authors.get(job.job_id, '') if job.kind == 'pixiv-illust' else authors.get(job.target_id, '')} "
                f"{self._managed_job_author_ids.get(job.job_id, '')}"
            ).casefold()
        ]
        if not self.failed_only:
            unfinished = [job for job in reversed(jobs) if job.state in UNFINISHED]
            finished = [job for job in jobs if job.state not in UNFINISHED]
            # Match the original newest-first history across media, keeping
            # dispatch order and the relative order of legacy rows intact.
            finished.sort(key=lambda job: job_created_order(job.job_id), reverse=True)
            return unfinished + finished
        return jobs

    def _failure_event_js(self):
        return f"() => {{const d=document.getElementById('{self.root.html_id}').dataset;emit({{epoch:d.epoch,viewGeneration:d.viewGeneration}})}}"

    async def _failure_event(self, event, callback):
        if self._valid() and _browser_event(event, epoch=self.epoch, view_generation=self.view_generation):
            result = callback()
            if asyncio.iscoroutine(result):
                await result

    def select_failure_category(self, category):
        if not self._valid() or not self.failed_only or category not in self.failure_categories:
            return
        self.failure_category = category
        self.page = 0
        self._bump_view()
        self.refresh()

    def failure_csv(self):
        stream = io.StringIO(newline='')
        writer = csv.writer(stream, lineterminator='\r\n')
        writer.writerow(('job_id', 'target_id', 'title', 'error_reason', 'retry_count'))
        for job in self._matching():
            reason = job_failure_text(job.error_code) or '処理に失敗しました'
            writer.writerow([_csv_safe(value) for value in (job.job_id, job.target_id, job.title, reason)]
                            + [max(0, job.attempt - 1)])
        return stream.getvalue().encode('utf-8-sig')

    def export_failures(self):
        if not self._valid() or not self.failed_only:
            return
        with self.client:
            ui.download.content(self.failure_csv(), 'managed_failed_queue.csv', 'text/csv;charset=utf-8')
        self.notice.set_text(f'{len(self._matching())} 件のCSVダウンロードを開始しました')

    async def retry_failures(self):
        if not self._valid() or self.bulk_busy or self._failure_confirming:
            return
        self.refresh()
        targets = tuple((job.job_id, job.control_revision) for job in self._matching())
        await self.apply_failure_action('retry', targets)

    async def confirm_clear_failures(self):
        if not self._valid() or self.bulk_busy or self._failure_confirming or self._visible_jobs is None:
            return
        targets = tuple((job.job_id, job.control_revision) for job in self._visible_jobs.snapshot()
                        if job.state == 'error')
        if not targets:
            return
        epoch = self.epoch
        generation = self.view_generation
        self._failure_confirming = True
        self.refresh()
        with self.client:
            with managed_dialog(focus_after_update=True) as dialog, ui.card():
                heading = ui.label(f'管理ジョブの失敗 {len(targets)} 件を全件クリアしますか？')
                dialog.props['aria-labelledby'] = heading.html_id
                ui.label('ジョブ履歴を削除します。保存済みファイルと旧失敗DBは変更しません。')
                with ui.row():
                    ui.button('キャンセル', on_click=lambda: dialog.submit(False)).props('flat autofocus')
                    danger_button('全件クリア', lambda: dialog.submit(True), testid='managed-failed-clear-confirm')
        try:
            confirmed = await dialog
        finally:
            self._failure_confirming = False
            if not self.closed:
                self.refresh()
            if not dialog.is_deleted:
                dialog.delete()
        if confirmed and self._valid(epoch) and generation == self.view_generation:
            await self.apply_failure_action('delete', targets)
        if self._valid(epoch) and generation == self.view_generation:
            # The opener was disabled while confirming. If clearing removed
            # the final error, return to the still-available refresh control.
            focus_after_dialog(self.client, f'#{self.failure_clear.html_id}',
                               f'#{self.refresh_button.html_id}', dialog=dialog)

    async def apply_failure_action(self, action, targets):
        service = self._visible_jobs
        if (not self._valid() or not self.failed_only or self.bulk_busy or service is None
                or service.faulted or action not in ('retry', 'delete') or not targets):
            return False
        self.bulk_busy = True
        self.busy.update(job_id for job_id, _ in targets)
        self.refresh()
        cancelled = Event()
        results = []
        def apply():
            for job_id, revision in targets:
                if cancelled.is_set():
                    return
                try:
                    accepted = service.control(job_id, action, expected_control_revision=revision)
                    results.append('accepted' if accepted else 'rejected')
                except Exception:
                    results.append('failed')
        task = asyncio.create_task(_accepted_call(apply))
        try:
            await asyncio.shield(task)
            return len(results) == len(targets) and all(result == 'accepted' for result in results)
        except asyncio.CancelledError:
            cancelled.set()
            await task
            raise
        finally:
            observed = tuple(results)
            failed = observed.count('failed')
            if failed:
                from ..shared_events import emit_shared
                emit_shared(self.services, f'\u5931\u6557\u30ea\u30b9\u30c8\u306e\u4e00\u62ec\u64cd\u4f5c\u3067{failed}\u4ef6\u5931\u6557\u3057\u307e\u3057\u305f\u3002', level='error')
            self.busy.difference_update(job_id for job_id, _ in targets)
            self.bulk_busy = False
            if not self.closed:
                self.notice.set_text(f'{ACTION_LABELS[action]}: \u53d7\u7406{observed.count("accepted")}\u4ef6\u30fb\u62d2\u5426{observed.count("rejected")}\u4ef6\u30fb\u5931\u6557{failed}\u4ef6')
                self.refresh()

    async def _bulk_event(self, event, action):
        if self._valid() and _browser_event(event, epoch=self.epoch,
                selection_revision=self.selection_revision, view_generation=self.view_generation):
            await self.bulk(action, event.args.get("epoch"), event.args.get("selectionRevision"))

    async def _bulk_delete_event(self, event):
        if (not self._valid() or not _browser_event(event, epoch=self.epoch,
                selection_revision=self.selection_revision, view_generation=self.view_generation)):
            return
        service = self._visible_jobs
        if service is None or service.faulted or self.bulk_busy or not self.selection_mode:
            return
        selected_jobs = tuple(job for job in service.snapshot() if job.job_id in self.selected)
        frozen = tuple((job.job_id, job.control_revision) for job in selected_jobs)
        selection_revision = self.selection_revision
        if not frozen:
            return
        # Anchor confirmation to the stable view, not a rendered row that a
        # two-second snapshot can replace while the dialog is open. Drop the
        # short-lived host afterward so NiceGUI's canary does not accumulate.
        with self.root:
            host = ui.element("div").classes("pv-job-dialog-anchor").style("display:none")
        with host:
            with managed_dialog(focus_after_update=True).props("transition-duration=150") as dialog, dialog_card():
                heading = ui.label(f"選択した {len(frozen)} 件のジョブ履歴を削除しますか？").classes('pv-dialog-title')
                dialog.props["aria-labelledby"] = heading.html_id
                names = [job.title or job.target_id for job in selected_jobs[:3]]
                if len(selected_jobs) > len(names):
                    names.append(f'ほか {len(selected_jobs) - len(names)} 件')
                ui.label('、'.join(names)).classes('break-words')
                if any(job.state in UNFINISHED for job in selected_jobs):
                    ui.label("未完了の処理を停止します。")
                ui.label("保存済みファイルは削除しません")
                with dialog_actions():
                    secondary_button("キャンセル", lambda: dialog.submit(False)).props("autofocus")
                    danger_button("削除する", lambda: dialog.submit(True), testid='queue-bulk-delete-confirm')

        try:
            confirmed = await dialog
        finally:
            if not dialog.is_deleted:
                dialog.delete()
            if not host.is_deleted:
                host.delete()
        if confirmed and self._selection_valid(event.args.get("epoch"), selection_revision):
            await self.bulk("delete", event.args.get("epoch"), selection_revision, frozen)
        if not self.closed and self.active:
            focus_after_dialog(self.client, f'#{self.bulk_delete_button.html_id}',
                               f'#{self.select_mode_button.html_id}',
                               f'#{self.queue_heading.html_id}', dialog=dialog)

    async def bulk(self, action, epoch=None, selection_revision=None, frozen=None):
        service = self._visible_jobs
        if (not self._valid(epoch) or self.failed_only or not self.selection_mode or self.bulk_busy
                or (selection_revision is not None and not self._selection_valid(epoch, selection_revision))
                or service is None or service.faulted or action not in ("pause", "resume", "stop", "delete")):
            return False
        snapshot = {job.job_id: job for job in service.snapshot()}
        candidates = frozen if frozen is not None else tuple(
            (job.job_id, job.control_revision) for job in snapshot.values() if job.job_id in self.selected)
        targets = [(job_id, revision) for job_id, revision in candidates
                   if job_id in snapshot and snapshot[job_id].state in ACTION_STATES[action]
                   and snapshot[job_id].control_revision == revision]
        if not targets:
            self.notice.set_text("操作可能な選択ジョブがありません")
            return False
        self.bulk_busy = True
        self.busy.update(job_id for job_id, _ in targets)
        self.refresh()
        cancelled = Event()
        results = []

        def apply_controls():
            for job_id, revision in targets:
                if cancelled.is_set():
                    return
                try:
                    accepted = service.control(job_id, action, expected_control_revision=revision)
                    results.append('accepted' if accepted else 'rejected')
                except Exception:
                    results.append('failed')

        try:
            await _accepted_call(apply_controls)
            return all(result == 'accepted' for result in results)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        finally:
            observed = tuple(results)
            accepted = observed.count('accepted')
            rejected = observed.count('rejected')
            failed = observed.count('failed')
            if failed:
                from ..shared_events import emit_shared
                emit_shared(self.services, f'キュー一括操作で{failed}件失敗しました。', level='error')
            self.selected.difference_update(job_id for job_id, _ in candidates)
            self._bump_selection()
            self.busy.difference_update(job_id for job_id, _ in targets)
            self.bulk_busy = False
            if not self.closed:
                self.notice.set_text(f"一括{ACTION_LABELS[action]}: 受理{accepted}件・状態変更/拒否{rejected}件・失敗{failed}件")
                self.refresh()

    def _make_row(self, job):
        with self.list:
            with ui.row().classes("pv-job-row w-full items-center").props(
                f"data-testid=job-row data-job-id={job.job_id} data-state={job.state}") as root:
                if not self.failed_only:
                    # Never double-toggle on checkbox or action-button bubbles.
                    # Actual selection remains server-side and revision-fenced.
                    root.on("click", lambda e, jid=job.job_id: self._toggle_row_event(e, jid),
                        js_handler=f"""event => {{
                            if (event.target.closest('button, input, .q-checkbox, .pv-job-order-wrap')) return;
                            const d=document.getElementById('{self.root.html_id}').dataset;
                            emit({{epoch:d.epoch,selectionRevision:d.selectionRevision,
                                   viewGeneration:d.viewGeneration}});
                        }}""")
                    checkbox = ui.checkbox(value=job.job_id in self.selected).props(
                        f"data-testid=job-select data-job-id={job.job_id} data-selection-revision={self.selection_revision}")
                    checkbox.props["data-pv-focus-key"] = f"job:{self.prefix}:{job.job_id}:select"
                    checkbox.on("update:model-value", lambda e, jid=job.job_id: self._select_job_event(e, jid),
                        js_handler=f"""value => {{const d=document.getElementById('{self.root.html_id}').dataset;
                            emit({{value,epoch:d.epoch,selectionRevision:d.selectionRevision,
                                   viewGeneration:'{self.view_generation}'}})}}""")
                    checkbox.set_visibility(self.selection_mode)
                else:
                    checkbox = None
                attention = ui.element("div").classes("pv-job-attention")
                with ui.element("div").classes("pv-job-status-wrap"):
                    status_icon = ui.icon(JOB_ICONS.get(job.state, "help_outline")).classes(
                        "pv-job-status-icon").props("data-testid=job-status-icon")
                with ui.column().classes("pv-job-description gap-0"):
                    display_title, display_target = _novel_identity(job)
                    display_title = self._managed_job_author_names.get(job.job_id) or display_title
                    with ui.row().classes("pv-job-head w-full items-center"):
                        title = ui.label(display_title).classes("pv-job-title")
                        title.props["title"] = display_title
                        if checkbox is not None:
                            checkbox.props["aria-label"] = _job_selection_name(job, display_title)
                        state = ui.label().classes("pv-job-state").props("data-testid=job-state")
                        with state:
                            tooltip = ui.tooltip().props("data-testid=job-error-tooltip")
                        count = ui.label().classes("pv-counter pv-job-progress-count").props(
                            "data-testid=job-progress")
                        target_text = "うごイラ保存ジョブ" if job.kind.startswith("ugoira-") else display_target
                        target = ui.label(target_text).classes("pv-subtitle pv-job-id-seat")
                        target.props["title"] = target_text
                        buttons = {}
                        order_wraps = {}
                        order_buttons = {}
                        order_tooltips = {}
                        with ui.row().classes("pv-job-actions"):
                            if not self.failed_only:
                                for action in ORDER_ACTIONS:
                                    label = ORDER_LABELS[action]
                                    with ui.element("span").classes("pv-job-order-wrap inline-flex items-center") as wrap:
                                        button = ui.button("", icon=ORDER_ICONS[action], color=None).classes('pv-hit28').props(
                                            f"flat dense data-testid=job-{action.replace('_', '-')} data-action={action} data-job-id={job.job_id}")
                                        button.props["aria-label"] = label
                                        button.props["data-pv-focus-key"] = f"job:{self.prefix}:{job.job_id}:{action}"
                                        button.on("click", self._action_event, js_handler=f"""event => {{
                                            const button = event.currentTarget;
                                            emit({{id:button.dataset.jobId, action:button.dataset.action,
                                                   revision:button.dataset.revision,
                                                   controlRevision:button.dataset.controlRevision,
                                                   epoch:document.getElementById('{self.root.html_id}').dataset.epoch,
                                                   viewGeneration:'{self.view_generation}'}});
                                        }}""")
                                        tip = ui.tooltip(label)
                                    order_wraps[action] = wrap
                                    order_buttons[action] = button
                                    order_tooltips[action] = tip
                            for action in (("retry", "delete") if self.failed_only else
                                           ("pause", "resume", "stop", "delete")):
                                label = "キューから削除" if self.failed_only and action == "delete" else ACTION_LABELS[action]
                                icon = "close" if self.failed_only and action == "delete" else ACTION_ICONS[action]
                                text = label if self.failed_only and action == "retry" else ""
                                button = ui.button(text, icon=icon, color=None).classes('pv-hit28').props(
                                    f"flat dense data-testid=job-{action} data-action={action} data-job-id={job.job_id}")
                                button.props["aria-label"] = label
                                button.props["data-pv-focus-key"] = f"job:{self.prefix}:{job.job_id}:{action}"
                                with button:
                                    ui.tooltip(label)
                                button.on("click", self._action_event, js_handler=f"""event => {{
                                    const button = event.currentTarget;
                                    emit({{id:button.dataset.jobId, action:button.dataset.action,
                                           revision:button.dataset.revision,
                                           controlRevision:button.dataset.controlRevision,
                                           epoch:document.getElementById('{self.root.html_id}').dataset.epoch,
                                           viewGeneration:'{self.view_generation}'}});
                                }}""")
                                buttons[action] = button
                    result = ui.label().classes("pv-subtitle pv-job-result").style("font-size:11px").props(
                        "data-testid=job-save-result")
                    result.set_visibility(False)
                    progress = ui.linear_progress(value=0, show_value=False).classes(
                        "pv-job-progress").props("size=4px data-error=false")
        return {"root": root, "attention": attention, "status_icon": status_icon,
                "title": title, "target": target, "progress": progress,
                "state": state, "tooltip": tooltip, "count": count, "buttons": buttons,
                "order_wraps": order_wraps, "order_buttons": order_buttons, "order_tooltips": order_tooltips,
                "checkbox": checkbox, "result": result, "rendered": None}

    def refresh(self):
        if not self._valid():
            return
        if not self.failed_only:
            self._refresh_log()
        service = self._visible_jobs
        if isinstance(service, MediaJobs):
            groups = service.snapshot_groups()
            jobs = tuple(job for group in groups for job in group)
        else:
            jobs = () if service is None else service.snapshot()
            groups = (jobs,)
        self._latest = jobs
        author_names = getattr(self.services, "managed_job_author_names", None)
        try:
            self._managed_job_author_names = author_names(jobs) if callable(author_names) else {}
        except Exception:
            self._managed_job_author_names = {}
        self._managed_job_author_ids = {
            job.job_id: author_id for job in jobs
            if (author_id := _accepted_author_id(self.services, job))
        }
        if service is None:
            self.notice.set_text("ダウンロードを始めるには設定でCookieと保存先を確認してください。"
                                 if getattr(self.services, 'profile_root', None) is not None else
                                 "専用保存先を指定するとキューと保存試験を利用できます")
        elif service.faulted:
            self.notice.set_text("保存失敗により処理を停止しています。表示は最後に保存できた状態です")
        exports=getattr(self.services,'save_exports',None)
        messages=exports.status_messages() if exports is not None else ()
        ugoira=getattr(self.services,'ugoira',None)
        if ugoira is not None:messages+=getattr(ugoira,'status_messages',lambda:())()
        authors=getattr(self.services,'author_media',None)
        if authors is not None:messages+=getattr(authors,'reconcile_status_messages',lambda:())()
        self.export_notice.set_text('\n'.join(messages))
        self.export_notice.set_visibility(bool(messages))
        offers=exports.retained_requests() if exports is not None and self.failed_only else ()
        signature=tuple(entry.job_id for entry in offers)
        if signature!=self._retained_signature:
            self._retained_signature=signature;self.retained_list.clear()
            with self.retained_list:
                if offers:
                    ui.label(f'保存保護のため保留中の更新（{len(offers)}件）').classes('pv-section-heading')
                for entry in offers:
                    with ui.row().classes('w-full justify-between items-center'):
                        with ui.column().classes('gap-0'):
                            ui.label(entry.title+' · '+entry.job_id).classes('pv-subtitle')
                            ui.label('以前保存したファイルを保護するため、同一作品の更新を保留しています').classes('pv-subtitle')
                        button=secondary_button('再試行', outline=True, testid='retained-export-retry').props(f'data-job-id={entry.job_id}')
                        button.on('click',lambda event,jid=entry.job_id:self._retained_event(event,jid),
                            js_handler=f"() => emit({{epoch:document.getElementById('{self.root.html_id}').dataset.epoch}})")
        self.retained_list.set_visibility(bool(offers))
        error_count = sum(job.state == "error" for job in jobs)
        if self._on_failed_count is not None:
            self._on_failed_count(error_count, has_retained_exports=bool(offers))
        if self.alongside_legacy:
            self._has_failed_content = bool(offers or messages or error_count or (service and service.faulted))
            self.root.set_visibility(self._has_failed_content)
        before = len(self.selected)
        self.selected.intersection_update(job.job_id for job in jobs)
        if len(self.selected) != before:
            self._bump_selection()
        matching = self._matching()
        page_count = max(1, math.ceil(len(matching) / self.PAGE_SIZE))
        self.page = min(self.page, page_count - 1)
        visible = matching[self.page * self.PAGE_SIZE:(self.page + 1) * self.PAGE_SIZE]
        # A new filter/page can produce the same IDs. Its handlers must still
        # belong to the new rendered generation, while progress keeps rows intact.
        signature = (self.view_generation, bool(jobs), bool(offers), error_count, self.query, tuple(job.job_id for job in visible))
        if signature != self._rows_signature:
            self.list.clear()
            self.rows = {}
            self._rows_signature = signature
            for job in visible:
                self.rows[job.job_id] = self._make_row(job)
            if not visible and not (self.failed_only and offers and not error_count):
                with self.list:
                    ui.label(("一致する失敗したジョブはありません" if error_count else
                              "失敗したジョブはありません") if self.failed_only else (
                        f"検索結果 0件（全{len(jobs)}件中）" if self.query else
                        "現在のジョブはありません" if not jobs else "該当するジョブはありません")).classes("pv-empty")
                    if self.query and not self.failed_only:
                        secondary_button('検索をクリア', self._clear_search)
        first_queued, last_queued = set(), set()
        if not self.failed_only:
            for group in groups:
                queued_ids = [job.job_id for job in reversed(group) if job.state == "queued"]
                if queued_ids:
                    first_queued.add(queued_ids[0])
                    last_queued.add(queued_ids[-1])
        for job in visible:
            row = self.rows[job.job_id]
            from ..saved_media_guard import saved_job_verification, PENDING, CORRUPT, FAILED
            verification = saved_job_verification(self.services, job)
            display_title, display_target = _novel_identity(job)
            display_title = self._managed_job_author_names.get(job.job_id) or display_title
            if job.kind.startswith("ugoira-"):
                display_target = "うごイラ保存ジョブ"
            elif job.kind == "pixiv-illust" and re.fullmatch(r"[1-9][0-9]{0,19}", job.target_id):
                author_id = self._managed_job_author_ids.get(job.job_id, "")
                display_target = (
                    f"作者 {author_id} · 作品 {job.target_id}" if author_id
                    else f"作品 {job.target_id}"
                )
            is_first_queued = job.job_id in first_queued
            is_last_queued = job.job_id in last_queued
            rendering = (job.revision, job.job_id in self.busy, service.faulted,
                         self.selection_mode, job.job_id in self.selected,
                         display_title, display_target, is_first_queued, is_last_queued, verification)
            if row["rendered"] == rendering:
                continue
            row["rendered"] = rendering
            # Accepted author metadata can arrive after the job snapshot. Keep
            # the row DOM/scroll stable, but refresh its visible name and ID.
            row["title"].set_text(display_title)
            row["title"].props["title"] = display_title
            row["title"].update()
            row["target"].set_text(display_target)
            row["target"].props["title"] = display_target
            row["target"].update()
            row["root"].props["data-state"] = job.state
            row["root"].update()
            row["status_icon"].props["name"] = JOB_ICONS.get(job.state, "help_outline")
            row["status_icon"].update()
            row["state"].set_text(
                '確認中' if verification == PENDING else '破損' if verification == CORRUPT else
                '確認できません' if verification == FAILED else
                "状態未確定" if service.faulted and job.state in UNFINISHED else LABELS[job.state])
            tooltip_text = job_failure_text(job.error_code) or ("状態保存失敗" if job.error_code == "storage_unavailable" else
                            "保存失敗。再試行または形式を選び直してください。MP4は既存OpenCV環境が必要です。"
                            if job.error_code and job.kind.startswith("ugoira-") else
                            "処理に失敗しました" if job.error_code else "")
            row["tooltip"].set_text(tooltip_text)
            if job.error_code == 'interrupted' and job.total:
                tooltip_text += f' {job.total}ページ中{job.done}ページ保存済み（途中データ・保存未完了）。'
                row['tooltip'].set_text(tooltip_text)
            row["tooltip"].set_visibility(bool(tooltip_text))
            fallback_message = ''
            owner = getattr(self.services, 'ugoira', None)
            if (verification not in (PENDING, CORRUPT, FAILED) and owner is not None
                    and callable(getattr(owner, 'fallback_message', None))):
                fallback_message = owner.fallback_message(job)
            row["result"].set_text(
                tooltip_text if job.state == "paused" and job.error_code in ('verification_pending', 'retry_pending') else
                (tooltip_text or "処理に失敗しました。状態を確認してから再試行してください。")
                if job.state == "error" else
                (tooltip_text or "停止しました。保存結果を確認してください。")
                if job.state == "stopped" else
                ('保存データを確認中です。' if verification == PENDING else
                 '保存データが破損しています。' if verification == CORRUPT else
                 '保存データを確認できません。' if verification == FAILED else
                 fallback_message or "保存済み · ライブラリで確認できます")
                if job.state == "done" and (job.kind == "novel-export" or job.kind.startswith("ugoira-"))
                else "")
            row["result"].set_visibility(bool(row["result"].text))
            row["count"].set_text("" if job.state == "error" and job.error_code != 'interrupted'
                                  else f"{job.done}/{job.total or 1}")
            row["progress"].set_value(min(1.0, job.done / (job.total or 1)))
            row["progress"].props["data-error"] = str(job.state == "error").lower()
            row["progress"].update()
            if not self.failed_only:
                checkbox = row["checkbox"]
                checkbox.set_visibility(self.selection_mode)
                checkbox.set_value(job.job_id in self.selected)
                checkbox.set_enabled(not self.bulk_busy)
                checkbox.props["aria-label"] = _job_selection_name(job, display_title)
                checkbox.props["data-selection-revision"] = str(self.selection_revision)
                checkbox.update()
                show_order = not self.selection_mode and job.state == "queued"
                for action, button in row["order_buttons"].items():
                    wrap = row["order_wraps"][action]
                    tip = row["order_tooltips"][action]
                    at_boundary = is_first_queued if action == "move_up" else is_last_queued
                    can_move = (job.state == "queued" and not at_boundary
                                and job.job_id not in self.busy and not service.faulted)
                    if job.state != "queued":
                        tip_text = "待機中のジョブのみ順序を変更できます"
                    elif service.faulted:
                        tip_text = "保存失敗により順序を変更できません"
                    elif at_boundary:
                        tip_text = ORDER_BOUNDARY_REASONS[action]
                    else:
                        tip_text = ORDER_LABELS[action]
                    button.props["data-revision"] = str(job.revision)
                    button.props["data-control-revision"] = str(job.control_revision)
                    button.props["aria-label"] = tip_text
                    button.props["title"] = tip_text
                    wrap.set_visibility(show_order)
                    button.set_enabled(can_move)
                    tip.set_text(tip_text)
                    button.update()
            for action, button in row["buttons"].items():
                button.props["data-revision"] = str(job.revision)
                button.props["data-control-revision"] = str(job.control_revision)
                button.set_visibility(not self.selection_mode and (action not in ('pause', 'resume', 'stop') or job.state not in ('done', 'stopped', 'error')))
                button.set_enabled(job.state in ACTION_STATES[action] and job.job_id not in self.busy
                                   and not service.faulted)
                button.update()
        for state, button in self.chips.items():
            count = len(jobs) if state == "all" else sum(job.state == state for job in jobs)
            self.chip_counts[state].set_text(str(count))
            pressed = str(state == self.filter).lower()
            if button.props.get("aria-pressed") != pressed:
                button.props["aria-pressed"] = pressed
        for category, button in self.failure_categories.items():
            errors = [job for job in jobs if job.state == 'error']
            count = sum(category == 'all' or _failure_category(job) == category for job in errors)
            self.failure_category_counts[category].set_text(str(count))
            pressed = str(category == self.failure_category).lower()
            if button.props.get('aria-pressed') != pressed:
                button.props['aria-pressed'] = pressed
        self.counter.set_text(f"{len(matching)}件")
        if self.failed_only:
            self.failure_retry_all.set_enabled(bool(matching) and not self.bulk_busy and not self._failure_confirming and service is not None and not service.faulted)
            self.failure_export.set_enabled(bool(matching))
            self.failure_clear.set_enabled(any(job.state == 'error' for job in jobs) and not self.bulk_busy and not self._failure_confirming and service is not None and not service.faulted)
        self.pager.set_visibility(not self.failed_only or bool(matching))
        self.page_label.set_text(f"{self.page + 1} / {page_count}")
        self.previous.set_enabled(self.page > 0)
        self.next.set_enabled(self.page + 1 < page_count)
        if not self.failed_only:
            self.select_mode_button.set_visibility(not self.selection_mode)
            self.select_all_button.set_visibility(self.selection_mode)
            self.select_clear_button.set_visibility(self.selection_mode)
            self.bulk_delete_button.set_visibility(self.selection_mode)
            self.bulk_delete_button.set_enabled(self.selection_mode and bool(self.selected) and not self.bulk_busy
                                                and service is not None and not service.faulted)
            self.selection_count.set_text(f"{len(self.selected)}件を選択中")
            self.selection_count.set_visibility(self.selection_mode)
            for action, button in self.bulk_buttons.items():
                button.set_visibility(self.selection_mode)
                button.set_enabled(not self.bulk_busy and service is not None and not service.faulted and any(
                    job.job_id in self.selected and job.state in ACTION_STATES[action] for job in jobs))

    async def _retained_event(self,event,job_id):
        if not self._valid() or not _browser_event(event,epoch=self.epoch) or job_id in self.busy:return
        self.busy.add(job_id)
        try:
            exports=getattr(self.services,'save_exports',None)
            changed=await _accepted_call(exports.retry_retained,job_id) if exports is not None else False
            if not self.closed:self.notice.set_text('再試行を受け付けました' if changed else '履歴の状態を確認してください')
        except Exception:
            if not self.closed:self.notice.set_text('履歴を復帰できません。状態を確認してください')
        finally:
            self.busy.discard(job_id);self.refresh()

    def _row_action_selector(self, job_id, action='delete'):
        return (f'#{self.root.html_id} '
                f'[data-testid="job-{action}"][data-job-id={json.dumps(str(job_id))}]')

    def _neighbor_job_ids(self, job_id):
        order = list(self.rows.keys())
        if job_id not in order:
            return ()
        idx = order.index(job_id)
        neighbors = []
        if idx + 1 < len(order):
            neighbors.append(order[idx + 1])
        if idx - 1 >= 0:
            neighbors.append(order[idx - 1])
        return tuple(neighbors)

    async def _action_event(self, event):
        if not self._valid() or not _browser_event(event, epoch=self.epoch,
                view_generation=self.view_generation):
            return
        data = event.args
        try:
            if not (_event_number(data, "revision", data.get("revision"))
                    and _event_number(data, "controlRevision", data.get("controlRevision"))):
                return
            revision = int(data["revision"])
            control_revision = int(data["controlRevision"])
        except (ValueError, TypeError):
            return
        action, job_id = data.get("action"), data.get("id")
        if action == "delete":
            job = next((item for item in self._visible_jobs.snapshot() if item.job_id == job_id), None) if self._visible_jobs else None
            if job is None:
                return
            neighbors = self._neighbor_job_ids(job_id)
            with self.root:
                host = ui.element("div").classes("pv-job-dialog-anchor").style("display:none")
            with host:
                with managed_dialog(focus_after_update=True).props("transition-duration=150") as dialog, dialog_card():
                    dialog.props["data-pv-focus-origin-key"] = f"job:{self.prefix}:{job_id}:delete"
                    heading = ui.label(f"この履歴を一覧から削除しますか？ {job.title or job.target_id}").classes('pv-dialog-title')
                    dialog.props["aria-labelledby"] = heading.html_id
                    if job.state in UNFINISHED:
                        ui.label("未完了の処理を停止します。")
                    ui.label("保存済みファイルは削除しません").classes("pv-subtitle")
                    with dialog_actions():
                        secondary_button("キャンセル", lambda: dialog.submit(False)).props("autofocus")
                        danger_button("削除する", lambda: dialog.submit(True), testid='job-delete-confirm')

            try:
                confirmed = await dialog
            finally:
                if not dialog.is_deleted:
                    dialog.delete()
                if not host.is_deleted:
                    host.delete()
            if confirmed and self._valid(data.get("epoch")):
                await self.command(job_id, action, revision, data.get("epoch"), control_revision)
            if not self.closed and self.active:
                selectors = [self._row_action_selector(job_id, 'delete')]
                selectors.extend(self._row_action_selector(other_id, 'delete') for other_id in neighbors)
                selectors.append(f'#{self.root.html_id} [data-testid="job-delete"]')
                if self.failed_only:
                    selectors.extend((f'#{self.search_input.html_id} input', f'#{self.refresh_button.html_id}'))
                else:
                    selectors.extend((f'#{self.select_mode_button.html_id}', f'#{self.queue_heading.html_id}',
                                      f'#{self.search_input.html_id} input'))
                focus_after_dialog(self.client, *selectors, dialog=dialog)
            return
        await self.command(job_id, action, revision, data.get("epoch"), control_revision)

    async def command(self, job_id, action, revision=None, epoch=None, control_revision=None):
        service = self._visible_jobs
        allowed = action in ACTION_STATES or (not self.failed_only and action in ORDER_ACTIONS)
        if not self._valid(epoch) or service is None or job_id in self.busy or not allowed:
            return False
        self.busy.add(job_id)
        self.refresh()
        try:
            changed = await _accepted_call(service.control, job_id, action,
                expected_revision=revision if control_revision is None else None,
                expected_control_revision=control_revision)
            if not self.closed:
                if action in ORDER_ACTIONS:
                    self.notice.set_text("待機中の順序を変更しました" if changed else "状態または順序が変わったため操作しませんでした")
                else:
                    self.notice.set_text("操作を受け付けました" if changed else "状態が変わったため操作しませんでした")
            return changed
        except Exception:
            from ..shared_events import emit_shared
            emit_shared(self.services, 'キュー操作に失敗しました。', level='error')
            if not self.closed:
                self.notice.set_text("操作結果を保存できませんでした")
            return False
        finally:
            self.busy.discard(job_id)
            self.refresh()

    def set_active(self, active):
        if self.closed:
            return
        was_active = self.active
        if self.active != bool(active):
            self.epoch += 1
        self.active = bool(active)
        self.root.props["data-active"] = str(self.active).lower()
        self.root.props["data-epoch"] = str(self.epoch)
        self.root.update()
        self.timer.active = self.active
        if self.alongside_legacy:
            self.root.set_visibility(self.active and self._has_failed_content)
        # Initial construction already took its single immediate snapshot.
        # Only a real inactive-to-active tab return needs another one.
        if self.active and not was_active:
            self.refresh()

    def close(self):
        if not self.closed:
            self.closed = True
            self.active = False
            self.epoch += 1
            self.timer.deactivate()
