"""メタデータ後埋めの画面（元 gui.py:1700-1814 の「作品メタデータ」相当）。

自動実行の入切は設定画面の「作品メタデータ」（meta_backfill_enabled、既定 ON）にある。
この画面は「いま埋める」「取れなかったものをもう一度」と状態行、台帳の保留・中断の
確認を持つ。通信はすべて services 側の取得停止ゲート・ダウンロード優先を通る。
"""
from __future__ import annotations

import asyncio
import re

from nicegui import ui

from .action_controls import outlined_input, primary_button, secondary_button
from .network_stop_message import stop_message
from .view_lifetime import activate_reused_detail_timer


def _feedback(label, text, *, error=False):
    label.set_text(text)
    label.classes(add='pv-tone-b-error' if error else None, remove=None if error else 'pv-tone-b-error')


def _run_failed(summary):
    return bool(summary.work_error or (summary.stopped and summary.stopped not in {
        'cancelled', 'download_busy', 'already_running', 'disabled',
    }))


class MetadataView:
    """Per-client view backed by an application-owned managed side-ledger.

    The ledger is initialized locally when its details are expanded.
    「いま埋める」は明示操作、自動実行は設定の入切に従う。
    """

    STOP_TEXTS = {
        'download_busy': 'ダウンロード中のため、いまは走れません。',
        'network_stopped': stop_message('network_stopped'),
        'global_failure': '通信の問題があったため止めました。しばらくしてからもう一度お試しください。',
        'authentication_unverified': 'ログインを確認できなかったため止めました。',
        'authentication_or_state_unavailable': 'ログインまたは状態を確認できなかったため止めました。',
        'five_consecutive_unknown_failures': '原因不明の失敗が続いたため止めました。',
        'cancelled': '中止しました。',
        'already_running': '別の取得が進行中です。',
        'managed_state_changed': '保存状態が変わったため止めました。もう一度お試しください。',
        'unavailable': 'いまは開始できません。',
    }

    def __init__(self, services, *, hosted=False):
        self.services = services
        self.closed = False
        self._detail_active = not hosted
        self._detail_epoch = 0
        self._busy = False
        self._status_busy = False
        self._hosted = hosted
        self._automation_running = False
        self._automation_state = None
        self._local_run_active = False
        self._has_local_result = False
        self._background_refresh_tasks: set[asyncio.Task] = set()
        self.revision = None
        with ui.column().classes('pv-metadata-view w-full gap-2').props('data-testid=metadata-view') as self.root:
            if not hosted:
                ui.label('メタデータ補完').classes('pv-library-heading pv-serif-heading')
            ui.label('作品ごとにブックマーク数などを取得して専用管理フォルダーに保存し、元DB・既存画像は変更しません。'
                     '自動実行は設定の「作品メタデータ」で切り替えられます（既定ON、ダウンロード中・取得停止中は待機し、停止要求時は通信完了待ち）。').classes('pv-subtitle')
            with ui.row().classes('pv-toolbar'):
                self.run_all_button = primary_button('取得を実行', self.run_all, testid='metadata-run-all')
                self.retry_button = secondary_button('再試行（取得に失敗した作品）', self.retry_gave_up,
                                                     icon='replay', testid='metadata-retry')
                self.retry_button.set_visibility(False)
                self.stop_button = secondary_button('取得の停止を要求', self.stop_run, outline=True, testid='metadata-stop')
            with ui.row().classes('w-full items-baseline gap-x-4 gap-y-1'):
                self.meta_status = ui.label('メタデータ: 状態を確認しています…').classes('pv-subtitle').props(
                    'data-testid=metadata-status-line role=status')
                self.run_status = ui.label('取得処理: 未実行').classes('pv-subtitle').props(
                    'data-testid=metadata-run-status role=status')
            self.manual_run_hint = ui.label('再確認のため手動で実行できます。').classes('pv-subtitle').props(
                'data-testid=metadata-manual-run-hint')
            self.manual_run_hint.set_visibility(False)
            self.action_notice = ui.label('').classes('pv-subtitle pv-tone-b-notice').props(
                'data-testid=metadata-action-notice role=status')
            with ui.expansion('台帳の詳細・保留と中断の確認', icon='fact_check').props('dense').classes('w-full') as self.details:
                with ui.column().classes('w-full gap-2'):
                    with ui.row().classes('w-full items-center gap-x-3 gap-y-1'):
                        self.status = ui.label('').classes('pv-subtitle').props(
                            'data-testid=metadata-status role=status')
                        self.progress_label = ui.label('台帳の作品状態: 未読込').classes('pv-subtitle').props(
                            'data-testid=metadata-progress role=status')
                    ui.separator()
                    self.work_id = outlined_input(label='台帳の作品ID（数字）').classes('pv-metadata-work-id').props('inputmode=numeric data-testid=metadata-work-id')
                    with ui.element('div').classes('w-full pv-tone-b-metadata-operations'):
                        with ui.column().classes('min-w-0 gap-1').props('data-testid=metadata-ledger-local'):
                            ui.label('台帳の確認・状態変更').classes('pv-section-heading')
                            ui.label('この欄の操作は通信や自動再試行を行いません。').classes('pv-subtitle')
                            with ui.row().classes('items-center gap-x-3 gap-y-1'):
                                self.inspect_button = secondary_button('作品の台帳状態を確認', self.inspect,
                                                                       outline=True, testid='metadata-inspect')
                                self.ack_button = secondary_button('以前の中断を確認済みにする', self.acknowledge,
                                                                   outline=True, testid='metadata-ack-interrupted')
                                self.resume_interrupted_button = secondary_button('中断不明から待機へ戻す', self.resume_interrupted,
                                                                                  outline=True, testid='metadata-resume-interrupted')
                                self.resume_blocked_button = secondary_button('保留から待機へ戻す', self.resume_blocked,
                                                                              outline=True, testid='metadata-resume-blocked')
                            self.entry_status = ui.label('指定した作品の状態: 未確認').classes('pv-subtitle').props(
                                'data-testid=metadata-entry-status role=status')
                        with ui.column().classes('min-w-0 gap-1 pv-tone-b-metadata-remote').props('data-testid=metadata-ledger-remote'):
                            ui.label('Pixivから取得（通信あり）').classes('pv-section-heading')
                            ui.label('上で指定した作品IDを使います。').classes('pv-subtitle')
                            self.run_button = secondary_button('指定した保存済み1作品を取得', self.run_one, icon='cloud_download',
                                                               outline=True, testid='metadata-run-one')
            self.stop_button.set_enabled(False)
        self.details.on('show', self.refresh)
        self._set_controls(False)
        self._timer = ui.timer(5.0, self._tick, active=not hosted, immediate=not hosted)

    def set_detail_active(self, active):
        if self.closed or active == self._detail_active:
            return
        if active:
            timer = activate_reused_detail_timer(self.root, self._timer, 5.0, self._tick)
            if timer is None:
                return
            self._timer = timer
        self._detail_active = active
        self._detail_epoch += 1
        if active:
            if ui.context.client.has_socket_connection:
                ui.timer(0, self._tick, once=True)
        else:
            self._timer.deactivate()

    async def _tick(self):
        if not self._detail_active or self.closed:
            return
        epoch = self._detail_epoch
        await self.refresh_status()
        if epoch == self._detail_epoch:
            await self.refresh()

    def _set_controls(self, enabled: bool):
        for widget in (self.work_id, self.inspect_button,
                       self.ack_button, self.resume_interrupted_button,
                       self.resume_blocked_button):
            widget.set_enabled(enabled)
        self.run_button.set_enabled(enabled and not self._automation_running)

    def _schedule_status_refresh(self):
        if self.closed:
            return
        task = asyncio.create_task(self.refresh_status())
        self._background_refresh_tasks.add(task)
        task.add_done_callback(self._background_refresh_tasks.discard)

    def update_automation_controls(self, state, running, *, next_display=None):
        if self.closed:
            return
        running = bool(running)
        was_running = self._automation_running
        self._automation_running = running
        self._automation_state = state
        if running and not self._local_run_active:
            self._has_local_result = False
        self.run_all_button.set_enabled(not running and not self._local_run_active)
        self.stop_button.set_enabled(bool(running and state == '実行中'))
        if running:
            self.retry_button.set_visibility(False)
            self.manual_run_hint.set_visibility(False)
        if self.revision is not None and not self._busy:
            self.run_button.set_enabled(not running)
        if not self._local_run_active and (running or not self._has_local_result):
            _feedback(self.run_status, f'取得処理: {state}', error=(state == '要確認'))
        if was_running and not running and self._detail_active and not self.closed:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                self._schedule_status_refresh()

    async def refresh_status(self, extra: str = ''):
        """「N / M 件（残り…）」。局所の台帳と保存済み一覧だけを読む（通信しない）。"""
        if self.closed or not self._detail_active or self._status_busy:
            return
        epoch = self._detail_epoch
        self._status_busy = True
        try:
            status = await asyncio.to_thread(self.services.managed_metadata_status)
            if self.closed or epoch != self._detail_epoch:
                return
            _feedback(self.meta_status, status.text + (f'  {extra}' if extra else ''))
            self.retry_button.set_visibility(bool(status.gave_up) and not self._busy and not self._automation_running)
            self.manual_run_hint.set_visibility(status.remaining == 0 and self.run_all_button.enabled)
        except Exception:
            if not self.closed and epoch == self._detail_epoch:
                self.manual_run_hint.set_visibility(False)
                _feedback(self.meta_status, 'メタデータ: 状態を読めませんでした', error=True)
        finally:
            self._status_busy = False

    def _summary_text(self, summary) -> str:
        if summary.stopped:
            return self.STOP_TEXTS.get(summary.stopped, f'止まりました（{summary.stopped}）。')
        if not summary.target:
            return '埋める対象はありません。'
        return (f'完了しました（取得 {summary.filled} 件 / 対象 {summary.target} 件'
                + (f' / 値なし {summary.no_value}' if summary.no_value else '')
                + (f' / 失敗 {summary.work_error}' if summary.work_error else '') + '）')

    async def run_all(self):
        if self.closed:
            return
        if self._busy or self._automation_running:
            self._busy_feedback(target='run')
            return
        self._busy = True
        self._local_run_active = True
        self.action_notice.set_text('')
        self.run_all_button.set_enabled(False)
        self.retry_button.set_visibility(False)
        self.stop_button.set_enabled(True)
        _feedback(self.run_status, 'メタデータを埋めています…（ダウンロード中・取得停止中は動きません）')
        tail = ''
        error = False
        try:
            summary = await asyncio.to_thread(self.services.run_managed_metadata_all)
            tail = self._summary_text(summary)
            error = _run_failed(summary)
        except Exception:
            tail = '取得不可。保存先と通信の状態を確認してください。'
            error = True
        finally:
            self._busy = False
            self._local_run_active = False
            self._has_local_result = True
            lock = getattr(self.services, '_metadata_run_lock', None)
            still_running = bool(lock is not None and lock.locked())
            if not self.closed:
                self.run_all_button.set_enabled(not still_running)
                self.stop_button.set_enabled(still_running and self._automation_state == '実行中')
                _feedback(self.run_status, '取得結果: ' + tail, error=error)
        await self.refresh_status()

    async def retry_gave_up(self):
        if self.closed:
            return
        if self._busy or self._automation_running:
            self._busy_feedback(target='run')
            return
        self._busy = True
        try:
            count = await asyncio.to_thread(self.services.reset_managed_metadata_gave_up)
            if not self.closed:
                self._has_local_result = True
                _feedback(self.run_status, f'{count} 件を対象へ戻しました。')
        except Exception:
            if not self.closed:
                self._has_local_result = True
                _feedback(self.run_status, '対象へ戻せませんでした。', error=True)
        finally:
            self._busy = False
        await self.refresh_status()

    def _busy_feedback(self, *, target: str = 'status'):
        """Never silently discard a click during a periodic refresh/GET."""
        message = '処理中です。完了後にもう一度操作してください'
        # A separate notice survives the periodic settings/progress refresh.
        self.action_notice.set_text(message)
        if target == 'entry':
            _feedback(self.entry_status, message)
        elif target == 'run':
            _feedback(self.run_status, message)
        else:
            _feedback(self.status, message)

    def _load(self, settings):
        # 台帳の enabled は内部の門。自動実行の入切は設定画面が持つ。
        self.revision = settings.revision
        _feedback(self.status, '')

    def _load_progress(self, counts):
        if counts is None:
            return
        self.progress_label.set_text(
            f'台帳登録 {counts.total}件 / 待機 {counts.pending} / 処理中の記録 {counts.in_flight} / '
            f'完了 {counts.done} / 保留 {counts.blocked} / 中断不明 {counts.unknown} / '
            f'打切り {counts.gave_up}（現在世代との照合件数ではありません）')

    async def refresh(self):
        if self.closed or not self._detail_active or self._busy or not self.details.value:
            return
        self._busy = True
        epoch = self._detail_epoch
        try:
            settings = await asyncio.to_thread(self.services.managed_metadata_settings)
            if self.closed or epoch != self._detail_epoch:
                return
            if settings is None:
                ledger = await asyncio.to_thread(self.services.enable_managed_metadata)
                settings = await asyncio.to_thread(ledger.settings)
            if not self.closed and epoch == self._detail_epoch:
                self._load(settings)
                self._set_controls(True)
                counts = await asyncio.to_thread(self.services.managed_metadata_progress)
                if not self.closed and epoch == self._detail_epoch:
                    self._load_progress(counts)
        except Exception:
            if not self.closed and epoch == self._detail_epoch:
                _feedback(self.status, '台帳の状態を取得できませんでした', error=True)
        finally:
            self._busy = False

    def _selected_work_id(self):
        value = (self.work_id.value or '').strip()
        if re.fullmatch(r'[1-9][0-9]{0,19}', value) is None:
            raise ValueError('invalid metadata work id')
        return value

    async def inspect(self):
        if self.closed or self.revision is None:
            return
        if self._busy:
            self._busy_feedback(target='entry')
            return
        self._busy = True
        self.action_notice.set_text('')
        try:
            wid = self._selected_work_id()
            entry = await asyncio.to_thread(self.services.managed_metadata_entry, wid)
            if not self.closed:
                if entry is None:
                    _feedback(self.entry_status, '台帳に指定作品の記録はありません')
                else:
                    _feedback(self.entry_status,
                        f'台帳状態: {entry.state} / 試行回数: {entry.attempts} '
                        '（現在の保存世代と照合済みではありません）')
        except Exception:
            if not self.closed:
                _feedback(self.entry_status, '作品IDが無効か、台帳を読み取れませんでした', error=True)
        finally:
            self._busy = False

    async def _apply_recovery(self, action: str):
        if self.closed or self.revision is None:
            return
        if self._busy:
            self._busy_feedback(target='entry')
            return
        self._busy = True
        self.action_notice.set_text('')
        self._set_controls(False)
        try:
            wid = self._selected_work_id()
            if action == 'ack':
                await asyncio.to_thread(
                    self.services.acknowledge_managed_metadata_interrupted, wid)
            elif action == 'interrupted':
                await asyncio.to_thread(
                    self.services.resume_managed_metadata_interrupted,
                    wid, expected_revision=self.revision)
            elif action == 'blocked':
                await asyncio.to_thread(
                    self.services.resume_managed_metadata_blocked,
                    wid, expected_revision=self.revision)
            else:
                raise ValueError('unsupported metadata recovery action')
            if self.closed:
                return
            settings = await asyncio.to_thread(self.services.managed_metadata_settings)
            if self.closed:
                return
            self._load(settings)
            counts = await asyncio.to_thread(self.services.managed_metadata_progress)
            if self.closed:
                return
            self._load_progress(counts)
            _feedback(self.entry_status, '指定作品の操作を記録しました。この操作自体は通信しません。')
        except Exception:
            if not self.closed:
                _feedback(self.entry_status,
                    '処理できませんでした。古い改訂番号、現在の保存世代、'
                    'または中断の状態を確認してください', error=True)
        finally:
            self._busy = False
            if not self.closed:
                self._set_controls(True)

    async def acknowledge(self):
        await self._apply_recovery('ack')

    async def resume_interrupted(self):
        await self._apply_recovery('interrupted')

    async def resume_blocked(self):
        await self._apply_recovery('blocked')

    async def run_one(self):
        if self.closed or self.revision is None:
            return
        if self._busy or self._automation_running:
            self._busy_feedback(target='run')
            return
        self._busy = True
        self._local_run_active = True
        self.action_notice.set_text('')
        self._set_controls(False)
        try:
            wid = self._selected_work_id()
            self.stop_button.set_enabled(True)
            self.run_all_button.set_enabled(False)
            _feedback(self.run_status, '明示取得の処理中（新規ダウンロード受付はGET完了まで待つことがあります）')
            summary = await asyncio.to_thread(
                self.services.run_managed_metadata_one, wid,
                expected_revision=self.revision)
            if self.closed:
                return
            # Stop reasons and counts contain no artwork titles, URLs, or credentials.
            _feedback(self.run_status,
                f'取得結果: 完了 {summary.filled} / 対象 {summary.target} / '
                f'保留理由 {self._summary_text(summary) if summary.stopped else "なし"}'
                + (f' / 失敗 {summary.work_error} 件' if summary.work_error else ''), error=_run_failed(summary))
            counts = await asyncio.to_thread(self.services.managed_metadata_progress)
            if not self.closed:
                self._load_progress(counts)
        except Exception:
            if not self.closed:
                _feedback(self.run_status, '取得不可。設定、保存済み作品とキューの状態を確認してください', error=True)
        finally:
            self._busy = False
            self._local_run_active = False
            self._has_local_result = True
            lock = getattr(self.services, '_metadata_run_lock', None)
            still_running = bool(lock is not None and lock.locked())
            if not self.closed:
                self.stop_button.set_enabled(still_running and self._automation_state == '実行中')
                self.run_all_button.set_enabled(not still_running)
                self._set_controls(True)

    def stop_run(self):
        if self.closed:
            return
        # Does not close an in-flight socket or tamper with the durable receipt;
        # bounded GET is allowed to drain before service shutdown.
        stopped = self.services.stop_managed_metadata()
        if self._hosted and stopped:
            self.update_automation_controls('停止要求中（通信完了待ち）', True)
        if self._local_run_active or not self._hosted:
            self.stop_button.set_enabled(False)
            _feedback(self.run_status, '停止を要求しました。通信中のGETは完了待ちです')

    def close(self):
        self.closed = True
        self._timer.cancel()
        for task in tuple(self._background_refresh_tasks):
            task.cancel()
        self._background_refresh_tasks.clear()
