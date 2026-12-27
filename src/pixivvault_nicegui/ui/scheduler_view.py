"""Per-client controls for opt-in managed author checks."""
from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timezone
from threading import Event
from uuid import uuid4
from .artwork_status import DETAIL_UNCONFIRMED
from .view_lifetime import activate_reused_detail_timer, register_view_cleanup
from .network_stop_message import FORBIDDEN_SCOPE
from ..account_scope import AccountMismatch, require_same_account
from ..following_sync import subscribe_owner_on_loop
from ..legacy_author_sync import LegacyAuthorSourceError
from ..managed_scheduler import ScheduleAccountError, ScheduleConfirmationUnavailable

from nicegui import ui

from .action_controls import notify_action, outlined_input, outlined_select, primary_button, secondary_button

STATUS_LABELS = {
    'never': '未実行', 'saved': '完了', 'queued': '受付済み', 'running': '実行中',
    'deferred': '保留', 'failed': '失敗', 'error': 'エラー', 'empty': '対象なし',
    'partial': '一部完了', 'unknown': '不明', 'interrupted': '中断', 'stopped': '停止',
}
FAILED_STATUSES = {'failed', 'error', 'interrupted'}
_UNSET = object()


def format_next_due(value):
    if not value:
        return '未設定'
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone().strftime('%Y-%m-%d %H:%M')
    except (TypeError, ValueError, OverflowError, OSError):
        return '確認できません'

CONFIRMATION_STATUS = {
    'waiting': '認証・フォロー情報の確認待ち',
    'unsynced': 'フォロー同期の完了待ち',
    'restart': 'Cookieの変更を反映するには再起動してください',
    'closing': '終了処理中',
    'busy': '別の画面で定期チェックの認証を確認中',
    'confirming': '定期チェックの認証を確認中',
}


