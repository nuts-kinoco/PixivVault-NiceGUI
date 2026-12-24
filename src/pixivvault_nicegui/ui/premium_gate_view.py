"""Borrow activation, local unlock, and bounded premium verification."""
import asyncio
import math
from pathlib import Path
from nicegui import ui

from .view_lifetime import register_view_cleanup
from .management_dialog import managed_dialog
from .action_controls import dialog_actions, dialog_card, notify_action, outlined_input, primary_button, secondary_button
from ..external_vault import VaultError, VAULT_INTEGRITY_ERRORS
from ..premium_gate import ATTEMPT_STATE_UNAVAILABLE, PremiumDisableUnconfirmed
from ..premium_uid_file import DEFAULT_UID_PATH, read_uid_file, uid_text_errors, apply_uid_file
from ..premium_read import BORROW_STATE_ERROR, borrow_wait_message, unavailable_message

SETUP_REQUIREMENTS = '初期設定には、Shaft 署名キーと UID 一覧の両方が必要です。'
OFF_SAVE_UNCONFIRMED = '次回も OFF にする設定を保存できませんでした。'
DISCONNECT_UNCONFIRMED = '借用接続の終了を確認できませんでした。'
ON_CONFIRMED = '借用プレミアムを有効化できました。'
VERIFYING = '確認中…'
CURRENTLY_OFF = '借用プレミアムの現在の設定は OFF です。'
CURRENT_SETTING_UNCONFIRMED = '借用プレミアムの現在の設定を確認できませんでした。'
ON_CONNECTION_UNCONFIRMED = '借用プレミアムの設定は ON ですが、借用接続の準備を確認できませんでした。'
WAIT_READY = '待機時間が終わりました。もう一度「有効にする」を押してください。'
NOTICE_WAIT_READY = '待機時間が終わりました。もう一度「API切り替え」を操作してください。'
WAIT_UNKNOWN = '待機時間を確認できません。しばらくしてからもう一度操作してください。'
PROMPT_UNAVAILABLE = '新しい確認を開始できませんでした。別の画面で確認中の場合は、そちらを完了してください。'
PROMPT_FAILED = '借用プレミアムの確認を開始できませんでした。もう一度操作してください。'
ACTIVATION_FAILED = '借用プレミアムの確認を完了できませんでした。'

def verification_error_message(code, diagnostic=None):
    if code in ('pixiv-network-stopped','borrow-stop-unverified','socket-shutdown-unverified',
                'oauth-review-required','pixiv-outcome-uncertain','shared-stop-migration-required'):
        if diagnostic == 'http-429':
            return 'HTTP 429 の応答を受信し、停止中のため確認できません'
        return '停止中のため確認できません'
    if code in ('rate-limited','payout-limit','backoff','account-cooldown','borrowed-rate-limited',
                'borrow-accounts-cooling-down','busy','pixiv-network-busy'):
        labels = {'rate-limited': '払い出し制限', 'payout-limit': '払い出し回数の上限',
                  'backoff': '更新の待機中', 'account-cooldown': 'アカウントの待機中',
                  'borrowed-rate-limited': '借用通信の制限', 'borrow-accounts-cooling-down': '借用アカウントの待機中',
                  'busy': '別の処理が実行中', 'pixiv-network-busy': '通信処理が実行中'}
        prior_429 = isinstance(diagnostic, str) and diagnostic.endswith('-after-429')
        if prior_429:
            diagnostic = diagnostic[:-10]
        detail = {'not-sent': '送信前に停止', 'sent-no-response': '送信後に応答なし'}.get(diagnostic)
        if isinstance(diagnostic, str) and diagnostic.startswith('http-') and diagnostic[5:].isdigit():
            detail = 'HTTP ' + diagnostic[5:] + ' の応答を受信'
        if prior_429:
            detail = (detail or '') + '。その前に HTTP 429 を受信'
        return (labels[code] + 'のため確認できません。' + (detail or '通信状況は不明') + '。'
                'しばらく待ってからもう一度試してください。')
    if code=='payout-auth-rejected':
        return unavailable_message(code)
    if code=='not-premium':
        return '借用アカウントがプレミアムではないため有効化できません。'
    if code=='premium-evidence-unavailable':
        return 'プレミアムを確認できませんでした。'
    if code in ('premium-probe-unverified','premium-read-rejected'):
        return 'プレミアム検索の結果を確認できなかったため有効化できません。'
    if code in ('transport-failed','transport-unavailable','payout-failed','search-failed','oauth-failed',
                'invalid-grant','expired-payout','short-payout','invalid-payout','invalid-response',
                'token-unavailable','read-deadline','refresh-token-rejected'):
        return '通信できないため確認できませんでした。接続状態を確認してもう一度試してください。'
    return vault_unlock_error_message(code)

