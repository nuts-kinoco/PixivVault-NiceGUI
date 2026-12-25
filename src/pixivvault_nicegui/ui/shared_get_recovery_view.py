"""Explicit, local-only acknowledgement of an interrupted shared GET."""
import asyncio
from nicegui import ui

from .view_lifetime import register_view_cleanup
from .management_dialog import managed_dialog
from .network_stop_message import (
    AUTH_RECOVERY, FORBIDDEN_REASON, PROCESS_RATE_STOP_MESSAGE, SAVED_VIEWING, VIEWING_SCOPE,
)

from .action_controls import danger_button, dialog_actions, dialog_card, secondary_button
from ..managed_network_stop_gate import (
    ManagedNetworkGateBusy, ManagedNetworkStopped,
)
from ..managed_network_stop_shared_scope import ManagedUserNetworkStopScope

UNCERTAIN_MESSAGE = ('前の取得の結果が不確かなため、新しい取得を停止しています。'
                     '画面上部の「取得停止の確認・回復」を開き、回復手順を確認してください。')



_UNCLASSIFIED_MESSAGE = '前の通信が停止に該当する応答を受けたか、記録からは確かめられません。時間を置いてから再試行してください。'


def shared_get_scope(services):
    scope = getattr(services, 'managed_network_stop', None)
    scope = getattr(scope, 'shared_owner', scope)
    return scope if type(scope) is ManagedUserNetworkStopScope else None