class SchedulerView:
    _stars_unknown_in_form = False   # the form was filled while the ☆ list could not be read
    def __init__(self, services, *, hosted=False):
        self.services = services
        self.closed = False
        self.hosted = hosted
        self._detail_active = not hosted
        self._detail_epoch = 0
        self.revision = None
        self._settings_account = None
        self._settings_owner = None
        self._stop_owner = None
        self._completion_notification = None
        self._hidden_star_draft = None
        self._preauth_base = None
        self._preauth_conflict = False
        self._busy = False
        self._confirming = False
        self._settings_dirty = False
        self._loading_settings = False
        self._refresh_pending = False
        self._status_label = None
        self._status_error = False
        self._hosted_next = None
        self._automation_running = False
        with ui.column().classes('pv-scheduler-view w-full gap-2').props('data-testid=scheduler-view') as self.root:
            ui.label('お気に入り作者の定期チェック').classes('pv-library-heading pv-serif-heading')
            ui.label('☆を付けた作者全員をチェックします（☆はダウンロード画面で変更できます）。'
                     '作品は専用管理フォルダーに保存します。').classes('pv-subtitle')
            with ui.row().classes('pv-toolbar'):
                self.confirm_account_button = secondary_button('定期チェックの認証を確認', self.confirm_account,
                                                               outline=True, testid='scheduler-confirm-account')
                self.confirm_account_button.set_visibility(False)
                self.run_button = primary_button('実行（今すぐチェック）', self.run_once, testid='scheduler-run')
                self.ack_button = secondary_button('中断状態を確認して解除', self.acknowledge, testid='scheduler-ack')
                self._show_acknowledgement(False)
                if hosted:
                    self.stop_button = secondary_button('取得の停止を要求', self.request_dispatch_stop, outline=True,
                                                        testid='scheduler-stop')
                    self.stop_button.disable()
            with ui.row().classes('w-full items-baseline gap-x-4 gap-y-1'):
                self.status = ui.label('定期状態: 状態を確認中').classes('pv-subtitle').props('role=status data-testid=scheduler-status')
                self.history_label = ui.label('実行履歴はありません').classes('pv-subtitle').props(
                    'data-testid=scheduler-history')
            if hosted:
                self.automation_status = ui.label('').classes('pv-subtitle').props(
                    'data-testid=scheduler-automation-status')
                self.automation_status.set_visibility(False)
            self.action_notice = ui.label('').classes('pv-subtitle pv-tone-b-notice').props(
                'data-testid=scheduler-action-notice role=status')
            with ui.expansion('定期チェックの設定', icon='settings').props(
                    'dense data-testid=scheduler-settings').classes('w-full'):
                with ui.row().classes('w-full items-center gap-3'):
                    self.interval = outlined_select({'0': '自動チェックしない', '6': '6時間', '12': '12時間',
                                                      '24': '24時間', '48': '48時間'}, value='24',
                                                    label='自動チェック間隔').classes('w-48 max-w-full').props(
                                                        'data-testid=scheduler-interval')
                    self.startup = ui.switch('起動時にもチェック').classes('pv-filter-switch').props(
                        'role=checkbox data-testid=scheduler-startup')
                    self.authors = outlined_input(label='お気に入り（☆）作者ID（カンマ区切り）').classes(
                        'pv-search pv-scheduler-authors').props('data-testid=scheduler-authors')
                    self.authors.props['title'] = 'お気に入り（☆）作者ID（カンマ区切り）'
                with ui.row().classes('pv-toolbar'):
                    self.save_button = secondary_button('設定を保存', self.save, outline=True, testid='scheduler-save')
                    self.discard_button = secondary_button('編集を破棄して再読込', self.discard_changes,
                                                           testid='scheduler-discard')
                    self.discard_button.set_visibility(False)
                self.account_label = ui.label('紐づけアカウントを確認できません').classes('pv-subtitle').props(
                    'data-testid=scheduler-account')
                self.star_notice = ui.label('').classes('pv-subtitle pv-tone-b-notice').props(
                    'data-testid=scheduler-star-import role=status')
            for control in (self.interval, self.startup, self.authors):
                control.on_value_change(lambda _: self._mark_settings_dirty())
        self._set_controls(False)
        self._startup_preferences = (services.preferences if getattr(services, 'profile_root', None) is not None
                                     and services.managed_downloads is None else None)
        if self._startup_preferences is not None:
            self.authors.set_visibility(False)
            self.account_label.set_text('認証後に☆を付けた作者が対象になります。')
            self._load_startup_preferences()
        self._refreshing = False
        self._background_refresh_tasks: set[asyncio.Task] = set()
        self._timer = ui.timer(5.0, self.refresh, active=not hosted, immediate=not hosted)
        self._unsubscribe_owner = None
        self._subscribe_to_owner()
        register_view_cleanup(ui.context.client, self.close)

    def set_detail_active(self, active):
        if self.closed or active == self._detail_active:
            return
        if active and self._startup_preferences is None:
            timer = activate_reused_detail_timer(self.root, self._timer, 5.0, self.refresh)
            if timer is None:
                return
            self._timer = timer
        self._detail_active = active
        self._detail_epoch += 1
        if active:
            if self._startup_preferences is not None:
                if not self._settings_dirty:
                    self._load_startup_preferences()
                return
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return
            self._schedule_refresh()
        else:
            self._timer.deactivate()

    def update_automation_controls(self, state, running, *, next_display=_UNSET):
        show_live = bool(running)
        was_running = self._automation_running
        self._automation_running = show_live
        self.automation_status.set_text(state if show_live else '')
        self.automation_status.set_visibility(show_live)
        runner = getattr(self.services, 'managed_schedule_runner', None)
        self.stop_button.set_enabled(bool(running and state == '実行中' and runner is not None))
        if next_display is not _UNSET:
            self._hosted_next = next_display
        if self.hosted:
            self._render_status()
            if was_running and not show_live and self._detail_active and not self.closed and self._startup_preferences is None:
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    pass
                else:
                    self._schedule_refresh()

    def _render_status(self):
        if self._status_label is None:
            return
        self._show_notice(self.status, f'定期状態: {self._status_label} / 次回: {self._hosted_next or "—"}',
                          error=self._status_error)

    def request_dispatch_stop(self):
        runner = getattr(self.services, 'managed_schedule_runner', None)
        ledger = self.services.managed_scheduler
        if self.closed or not self._detail_active or runner is None or ledger is None:
            return
        try:
            if getattr(ledger, '_account_guard', False):
                self._verify_result(self._settings_owner)
            if runner.request_dispatch_stop():
                self.update_automation_controls('停止要求中（通信完了待ち）', True)
        except (AccountMismatch, OSError, sqlite3.Error):
            self._hide_account_data()
            self._show_notice(self.action_notice, '現在の定期チェックを確認できません', error=True)

    def _show_status(self, text, *, error=False):
        self._status_label = None
        self._show_notice(self.status, text, error=error)

    @staticmethod
    def _show_notice(label, text, *, error=False):
        label.set_text(text)
        label.classes(add='pv-tone-b-error' if error else None, remove=None if error else 'pv-tone-b-error')

    def _subscribe_to_owner(self):
        store = getattr(self.services, 'following_sync', None)
        if store is None:
            return
        def invalidate(epoch):
            owner = self._settings_owner
            if not self.closed and owner is not None and owner.epoch < epoch:
                self._hide_account_data()

        self._unsubscribe_owner = subscribe_owner_on_loop(store, invalidate)

    def _set_controls(self, enabled):
        for widget in (self.interval, self.startup, self.authors, self.save_button, self.discard_button,
                       self.run_button):
            widget.set_enabled(enabled)

    def _mark_settings_dirty(self):
        if not self._loading_settings:
            self._settings_dirty = True
            self._enable_save()

    def _load_startup_preferences(self):
        snapshot = self._startup_preferences.snapshot()
        self.revision = snapshot.revision
        self._loading_settings = True
        try:
            self.interval.set_value(snapshot.values.get('auto_check_interval_hours', '24'))
            self.startup.set_value(snapshot.values.get('check_on_startup', '0') == '1')
        finally:
            self._loading_settings = False
        self._settings_dirty = False
        self.interval.enable()
        self.startup.enable()
        self.discard_button.enable()
        self._enable_save()
        self._show_status('定期状態: 認証前に間隔と起動時の動作を設定できます。')

    def _enable_save(self):
        self.discard_button.set_visibility(self._settings_dirty)
        if getattr(self, '_startup_preferences', None) is not None:
            self.save_button.set_enabled(self._settings_dirty and not self._busy)
            return
        ledger = self.services.managed_scheduler
        if ledger is None or self.revision is None:
            return
        usable = (not getattr(ledger, '_account_guard', False)
                  or self._settings_owner is not None or self._can_save_global_off())
        self.save_button.set_enabled(usable and not self._busy)

    def _can_save_global_off(self):
        if str(self.interval.value) != '0' or self.startup.value:
            return False
        if self._settings_account is None:
            return True
        if self._stop_owner is None:
            return False
        try:
            self._stop_owner.verify_stop_allowed()
            return True
        except (OSError, RuntimeError, sqlite3.Error):
            return False

    def _finish_action(self):
        self._busy = False
        if self.closed:
            return
        ledger = self.services.managed_scheduler
        self._enable_save()
        if ledger is None or self.revision is None:
            return
        if not getattr(ledger, '_account_guard', False):
            self.run_button.set_enabled(True)
        elif self._settings_owner is not None:
            self._show_account(ledger)

    def _load(self, ledger):
        guarded = getattr(ledger, '_account_guard', False)
        account_id = self._settings_account
        account_read_failed = False
        if not self._settings_dirty or (self._preauth_base is not None and account_id is None):
            try:
                account_id = ledger.favourite_account()
            except (OSError, RuntimeError, sqlite3.Error):
                account_id = None
                account_read_failed = True
        editor = self._editor(ledger, account_id) if guarded else None
        state = editor.state if editor is not None else ledger.snapshot()
        lookup_account = account_id
        if self._settings_dirty and self._preauth_base is not None and editor is not None:
            if (state.interval_hours, state.startup_check) != self._preauth_base:
                self._preauth_conflict = True
            if self._settings_account is None and self._hidden_star_draft is None:
                # Only global fields were available before identity verification.
                self._settings_account = account_id
                self._loading_settings = True
                try:
                    self.authors.set_value(','.join(editor.authors))
                    self._loaded_authors = self.authors.value or ''
                    self._stars_unknown_in_form = False
                finally:
                    self._loading_settings = False
            if (not self._preauth_conflict and self._settings_account == account_id
                    and not self._stars_unknown_in_form
                    and ','.join(editor.authors) == self._loaded_authors):
                self.revision = state.revision
        if guarded and editor is None and not self._settings_dirty:
            # A new unverified editor has only global controls, including OFF.
            account_id = None
        if not self._settings_dirty:
            # The revision belongs to the editable form, even during a poll.
            self.revision = state.revision
            reader = getattr(self.services, 'live_client', None)
            book = getattr(ledger, '_favourites_source', None)
            preauth = (guarded and editor is None and reader is not None and not account_read_failed
                       and getattr(reader, '_verified_identity', None) is None
                       and getattr(book, 'following', None) is not None)
            if preauth and lookup_account is not None:
                try:
                    ledger.favourites(lookup_account)
                except (OSError, RuntimeError, sqlite3.Error):
                    preauth = False
            self._preauth_base = (state.interval_hours, state.startup_check) if preauth else None
            self._preauth_conflict = False
            self._stop_owner = editor.owner if editor is not None else None
            self._hidden_star_draft = None
            self._loading_settings = True
            try:
                self.interval.set_value(str(state.interval_hours))
                self.startup.set_value(state.startup_check)
                if self._settings_account != account_id:
                    self._show_notice(self.action_notice, '')
                    self._hide_history()
                self._settings_account = account_id
                authors = editor.authors if editor is not None else (() if guarded else ledger.favourites(account_id))
                self.authors.set_value(','.join(authors))
                self._loaded_authors = self.authors.value or ''
                self._stars_unknown_in_form = guarded and editor is None
            finally:
                self._loading_settings = False
        self._show_notice(self.star_notice,
            '☆の一覧を読み込めません。読み込めるまで、☆の設定は保存できません（保留中の取得は消しません）。'
            if self._stars_unknown_in_form else '', error=self._stars_unknown_in_form)
        self._enable_save()
        if guarded and not self._show_editor(editor):
            return
        owns_history = editor is None or editor.owns_history
        status = state.last_status
        runner = getattr(self.services, 'managed_schedule_runner', None)
        if status == 'interrupted' and runner is not None and not runner.can_acknowledge():
            status = 'running'
        self._show_acknowledgement(owns_history and status == 'interrupted')
        self._show_retry(status)
        if not owns_history and (not editor.unbound or state.last_status != 'never'):
            self._show_status('定期状態: 実行履歴の紐づけを確認できません')
            return
        status_label = STATUS_LABELS.get(status, '状態不明')
        self._status_label = status_label
        self._status_error = status in FAILED_STATUSES
        if not self.hosted:
            self._hosted_next = format_next_due(state.next_due_utc)
        self._render_status()

    def _show_acknowledgement(self, visible):
        self.ack_button.set_visibility(visible)
        self.ack_button.set_enabled(visible)

    def _show_retry(self, status):
        self.run_button.set_text('再試行（今すぐチェック）' if status in {'failed', 'error'}
                                 else '実行（今すぐチェック）')

    def _editor(self, ledger, account_id):
        try:
            if self._cookie_restart_required():
                return None
            owner = ledger.capture_owner(self.services, account_id=account_id)
            return ledger.read_editor(owner=owner)
        except (OSError, RuntimeError, sqlite3.Error):
            return None

    def _cookie_restart_required(self):
        check = getattr(self.services, 'scheduler_cookie_restart_required', None)
        return check is not None and check()

    def _confirmation_blocker(self):
        check = getattr(self.services, 'scheduler_account_confirmation_blocker', None)
        if check is not None:
            return check()
        if self._cookie_restart_required():
            return 'restart'
        if getattr(self.services, '_scheduler_waiting_for_auth', False):
            return 'waiting'
        return None

    async def confirm_account(self):
        confirm = getattr(self.services, 'confirm_scheduler_account', None)
        if self.closed or self._busy or confirm is None:
            return
        if self._confirmation_blocker() is not None:
            await self._refresh_confirmation_conflict()
            return
        self._busy = self._confirming = True
        self.confirm_account_button.set_enabled(False)
        try:
            await asyncio.to_thread(confirm)
        except Exception as error:
            self._confirming = False
            if not self.closed:
                if isinstance(error, ScheduleConfirmationUnavailable) and error.reason == 'busy':
                    await self._refresh_confirmation_conflict()
                elif self._hide_account_data() != 'restart':
                    self._show_notice(self.action_notice, check_failure_message(error), error=True)
        else:
            self._confirming = False
            if not self.closed:
                await self.refresh(ensure_after_current=True)
        finally:
            self._confirming = False
            self._finish_action()
            if not self.closed:
                self.confirm_account_button.set_enabled(self.confirm_account_button.visible)

    async def _refresh_confirmation_conflict(self):
        await self.refresh(ensure_after_current=True)
        if not self.closed and self._settings_owner is None and self._confirmation_blocker() == 'busy':
            self._show_notice(self.action_notice, CONFIRMATION_STATUS['busy'])

    def _verify_result(self, owner):
        if owner is None or owner != self._settings_owner or self._cookie_restart_required():
            raise AccountMismatch()
        owner.verify_current()

    def _dismiss_completion(self):
        notice, self._completion_notification = self._completion_notification, None
        if notice is not None and not notice.is_deleted:
            notice.dismiss()

    def _hide_history(self):
        self._dismiss_completion()
        self._show_notice(self.history_label, '')
        self.history_label.set_visibility(False)

    def _hide_account_data(self):
        self._settings_owner = None
        if self.authors.visible or self.history_label.visible:
            self._show_notice(self.action_notice, '')
        if self._settings_dirty and self.authors.visible and self._settings_account is not None:
            self._hidden_star_draft = (self._settings_account, self.authors.value, self._loaded_authors,
                                       self._stars_unknown_in_form)
        loading = self._loading_settings
        self._loading_settings = True
        try:
            self.authors.set_value('')
        finally:
            self._loading_settings = loading
        self.authors.set_visibility(False)
        self._loaded_authors = ''
        self._stars_unknown_in_form = True
        self._show_notice(self.star_notice, '☆一覧を読み込めません。ログイン中のアカウントと保存済みのフォロー情報を照合できるまで、履歴も非表示になります。', error=True)
        self.account_label.set_text('紐づけアカウントを確認できません')
        blocker = self._confirmation_blocker()
        if self._confirming and blocker in (None, 'busy'):
            blocker = 'confirming'
        if blocker != 'busy' and self.action_notice.text == CONFIRMATION_STATUS['busy']:
            self._show_notice(self.action_notice, '')
        show_confirm = blocker is None and callable(getattr(self.services, 'confirm_scheduler_account', None))
        self.confirm_account_button.set_visibility(show_confirm)
        self.confirm_account_button.set_enabled(show_confirm and not self._busy)
        status = CONFIRMATION_STATUS.get(blocker, '紐づけアカウントを確認できません')
        self._show_status(f'定期状態: {status}')
        self._show_acknowledgement(False)
        self.run_button.set_enabled(False)
        self._hide_history()
        self._enable_save()
        return blocker

    def _show_account(self, ledger):
        if getattr(ledger, '_account_guard', False):
            self._show_editor(self._editor(ledger, self._settings_account))

    def _show_editor(self, editor):
        if editor is None:
            self._hide_account_data()
            return False
        try:
            editor.owner.verify_current()
        except (OSError, RuntimeError, sqlite3.Error):
            self._hide_account_data()
            return False
        self._settings_owner = self._stop_owner = editor.owner
        if self.action_notice.text == CONFIRMATION_STATUS['busy']:
            self._show_notice(self.action_notice, '')
        self.confirm_account_button.set_visibility(False)
        account_id = editor.owner.account_id
        draft = self._hidden_star_draft
        if draft is not None and draft[0] == account_id:
            self._loading_settings = True
            try:
                self.authors.set_value(draft[1])
                self._loaded_authors, self._stars_unknown_in_form = draft[2:]
                self._hidden_star_draft = None
                if not self._stars_unknown_in_form:
                    self._show_notice(self.star_notice, '')
            finally:
                self._loading_settings = False
        self.authors.set_visibility(True)
        if not editor.owns_history:
            self._hide_history()
            self._show_acknowledgement(False)
        self.run_button.set_enabled(not self._busy and (editor.owns_history or editor.unbound))
        self._enable_save()
        if not (editor.owns_history or editor.unbound):
            self._show_notice(self.star_notice, '定期チェックの履歴は別のアカウントに紐づいているか、作成元を確認できません。履歴を保持しています。', error=True)
            self.account_label.set_text('紐づけアカウントを確認できません')
        elif self._stars_unknown_in_form:
            self.account_label.set_text('紐づけアカウントを確認できません')
        elif editor.unbound:
            self.account_label.set_text(f'対象アカウント ID {account_id}（未紐づけ）')
        else:
            self.account_label.set_text(f'紐づけアカウント ID {account_id}')
        return True

    def discard_changes(self):
        """Explicitly abandon stale edits and adopt the newest CAS revision."""
        if not self.closed and self._startup_preferences is not None:
            self._load_startup_preferences()
            self._show_notice(self.action_notice, '')
            return
        if self.closed or self.services.managed_scheduler is None:
            return
        if self._busy:
            self._show_notice(self.action_notice, '処理中です。完了後に編集を破棄してください')
            return
        self._settings_dirty = False
        try:
            self._load(self.services.managed_scheduler)
        except Exception:
            self._settings_dirty = True
            self._show_status('設定を再読込できませんでした', error=True)

    async def acknowledge(self):
        if self.closed or self.services.managed_scheduler is None:
            return
        if self._busy:
            self._show_notice(self.action_notice, '処理中です。完了後に中断状態を確認してください')
            return
        self._busy = True
        try:
            ledger = self.services.managed_scheduler
            from ..job_service import UNFINISHED
            owner, revision = self._settings_owner, self.revision

            from ..managed_scheduler import reserve_scheduler_dispatch

            def inspect():
                # Never silently requeue an ambiguous accepted job; the
                # existing JobService owns reconciliation and receipt checks.
                with reserve_scheduler_dispatch(self.services):
                    if any(job.state in UNFINISHED for job in self.services.jobs.snapshot()):
                        raise RuntimeError('unfinished managed jobs must be inspected first')
                    return self.services.managed_schedule_runner.acknowledge_interrupted(
                        expected_revision=revision, owner=owner)
            saved = await asyncio.to_thread(inspect)
            self.services.managed_schedule_runner.settings_changed()
            if self.closed:
                return
            if getattr(ledger, '_account_guard', False):
                self._verify_result(owner)
            self.revision = saved.revision
            self._load(ledger)
        except (ScheduleAccountError, AccountMismatch):
            if not self.closed:
                self._show_account(ledger)
                self._show_notice(self.action_notice, '同期先を確認して、定期チェック画面を再読込してください。', error=True)
        except Exception:
            if not self.closed:
                self._show_account(ledger)
                self._show_status('未完了ジョブまたは設定更新があり中断状態を解除できません。キューを確認してください', error=True)
        finally:
            self._finish_action()

    async def refresh(self, *, ensure_after_current: bool = False):
        if self.closed or not self._detail_active or self._startup_preferences is not None:
            return
        if self._refreshing:
            # Queue explicit user/manual-run refreshes, but do not let every
            # five-second timer tick extend a long reconciliation forever.
            if ensure_after_current:
                self._refresh_pending = True
            return
        epoch = self._detail_epoch
        self._refreshing = True
        try:
            ledger = self.services.managed_scheduler
            if ledger is None:
                if (getattr(self.services, 'profile_root', None) is not None
                        and self.services.preferences is None and self.services.managed_downloads is None):
                    self._show_status('定期状態: 利用できません')
                    return
                initialize = getattr(self.services, 'enable_managed_scheduler', None)
                if initialize is None:
                    self._show_status('定期状態: 利用できません')
                    return
                ledger = await asyncio.to_thread(initialize)
                if self.closed or epoch != self._detail_epoch:
                    return
            self._show_account(ledger)
            if not self.hosted:
                await asyncio.to_thread(self.services.reconcile_managed_scheduler)
            if self.closed or epoch != self._detail_epoch:
                return
            if self.services.managed_scheduler is not ledger:
                return
            if not self.interval.enabled:
                self._set_controls(True)
            self._load(ledger)
            owner = self._settings_owner
            guarded = getattr(ledger, '_account_guard', False)

            def read_activity():
                if not guarded:
                    return None, ledger.history(), (() if self.hosted else ledger.claim_pending_notifications(owner=None))
                history = ledger.history_for(owner=owner)
                pending = () if self.hosted or history.rows is None else ledger.claim_pending_notifications(owner=history.owner)
                return history.owner, history.rows, pending

            try:
                result_owner, history, pending = await asyncio.to_thread(read_activity)
                if self.closed or epoch != self._detail_epoch:
                    return
                if self.services.managed_scheduler is not ledger:
                    self._hide_account_data()
                    return
                if guarded:
                    self._verify_result(result_owner)
                    if history is None:
                        self._hide_history()
                        return
            except (ScheduleAccountError, AccountMismatch):
                if not self.closed and epoch == self._detail_epoch:
                    self._show_account(ledger)
                    self._hide_history()
                return
            self._show_notice(self.history_label, '実行履歴はありません')
            self.history_label.set_visibility(True)
            notification_error = False
            if pending:
                # _schedule_refresh creates a fresh asyncio task whose
                # NiceGUI slot stack is empty. Restore this view's client
                # context before using ui.notify; otherwise a claimed durable
                # notification can be lost and the whole refresh misreported.
                try:
                    with self.root:
                        if guarded:
                            self._dismiss_completion()
                            self._completion_notification = notify_action(f'保存完了: {len(pending)}件', type='positive', replaceable=True)
                        else:
                            notify_action(f'保存完了: {len(pending)}件', type='positive')
                except Exception:
                    # Delivery is deliberately at-most-once; if this client is
                    # disappearing, keep durable history readable instead of
                    # aborting the entire refresh with a misleading error.
                    notification_error = True
            if history:
                latest = history[0]
                status_label = ('対象あり・実行中のため見送り'
                                if latest.get('error_code') == 'run_active'
                                else STATUS_LABELS.get(latest['status'], '状態不明'))
                if latest['status'] in {'failed', 'error'}:
                    self._show_retry(latest['status'])
                finished = (format_next_due(latest['finished_utc']) if latest['finished_utc']
                            else ('実行中' if latest['status'] == 'running' else '完了日時なし'))
                self._show_notice(self.history_label,
                    f'最終実行: {status_label} / 受付 {latest["accepted"]}件 / '
                    f'保留 {latest["deferred"]}件 / {finished}', error=latest['status'] in FAILED_STATUSES)
                if latest.get('error_code') == AccountMismatch.code:
                    self._show_notice(self.action_notice, check_failure_message(AccountMismatch()), error=True)
            if notification_error and not self.closed:
                self._show_notice(self.action_notice, '保存完了の通知を表示できませんでした。実行履歴で確認してください', error=True)
        except Exception:
            if not self.closed and epoch == self._detail_epoch:
                self._hide_account_data()
                self._show_status('状態を取得できませんでした', error=True)
        finally:
            self._refreshing = False
            if self._refresh_pending and not self.closed:
                self._refresh_pending = False
                self._schedule_refresh()

    def _schedule_refresh(self):
        if self.closed:
            return
        task = asyncio.create_task(self.refresh(ensure_after_current=True))
        self._background_refresh_tasks.add(task)
        task.add_done_callback(self._background_refresh_tasks.discard)

    async def save(self):
        if self.closed or self.revision is None:
            return
        if self._busy:
            self._show_notice(self.action_notice, '処理中です。完了後に設定を保存してください')
            return
        if self._startup_preferences is not None:
            from ..preferences import PreferencesError
            try:
                self._startup_preferences.update({
                    'auto_check_interval_hours': self.interval.value,
                    'check_on_startup': '1' if self.startup.value else '0',
                }, expected_revision=self.revision)
                self._load_startup_preferences()
                self._show_notice(self.action_notice, '設定を保存しました。')
            except (PreferencesError, sqlite3.Error):
                self._show_notice(self.action_notice, '設定を保存できません。編集を破棄して再読込してください。', error=True)
            return
        self._busy = True
        self._show_notice(self.action_notice, '')
        # An in-flight CAS save must not permit a Run click that the busy
        # guard would silently discard (or run under the previous settings).
        self.save_button.set_enabled(False)
        self.run_button.set_enabled(False)
        stop_saved = False
        try:
            ledger = self.services.managed_scheduler
            form = (self.authors.value or '', self.interval.value, self.startup.value)
            revision = self.revision
            account_id = self._settings_account
            guarded = getattr(ledger, '_account_guard', False)
            owner = self._settings_owner
            proof = owner if guarded else account_id
            if str(form[1]) == '0' and not form[2]:
                if guarded and not self._can_save_global_off():
                    raise ScheduleAccountError('mismatch')
                stop_owner = self._stop_owner if guarded else proof
                authors_edited = form[0] != getattr(self, '_loaded_authors', '')
                saved = await asyncio.to_thread(ledger._disable, expected_revision=revision,
                                                account_id=stop_owner)
                stop_saved = True
                runner = getattr(self.services, 'managed_schedule_runner', None)
                if runner is not None:
                    runner.settings_changed()
                if self.closed:
                    return
                if guarded and stop_owner is not None:
                    stop_owner.verify_stop_allowed()
                self.revision = revision = saved.revision
                if not authors_edited:
                    self._settings_dirty = (self.authors.value or '', self.interval.value, self.startup.value) != form
                    self._load(ledger)
                    return
                if self._stars_unknown_in_form or (guarded and owner is None):
                    self._show_notice(self.action_notice, '停止を保存しました。☆を変更するには再読込してください。')
                    return
            if guarded:
                self._verify_result(owner)
            else:
                require_same_account(account_id, ledger.favourite_account(),
                                     error=ScheduleAccountError('mismatch'))
            raw = tuple(part.strip() for part in form[0].split(',') if part.strip())
            if self._stars_unknown_in_form:
                try:
                    ledger.favourites(account_id)
                    readable = True
                except Exception:
                    readable = False
                if readable:
                    # The list can be read now, but this form was filled while it could not: saving it
                    # would replace every star with an empty box. Make the user reload first.
                    self._show_notice(self.action_notice,
                        '☆の一覧を読めるようになりました。「編集を破棄して再読込」してから保存してください')
                    return
                if form[0].strip():
                    self._show_notice(self.action_notice,
                        '☆の一覧を読めないため入力したIDは保存できません。復旧後に再読込してください', error=True)
                    return
                raw = None   # still unknown: save only the interval / startup, never the stars
            loaded_authors = self._loaded_authors if raw is not None else None

            def update():
                if raw is None or form[0] == loaded_authors:
                    return ledger.configure(interval_hours=int(form[1]), startup_check=bool(form[2]),
                                            expected_revision=revision, now=datetime.now(timezone.utc),
                                            account_id=proof), (), ()
                return ledger.configure_all(author_ids=raw, interval_hours=int(form[1]),
                                            startup_check=bool(form[2]), expected_revision=revision,
                                            now=datetime.now(timezone.utc), return_ignored=True,
                                            account_id=proof, report_retained=True)
            saved, ignored, retained = await asyncio.to_thread(update)
            runner = getattr(self.services, 'managed_schedule_runner', None)
            if runner is not None:
                runner.settings_changed()
            # Edits made while the worker saved the captured form still belong
            # to the user. Keep them and base the next CAS on this commit.
            self._settings_dirty = (self.authors.value or '', self.interval.value, self.startup.value) != form
            self.revision = saved.revision
            if self.closed:
                return
            if guarded:
                self._verify_result(owner)
            self._load(ledger)
            if guarded:
                self._verify_result(owner)
            notices = []
            if ignored:
                notices.append('フォローしていないため保存しなかったID: ' + ', '.join(ignored))
            if retained:
                notices.append('フォローが解除された作者の☆と保留を保持しました。ID ' + ', '.join(retained))
            if notices:
                self._show_notice(self.action_notice, ' / '.join(notices))
        except (ScheduleAccountError, AccountMismatch):
            if not self.closed:
                self._show_account(ledger)
            notice = '同期先アカウントが変わりました。「編集を破棄して再読込」してから保存してください'
            if account_id is None and form[0].strip():
                notice = '☆の一覧を読めないため入力したIDは保存できません。復旧後に再読込してください'
            self._show_notice(self.action_notice, ('停止を保存しました。' if stop_saved else '') + notice, error=True)
        except Exception:
            notice = '設定を保存できませんでした。別画面の更新や入力を確認してください'
            self._show_status(('停止を保存しました。' if stop_saved else '') + notice, error=True)
        finally:
            self._finish_action()

    async def run_once(self):
        if self.closed or self.services.closing or self.services.managed_scheduler is None:
            return
        if self._busy:
            self._show_notice(self.action_notice, '処理中です。完了後にもう一度操作してください')
            return
        if self._settings_dirty:
            self._show_notice(self.action_notice, '未保存の設定があります。保存または破棄してからチェックしてください')
            return
        runner = getattr(self.services, 'managed_schedule_runner', None)
        manual_runner = runner if (runner is not None and callable(getattr(runner, 'begin_manual_dispatch', None))) else None
        cancellation = None
        handed_off = False
        ledger = self.services.managed_scheduler
        if manual_runner is not None:
            try:
                cancellation = manual_runner.begin_manual_dispatch()
            except Exception as error:
                self._show_notice(self.action_notice, check_failure_message(error), error=True)
                return
            if cancellation is None:
                self._show_notice(self.action_notice, '定期チェックを実行中です。完了または停止後にもう一度操作してください')
                return
        else:
            cancellation = self.services._scheduler_cancel_event
        self._busy = True
        self._show_notice(self.action_notice, '作者一覧を確認中です。受付件数を集計しています…')
        self.run_button.set_enabled(False)
        self.save_button.set_enabled(False)
        if self.hosted and manual_runner is not None:
            self.update_automation_controls('実行中', True)
        slot = f'manual-{uuid4().hex}'
        try:
            from ..managed_scheduler import reserve_scheduler_dispatch, submit_author_batch
            guarded = getattr(ledger, '_account_guard', False)
            owner = self._settings_owner
            if guarded:
                self._verify_result(owner)

            def on_batch_started(stop_callback):
                if manual_runner is not None:
                    manual_runner.attach_manual_stop(cancellation, stop_callback)

            def on_manual_complete(*, outcome='waiting', keep_failure=False):
                if manual_runner is not None:
                    manual_runner.finish_manual_dispatch(
                        cancellation, outcome=outcome, slot=slot, keep_failure=keep_failure)

            def submit():
                with reserve_scheduler_dispatch(self.services):
                    if owner is not None:
                        editor = ledger.read_editor(owner=owner)
                        if not (editor.owns_history or editor.unbound):
                            raise ScheduleAccountError('mismatch')
                    dispatch = getattr(self.services, 'dispatch_author_check', None)
                    displayed = {} if owner is None else {'displayed_owner': owner}
                    if dispatch is not None:
                        return dispatch(ledger, slot, cancellation, wait=False,
                                        on_batch_started=on_batch_started,
                                        on_manual_complete=on_manual_complete, **displayed)
                    source = getattr(self.services, 'scheduler_favourite_authors', None)
                    authors = source() if source is not None else ledger.favourites()
                    if source is not None:
                        ledger._sync_favourites(authors)
                    return submit_author_batch(self.services, authors,
                                               cancellation=cancellation,
                                               ledger=ledger, slot=slot, **displayed)
            result = await asyncio.to_thread(submit)
            handed_off = bool(result.get('started'))
            if not handed_off:
                if (not result.get('skipped_active') and hasattr(ledger, '_record_manual_outcome')
                        and getattr(self.services, 'batch_runs', None) is None):
                    bound = ledger._bound_account() if hasattr(ledger, '_bound_account') else None
                    manual_status = ('stopped' if cancellation.is_set()
                                     else 'queued' if result.get('accepted') else 'empty')
                    ledger._record_manual_outcome(status=manual_status, account_id=bound)
                if manual_runner is not None:
                    outcome = 'stopped' if cancellation.is_set() else 'waiting'
                    manual_runner.finish_manual_dispatch(cancellation, outcome=outcome, slot=slot)
            if self.closed:
                return
            if guarded:
                self._verify_result(owner)
            if handed_off:
                self._show_notice(self.action_notice, f'☆作者 {result["authors"]}人のチェックを始めました。進捗はダウンロード画面で確認できます')
                self._schedule_refresh()
            elif cancellation.is_set():
                self._show_notice(self.action_notice, '定期チェックの停止を受け付けました')
                if self.hosted and manual_runner is not None:
                    self.update_automation_controls('停止しました', False)
                self._schedule_refresh()
            else:
                self._show_notice(self.action_notice,
                    f'受付 {result["accepted"]}件、保留 {result["deferred"]}件。保存結果はキューで確認してください')
                if self.hosted and manual_runner is not None:
                    self.update_automation_controls('予定待ち', False)
                self.history_label.set_visibility(True)
                self._show_notice(self.history_label,
                    f'今回のチェック: 受付 {result["accepted"]}件 / 保留 {result["deferred"]}件 / 保存結果を確認中')
                # Show admission immediately and release the form. Receipt
                # reconciliation can be much slower than enqueue (e.g. a
                # large deferred batch); do not keep Save/Run disabled while
                # the UI only needs a background history refresh.
                self._schedule_refresh()
        except Exception as error:
            from ..acquisition_stop import stop_code
            from ..job_service import JobCancelled
            from ..managed_network_stop_gate import ManagedNetworkStopped
            cancelled_by_user = isinstance(error, JobCancelled) and cancellation.is_set()
            account_error = isinstance(error, (ScheduleAccountError, AccountMismatch))
            if not handed_off:
                if not account_error and hasattr(ledger, '_record_manual_outcome'):
                    try:
                        bound = ledger._bound_account() if hasattr(ledger, '_bound_account') else None
                        if not (getattr(ledger, '_account_guard', False) and bound is None):
                            ledger._record_manual_outcome(
                                status='stopped' if cancelled_by_user else 'error', account_id=bound)
                    except (ScheduleAccountError, AccountMismatch, OSError, sqlite3.Error):
                        pass
                if manual_runner is not None:
                    outcome = ('stopped' if cancelled_by_user
                               else 'waiting' if account_error
                               else 'blocked' if (isinstance(error, ManagedNetworkStopped)
                                                  or stop_code(error) in ('verification_pending', 'retry_pending')
                                                  or getattr(error, 'process_rate_stopped', False))
                               else 'failed')
                    manual_runner.finish_manual_dispatch(
                        cancellation, outcome=outcome, slot=slot, keep_failure=account_error)
            if not self.closed:
                if self.hosted and manual_runner is not None and not handed_off:
                    self.update_automation_controls('停止しました' if cancelled_by_user else '予定待ち', False)
                if cancelled_by_user:
                    self._show_notice(self.action_notice, '定期チェックの停止を受け付けました')
                    self._schedule_refresh()
                else:
                    self._show_account(ledger)
                    self._show_notice(self.action_notice, check_failure_message(error), error=True)
        finally:
            self._finish_action()

    def close(self):
        self.closed = True
        self._timer.cancel()
        self._dismiss_completion()
        if self._unsubscribe_owner is not None:
            self._unsubscribe_owner()
            self._unsubscribe_owner = None