def vault_unlock_error_message(code):
    if code == ATTEMPT_STATE_UNAVAILABLE:
        return '借用の試行記録を確認できません。保存先を読み取れる状態にしてから、もう一度操作してください。'
    if code in ('premium-verifier-unconfigured','vault-key-unconfigured','oauth-profile-unconfigured'):
        return unavailable_message(code)
    if code == 'premium-vault-password-rejected':
        return '以前のパスワードが違います。'
    if code == 'premium-legacy-unlock-required':
        return '以前に設定したパスワードを入力してください。'
    if code == 'premium-material-stale':
        return '上のトグルを ON にしてパスワードを入力してください。'
    if code in ('vault-state-unavailable', 'premium-restore-unconfirmed'):
        return unavailable_message('vault-state-unavailable')
    if code in VAULT_INTEGRITY_ERRORS or code in (
            'premium-recovery-failed', 'vault-permission-denied', 'vault-io-error'):
        return BORROW_STATE_ERROR
    if code in ('unlock-failed','premium-password-rejected'):
        return 'パスワードが一致しません。入力を確認して、もう一度試してください。'
    return borrow_wait_message(code)

def dialog_error_message(code):
    """In-dialog wording; the original says the password is wrong (gui.py:947)."""
    if code in ('premium-password-rejected','unlock-failed'):
        return 'パスワードが違います。入力を確認して、もう一度試してください。'
    return vault_unlock_error_message(code) or ''

