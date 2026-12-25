"""Legacy failed_queue inspection, separate from in-flight job errors.

Explicit retries enter the isolated managed queue. The original DB stays intact.
"""
from __future__ import annotations

import asyncio
from collections import Counter
import json
import re
from uuid import uuid4

from nicegui import background_tasks, ui

from .artwork_status import DETAIL_UNCONFIRMED, RETAINED_SAVE_NOTICE
from ..retained_save import RetainedAlreadySaved
from .view_lifetime import register_view_cleanup, save_generation_retired
from ..failed_records_fixtures import build_failed_records_fixture
from ..failed_records_state import CATEGORIES, MAX_RECORDS, PAGE_SIZE, FailedRecordsState, classify_reason, csv_bytes
from ..job_service import JobServiceError
from ..managed_download_requests import ManagedRequestError
from ..legacy_retry_errors import (DownloadQueueCapacityReached, LegacyRetryCancelled,
                                   LegacyRetryRowUnavailable)
from ..pixiv_read_client import ArtworkDetailUnconfirmed, HTTPStatusRejected, PixivReadError
from ..request_policy import request_scope
from ..legacy_retry_batch import retry_batch_scope, RETRY_CAPACITY_WAIT_SECONDS
from ..managed_network_stop_gate import ManagedNetworkStopped
from .network_stop_message import is_network_stop, network_stop_message, stop_message
from .job_views import _accepted_call
from .action_controls import control_tooltip, danger_button, retry_button, page_navigation
from .management_dialog import bind_menu_open_focus, focus_after_dialog, managed_dialog


CSS = """
/* Let both failure sections share one scrollbar only while this tab is active. */
.pv-failure-records {flex:1 1 0;min-height:0;min-width:0;width:100%;overflow:auto;gap:8px;}
.pv-content:has(> .pv-failure-records[data-active=true]) {overflow-y:auto;}
.pv-content:has(> .pv-failure-records[data-active=true]) > :is(.pv-failure-records,.pv-queue-view)[data-active=true],
.pv-content:has(> .pv-failure-records[data-active=true]) > .pv-queue-view[data-active=true] .pv-jobs-scroll {
    flex:0 0 auto;overflow:visible;
}
.pv-failure-summary {width:100%;gap:4px 12px;align-items:center;flex-wrap:wrap;}
.pv-failure-summary .pv-failure-reason {flex:1 1 280px;min-width:0;width:auto;}
.pv-failure-heading {font-family:'Yu Mincho',serif;font-size:15px;font-weight:700;}
.pv-failure-toolbar {display:flex;flex-wrap:wrap;gap:8px 12px;align-items:center;width:100%;}
.pv-failure-search {width:360px;max-width:100%;}
.pv-failure-chips {gap:8px;flex-wrap:wrap;}
.pv-failure-chip {border:1px solid var(--pv-border);border-radius:8px;min-height:34px;min-width:112px;padding:0 10px;font-size:12px;}
.pv-failure-chip-text {width:100%;text-align:left;white-space:nowrap;}
.pv-failure-chip-count {display:inline-block;margin-left:6px;border-radius:4px;min-width:26px;padding:1px 4px;text-align:center;background:var(--pv-raised);color:var(--pv-text);}
.pv-failure-chip[aria-pressed=true] .pv-failure-chip-count {background:var(--pv-surface);color:var(--pv-text);}
.pv-failure-chip[aria-pressed=true] {background:var(--pv-fill) !important;color:var(--pv-action-text) !important;border-color:var(--pv-fill) !important;}
.pv-failure-rows {width:100%;gap:0;}
.pv-failure-row {width:100%;padding:2px 14px;border-bottom:1px solid var(--pv-border);gap:0;min-width:0;}
.pv-failure-row-top {width:100%;gap:8px;align-items:center;flex-wrap:wrap;}
.pv-failure-row-top .pv-failure-reason {width:auto;max-width:100%;}
.pv-failure-work {display:flex;flex:1 1 240px;min-width:0;align-items:baseline;}
.pv-failure-title {min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:13px;}
.pv-failure-work-id {flex:none;max-width:100%;overflow-wrap:anywhere;font-size:13px;}
.pv-failure-reason {font-size:13px;color:var(--pv-muted);white-space:pre-wrap;overflow-wrap:anywhere;width:100%;}
.pv-failure-meta {font-size:11px;color:var(--pv-text);}
.pv-failure-empty {width:100%;padding:24px 14px 0;white-space:pre-wrap;text-align:center;}
.pv-failure-recovery {justify-content:center;}
.pv-failure-pages {width:100%;justify-content:flex-end;align-items:center;gap:4px;}
"""