def check_failure_message(error):
    # Never display raw exception text: it may contain paths or credentials.
    if isinstance(error, LegacyAuthorSourceError):
        return '参照用データベースまたは画像フォルダーを確認できません。参照先を確認してください'
    from ..managed_network_stop_gate import ManagedNetworkStopped, ManagedNetworkGateBusy, ManagedNetworkGateStorageError
    from ..pixiv_read_client import HTTPStatusRejected, AuthenticationMissing, ArtworkDetailUnconfirmed
    if isinstance(error, ScheduleConfirmationUnavailable):
        return CONFIRMATION_STATUS.get(error.reason, '定期チェックの認証を確認できません。')
    if isinstance(error, (ScheduleAccountError, AccountMismatch)):
        if getattr(error, 'reason', None) == 'unknown':
            return '定期チェックの既存データの出所を確認できません。データを保持して停止しました。'
        return '定期チェックの同期先または台帳が別のアカウントです。既存データを保持して停止しました。画面を再読込してください。'
    if isinstance(error, ManagedNetworkStopped):
        if error.status_code == 403:
            return 'HTTP 403による取得停止が記録されています（アクセス拒否）。' + FORBIDDEN_SCOPE
        return f'HTTP {error.status_code}による取得停止が記録されています。取得停止の確認・回復で状態を確認してください。'
    if isinstance(error, ManagedNetworkGateBusy):
        return '別の取得処理が通信記録を使用中です。完了を待って再確認してください。'
    if isinstance(error, ManagedNetworkGateStorageError):
        return '前の送信結果が不確か、または通信記録を確認できないため停止しました。「取得停止の確認・回復」を開いて確認してください。'
    if isinstance(error, ArtworkDetailUnconfirmed):
        return DETAIL_UNCONFIRMED
    if isinstance(error, AuthenticationMissing):
        return '認証情報を確認できません。Cookieの読込・認証状態を確認してください。'
    if isinstance(error, HTTPStatusRejected):
        if error.status_code in (401,403,429):
            reason={401:'認証エラー',403:'アクセス拒否',429:'アクセス制限'}[error.status_code]
            return f'HTTP {error.status_code}（{reason}）を確認しました。発生時点は未確認です。停止状態と回復手順を確認してください。'
        if error.status_code == 404:
            return '通信先がHTTP 404を返したためチェックを完了できませんでした。作者IDと作品の公開状態を確認して、再実行してください。'
        return f'通信先がHTTP {error.status_code}を返したためチェックを完了できませんでした。'
    if isinstance(error, (TimeoutError, ConnectionError, OSError)):
        return '通信または保存先へのアクセスに失敗しました。接続状態と保存先を確認してください。'
    return '作者情報またはチェック結果を確認できませんでした。作者ID・接続状態・保存先を確認して再実行してください。'
