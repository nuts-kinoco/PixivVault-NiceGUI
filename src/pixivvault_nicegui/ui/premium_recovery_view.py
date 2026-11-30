"""Recovery from an unconfirmed Pixiv result, reachable from the borrow popup and Settings.

The unconfirmed state (oauth_send_pending) used to be left only through the removed
"Shaft連携" tab. These are the same explicit, local, password-checked operations:
re-read the saved state, restore a recorded update result, and update the account.
"""
import asyncio
from nicegui import ui
from .action_controls import outlined_input, secondary_button
from ..external_vault import VaultError, VAULT_INTEGRITY_ERRORS


class PremiumRecoveryPanel:
    def __init__(self, vault, *, gate=None, on_change=None):
        self.vault = vault
        self.gate = gate
        self.on_change = on_change
        self.busy = False
        self.closed = False
        self.saved_pending = False
        with ui.column().classes('w-full gap-2').props('data-testid=premium-recovery') as self.root:
            self.guide = ui.label('').classes('pv-subtitle').props('role=status data-testid=premium-recovery-guide')
            self.password = outlined_input('保管庫のパスワード', password=True).classes('w-full').props(
                'autocomplete=off input-class=pv-focus-ring data-testid=premium-recovery-password')
            with ui.row().classes('pv-toolbar pv-compact-toolbar'):
                self.reopen_button = secondary_button(
                    '保存済み状態を再確認（通信なし）', lambda: self.action('reopen_saved'), testid='premium-recovery-reopen', outline=True)
                self.recover_button = secondary_button(
                    '記録済み更新結果を復元（通信なし）', lambda: self.action('recover_known'), testid='premium-recovery-recover', outline=True)
                self.refresh_button = secondary_button(
                    'アカウントを更新', lambda: self.action('refresh'), testid='premium-recovery-refresh', outline=True)
            with ui.column().classes('w-full gap-1') as self.discard_controls:
                self.discard_confirmation = ui.checkbox(
                    '復元できない更新を破棄し、次に必要になったときに取り直すことを確認しました',
                    on_change=lambda _: self.render()).props('data-testid=premium-recovery-confirm-discard')
                self.discard_button = secondary_button(
                    '未確認の更新を破棄して、取り直す', lambda: self.action('discard_unconfirmed'),
                    testid='premium-recovery-discard', outline=True)
            self.result = ui.label('').classes('pv-subtitle pv-compact-status').props('role=status data-testid=premium-recovery-result')
        try:
            ui.context.client.on_delete(self.close)
        except Exception:
            pass
        self.render()

    def close(self):
        self.closed = True

    def unconfirmed(self):
        try:
            return bool(self.vault.status().get('oauth_review_required'))
        except Exception:
            return False

    def render(self):
        """Buttons follow the vault state; the original disabled the update while unconfirmed."""
        if self.closed:
            return
        try:
            state = self.vault.status()
        except Exception:
            state = {}
        review = bool(state.get('oauth_review_required'))
        opened = bool(state.get('open'))
        available = bool(state.get('initialized') and not state.get('socket_shutdown_unverified')
                         and not state.get('inspection_error') and not state.get('closed'))
        self.guide.set_text(
            '保管庫がロック中のため、更新結果を確認できません。' if not opened else
            '更新結果が未確認のため、借用の通信を止めています。記録から復元できない場合は、未確認の更新を破棄できます。'
            if review else '未確認の更新結果はありません。必要なときだけアカウントを更新できます。')
        idle = available and not self.busy and not state.get('busy')
        self.reopen_button.set_enabled(idle)
        self.recover_button.set_enabled(idle and (review or (not opened and self.saved_pending)))
        self.refresh_button.set_enabled(idle and opened and not review)
        may_discard = available and (review or not opened)
        self.discard_controls.set_visibility(may_discard)
        self.discard_confirmation.set_enabled(idle and may_discard)
        self.discard_button.set_enabled(idle and may_discard and bool(self.discard_confirmation.value))

    async def action(self, kind):
        if self.closed or self.busy:
            return
        password = str(self.password.value or '')
        self.password.set_value('')
        if kind == 'discard_unconfirmed' and not self.discard_confirmation.value:
            self.result.set_text('破棄するには、確認欄にチェックを入れてください。')
            return
        if kind in ('reopen_saved', 'recover_known', 'discard_unconfirmed') and not password:
            self.result.set_text('保管庫のパスワードを入力してください。')
            return
        self.busy = True
        self.render()
        self.result.set_text('処理中…')
        error = None
        review = None
        discarded = 0
        try:
            if kind == 'reopen_saved':
                review = await asyncio.to_thread(self.vault.reopen_saved_state, password)
            elif kind == 'recover_known':
                review = await asyncio.to_thread(self.vault.recover_known_result, password)
            elif kind == 'discard_unconfirmed':
                self.discard_confirmation.set_value(False)
                discarded = await asyncio.to_thread(self.vault.discard_unconfirmed_updates, password)
            elif kind == 'refresh':
                await asyncio.to_thread(self.vault.refresh)
            else:
                raise ValueError('invalid action')
        except Exception as exc:
            error = (exc.code if isinstance(exc, VaultError) else
                     'vault-permission-denied' if isinstance(exc, PermissionError) else
                     'vault-io-error' if isinstance(exc, OSError) else 'operation-failed')
            if error in VAULT_INTEGRITY_ERRORS and self.gate is not None:
                try:
                    await asyncio.to_thread(self.gate.disable)
                except Exception:
                    pass
        finally:
            password = ''
            if error is None and kind in ('reopen_saved', 'recover_known', 'discard_unconfirmed'):
                self.saved_pending = bool(review)
            elif error == 'known-result-available':
                self.saved_pending = True
            await asyncio.to_thread(self._settle, kind)
            self.busy = False
            if not self.closed:
                self.render()
        if self.closed:
            return
        from .premium_gate_view import vault_unlock_error_message  # lazy: avoids an import cycle
        if error:
            if kind == 'recover_known' and error == 'known-result-unavailable':
                text = '検証済みの記録がないため復元できません。停止と履歴を維持しています。'
            elif error == 'known-result-available':
                text = '検証済みの更新結果があります。「記録済み更新結果を復元（通信なし）」を押してください。'
            else:
                text = vault_unlock_error_message(error) or '操作を完了できませんでした。'
            self.result.set_text(text)
        elif kind == 'reopen_saved':
            self.result.set_text('保存済み状態を読み直しました。通信や自動更新は開始していません。' + (
                '保存済みの更新結果は未確認のままです。' if review else
                '未確認の更新はありません。借用を再開するには、借用プレミアムを一度OFFにして、もう一度ONにしてください。'))
        elif kind == 'recover_known':
            self.result.set_text('記録済みの更新結果を復元しました。通信・自動更新は開始していません。共通STOPは解除していません。'
                                 + ('' if review else '借用を再開するには、借用プレミアムを一度OFFにして、もう一度ONにしてください。'))
        elif kind == 'discard_unconfirmed':
            self.result.set_text(
                f'未確認の更新を {discarded} 件破棄しました。以前の世代と記録を保存しています。'
                '取り直しは借用を再開してから行います。この操作による通信はありません。取得停止は維持しています。'
                if discarded else '保存済み状態を確認しました。未確認の更新はありません。')
        else:
            self.result.set_text('アカウントを更新しました。')
        if self.on_change:
            self.on_change()

    def _settle(self, kind):
        """Keep the vault in the state the permission says (blocking; runs in a thread)."""
        if self.gate is None:
            return
        try:
            enabled = self.gate.status()['enabled']
            opened = self.vault.status()['open']
            if enabled and not opened:
                # reopen/recover lock first; a failed password must not leave ON with a locked vault.
                self.gate.restore_vault()
            elif not enabled and opened and kind != 'refresh':
                self.vault.lock()  # OFF means locked
        except Exception:
            pass