class PremiumGateDialog:
    def __init__(self,gate,*,on_change=None, default_uid_path=DEFAULT_UID_PATH):
        self.gate=gate;self.on_change=on_change;self.closed=False
        self.client=ui.context.client
        self._wait_task=None;self._notice_wait_task=None
        self._setup_mode=False
        self._prompt_epoch=None
        self.clear_button=None
        self.clear_dialog=None
        self.default_uid_path=default_uid_path;self._uids=[];self._pick_epoch=0;self._uid_error=False
        with managed_dialog().props('persistent no-shake data-testid=premium-activation-dialog') as self.password_dialog:
            self.password_dialog.on('keydown.esc.stop', self.cancel_password_prompt)
            self.password_dialog.on('hide', self._stop_wait_timer)
            with dialog_card(classes='pv-settings-modal'):
                title = ui.label('借用プレミアムをONにする').classes('pv-dialog-title').props('role=heading aria-level=1')
                self.password_dialog.props['aria-labelledby'] = title.html_id
                with ui.column().classes('w-full gap-1'):
                    with ui.column().classes('w-full') as self.password_slot:
                        self.password=None
                        self._reset_password()
                    self.dialog_progress=ui.label('').classes('pv-field-hint').props(
                        'role=status data-testid=premium-dialog-progress')
                    self.dialog_error=ui.label('').classes('pv-alert-banner').props('role=alert data-testid=premium-dialog-error')
                with ui.column().classes('w-full gap-2') as self.legacy_box:
                    ui.label('以前に設定したパスワードを入力してください。').classes('pv-subtitle')
                    with ui.column().classes('w-full') as self.legacy_slot:
                        self.legacy=None  # the input exists only while it is needed
                self.legacy_box.set_visibility(False)
                with ui.column().classes('w-full gap-2 pv-premium-setup') as self.main_box:
                    self.setup_note = ui.label(SETUP_REQUIREMENTS).classes('pv-subtitle').props('data-testid=premium-setup-guidance')
                    self.setup_note.set_visibility(False)
                    with ui.column().classes('w-full') as self.secret_slot:
                        self.secret=None
                        self._reset_secret()
                    self.uid_upload=ui.upload(on_upload=self.pick_uid_file,on_rejected=self.reject_uid_file,
                        multiple=False,max_file_size=65536,auto_upload=True,label='UID\u4e00\u89a7 txt \u3092\u9078\u629e').props('accept=.txt data-testid=premium-uid-upload').classes('pv-compact-upload')
                    self.uid_upload.on('vnode-mounted', js_handler='''({el}) => {
                        const namePicker = () => {
                            const input = el.querySelector('input[type=file]');
                            input?.setAttribute('aria-label', 'UID一覧ファイル');
                            input?.closest('[role=button], button')?.setAttribute('aria-label', 'UID一覧のテキストファイルを選ぶ');
                        };
                        namePicker();
                        // QUploader recreates the picker after an upload.
                        new MutationObserver(namePicker).observe(el, {childList:true, subtree:true});
                    }''')
                    self.uid_notice=ui.label('').classes('pv-field-hint pv-compact-status').props('role=status data-testid=premium-uid-count')
                    self.remember=ui.checkbox('この端末に保存して、次回から入力しない',value=True).props(
                        'dense data-testid=premium-remember-key')
                with dialog_actions():
                    secondary_button('キャンセル', self.cancel_password_prompt)
                    self.confirm_button=primary_button('有効にする', lambda:self.password_dialog.submit(True), testid='premium-password-confirm')
        message = vault_unlock_error_message(gate.status().get('error'))
        self.notice=ui.label(message or '').props('role=status data-testid=premium-permission-status')
        register_view_cleanup(ui.context.client, self.close)

    def sync_success_notice(self, status):
        """Retire just the previous success notice when the observed state changes."""
        if self.closed:return
        if self.clear_button is not None:
            try:saved=self.gate.has_saved_material()
            except Exception:saved=False
            self.clear_button.set_visibility(saved)
            self.clear_button.set_enabled(not (status.get('verifying') or self.verification_requested))
        if status.get('verifying'):
            self.notice.set_text(VERIFYING)
            return
        if self.notice.text==VERIFYING and self._prompt_epoch is None:self.notice.set_text('')
        if self.notice.text != ON_CONFIRMED:return
        enabled = status.get('enabled')
        if enabled is not True:
            self.notice.set_text(CURRENTLY_OFF if enabled is False else CURRENT_SETTING_UNCONFIRMED)

    def add_clear_saved_control(self):
        with managed_dialog() as self.clear_dialog, dialog_card(classes='pv-settings-modal'):
            title=ui.label('保存した解錠情報を削除しますか？').classes('pv-dialog-title')
            self.clear_dialog.props['aria-labelledby']=title.html_id
            with dialog_actions():
                secondary_button('キャンセル',lambda:self.clear_dialog.submit(False))
                primary_button('削除',lambda:self.clear_dialog.submit(True),testid='premium-clear-saved-confirm')
        self.clear_button=secondary_button('保存した解錠情報を削除',self.request_clear_saved_material,
                                           testid='premium-clear-saved-key').props('dense')

    @property
    def verification_requested(self):
        return self._prompt_epoch is not None and self.notice.text == VERIFYING

    def _show_verifying(self):
        self.notice.set_text(VERIFYING)
        if self.clear_button is not None:self.clear_button.set_enabled(False)
        if self.on_change:self.on_change()

    async def request_clear_saved_material(self):
        if self.closed or self.verification_requested or self.gate.status().get('verifying'):return
        if not await self.clear_dialog or self.closed:return
        try:
            await asyncio.to_thread(self.gate.clear_saved_material)
        except Exception:
            message='保存した解錠情報を削除できませんでした。'
        else:
            message='保存した解錠情報を削除しました。'
        if not self.closed:
            self.notice.set_text(message)
            self.sync_success_notice(self.gate.status())
            if self.on_change:self.on_change()

    async def request_disable(self):
        if self.closed:return
        self._stop_notice_wait_timer()
        try:
            await asyncio.to_thread(self.gate.disable)
        except PremiumDisableUnconfirmed as error:
            message = DISCONNECT_UNCONFIRMED
            if not error.settings_saved:
                message = OFF_SAVE_UNCONFIRMED + message
        except Exception:
            message = OFF_SAVE_UNCONFIRMED
        else:
            message = ''
        if not self.closed:
            self.notice.set_text(message)
            if self.on_change:self.on_change()

    def _stop_wait_timer(self, event=None):
        if self._wait_task is not None:
            self._wait_task.cancel()
            self._wait_task=None
    def _start_wait_timer(self, base):
        self._stop_wait_timer()
        self._set_dialog_error(base or '利用できるまで待機しています。')
        async def update():
            try:
                while not self.closed:
                    try:
                        state=self.gate.status()
                    except Exception:
                        self._set_dialog_error(base or WAIT_UNKNOWN)
                        return
                    if state.get('error') == ATTEMPT_STATE_UNAVAILABLE:
                        self._set_dialog_error(vault_unlock_error_message(ATTEMPT_STATE_UNAVAILABLE))
                        return
                    remaining=state['retry_after']
                    if remaining<=0:
                        self._set_dialog_error(base or WAIT_READY)
                        return
                    suffix=f' あと{math.ceil(remaining)}秒待ってください。'
                    self._set_dialog_error(base+suffix if base else suffix.strip())
                    await asyncio.sleep(min(1, remaining))
            finally:
                if self._wait_task is asyncio.current_task():self._wait_task=None
        self._wait_task=asyncio.create_task(update())
    def _set_dialog_error(self,text):
        self.dialog_error.set_text(text)
        self.setup_note.set_visibility(self._setup_mode and text != SETUP_REQUIREMENTS)
    def _stop_notice_wait_timer(self):
        if self._notice_wait_task is not None:
            self._notice_wait_task.cancel()
            self._notice_wait_task=None
    def _start_notice_wait_timer(self, base, *, initial=False):
        self._stop_notice_wait_timer()
        self.notice.set_text(base)
        async def update():
            try:
                while not self.closed:
                    try:
                        state=self.gate.status()
                    except Exception:
                        self.notice.set_text(base or WAIT_UNKNOWN)
                        return
                    if state.get('error') == ATTEMPT_STATE_UNAVAILABLE:
                        self.notice.set_text(vault_unlock_error_message(ATTEMPT_STATE_UNAVAILABLE))
                        return
                    remaining=state['retry_after']
                    if remaining<=0:
                        self.notice.set_text(NOTICE_WAIT_READY if initial else base)
                        return
                    seconds=math.ceil(remaining)
                    text=(f'{base}（あと{seconds}秒）。' if initial
                          else f'{base} あと{seconds}秒待ってください。')
                    self.notice.set_text(text)
                    await asyncio.sleep(min(1, remaining))
            finally:
                if self._notice_wait_task is asyncio.current_task():self._notice_wait_task=None
        self._notice_wait_task=asyncio.create_task(update())
    async def _wait_password(self):
        """Wait for submit() WITHOUT closing the dialog (awaiting it would close it).

        True/False is the user's confirm/cancel; a closed or deleted dialog is a cancel.
        """
        dialog=self.password_dialog
        if self.closed:return False
        dialog._result=None;dialog.submitted.clear()
        if not dialog.value:dialog.open()
        await dialog.submitted.wait()
        result=dialog._result;dialog._result=None
        return result is True and not self.closed
    def _close_password_dialog(self):
        self._stop_wait_timer()
        if not self.closed:self.password_dialog.close()
    def cancel_password_prompt(self):
        if not self.closed and self.confirm_button.enabled:
            self._stop_wait_timer()
            self.password_dialog.submit(False)
    def _reset_password(self):
        # QDialog unmount can restore QInput's last inputValue on the client
        # after set_value('') was sent. A new element ID cannot inherit that
        # old client model, even when the server value was already empty.
        if self.password is not None:
            self.password.set_value('')
        self.password_slot.clear()
        with self.password_slot:
            self.password=outlined_input('パスワード',password=True).props(
                'autofocus data-autofocus autocomplete=off '
                'data-testid=premium-activation-password').classes('w-full pv-management-input')
            self.password.on('keydown.enter',lambda:self.password_dialog.submit(True))
    def _reset_secret(self, *, setup=False):
        # Same reason as _reset_password: a fresh element ID per popup so the
        # browser cannot restore the previously typed signing key.
        if self.secret is not None:
            self.secret.set_value('')
        self.secret_slot.clear()
        with self.secret_slot:
            label = 'Shaft 署名キー（初期設定）' if setup else 'Shaft 署名キー（変更するときだけ入力）'
            self.secret=outlined_input(label,password=True).props(
                'autocomplete=off data-testid=premium-secret').classes('w-full pv-management-input')
            if not setup:
                ui.label('空欄のままで、保存済みの鍵を使います。').classes('pv-field-hint').props(
                    'data-testid=premium-optional-hint')
    def _reset_legacy(self,create=False):
        if self.legacy is not None:
            self.legacy.set_value('')
        self.legacy=None
        self.legacy_slot.clear()
        if not create:return
        with self.legacy_slot:
            self.legacy=outlined_input('以前のパスワード',password=True).props(
                'autofocus autocomplete=off data-testid=premium-vault-password').classes('w-full pv-management-input')
            self.legacy.on('keydown.enter',lambda:self.password_dialog.submit(True))
    def _show_legacy(self,visible):
        self._reset_legacy(create=visible)
        self.password_slot.set_visibility(not visible)
        self.main_box.set_visibility(not visible)
        self.legacy_box.set_visibility(visible)
    def _set_uid_notice(self,text,*,error=False):
        self.uid_notice.set_text(text)
        if error:self.uid_notice.classes(add='text-negative')
        else:self.uid_notice.classes(remove='text-negative')
    def _clear_uids(self):
        self._pick_epoch+=1;self._uids=[];self._uid_error=False
        self._set_uid_notice('UID一覧: 未読み込み（変更しません）')
    def _load_uid_bytes(self,payload):
        """Take a UID list from a picked file.

        A bad list shows EVERY problem line (line numbers only) in the dialog and
        leaves the list loaded before it untouched, as the original does.
        """
        try:
            if not isinstance(payload,bytes) or len(payload)>65536:raise ValueError()
            uids,errors=uid_text_errors(payload.decode('utf-8-sig'))
        except (ValueError,UnicodeError):
            self._uid_error=True
            self._set_uid_notice('ファイルを読めませんでした（UTF-8のテキストにしてください）。',error=True);return False
        if errors:
            self._uid_error=True
            self._set_uid_notice(' '.join(errors),error=True);return False
        self._uids=uids;self._uid_error=False
        self._set_uid_notice(f'UID一覧: {len(uids)}件を読み込みました（有効にすると保存されます）')
        return True
    def reject_uid_file(self,event=None):
        self._uid_error=True;self._set_uid_notice('UID一覧の txt を読み込めません。',error=True)
    async def pick_uid_file(self,event):
        self._pick_epoch+=1;epoch=self._pick_epoch
        try:
            file=event.file
            if not str(file.name).lower().endswith('.txt'):raise ValueError()
            payload=await file.read()
        except Exception:
            if not self.closed and epoch==self._pick_epoch:self.reject_uid_file()
            return
        if not self.closed and epoch==self._pick_epoch:self._load_uid_bytes(payload)
    def _load_default_uids(self):
        """The fixed UID file is the authority whenever it exists (original gui.py:859).

        Absent: nothing is loaded and the saved UIDs stay. Unreadable or invalid: every
        problem is shown, nothing is loaded and the saved UIDs are never overwritten.
        """
        self._clear_uids()
        state,uids,errors=read_uid_file(self.default_uid_path)
        if state=='ok':
            self._uids=uids
            self._set_uid_notice(f'UID一覧: {len(uids)}件を自動読み込みしました（{Path(self.default_uid_path).name}）')
        elif state=='error':
            self._uid_error=True;self._set_uid_notice(' '.join(errors),error=True)
    def reflect_uid_file_at_startup(self):
        """At application start an opened vault takes the file's list (original). Never raises."""
        try:
            if self.closed or not self.default_uid_path or not self.gate.status()['enabled']:return 'skipped'
            return apply_uid_file(self.gate.vault,self.default_uid_path)
        except Exception:return 'failed'

    def _finish_activation(self):
        if self.closed:return
        if self.gate.status().get('enabled') is True:
            self.gate.vault.start_keeper()
        try:
            enabled=self.gate.status().get('enabled')
        except Exception:
            enabled=None
        if self.closed:return
        if enabled is True:
            self.notice.set_text(ON_CONFIRMED)
            with self.client:notify_action(ON_CONFIRMED,type='positive')
        else:
            self.notice.set_text(CURRENTLY_OFF if enabled is False else CURRENT_SETTING_UNCONFIRMED)

    async def request_enable(self):
        if self.closed:
            return
        try:
            epoch=self.gate.begin_prompt()
        except Exception:
            self.notice.set_text(PROMPT_FAILED)
            return
        if epoch is None:
            if self.notice.text != VERIFYING:
                self.notice.set_text(PROMPT_UNAVAILABLE)
            return
        self._prompt_epoch=epoch
        self._stop_notice_wait_timer()
        self.notice.set_text('')
        password='';legacy_password='';keeper_step=False;failure=ACTIVATION_FAILED
        try:
            state=self.gate.status()
            if state.get('error') == ATTEMPT_STATE_UNAVAILABLE:
                self.notice.set_text(vault_unlock_error_message(ATTEMPT_STATE_UNAVAILABLE))
                return
            if state['retry_after']>0:
                self._start_notice_wait_timer('しばらく待ってから操作してください', initial=True)
                return
            vault = getattr(self.gate, 'vault', None)
            vault_state = vault.status() if vault is not None else {}
            if state.get('error') in ('premium-verifier-unconfigured','vault-key-unconfigured'):
                self.notice.set_text(vault_unlock_error_message(state['error']))
                return
            saved=await asyncio.to_thread(self.gate.prepare_saved_material,expected_epoch=epoch) if self.gate.has_saved_material() else False
            if self.closed:return
            if saved:
                self._show_verifying()
                await asyncio.to_thread(self.gate.verify_activation,epoch,True,'','',uid_path=self.default_uid_path)
                keeper_step=True
                self._finish_activation()
                return
            setup = not vault_state.get('initialized', True) and not vault_state.get('inspection_error')
            self._setup_mode = setup
            self._show_legacy(False);self._reset_password();self._reset_secret(setup=setup);self._set_dialog_error('')
            self.remember.set_value(True)
            # The fixed UID file is read every time the popup opens (original).
            self._load_default_uids()
            if setup and not self._uids and not self._uid_error:
                self._set_uid_notice('UID一覧: 未読み込み（初期設定に必要です）')
            while True:
                if not await self._wait_password():return
                self._stop_wait_timer();self._set_dialog_error('')
                # Activation passwords are exact strings, including whitespace.
                password=str(self.password.value or '')
                failure='パスワードの確認を完了できませんでした。'
                self.dialog_progress.set_text('パスワードを確認しています。お待ちください。')
                self.confirm_button.disable()
                try:
                    await asyncio.to_thread(self.gate.authenticate,password,expected_epoch=epoch)
                except VaultError as error:
                    if self.closed:return
                    code=getattr(error,'code',None)
                    if code=='premium-password-wait':
                        # Typed but not tried: keep it and let the user press again.
                        self._start_wait_timer('');continue
                    if code=='premium-password-rejected':
                        self._reset_password()
                        self._start_wait_timer(dialog_error_message(code));continue
                    raise
                finally:
                    password=''
                    if not self.closed:
                        self.dialog_progress.set_text('')
                        self.confirm_button.enable()
                if not self.gate.vault.status()['initialized'] and (not str(self.secret.value or '').strip() or not self._uids):
                    # The password itself was right; keep the dialog and everything typed.
                    self._set_dialog_error(SETUP_REQUIREMENTS);continue
                break
            # The password was accepted: take the remaining inputs and leave the dialog.
            self._reset_password()
            # The original strips the signing key before saving it (gui.py:989).
            secret=str(self.secret.value or '').strip();self._reset_secret()
            remember=bool(self.remember.value)
            uid_list=list(self._uids);uid_text='\n'.join(map(str,uid_list));self._clear_uids()
            self._close_password_dialog()
            vault_status=self.gate.vault.status()
            if (self.gate.status().get('error')=='premium-legacy-unlock-required'
                    and vault_status['initialized'] and not vault_status['open']):
                # The vault was protected with a different (earlier) password.
                self._show_legacy(True)
                accepted=await self._wait_password()
                legacy_password=str(self.legacy.value or '');self._reset_legacy()
                self._show_legacy(False)
                if not accepted or self.closed:return
                self._close_password_dialog()
                failure='以前のパスワードの確認を完了できませんでした。'
                self.notice.set_text('以前のパスワードを確認しています。')
                await asyncio.to_thread(self.gate.unlock_legacy,legacy_password,expected_epoch=epoch)
                legacy_password=''
            if not self.gate.vault.status()['initialized'] and (not secret or not uid_text):
                self.notice.set_text(SETUP_REQUIREMENTS)
                return
            if self.closed:return
            failure=ACTIVATION_FAILED
            self._show_verifying()
            await asyncio.to_thread(self.gate.verify_activation,epoch,remember,uid_text,secret)
            secret=uid_text=''
            failure='借用接続の準備を確認できませんでした。'
            self.notice.set_text('借用接続を準備しています。')
            keeper_step=True
            self._finish_activation()
        except asyncio.CancelledError:
            self.gate.cancel_prompt(epoch)
            raise
        except Exception as error:
            if self.closed:return
            code=getattr(error,'code',None) if isinstance(error,VaultError) else None
            message=verification_error_message(code, getattr(error,'premium_diagnostic',None)) or failure
            self.notice.set_text(message)
            try:
                state=self.gate.status()
            except Exception:
                state={}
            if keeper_step and state.get('enabled'):
                message=ON_CONNECTION_UNCONFIRMED
                self.notice.set_text(message)
            if state.get('retry_after',0)>0:self._start_notice_wait_timer(message)
        finally:
            password=legacy_password='';secret=uid_text=''
            if not self.closed:
                self._close_password_dialog();self._set_dialog_error('');self.dialog_progress.set_text('')
                self._show_legacy(False);self._clear_uids();self._reset_password();self._reset_legacy();self._reset_secret()
            self._prompt_epoch=None
            self.gate.end_prompt()
            if not self.closed:
                if self.clear_button is not None:
                    self.sync_success_notice(self.gate.status())
                if self.on_change:self.on_change()
    def close(self):
        if self.closed:return
        self._stop_wait_timer()
        self._stop_notice_wait_timer()
        self.closed=True;self.password.set_value('');self.secret.set_value('')
        if self._prompt_epoch is not None:self.gate.cancel_prompt(self._prompt_epoch)
        if self.legacy is not None:self.legacy.set_value('')
        self._clear_uids()
        self.password_dialog.submit(False)
        if self.clear_dialog is not None:self.clear_dialog.submit(False)