class SharedGetRecoveryView:
    def __init__(self, scope, recovered_401=None, *, can_check_auth=False, request_policy=None,
                 can_browse=True):
        self.scope = scope
        self.can_browse = can_browse
        self.request_policy = request_policy
        self.closed = self.busy = False
        self.plan = None
        self.client = ui.context.client
        self.recovered_401 = recovered_401
        self._initial_generation = recovered_401.generation if recovered_401 is not None else None
        self.can_check_auth = can_check_auth
        self.on_recovered = None
        self._summary_status = None
        self._summary_generation = None
        self._summary_revision = None
        self._unsubscribe_recovery = None
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None
        with ui.row().classes('items-center'):
            self.summary_reason = ui.label('').props('role=alert data-testid=shared-get-recovery-reason')
            self.entry = secondary_button('取得停止の確認・回復', self.open, testid='shared-get-recovery-open')
            self.busy_reason = ui.label('通信記録を処理中です。処理が終わるまでお待ちください。').classes(
                'pv-subtitle').props('role=status data-testid=shared-get-recovery-busy')
            self.entry.props['aria-describedby'] = self.busy_reason.html_id
        self.summary_reason.set_visibility(False)
        with ui.expansion('詳しい手順').props('data-testid=shared-get-recovery-details') as self.summary_details:
            self.summary = ui.label('').classes('pv-alert-banner').props('data-testid=shared-get-recovery-summary')
        self.summary_details.set_visibility(False)
        self.summary.set_visibility(False)
        with managed_dialog(return_focus=self.entry).props('persistent no-shake data-testid=shared-get-recovery-dialog') as self.dialog:

            self.dialog.on('keydown.esc.stop', self.cancel)
            with dialog_card(size='lg', classes='pv-settings-modal'):
                title = ui.label('中断された通信の確認と片づけ').classes('pv-dialog-title').props(
                    'role=heading aria-level=1 tabindex=-1 data-autofocus')
                self.dialog.props['aria-labelledby'] = title.html_id
                self.action = ui.label('').props('role=status data-testid=shared-get-recovery-action')
                self.action.set_visibility(False)
                with ui.column().classes('w-full gap-0') as self.notice_box:
                    self.notice = ui.label('まだ確認していません。').classes('pv-subtitle').props(
                        'role=status data-testid=shared-get-recovery-notice')
                self.failure_details = ui.expansion('詳しい説明', value=False).classes(
                    'w-full pv-settings-expansion').props(
                    'dense header-class=pv-focus-ring data-testid=shared-get-recovery-failure-details')
                self.failure_details.set_visibility(False)
                self.instructions = ui.label('').classes('pv-subtitle')
                with ui.expansion('詳しい説明', value=False).classes('w-full pv-settings-expansion').props(
                        'dense header-class=pv-focus-ring data-testid=shared-get-recovery-constraints') as self.constraints:
                    ui.label('他のPixivVaultで取得が動いていないことを確認してください。'
                             '記録済みのHTTP 401・403・429によるSTOPは解除しません。'
                             '今回の429の設定待機・再試行や、試行上限による起動中の停止も解除しません。'
                             ).classes('pv-field-hint')
                self.acknowledge = ui.checkbox('他の取得処理が動いていないことと、退避する記録の内容を確認しました',
                    on_change=lambda _: self.sync()).props('dense data-testid=shared-get-recovery-ack').classes('pv-hit28')
                with dialog_actions():
                    self.cancel_button = secondary_button('閉じる', self.cancel, testid='shared-get-recovery-cancel')
                    self.confirm_button = danger_button('中断した記録を退避する（再送なし）', self.recover,
                                                        testid='shared-get-recovery-confirm')
        self.sync()
        if recovered_401 is not None:
            self._unsubscribe_recovery = recovered_401.subscribe(self._recovery_notified)
        self._initial_check = ui.timer(.1, self._initial_inspect, once=True)
        register_view_cleanup(self.client, self.close)

    async def _initial_inspect(self):
        if (self.recovered_401 is not None
                and self._initial_generation != self.recovered_401.generation):
            return
        await self.inspect_summary()

    def _recovery_notified(self, generation, revision):
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._clear_recovered_401, generation, revision)

    def _clear_recovered_401(self, generation, revision):
        if (not self.closed and not self.client.is_deleted and self._summary_status in (401, 403, 429)
                and ((self._summary_revision is not None and revision is not None
                      and self._summary_revision < revision)
                     or (self._summary_revision is None and self._summary_generation < generation))):
            self._summary_status = None
            self.summary.set_text('')
            self.summary.set_visibility(False)
            self.summary_reason.set_visibility(False)
            self.summary_details.set_visibility(False)

    async def inspect_summary(self):
        if self.closed:
            return
        generation = self.recovered_401.generation if self.recovered_401 is not None else None
        status = None
        revision = None
        try:
            plan = await asyncio.to_thread(self.scope.preview_uncertain_get_recovery)
            message = ''
            if plan is not None:
                message = _UNCLASSIFIED_MESSAGE if plan.deferred_status else UNCERTAIN_MESSAGE
        except ManagedNetworkGateBusy:
            return  # A running GET is not evidence of an abandoned intent.
        except Exception as error:
            status = error.status_code if isinstance(error, ManagedNetworkStopped) else None
            revision = getattr(error, 'gate_revision', None)
            can_check = await self._check_auth_availability() if status is not None else False
            message = self.failure_message(error, can_check_auth=can_check)
        if status is not None and self.recovered_401 is not None:
            cleared = self.recovered_401.revision
            if ((revision is not None and cleared is not None and revision < cleared)
                    or (revision is None and generation != self.recovered_401.generation)):
                return
        if not self.closed and not self.client.is_deleted:
            self._summary_status = status
            self._summary_generation = generation
            self._summary_revision = revision
            self.summary.set_text(message)
            self.summary.set_visibility(bool(message))
            reason = {401: '認証エラーで取得停止', 403: 'アクセス拒否で取得停止',
                      429: 'アクセス制限で取得停止'}.get(status, '前の取得結果を確認できません')
            self.summary_reason.set_text(reason + '。' + SAVED_VIEWING if self.can_browse else reason)
            self.summary_reason.set_visibility(bool(message))
            self.summary_details.set_visibility(bool(message))

    def sync(self):
        self.entry.set_enabled(not self.closed and not self.busy)
        self.busy_reason.set_visibility(self.busy)
        has_plan = self.plan is not None
        self.instructions.set_visibility(has_plan)
        self.constraints.set_visibility(has_plan)
        self.acknowledge.set_visibility(has_plan)
        self.confirm_button.set_visibility(has_plan)
        self.acknowledge.set_enabled(not self.closed and not self.busy and has_plan)
        self.confirm_button.set_enabled(not self.closed and not self.busy
                                        and self.plan is not None and bool(self.acknowledge.value))
        self.cancel_button.set_enabled(not self.busy)

    def _can_check_auth(self):
        return self.can_check_auth() if callable(self.can_check_auth) else self.can_check_auth

    async def _check_auth_availability(self):
        try:
            return await asyncio.to_thread(self._can_check_auth)
        except Exception:
            return False

    def refresh_auth_guidance(self):
        if self.closed or self.client.is_deleted:
            return
        self.summary.set_text(self.summary.text.replace(AUTH_RECOVERY, ''))
        self.action.set_text(self.action.text.replace(AUTH_RECOVERY, ''))
        self.notice.set_text(self.notice.text.replace(AUTH_RECOVERY, '').replace(
            '設定で「選択したCookieの認証を確認」を押してください。', '認証確認が可能な画面から回復してください。'))

    def failure_message(self, error, *, can_check_auth=False):
        if isinstance(error, ManagedNetworkStopped):
            reason = {429: 'アクセス制限', 401: '認証エラー', 403: 'アクセス拒否'}.get(error.status_code, '通信エラー')
            message = f'過去のHTTP {error.status_code}（{reason}）によるSTOPが記録されています。この回復では解除できません。'
            viewing = VIEWING_SCOPE if self.can_browse else ''
            if error.status_code == 429:
                message += ('今回の429の設定待機・再試行とは別の永続停止履歴で、再起動しても残ります。'
                            + viewing + '停止履歴・所有情報を削除せず、確認を依頼してください。'
                            '保存元の正式移行が必要な場合は、起動時の「停止履歴を確認」で確認してください。'
                            '正式移行でもSTOPは維持されます。')
            elif error.status_code == 403:
                message += (FORBIDDEN_REASON + viewing + '「取得停止の確認・回復」は状態の確認用です。停止履歴を消さず、ログイン情報とアクセス権の確認を依頼してください。')
            elif error.status_code == 401:
                message += viewing
            if error.status_code in (403, 429) and self.can_check_auth and not can_check_auth:
                message += '「取得停止の確認・回復」で中断した記録の退避が表示されたら、内容を確認して退避してください。'
            if can_check_auth:
                message += AUTH_RECOVERY
            return message
        if isinstance(error, ManagedNetworkGateBusy):
            return '取得処理または別の画面が通信記録を使用中です。処理が終わってから再度確認してください。'
        return '通信記録または所有者を確認できません。回復は実行せず停止を維持します。保存先を変更せず確認を依頼してください。'

    def _show_notice(self, message, stop_code=None, *, can_check_auth=False):
        # A historical stop and a launch-only rate limit have different recovery paths.
        action = {
            429: '以前のアクセス制限は再起動しても解除されません。',
            403: 'アクセス拒否で取得を停止中です。',
            401: '認証エラーによる停止はここでは解除できません。',
        }.get(stop_code, '')
        if action:
            action += AUTH_RECOVERY if can_check_auth else {
                429: '記録を消さずに確認を依頼してください。',
                403: '停止履歴を消さず、ログイン情報とアクセス権の確認を依頼してください。',
                401: 'ログイン情報を確認してください。',
            }[stop_code]
        self.action.set_text(action)
        self.action.set_visibility(bool(action))
        self.failure_details.close()
        self.failure_details.set_visibility(bool(action))
        self.notice_box.set_visibility(not action)
        container = self.failure_details if action else self.notice_box
        if self.notice.parent_slot.parent is not container:
            self.notice.move(container)
        self.notice.set_text(message)

    async def open(self):
        if self.closed:
            return
        if self.busy:
            # The automatic-process dialog can call this while the header entry is disabled.
            self.dialog.open()
            return
        self.plan = None
        self.busy = True
        self.acknowledge.set_value(False)
        self.constraints.close()
        stop_code = None
        can_check = False
        self._show_notice('送信中の記録を確認しています（通信なし）。')
        self.dialog.open()
        self.sync()
        try:
            try:
                # Only an explicit opening with a settings confirmation route
                # can offer this step. A standalone STOP inspector stays read-only.
                options = {'include_stopped': True} if self.can_check_auth else {}
                plan = await asyncio.to_thread(self.scope.preview_uncertain_get_recovery, **options)
                message = '中断された取得の記録はありません。回復操作は不要です。'
                if plan is not None:
                    message = (_UNCLASSIFIED_MESSAGE if plan.deferred_status else
                               '他のPixivVaultで取得が動いていないことを確認してください。')
                    if getattr(plan, 'stop_status', None) in (403, 429):
                        message = '記録を退避しても通信停止は続きます。退避後、待機時間が過ぎてから設定で認証を確認してください。'
                if getattr(self.request_policy, '_rate_stopped', False):
                    message += ' ' + PROCESS_RATE_STOP_MESSAGE
            except Exception as error:
                stop_code = error.status_code if isinstance(error, ManagedNetworkStopped) else None
                can_check = await self._check_auth_availability() if stop_code is not None else False
                plan, message = None, self.failure_message(error, can_check_auth=can_check)
            if not self.closed:
                self.plan = plan
                if plan is not None:
                    observed = getattr(plan, 'observed_status', None)
                    outcome = f'HTTP {observed} の応答が記録されています。' if observed else '前の送信結果は不明なままです。'
                    self.instructions.set_text(outcome + '記録を退避しても、取得停止の解除や自動再送は行いません。')
                self._show_notice(message, stop_code, can_check_auth=can_check)
        finally:
            self.busy = False
            if not self.closed:
                self.sync()

    async def recover(self):
        if self.closed or self.busy or self.plan is None or not self.acknowledge.value:
            return
        plan = self.plan
        self.busy = True
        self.sync()
        recovered = False
        stop_code = None
        can_check = False
        try:
            await asyncio.to_thread(self.scope.recover_uncertain_get, plan, confirmed=True)
            recovered = True
            if getattr(plan, 'stop_status', None) in (401, 403, 429):
                message = ('送信中の記録を退避しました。認証エラーによる停止は続いています。'
                           if plan.stop_status == 401 else
                           '送信中の記録を退避しました。通信停止は続いています。待機時間が過ぎてから、')
                if await self._check_auth_availability():
                    message += '設定で「選択したCookieの認証を確認」を押してください。'
                else:
                    message += '認証確認が可能な画面から回復してください。'
                message += '設定が反映されない場合は、アプリを起動し直してください。'
            else:
                message = '送信中の記録を退避しました。自動再送はしていません。'
                if getattr(self.request_policy, '_rate_stopped', False):
                    message += PROCESS_RATE_STOP_MESSAGE + '再起動後、必要な取得は手動で行ってください。'
                elif getattr(plan, 'deferred_status', None):
                    message += _UNCLASSIFIED_MESSAGE
                else:
                    message += '取得できる状態を確認してから、元の画面で手動でやり直してください。'
        except Exception as error:
            stop_code = error.status_code if isinstance(error, ManagedNetworkStopped) else None
            can_check = await self._check_auth_availability() if stop_code is not None else False
            message = self.failure_message(error, can_check_auth=can_check)
        finally:
            self.busy = False
            if not self.closed:
                self.plan = None
                self.acknowledge.set_value(False)
                self.sync()
        if not self.closed:
            self._show_notice(message, stop_code, can_check_auth=can_check)
            await self.inspect_summary()
        if recovered and self.on_recovered is not None:
            await self.on_recovered(self.scope)

    def cancel(self):
        if self.busy:
            return
        self.plan = None
        self.acknowledge.set_value(False)
        self.dialog.close()
        self.sync()

    def close(self):
        self.closed = True
        self.plan = None
        self._initial_check.cancel()
        if self._unsubscribe_recovery is not None:
            self._unsubscribe_recovery()
            self._unsubscribe_recovery = None
        self.dialog.close()