class FailedRecordsView:
    def __init__(self, services, *, on_refreshed=None) -> None:
        self.services = services
        self._on_refreshed = on_refreshed
        self.client = ui.context.client
        self.active = True
        self.closed = False
        self._epoch = uuid4().hex
        self._search_epoch = uuid4().hex
        self._read_revision = 0
        self._retry_busy = False
        self._retry_generation = 0
        self._retry_owner = uuid4().hex
        self._retry_ops = {}
        self._retry_results = {}
        self._retry_batch_summary = None
        self._retry_state_labels = {}
        self._visible_row_signature = None
        self._pending_accepts = set()
        self._retry_owner_released = False
        self._failure_snapshot = None
        self._managed_failure_count = None
        self._has_retained_exports = False
        self._remove_busy = False
        self._remove_token = None
        self._remove_dialog = None
        self._pending_removals = set()
        self._pending_remove_focus = None
        self._loaded = (services.data_mode == "synthetic"
                        and not getattr(services, 'failed_record_removal_available', False))
        initial = build_failed_records_fixture() if self._loaded else ()
        self.state = FailedRecordsState(initial)
        self._category_labels = {key: label for key, label, _ in CATEGORIES}
        ui.add_css(CSS)
        with ui.column().classes("pv-failure-records").props(
                "data-testid=failed-records-view data-active=true") as self.root:
            if getattr(services, 'failed_record_removal_available', False):
                subtitle = ('一覧の削除は専用台帳に保存します。元DB・画像・ZIPは変更しません。'
                            + (' 再試行は対応作品だけ管理キューへ明示再投入します。'
                               if getattr(services, 'legacy_failed_retry_available', False) else ''))
            else:
                subtitle = ("合成データ · 保存先・実アカウントへの変更なし" if self._loaded else
                    ("静的DBコピーは読取専用。対応作品だけ管理キューへ明示再投入し、元の失敗記録は消しません"
                     if getattr(services, 'legacy_failed_retry_available', False) else
                     "読取専用 · 再試行・記録削除は未接続です"))
            with ui.row().classes("pv-failure-summary"):
                ui.label("ダウンロード失敗キュー・保存品質異常リスト").classes("pv-failure-heading")
                self.reload_button = ui.button(icon="refresh", color=None).props(
                    "flat dense aria-label=リスト更新 data-testid=failed-reload")
                self.reload_button.tooltip("リスト更新")
                ui.label(subtitle).classes('pv-subtitle')
            with ui.row().classes("pv-failure-summary"):
                self.search_input = ui.input(placeholder="タイトル・IDで検索").props(
                    "outlined dense clearable maxlength=4096 data-testid=failed-search"
                ).classes("pv-failure-search")
                self.search_input.props["aria-label"] = "失敗記録を検索"
                self.counter = ui.label().classes("pv-counter").props("data-testid=failed-count")
                self.retry_exclusions = ui.label().classes('pv-failure-reason').props(
                    'role=status data-testid=failed-retry-exclusions')
            with ui.element("div").classes("pv-failure-toolbar"):
                with ui.row().classes("pv-failure-chips"):
                    self.category_buttons = {}
                    self.category_counts = {}
                    for key, label in [("all", "すべて"), *self._category_labels.items()]:
                        button = ui.button(color=None).props(
                            f"flat dense no-caps data-testid=failed-category-{key}").classes("pv-failure-chip")
                        self.category_buttons[key] = button
                        with button, ui.element("div").classes("pv-failure-chip-text"):
                            ui.label(f"{label} ").classes("inline")
                            self.category_counts[key] = ui.label().classes("pv-failure-chip-count")
                        self._wire(button, "click", lambda value=key: self.select_category(value))
                self.retry_all = ui.button("再試行", color=None).props(
                    "flat dense data-testid=failed-retry-all")
                self.retry_all.disable()
                # Only the disabled button explains itself; render() hides this
                # once the retry connection is accepted and the button is live.
                with self.retry_all:
                    self._retry_unaccepted_tip = ui.tooltip("ダウンロード再試行の書込み接続は未受入です")
                self.cancel_retry_button = ui.button('再投入を中断', color=None).props(
                    'flat dense data-testid=failed-retry-cancel')
                self.cancel_retry_button.set_visibility(False)
                with ui.button(icon="more_vert", color=None).props(
                        "flat dense aria-label=その他の操作 data-testid=failed-menu") as menu_button:
                    control_tooltip(menu_button, "その他の操作")
                    with bind_menu_open_focus(ui.menu()):
                        self.export_item = ui.menu_item(auto_close=False).props(
                            "role=menuitem data-testid=failed-export")
                        with self.export_item:
                            self.export_label = ui.item_section("表示中の件数をCSV出力")
                        ui.separator()
                        self.clear_all_item = ui.menu_item(auto_close=False).props(
                            "disable role=menuitem data-testid=failed-clear-all").classes('pv-warning-action')
                        with self.clear_all_item:
                            self.clear_all_label = ui.item_section()
                        self.clear_all_item.tooltip("一覧から除外します。元DB・作品ファイルは変更しません")
            self.status = ui.label().classes("pv-subtitle").props("role=status data-testid=failed-status")
            self.retry_notice = ui.label().classes('pv-subtitle').props(
                'role=status data-testid=failed-managed-retry-status')
            self.remove_notice = ui.label().classes('pv-subtitle').props(
                'role=status data-testid=failed-remove-status')
            self.alert = ui.label("失敗記録を読み込めませんでした。最後に取得できた一覧を保持しています。リスト更新で再試行できます。"
                                  ).classes("pv-viewer-error").props("role=alert data-testid=failed-error")
            self.empty = ui.label().classes("pv-failure-empty").props("data-testid=failed-empty")
            with ui.row().classes("w-full pv-failure-recovery") as self.recovery:
                self.clear_search = ui.button("検索を消す", color=None).props("outline dense data-testid=failed-clear-search")
                self.clear_category = ui.button("すべて", color=None).props("outline dense data-testid=failed-clear-category")
            self.rows = ui.column().classes("pv-failure-rows").props("data-testid=failed-rows")
            with ui.row().classes("pv-failure-pages"):
                self.pages = page_navigation(1, 0, None, return_handle=True, testid='failed-pager',
                                             previous_testid='failed-previous', label_testid='failed-page',
                                             next_testid='failed-next')
        self._wire(self.pages.previous, 'click', lambda: self.change_page(-1))
        self._wire(self.pages.next, 'click', lambda: self.change_page(1))
        self._wire(self.reload_button, "click", self.request_refresh)
        self._wire(self.retry_all, 'click', self.request_retry)
        self._wire(self.cancel_retry_button, 'click', self.cancel_retry)
        self._wire(self.clear_search, "click", lambda: self.search(""))
        self._wire(self.clear_category, "click", lambda: self.select_category("all"))
        self._wire(self.export_item, "click", self.export)
        self._wire(self.clear_all_item, 'click', self.request_remove)
        self._wire(self.search_input, "update:model-value", self.search, value=True)
        self._invalidate()
        self._retry_timer = ui.timer(0.5, self._refresh_retry_states)
        self.render()
        register_view_cleanup(self.client, self.close)

    def _allowed(self) -> bool:
        return self.active and not self.closed

    def _wire(self, element, event, callback, *, value=False) -> None:
        def receive(message):
            payload = message.args
            epoch = self._search_epoch if value else self._epoch
            if not self._allowed() or not isinstance(payload, dict) or payload.get("epoch") != epoch:
                if value and not self.closed:
                    self.search_input.set_value(self.state.query)
                return
            if value:
                if "value" not in payload:
                    return
                text = payload.get("value")
                if text is None:
                    text = ""
                if isinstance(text, str) and len(text) <= 4096:
                    callback(text)
            else:
                callback()
        # During construction self.root is not assigned yet inside its context;
        # current client-local wrapper is found from the triggering control.
        root_id = getattr(self, "root", None)
        if root_id is None:
            # Defer wiring category controls until the wrapper exists.
            self._pending_wires = getattr(self, "_pending_wires", [])
            self._pending_wires.append((element, event, callback, value))
            return
        element.on(event, receive, js_handler=f"""(value) => {{
            const root=document.getElementById('{self.root.html_id}');
            if(!root) return;
            emit({{epoch:root.dataset.{"failedSearchEpoch" if value else "failedEpoch"}{", value: value ?? ''" if value else ""}}});
        }}""")

    def _invalidate(self, *, search=False) -> None:
        self._epoch = uuid4().hex
        if search:
            self._search_epoch = uuid4().hex
        self.root.props["data-failed-epoch"] = self._epoch
        self.root.props["data-failed-search-epoch"] = self._search_epoch
        self.root.props["data-read-revision"] = str(self._read_revision)
        self.root.update()
        pending, self._pending_wires = getattr(self, "_pending_wires", []), []
        for element, event, callback, value in pending:
            self._wire(element, event, callback, value=value)

    def set_managed_failure_count(self, count: int, *, has_retained_exports=False) -> None:
        if (self._managed_failure_count, self._has_retained_exports) != (count, has_retained_exports):
            self._managed_failure_count = count
            self._has_retained_exports = has_retained_exports
            self.render()

    def render(self) -> None:
        if self.closed:
            return
        state = self.state
        available = self.services.failed_records_available
        matched, counts = state.matched_records, state.counts
        pages = max(1, (len(matched) + PAGE_SIZE - 1) // PAGE_SIZE)
        visible = matched[state.page_index * PAGE_SIZE:(state.page_index + 1) * PAGE_SIZE]
        count_text = f"{len(matched)} / {len(state.records)} 件" if self._loaded else "未取得"
        if self._managed_failure_count is not None:
            count_text = f"旧失敗記録 {count_text} · 管理取得の失敗 {self._managed_failure_count} 件"
        self.counter.set_text(count_text)
        self.pages.update(state.page_index + 1, pages if self._loaded and matched else 0)
        self.reload_button.set_enabled(available and not state.loading)
        self.search_input.set_enabled(self._loaded)
        self.search_input.set_value(state.query)
        for key, button in self.category_buttons.items():
            self.category_counts[key].set_text(str(counts[key]) if self._loaded else "?")
            button.props["aria-pressed"] = str(state.category == key).lower()
            button.set_enabled(self._loaded)
        opted_in = getattr(self.services, 'legacy_failed_retry_available', False)
        can_retry = (opted_in and self._loaded and not state.loading
                     and not state.error and not self._retry_busy
                     and not self._remove_busy and self._allowed())
        can_remove = (getattr(self.services, 'failed_record_removal_available', False)
                      and self._failure_snapshot is not None and self._loaded
                      and not state.loading and not state.error and not self._retry_busy
                      and not self._remove_busy and self._allowed())
        self.clear_all_item.set_enabled(can_remove and bool(state.records))
        self.clear_all_label.set_text(f'失敗リストを全件クリア（全{len(state.records)}件）')
        excluded = {item: self._retry_exclusion_reason(item) for item in matched
                    if not self._retry_supported(item)}
        eligible_count = sum(item not in excluded for item in matched)
        self.retry_all.set_enabled(can_retry and eligible_count > 0)
        self._retry_unaccepted_tip.set_visibility(not opted_in)
        self.cancel_retry_button.set_visibility(self._retry_busy)
        self.cancel_retry_button.set_enabled(self._retry_busy and self._allowed())
        if not self._loaded:
            self.retry_all.set_text('失敗記録は未取得です')
        elif not matched:
            self.retry_all.set_text('再試行できるものがありません')
        elif eligible_count == len(matched):
            self.retry_all.set_text(f'{len(matched)}件を再試行')
        else:
            self.retry_all.set_text(
                f'全 {len(matched)} 件中 {eligible_count} 件を再試行（{len(matched) - eligible_count} 件は対象外）')
        show_summary = self._loaded and bool(matched) and eligible_count == 0
        self.retry_exclusions.set_visibility(show_summary)
        if show_summary:
            reasons = Counter(excluded[item] for item in matched)
            detail = '、'.join(f'{reason}（{count} 件）' for reason, count in reasons.items())
            self.retry_exclusions.set_text(f'再試行できる対応作品がありません。{detail}。')
        self.export_label.set_text(f"表示中の{len(matched)}件をCSV出力")
        self.export_item.set_enabled(self._loaded and not state.loading and not state.error)
        self.status.set_text("読み込み中です" if state.loading else "")
        self.status.set_visibility(state.loading)
        self.alert.set_visibility(state.error)
        if not available:
            empty_text = "失敗記録のDBが指定されていません。実アカウントの失敗が0件であることを意味しません。"
        elif not self._loaded:
            empty_text = "失敗記録を読み込んでいません"
        elif not state.records:
            empty_text = ("旧失敗記録は0件です" if self._managed_failure_count
                          else "失敗した取得はありません")
        else:
            empty_text = ("一致する旧失敗記録はありません" if self._managed_failure_count is not None
                          else "一致する失敗はありません")
        self.empty.set_text(empty_text)
        retained_only = (available and self._loaded and not state.error and not state.records
                         and not self._managed_failure_count and self._has_retained_exports)
        self.empty.set_visibility(not visible and not state.loading and not retained_only)
        self.recovery.set_visibility(self._loaded and bool(state.records) and not matched)
        self.clear_search.set_visibility(bool(state.query))
        self.clear_category.set_visibility(state.category != "all")
        signature = (visible, can_retry, can_remove, tuple(excluded.get(record) for record in visible))
        if signature != self._visible_row_signature:
            self._render_rows(visible, can_retry, can_remove, excluded)
            self._visible_row_signature = signature
        self._refresh_retry_states()

    def _render_rows(self, visible, can_retry, can_remove, excluded):
        self.rows.clear()
        self._retry_state_labels.clear()
        with self.rows:
            for record in visible:
                with ui.column().classes("pv-failure-row").props("data-testid=failed-record") as row:
                    row.props["data-work-id"] = record.work_id
                    with ui.row().classes("pv-failure-row-top"):
                        with ui.element('div').classes('pv-failure-work'):
                            title = record.title or '無題'
                            work_id = f'（ID: {record.work_id}）'
                            title_label = ui.label(title).classes('pv-failure-title')
                            title_label.props['title'] = title + work_id
                            ui.label(work_id).classes('pv-failure-work-id')
                        if record in excluded:
                            ui.label(f'再試行の対象外: {excluded[record]}').classes('pv-failure-reason').props(
                                'data-testid=failed-row-retry-exclusion')
                        category = self._category_labels[classify_reason(record.error_reason)]
                        ui.label(f"{category} ・ リトライ回数: {record.retry_count}").classes("pv-failure-meta")
                        retry = retry_button(testid="failed-row-retry")
                        if can_retry and record not in excluded:
                            self._wire(retry, 'click', lambda row=record: self.request_retry((row,)))
                        else:
                            retry.disable()
                        remove = ui.button(icon="close", color=None).props("flat dense aria-label=キューから削除 data-testid=failed-row-delete")
                        control_tooltip(remove, "キューから削除")
                        remove.props["data-pv-focus-key"] = f"failed-record:{record.work_id}:delete"
                        if can_remove:
                            self._wire(remove, 'click', lambda row=record: self.request_remove((row,)))
                        else:
                            remove.disable()
                    ui.label(record.error_reason or "不明エラー").classes("pv-failure-reason").props("data-testid=failed-reason")
                    self._retry_state_labels[self._retry_key(record)] = ui.label().classes(
                        'pv-failure-meta').props('role=status data-testid=failed-row-retry-state')

    @staticmethod
    def _retry_key(row):
        return (row.work_id, row.user_id, row.work_type, row.failed_at,
                row.retry_count, row.title, row.error_reason)

    def _refresh_retry_states(self):
        if save_generation_retired(self.services):
            self._retry_timer.cancel()
            return
        if self.closed or not self.active or not self._retry_ops:
            return
        jobs = getattr(self.services, 'jobs', None)
        try:
            snapshot = {job.job_id: job for job in jobs.snapshot()} if jobs is not None else {}
        except Exception:
            snapshot = {}
        labels = {'queued': '待機中', 'running': '実行中', 'paused': '一時停止',
                  'stopping': '停止処理中', 'stopped': '停止',
                  'done': '完了', 'error': '失敗（管理キューで詳細を確認）'}
        for key, label in self._retry_state_labels.items():
            operation = self._retry_ops.get(key)
            job = snapshot.get(operation[1]) if operation else None
            if job is not None:
                self._retry_results[job.job_id] = job
            if job is None and operation and operation[1] in self._retry_results:
                old = self._retry_results[operation[1]]
                label.set_text('再試行履歴: 前回確認 ' + labels.get(getattr(old, 'state', None), '状態未確認')
                               + '（現在の一覧外）')
                continue
            text = ('再試行: ' + labels.get(job.state, '状態未確認')) if job else (
                '再試行: 受理結果を確認中' if operation else '')
            if label.text != text:
                label.set_text(text)

        self._update_retry_summary()

    def _update_retry_summary(self):
        batch = self._retry_batch_summary
        if batch is None or self.closed or self._retry_busy:
            return
        try:
            jobs = {j.job_id: j for j in self.services.jobs.snapshot()}
        except Exception:
            jobs = {}
        failed = batch['failed']; done = pending = 0
        retained = batch.get('retained', 0)
        stopped = batch.get('blocked', 0)
        admission_reason = ''
        for job_id in batch['jobs']:
            job = jobs.get(job_id) or self._retry_results.get(job_id)
            if job is not None:self._retry_results[job_id] = job
            state = getattr(job, 'state', None)
            if state == 'error': failed += 1
            elif state == 'done': done += 1
            elif state == 'stopped': stopped += 1
            elif state == 'paused' and getattr(job, 'error_code', None) in (
                    'admission_blocked', 'verification_pending', 'retry_pending'):
                stopped += 1
                admission_reason = (network_stop_message() if job.error_code == 'admission_blocked'
                                    else stop_message(job.error_code))
            else: pending += 1
        unprocessed = batch['total'] - batch['failed'] - retained - len(batch['jobs']) - batch.get('blocked', 0)
        if batch['total'] == retained == 1:
            self.retry_notice.set_text(RETAINED_SAVE_NOTICE + '元の失敗記録は変更していません。')
            return
        # Original `_on_retry_filtered` aggregate notice; unprocessed only when a gate aborted.
        self.retry_notice.set_text(
            f"再試行: {failed}/{batch['total']}件が失敗しました"
            + (f"、未処理 {unprocessed} 件" if unprocessed > 0 else '') + '。'
            + f"対象 {batch['total']} 件中、再失敗 {failed} 件 · 未処理 {unprocessed} 件"
            + (f" · 以前の保存先に保存済み {retained} 件" if retained else "")
            + f" · 保存完了 {done} 件 · 保存結果未確定 {pending} 件 · 停止 {stopped} 件。"
            + f"{len(batch['jobs'])} 件を管理キューへ追加・照合しました。元失敗DBは変更していません"
            + (f"。未追加 {batch['total']-len(batch['jobs'])-retained} 件"
               if len(batch['jobs']) + retained != batch['total'] else '')
            + ('。' + (batch.get('stop_reason') or admission_reason)
               if batch.get('stop_reason') or admission_reason else
               '。中断しました。接続・保存先・キュー状態を確認してください' if batch['interrupted'] else '')
            + (' ' + DETAIL_UNCONFIRMED if batch.get('detail_unconfirmed') else ''))

    def _retry_supported(self, item) -> bool:
        supported = getattr(self.services, 'supports_legacy_failed_retry', None)
        if callable(supported):
            return supported(item)
        from ..services import ApplicationServices
        return ApplicationServices._supported_failed_original(item)

    def _retry_exclusion_reason(self, item) -> str:
        # Display only: the service predicate still decides whether a row can be retried.
        if type(item.work_id) is not str or re.fullmatch(r'[1-9][0-9]{0,19}', item.work_id) is None:
            return '作品 ID が有効な数字ではありません'
        if type(item.user_id) is not str:
            return 'ユーザー ID が有効な数字ではありません'
        if item.work_type == 'novel' and getattr(self.services, 'novel_jobs', None) is None:
            return '小説の保存先が設定されていません'
        return 'この作品を安全に再試行できません'

    def request_retry(self, rows=None) -> None:
        """Start the explicit managed retry; never delete or update old rows."""
        if (not self._allowed() or self._retry_busy or self._remove_busy or
                not getattr(self.services, 'legacy_failed_retry_available', False)
                or not self._loaded or self.state.loading or self.state.error):
            return
        if rows is None:
            # The original command captures the entire filtered set, including
            # pages beyond the first 50. The state already bounds it to 10k.
            rows = tuple(item for item in self.state.matched_records
                         if self._retry_supported(item))
        else:
            rows = tuple(rows)
        known = set(self.state.records)
        if (not rows or len(rows) > MAX_RECORDS or
                any(not self._retry_supported(row) or row not in known for row in rows)):
            return
        self._invalidate()  # Consume this browser epoch before the first await.
        background_tasks.create(self._retry_records(rows))

    def request_remove(self, rows=None):
        """Capture the unfiltered loaded snapshot before a confirmation dialog."""
        if (not self._allowed() or self._remove_busy or self._retry_busy
                or self.state.loading or self.state.error or not self._loaded
                or self._failure_snapshot is None
                or not getattr(self.services, 'failed_record_removal_available', False)):
            return
        selected = tuple(self.state.records if rows is None else rows)
        known = frozenset(self.state.records)
        if not selected or any(row not in known for row in selected):
            return
        self._invalidate()
        epoch, revision = self._epoch, self._read_revision
        token = self._remove_token = uuid4().hex
        self._remove_busy = True
        return_work_id = selected[0].work_id if rows is not None and len(selected) == 1 else None
        neighbor_work_ids = ()
        if return_work_id is not None:
            visible_ids = [item.work_id for item in self.state.matched_records]
            if return_work_id in visible_ids:
                idx = visible_ids.index(return_work_id)
                neighbors = []
                if idx + 1 < len(visible_ids):
                    neighbors.append(visible_ids[idx + 1])
                if idx - 1 >= 0:
                    neighbors.append(visible_ids[idx - 1])
                neighbor_work_ids = tuple(neighbors)
        self.clear_all_item.menu.close()
        self.render()
        background_tasks.create(self._remove_records(
            self._failure_snapshot, selected, epoch, revision, token,
            return_work_id=return_work_id, neighbor_work_ids=neighbor_work_ids))

    async def _confirm_remove(self, count, *, return_work_id=None):
        with self.client:
            with managed_dialog(focus_after_update=True).props('transition-duration=150') as dialog, ui.card().props('data-testid=failed-remove-dialog') as card:
                if return_work_id is not None:
                    dialog.props['data-pv-focus-origin-key'] = f'failed-record:{return_work_id}:delete'
                heading = ui.label(f'{count} 件の失敗記録を一覧から削除しますか？').props(
                    'data-testid=failed-remove-confirm-count')
                dialog.props['aria-labelledby'] = heading.html_id
                ui.label('この一覧での削除は取り消せません。元のDB・画像・ZIPと受理済みジョブは変更しません。')
                with ui.row():
                    ui.button('キャンセル', on_click=lambda: dialog.submit(False)).classes('pv-focus-ring').props(
                        'flat autofocus data-testid=failed-remove-cancel')
                    danger_button('一覧から削除', lambda: dialog.submit(True), testid='failed-remove-confirm')

            self._remove_dialog = dialog
        try:
            return await dialog is True, dialog.html_id
        finally:
            if self._remove_dialog is dialog:
                self._remove_dialog = None
            if not dialog.is_deleted:
                dialog.delete()

    def _remove_focus_selectors(self, return_work_id, neighbor_work_ids=()):
        root = f'#{self.root.html_id}'
        selectors = []
        if return_work_id is not None:
            selectors.append(
                f'{root} [data-testid=failed-record][data-work-id={json.dumps(return_work_id)}] [data-testid=failed-row-delete]'
            )
            for other_id in neighbor_work_ids:
                selectors.append(
                    f'{root} [data-testid=failed-record][data-work-id={json.dumps(other_id)}] [data-testid=failed-row-delete]'
                )
            selectors.append(f'{root} [data-testid=failed-row-delete]')
        selectors.extend((f'{root} [data-testid=failed-menu]', f'{root} .pv-failure-heading'))
        return tuple(selectors)

    async def _remove_records(self, snapshot, selected, epoch, revision, token, *,
                              return_work_id=None, neighbor_work_ids=()):
        def current():
            return (self._allowed() and self._remove_token == token
                    and self._epoch == epoch and self._read_revision == revision
                    and self._failure_snapshot is snapshot)
        dialog_id = None
        refresh_started = False
        try:
            confirmed, dialog_id = await self._confirm_remove(len(selected), return_work_id=return_work_id)
            if not confirmed:
                if current():
                    self.remove_notice.set_text('削除をキャンセルしました。記録は変更していません。')
                return False
            if not current():
                if not self.closed:
                    self.remove_notice.set_text('一覧が変わったため削除を中止しました。再読み込みしてください。')
                return False
            task = asyncio.create_task(_accepted_call(
                self.services.dismiss_failed_records, snapshot, selected))
            self._pending_removals.add(task)
            def finished(done):
                self._pending_removals.discard(done)
                if not done.cancelled():
                    done.exception()
            task.add_done_callback(finished)
            await asyncio.shield(task)
            if not self.closed:
                self.remove_notice.set_text(f'{len(selected)} 件を一覧から削除しました。元DB・作品は変更していません。')
                if self.active:
                    self._pending_remove_focus = (dialog_id, self._remove_focus_selectors(return_work_id, neighbor_work_ids))
                    refresh_started = True
                    self.request_refresh()
                else:
                    self._loaded = False
            return True
        except Exception:
            if not self.closed:
                self.remove_notice.set_text('失敗記録を削除できませんでした。一覧を再読み込みして確認してください。')
            return False
        finally:
            if self._remove_token == token:
                self._remove_token = None
                self._remove_busy = False
            if not self.closed:
                self.render()
                if self.active and not refresh_started:
                    selectors = self._remove_focus_selectors(return_work_id, neighbor_work_ids)
                    focus_after_dialog(self.client, *selectors, dialog=dialog_id)

    def _release_retry_owner(self) -> None:
        if (self.closed and not self._pending_accepts and not self._retry_busy
                and not self._retry_owner_released):
            self._retry_owner_released = True
            release = getattr(self.services, 'release_managed_owner', None)
            if callable(release):
                release(self._retry_owner)

    def _accept_finished(self, task):
        self._pending_accepts.discard(task)
        if not task.cancelled():
            task.exception()
        self._release_retry_owner()

    def _retry_operation(self, key):
        """Keep a pending request's idempotency key, rotate after terminal.

        The old failure stays visible because its source is read-only. A second
        explicit click after a completed/error/stopped job must start a *new*
        attempt, not silently return the former terminal JobSnapshot.
        """
        previous = self._retry_ops.get(key)
        if previous is not None:
            operation, job_id = previous
            if job_id is None:
                return operation  # DB accept may have failed after intent store.
            if (self.services.jobs is not None and
                    any(job.job_id == job_id and job.state in
                        ('queued', 'running', 'paused', 'stopping')
                        for job in self.services.jobs.snapshot())):
                return operation
        operation = uuid4().hex
        # Never evict a possibly uncommitted operation merely because a single
        # explicit filtered command contains more than 256 rows. Such an
        # eviction can turn an uncertain accepted job into a duplicate retry.
        # Each snapshot is already capped by FailedRecordsState.MAX_RECORDS.
        self._retry_ops[key] = (operation, None)
        return operation

    def cancel_retry(self):
        if self._allowed() and self._retry_busy:
            self._retry_generation += 1
            self.cancel_retry_button.disable()
            self.retry_notice.set_text('再投入の中断を要求しました。受理済みのジョブは保持します。')

    async def _retry_records(self, rows) -> bool:
        if not self._allowed() or self._retry_busy:
            return False
        self._retry_busy = True
        self._retry_generation += 1
        generation = self._retry_generation
        start_epoch, start_revision = self._epoch, self._read_revision
        accepted, retained, failed = 0, 0, 0
        total = len(rows)
        accepted_ids = []
        self._retry_batch_summary = None
        interrupted = False
        blocked = 0
        stop_reason = ''
        detail_unconfirmed = False
        unobserved_accept = False
        bulk = total > 1
        def current():
            return (not self.closed and self._retry_generation == generation
                    and (bulk or (self.active and self._epoch == start_epoch
                                  and self._read_revision == start_revision))
                    and not getattr(self.services, 'closing', False))
        def checkpoint():
            if not current():
                raise LegacyRetryCancelled('legacy retry cancelled')
        wait_capacity = getattr(self.services, 'wait_legacy_retry_capacity', None)
        scope = retry_batch_scope(self.services, rows, self._retry_owner, is_current=current)
        scope_entered = False
        self.render()
        try:
            await scope.__aenter__()
            scope_entered = True
            for index, row in enumerate(rows, 1):
                if not current():
                    interrupted = True
                    return False
                key, operation = None, None
                capacity_deadline = asyncio.get_running_loop().time() + RETRY_CAPACITY_WAIT_SECONDS
                try:
                    policy = getattr(self.services, '_request_retry', None)
                    if policy is not None:
                        policy.require_rate_open()
                    if callable(wait_capacity):
                        await wait_capacity(row, is_current=current, deadline=capacity_deadline)
                    checkpoint()
                    with request_scope(checkpoint=checkpoint):
                        candidate = await self.services.lookup_legacy_failed_original(
                            row, owner=self._retry_owner)
                    if not current():
                        interrupted = True
                        return False
                    if policy is not None:
                        policy.require_rate_open()
                    key = self._retry_key(row)
                    operation = self._retry_operation(key)
                    # A client's disconnect cannot cancel a committed intent.
                    while True:
                        checkpoint()
                        task = asyncio.create_task(_accepted_call(
                            self.services.enqueue_legacy_failed_original,
                            row, candidate, operation, owner=self._retry_owner))
                        self._pending_accepts.add(task)
                        task.add_done_callback(self._accept_finished)
                        try:
                            accepted_job = await asyncio.shield(task)
                            break
                        except asyncio.CancelledError:
                            # The shielded admission may still commit after
                            # this caller leaves. Do not count it as rejected.
                            unobserved_accept = True
                            raise
                        except DownloadQueueCapacityReached:
                            # No job/intention was accepted by this exception.
                            # Keep the exact DTO and operation ID; never issue
                            # another metadata GET while waiting for a slot.
                            if (not callable(wait_capacity) or
                                    asyncio.get_running_loop().time() >= capacity_deadline):
                                raise
                            if current():
                                self.retry_notice.set_text(
                                    f'管理キューの空きを待っています · 受理 {accepted}/{total} 件')
                            await asyncio.sleep(0.2)
                            await wait_capacity(row, is_current=current, deadline=capacity_deadline,
                                                candidate=candidate)
                    self._retry_ops[key] = (operation, accepted_job.job_id)
                    self._retry_results[accepted_job.job_id] = accepted_job
                    accepted += 1
                    accepted_ids.append(accepted_job.job_id)
                except RetainedAlreadySaved:
                    retained += 1
                    if key is not None and self._retry_ops.get(key) == (operation, None):
                        self._retry_ops.pop(key, None)
                except LegacyRetryCancelled:
                    interrupted = True
                    break
                except LegacyRetryRowUnavailable:
                    failed += 1
                except HTTPStatusRejected as exc:
                    if is_network_stop(exc):
                        blocked = total - index + 1
                        stop_reason = network_stop_message(exc)
                        interrupted = True
                        break
                    failed += 1
                    if isinstance(exc, ArtworkDetailUnconfirmed):
                        detail_unconfirmed = True
                    if exc.status_code not in (404, 410):
                        interrupted = True
                        break
                except ManagedNetworkStopped as exc:
                    blocked = total - index + 1
                    stop_reason = network_stop_message(exc)
                    interrupted = True
                    break
                except PixivReadError:
                    failed += 1
                    interrupted = True
                    break
                except (ManagedRequestError, JobServiceError) as exc:
                    failed += 1
                    # Only a known ledger collision invalidates an unaccepted
                    # operation token. Uncertain I/O keeps its idempotency key.
                    if (str(exc) in ('operation intent collision', 'operation already used')
                            and key is not None
                            and self._retry_ops.get(key) == (operation, None)):
                        self._retry_ops.pop(key, None)
                    else:
                        interrupted = True
                        break
                except Exception:
                    # Unknown source/storage/closing errors are systemic until
                    # proven otherwise. Never multiply them across 10k GETs.
                    failed += 1
                    interrupted = True
                    break
                if index % 16 == 0 and current():
                    self.retry_notice.set_text(
                        f'再投入中 {index}/{total} 件 · 受理 {accepted} 件 · 保存済み {retained} 件 · 未追加 {failed} 件')
        except asyncio.CancelledError:
            interrupted = True
            raise
        except ManagedNetworkStopped as exc:
            blocked = total - accepted - retained - failed
            stop_reason = network_stop_message(exc)
            interrupted = True
        except Exception as exc:
            # Source admission failed before the first GET or commit.
            if is_network_stop(exc):
                blocked = total - accepted - retained - failed
                stop_reason = network_stop_message(exc)
            interrupted = True
        finally:
            if scope_entered:
                await scope.__aexit__(None, None, None)
            self._retry_busy = False
            self._release_retry_owner()
            from ..shared_events import emit_shared
            if unobserved_accept:
                emit_shared(self.services, f'失敗リストの再投入を中断しました（受理済み{accepted}件・保存済み{retained}件・受付結果未確認1件）。')
            elif interrupted:
                emit_shared(self.services, f'失敗リストの再投入を中断しました（受理{accepted}件・保存済み{retained}件）。')
            else:
                emit_shared(self.services, f'失敗リストの再投入: 受理{accepted}件・保存済み{retained}件・失敗{failed}件。',
                            level='error' if failed else 'normal')
            if not self.closed:
                self.render()
                if bulk or (self._allowed() and start_epoch == self._epoch):
                    self._retry_batch_summary = dict(total=total, failed=failed, retained=retained,
                                                     jobs=tuple(accepted_ids), interrupted=interrupted,
                                                     blocked=blocked, stop_reason=stop_reason,
                                                     detail_unconfirmed=detail_unconfirmed)
                    self._update_retry_summary()
        return accepted + retained == total

    def search(self, query: str) -> None:
        if self._allowed() and self.state.set_query(query):
            self._invalidate()
            self.render()

    def select_category(self, category: str) -> None:
        if self._allowed() and self.state.select_category(category):
            self._invalidate()
            self.render()

    def change_page(self, delta: int) -> None:
        if self._allowed() and self.state.set_page(self.state.page_index + delta):
            self._invalidate()
            self.render()

    def export(self) -> None:
        if not self._allowed() or not self._loaded or self.state.loading or self.state.error:
            return
        try:
            content = csv_bytes(self.state.matched_records)
            with self.client:
                ui.download.content(content, "failed_queue_export.csv", "text/csv;charset=utf-8")
            self.export_item.menu.close()
            self.status.set_text(
                f"{len(self.state.matched_records)} 件のCSVダウンロードを開始しました"
                "（failed_queue_export.csv）。保存先はブラウザーの設定を確認してください")
            self.status.set_visibility(True)
        except Exception:
            self.status.set_text("CSVを出力できませんでした。条件を確認して再試行してください")
            self.status.set_visibility(True)

    def request_refresh(self) -> None:
        if not self._allowed() or not self.services.failed_records_available:
            return
        token = self.state.begin_refresh()
        if token is None:
            return
        self._invalidate(search=True)
        self.render()
        background_tasks.create(self._refresh(token))

    async def _refresh(self, token) -> None:
        try:
            snapshot = None
            if getattr(self.services, 'failed_record_removal_available', False):
                snapshot = await self.services.read_failed_records_view()
                records = snapshot.records
            else:
                records = await self.services.read_failed_records()
            accepted = self.state.complete_refresh(token, records, ok=True)
        except Exception:
            accepted = self.state.complete_refresh(token, (), ok=False)
        else:
            if accepted:
                self._loaded = True
                self._read_revision += 1
                self._failure_snapshot = snapshot
        if accepted and not self.closed:
            with self.client:
                self._invalidate()
                self.render()
                pending_focus, self._pending_remove_focus = self._pending_remove_focus, None
                if pending_focus is not None and self.active:
                    dialog_id, selectors = pending_focus
                    focus_after_dialog(self.client, *selectors, dialog=dialog_id)
                if self._on_refreshed is not None:
                    self._on_refreshed(self)

    def set_active(self, active: bool) -> None:
        if self.closed:
            return
        if self.active != bool(active):
            self.active = bool(active)
            self.state.set_active(self.active)
            self._invalidate(search=True)
            if not self.active and self._remove_dialog is not None:
                self._remove_dialog.submit(False)
            # A tab roundtrip must not replace rows or reset their scroll DOM.
            # Only the pending refresh is invalidated by state.set_active().
            self.status.set_visibility(False)
            self.reload_button.set_enabled(self.services.failed_records_available)
            self.export_item.set_enabled(self._loaded and not self.state.error)
        self.root.props["data-active"] = str(self.active).lower()
        self.root.update()
        if self.active and not self._loaded and not self.state.loading:
            self.request_refresh()
        self._refresh_retry_states()

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._retry_timer.cancel()
            self.active = False
            self._epoch = uuid4().hex
            self._search_epoch = uuid4().hex
            self.state.close()
            self._remove_token = None
            if self._remove_dialog is not None:
                self._remove_dialog.submit(False)
            self._release_retry_owner()
