"""S01/S04 native startup profile controls; local picker/auth are injected.

Embed ``build()`` in the existing PreferencesView card, or call ``open()``
from the first-run settings button. The application owns live activation.
"""
from __future__ import annotations

import asyncio
import inspect
import sqlite3
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from threading import Event

from nicegui import background_tasks, ui

from .management_dialog import managed_dialog

from .action_controls import (
    dialog_actions, dialog_card, notify_action, outlined_select, primary_button, secondary_button,
)

from ..native_profile import (
    FolderRejection, folder_error_message, plain_storage_message as _plain_storage_message,
    previous_save_parents_after_change,
    FOLDER_ERRORS, JOBS_BUSY, NativeProfileConflict, NativeProfileError,
)
from ..native_storage_move import (
    StorageMoveError, format_bytes, inspect_storage_move,
)


class NativeProfileView:
    def __init__(self, store, *, pick_file=None, pick_folder=None,
                 pick_model=None,
                 verify_auth=None):
        self.store = store
        self.pick_file = pick_file
        self.pick_folder = pick_folder
        self.pick_model = pick_model
        self.draft_model = None
        self.model_value = None
        self.model_button = None
        self.provider_select = None
        self.auto_switch = None
        self.verify_auth = verify_auth
        self.reserve_auth_button = False
        self._lock_save_parent = False
        self.save_parent_wait = None
        self.recovery_available = None
        self.recovery_observed = None
        self.auth_actions = None
        self._recovery_timer = None
        # Called (no arguments) after a successful save; the application then
        # rechecks the saved Cookie and updates the header login status.
        self.on_saved = None
        self.save_profile_settings = None
        self.change_save_folder = None
        self.recover_folder_queue = None
        self.decide_isolated_save_drain = None
        self.move_profile_storage = None
        self.consume_profile_notice = None
        self.import_cookie = None
        self.apply_profile_settings = None
        self.move_dialog = None
        self.move_storage_button = None
        self.move_count_label = None
        self.move_size_label = None
        self.move_dest_label = None
        self.move_dialog_status = None
        self._move_confirm_button = None
        self._move_cancel_button = None
        self._move_abort_button = None
        self._pending_move_summary = None
        self._move_cancel_event = None
        self._moving = False
        self.folder_switch_pending = None
        self.dialog = managed_dialog().props('persistent no-shake data-testid=native-profile-dialog')

        @background_tasks.await_on_shutdown
        async def finish_on_escape():
            await self.finish_editing()
        self.dialog.on('keyup.esc.stop', finish_on_escape)
        self.snapshot = None
        self.draft_cookie = None
        self.draft_parent = None
        self.default_parent = None
        self.active_save_parent = None
        self.convert_storage = None
        self.active_folder = self.pending_folder = None
        self.status = None
        self.cookie_value = None
        self.folder_value = None
        self.cookie_button = None
        self.folder_button = None
        self.auth_button = None
        self.save_button = None
        self._epoch = 0
        self._busy = False
        self._picking = False
        self._picker_revision = 0
        self._auth_revision = 0
        self._auth_task = None
        self._active = False
        self.edit_allowed = None
        self._closed = False
        self._standalone = False
        self.on_conflict = None
        self.reload_button = None
        self._request_status = None

    def _render_isolated_save_drains(self, epoch):
        with ui.column().classes('w-full') as rows:
            pass
        result = ui.label().classes('pv-field-hint').props('role=status')

        async def decide(generation, retry):
            if not self._can_edit() or self._epoch != epoch or self.editing_busy:
                return
            self._busy = True
            self._sync_values()
            try:
                message = await self.decide_isolated_save_drain(generation, self._expected_revision, retry=retry)
            finally:
                if self._active and self._epoch == epoch:
                    self._busy = False
                    self._sync_values()
            if self._active and self._epoch == epoch:
                render()
                result.set_text(message)

        def render():
            rows.clear()
            try:
                isolated = self.store.isolated_save_drains()
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                result.set_text('旧保存先の保留一覧を確認できません。')
                return
            with rows:
                for witness in isolated:
                    with ui.expansion(f'旧保存先の保留ジョブ（{len(witness.jobs)}件）', icon='history').classes('w-full'):
                        ui.label(str(witness.parent)).classes('pv-field-hint break-all')
                        for kind, job, attempt in witness.jobs:
                            ui.label(f'{kind} · {job} · 試行 {attempt}').classes('pv-field-hint break-all')
                        if witness.batch is not None:
                            ui.label(f'作者処理 · {witness.batch}').classes('pv-field-hint break-all')
                        secondary_button('確認して手動再試行を準備',
                            lambda generation=witness.generation: decide(generation, True),
                            outline=True, testid='native-drain-prepare-retry')
                        secondary_button('この引継ぎを破棄',
                            lambda generation=witness.generation: decide(generation, False),
                            outline=True, testid='native-drain-discard')

        render()

    def open(self) -> None:
        self.edit_allowed = None
        if self._closed:
            return
        self.dialog.clear()
        with self.dialog, dialog_card(size='lg', classes='pv-settings-modal'):
            title = ui.label('起動と保存先の設定').classes('pv-dialog-title').props(
                'role=heading aria-level=1 tabindex=-1 data-autofocus')
            self.dialog.props['aria-labelledby'] = title.html_id
            self.build(standalone=True)
        self.dialog.open()

    def build(self, *, standalone: bool = False, embedded: bool = False,
              after_cookie=None, after_folder=None) -> None:
        """Inline view, suitable for the application's existing settings card."""
        if self._closed:
            return
        self._cancel_auth_task()
        self._epoch += 1
        self._picker_revision += 1
        self._auth_revision += 1
        self._standalone = standalone
        self.active_folder = self.pending_folder = None
        self._active = True
        self._busy = False
        self._picking = False
        self._activation_pending = False
        self._expected_revision = None
        self.reload_button = None
        epoch = self._epoch
        self._stop_request_status()
        policy = getattr(self, 'request_retry_policy', None)
        if policy is not None:
            from .request_status_view import RequestStatusView
            self._request_status = RequestStatusView(policy, prefix='native-request-retry')

        async def choose_cookie():
            if self._active and self._epoch == epoch:
                await self.choose_cookie()
        async def choose_folder():
            if self._active and self._epoch == epoch:
                await self.choose_folder()
        async def choose_storage_move():
            if self._active and self._epoch == epoch:
                await self.choose_storage_move()
        async def check_auth():
            if self._active and self._epoch == epoch:
                await self.check_auth()
        async def choose_model():
            if self._active and self._epoch == epoch:
                await self.choose_model()
        try:
            self.snapshot = self.store.snapshot()
            self._expected_revision = self.snapshot.revision
        except NativeProfileError:
            self.snapshot = None
        self.draft_cookie = self.snapshot.cookie_file if self.snapshot else None
        self.draft_parent = self.snapshot.save_parent if self.snapshot else None
        self.draft_model = self.snapshot.similarity_model_file if self.snapshot else None
        self.model_value = self.model_button = self.provider_select = self.auto_switch = None
        # A previous PreferencesView generation may have destroyed its widgets.
        self.cookie_button = None
        self.folder_button = None
        self.move_storage_button = None
        self.auth_button = None
        self.auth_actions = None
        self.save_button = None
        if not standalone and not embedded:
            if not hasattr(self, 'container'):
                self.container = ui.column().classes('w-full')
            target = self.container
        else:
            target = ui.context.slot.parent
        with target, ui.column().classes('w-full pv-native-profile gap-2'):
            with ui.element('div').classes('pv-settings-fields').style('grid-template-columns:minmax(0,1fr)' if embedded else ''):
                with ui.column().classes('pv-settings-field'):
                    ui.label('Pixiv Cookieファイル').classes('pv-section-heading pv-serif-heading')
                    self.cookie_value = ui.label().classes('pv-field-hint').props('data-testid=native-profile-cookie-value')
                    ui.label('Pixivにログインしたブラウザで「Get cookies.txt LOCALLY」などを使い、'
                             'Pixivの cookies.txt を書き出して選択します。ファイルは他人に渡さないでください。'
                             'Exeと同じフォルダーから選ぶ場合、既定の保存先を使うためPixivのCookieを専用の保管先に取り込みます。'
                             'PV拡張機能は配布元の GitHub（nuts-kinoco/PixivVault-Extension）で'
                             'この版に対応するものを確認してください。').classes('pv-field-hint')
                    self.folder_value = None
                    self._sync_values()
                    with ui.row().classes('pv-toolbar pv-compact-toolbar'):
                        self.cookie_button = secondary_button('Cookieファイルを選択', choose_cookie, icon='upload_file',
                            outline=True, testid='native-profile-pick-cookie')
                        self.cookie_button.set_enabled(self.pick_file is not None and self.snapshot is not None)
                        secondary_button('選択解除', lambda:self.clear_cookie() if self._epoch == epoch else None,
                            outline=True, testid='native-profile-clear-cookie').set_enabled(self.snapshot is not None)
                if after_cookie is not None:
                    after_cookie()
                with ui.column().classes('pv-settings-field'):
                    ui.label('今後の保存先' if self.active_save_parent is not None else '作品の保存先').classes(
                        'pv-section-heading pv-serif-heading')
                    if self.active_save_parent is not None:
                        self.active_folder = ui.label().classes('break-all').props(
                            'data-testid=native-profile-active-folder')
                        self.pending_folder = ui.label().classes('pv-field-hint break-all').props(
                            'data-testid=native-profile-pending-folder role=status')
                        chooser = ui.expansion(
                            '保存先の設定', value=self.active_save_parent() is None
                        ).classes('w-full pv-settings-expansion').props(
                            'dense header-class=pv-focus-ring data-testid=native-profile-change-folder')
                    else:
                        chooser = nullcontext()
                    with chooser:
                        if self.active_save_parent is not None:
                            ui.label('保存済みの作品は元の場所に残り、そのまま開けます。').classes('pv-field-hint')
                        self.folder_value = ui.label().classes('pv-field-hint break-all').props('data-testid=native-profile-folder-value')
                        self._sync_values()
                        with ui.row().classes('pv-toolbar pv-compact-toolbar'):
                            self.folder_button = secondary_button('保存先を変更', choose_folder, icon='folder_open',
                                outline=True, testid='native-profile-pick-folder')
                            self.folder_button.set_enabled(not self.lock_save_parent and self.pick_folder is not None and self.snapshot is not None)
                            async def clear_folder():
                                if self._epoch == epoch:
                                    await self.clear_folder()
                            secondary_button('選択解除', clear_folder,
                                outline=True, testid='native-profile-clear-folder').set_enabled(
                                    not self.lock_save_parent and self.snapshot is not None)
                        if self.move_profile_storage is not None:
                            self.move_storage_button = secondary_button(
                                '保存済みの作品をまとめて移す…', choose_storage_move, icon='drive_file_move',
                                outline=True, testid='native-profile-move-storage')
                            self._sync_values()
                        if self.convert_storage is not None and self.active_save_parent():
                            async def convert():
                                if not self._can_edit() or self._epoch != epoch:
                                    return
                                button.disable()
                                result.set_text('元の作品を保持して作者ごとに照合しています…')
                                try:
                                    message = await self.convert_storage(self.snapshot.revision)
                                    if self._active and self._epoch == epoch:
                                        result.set_text(message)
                                except Exception:
                                    if self._active and self._epoch == epoch:
                                        result.set_text('変換を中断しました。保存先を確認し、もう一度実行してください。')
                                finally:
                                    if self._active and self._epoch == epoch:
                                        button.enable()
                            button = secondary_button('旧形式の保存作品をZIPに変換・再開', convert,
                                outline=True, testid='native-convert-zip')
                            result = ui.label('元データは残ります。同名で内容の異なる作品は保留します。').classes(
                                'pv-field-hint').props('role=status data-testid=native-convert-zip-status')
                    if (self.recover_folder_queue is not None and self.snapshot is not None
                            and self.snapshot.queued_save_handoff is not None):
                        ui.label('保存待ちの引継ぎを確認できていません。'
                                 '新しい保存先に同じ仕事がないことを確認できた場合だけ、元の場所へ戻します。').classes('pv-field-hint')

                        async def recover_queue():
                            if not self._can_edit() or self._epoch != epoch or self.editing_busy:
                                return
                            self._busy = True
                            self._sync_values()
                            try:
                                _ok, message = await self.recover_folder_queue(self._expected_revision)
                            finally:
                                if self._active and self._epoch == epoch:
                                    self._busy = False
                                    self._sync_values()
                            if self._active and self._epoch == epoch:
                                self.status.set_text(message)

                        secondary_button('保存待ちを確認して元に戻す…', recover_queue, icon='restore',
                                         outline=True, testid='native-profile-recover-queue')
                    if self.decide_isolated_save_drain is not None and self.snapshot is not None:
                        self._render_isolated_save_drains(epoch)
                if after_folder is not None:
                    after_folder()
            with ui.expansion('画像解析・GPU', icon='memory', value=self.draft_model is not None).classes(
                    'w-full pv-settings-expansion').props('dense header-class=pv-focus-ring data-testid=native-gpu-section'):
                self.model_value = ui.label().classes('pv-field-hint').props('data-testid=native-gpu-model')
                with ui.row().classes('pv-toolbar pv-compact-toolbar'):
                    self.model_button = secondary_button('EgaraNetモデルを選択', choose_model, outline=True, testid='native-gpu-pick-model')
                    self.model_button.set_enabled(self.pick_model is not None and self.snapshot is not None)
                    secondary_button('解析モデルの選択解除',
                        lambda:self.clear_model() if self._epoch == epoch else None, outline=True, testid='native-gpu-clear-model')
                self.provider_select = outlined_select({'auto':'自動（GPU優先・利用不可ならCPU）', 'cuda':'GPU（CUDA必須）', 'cpu':'CPU'},
                    label='解析の実行先', value=self.snapshot.similarity_provider if self.snapshot else 'auto').classes('w-full').props('data-testid=native-gpu-provider')
                ui.label('絵柄・構図の推論に使う egara_bb.onnx と実行先を選びます。').classes('pv-field-hint')
                ui.label('自動で推論するかどうかは、この下の設定「絵柄・構図の推論」で切り替えます（すぐ反映します）。').classes('pv-field-hint')
                self._sync_values()
            if self.save_profile_settings is None:
                ui.label('保存した設定は次回起動から反映されます。').classes('pv-field-hint')
            self.status = ui.label('' if self.snapshot else '設定を読み込めません。旧設定は保持されています。').classes(
                'pv-subtitle pv-compact-status').props(
                'data-testid=native-profile-status role=status')
            if self.snapshot is not None and self.consume_profile_notice is not None:
                pending_notice = self.consume_profile_notice()
                if pending_notice is not None:
                    notice_text, notice_tone = pending_notice
                    self.status.set_text(notice_text)
                    if notice_tone in ('positive', 'warning'):
                        notify_action(notice_text, type=notice_tone, important=True)
            if self.import_cookie is None or not embedded or self.recovery_available is not None:
                with dialog_actions() as actions:
                    if embedded and self.recovery_available is not None:
                        self.auth_actions = actions
                        actions.set_visibility(False)
                    if (self.import_cookie is None or self.recovery_available is not None) and (self.verify_auth is not None or self.reserve_auth_button):
                        self.auth_button = secondary_button('選択したCookieの認証を確認', check_auth,
                            outline=True, testid='native-profile-auth-check')
                        self.auth_button.set_visibility(self.verify_auth is not None and self.recovery_available is None)
                    if not embedded:
                        reload_profile = self.open if standalone else self.reload_inline
                        self.reload_button = secondary_button('変更を破棄して再読込', reload_profile,
                            icon='refresh', testid='native-profile-reload')
                        self.reload_button.set_visibility(False)

                        @background_tasks.await_on_shutdown
                        async def finish():
                            if self._epoch == epoch:
                                await self.finish_editing()
                        self.save_button = primary_button(
                            '閉じる' if standalone else '保存', finish,
                            testid='native-profile-close' if standalone else 'native-profile-save')
            self._sync_values()
        if self.recovery_available is not None:
            if self._recovery_timer is not None:
                self._recovery_timer.cancel()
            self._recovery_timer = ui.timer(2, self.refresh_recovery_button)
            ui.timer(.1, self.refresh_recovery_button, once=True)

    async def refresh_recovery_button(self):
        if self.recovery_available is None or not self._active:
            return
        epoch = self._epoch
        visible = (await asyncio.to_thread(self.recovery_available)
                   if self.recovery_observed is None or self.recovery_observed() else False)
        if self._active and self._epoch == epoch and self.auth_button is not None:
            visible = bool(visible) and self.verify_auth is not None
            self.auth_button.set_visibility(visible)
            if self.auth_actions is not None:
                self.auth_actions.set_visibility(visible)

    def reload_inline(self) -> None:
        if not self.editing_busy:
            self.container.clear()
            with self.container:
                self.build()

    def set_auth_verifier(self, verify_auth):
        self.verify_auth = verify_auth
        if self.auth_button is not None:
            self.auth_button.set_visibility(verify_auth is not None)
        self._sync_values()

    def _sync_values(self) -> None:
        if self.cookie_value is not None:
            self.cookie_value.set_text('ファイル選択済み' if self.draft_cookie is not None else '未設定')
        if self.folder_value is not None:
            parent = self.draft_parent
            self.folder_value.set_text(str(parent) if parent is not None else '未設定')
            if self.active_folder is not None:
                active = self.active_save_parent()
                self.active_folder.set_text(str(active) if active is not None else '未設定')
                offline_pending = (self.save_profile_settings is None and self.snapshot is not None
                                   and self.snapshot.save_parent != active)
                waiting = self.folder_switch_pending is not None and self.folder_switch_pending()
                if waiting:
                    self.pending_folder.set_text('保存中の1件は変更前の場所に保存されます。')
                elif offline_pending:
                    plan = self.snapshot.save_parent
                    dest = str(plan) if plan is not None else '未設定'
                    self.pending_folder.set_text(f'原画の変更先（未反映）: {dest}')
                self.pending_folder.set_visibility(waiting or offline_pending)
        if self.model_value is not None:
            from ..egara_inference import default_model_path
            if self.draft_model:
                self.model_value.set_text(str(self.draft_model))
            else:
                model = default_model_path()
                self.model_value.set_text(f'既定の解析モデル　{model}' if model else '解析モデル未設定')
        if self.model_button is not None:
            self.model_button.set_enabled(self.snapshot is not None and self.pick_model is not None and not self._picking and not self._busy and self._active)
        if self.auth_button is not None:
            self.auth_button.set_enabled(self.verify_auth is not None and self.draft_cookie is not None
                                         and not self._busy and not self._picking and self._active)
        if self.cookie_button is not None:
            self.cookie_button.set_enabled(self.snapshot is not None and self.pick_file is not None and not self._picking and not self._busy and self._active)
        if self.folder_button is not None:
            self.folder_button.set_enabled(not self.lock_save_parent and self.snapshot is not None
                                           and self.pick_folder is not None and not self._picking and not self._busy and self._active)
        if self.move_storage_button is not None:
            self.move_storage_button.set_enabled(
                self.snapshot is not None and self.snapshot.save_parent is not None
                and self.pick_folder is not None and not self._picking and not self._busy and self._active)
        if self.save_button is not None:
            self.save_button.set_enabled((self.snapshot is not None or self._standalone)
                                         and not self.editing_busy and self._active)

    def _can_edit(self):
        return self._active and (self.edit_allowed is None or self.edit_allowed())

    async def _choose(self, callback):
        if callback is None or self.snapshot is None or self._busy or self._picking or not self._can_edit():
            return None
        epoch = self._epoch
        picker_revision = self._picker_revision
        self._picking = True
        self._sync_values()
        try:
            # Picker callback owns native OS interaction. No file reading here.
            result = callback()
            if inspect.isawaitable(result):
                result = await result
            if (epoch != self._epoch or picker_revision != self._picker_revision
                    or not self._can_edit() or result is None or result == ''):
                return None  # OS picker cancelled: keep the existing draft.
            if not isinstance(result, (str, Path)) or not Path(result).is_absolute():
                raise NativeProfileError('絶対パスを選択してください。')
            return Path(result)
        except Exception:
            if (epoch == self._epoch and picker_revision == self._picker_revision
                    and self._active):
                self.status.set_text('選択を完了できませんでした。')
            return None
        finally:
            if (epoch == self._epoch and picker_revision == self._picker_revision
                    and self._active):
                self._picking = False
                self._sync_values()

    async def choose_cookie(self) -> None:
        value = await self._choose(self.pick_file)
        if value is None:
            return
        if self.import_cookie is not None:
            def saved(snapshot):
                self._set_snapshot(snapshot)
                self.draft_cookie = snapshot.cookie_file
                self.draft_parent = snapshot.save_parent

            changes = {}
            if self.draft_parent != self.snapshot.save_parent:
                changes['save_parent'] = self.draft_parent
            await self._apply_settings(lambda: self.import_cookie(
                value, replace(self.snapshot, revision=self._expected_revision), on_saved=saved, **changes))
            return
        self.draft_cookie = value
        self._auth_revision += 1
        self._sync_values()

    @property
    def lock_save_parent(self) -> bool:
        # A folder whose stop wait has not expired must not be left behind.
        return self._lock_save_parent or bool(self.save_parent_wait and self.save_parent_wait())

    @lock_save_parent.setter
    def lock_save_parent(self, value) -> None:
        self._lock_save_parent = bool(value)

    async def choose_folder(self) -> None:
        if self.lock_save_parent:
            return
        value = await self._choose(self.pick_folder)
        if value is None or self.snapshot is None or not self._active:
            return
        self.draft_parent = value
        await self._save_folder()

    async def choose_storage_move(self) -> None:
        if self.move_profile_storage is None:
            return
        value = await self._choose(self.pick_folder)
        if value is None or self.snapshot is None or not self._active:
            return
        current = self.snapshot.save_parent
        if current is None or value == current:
            return
        epoch = self._epoch
        self._busy = True
        self._sync_values()
        try:
            summary = await asyncio.to_thread(
                inspect_storage_move, current, value, profile_root=self.store.root)
            if summary.has_data and self._active and self._epoch == epoch:
                self._open_move_dialog(summary)
                return
            if self._active and self._epoch == epoch:
                self.status.set_text('現在の保存先に、移せる作品はありません。')
        except (StorageMoveError, OSError) as exc:
            if self._active and self._epoch == epoch:
                self.status.set_text(_plain_storage_message(str(exc)))
                notify_action(self.status.text, type='warning', important=True)
        finally:
            if self._active and self._epoch == epoch:
                self._busy = False
                self._sync_values()

    def _close_move_dialog(self) -> None:
        dialog = self.move_dialog
        self._pending_move_summary = None
        self._move_cancel_event = None
        self._moving = False
        if dialog is not None:
            dialog.close()

    def _open_move_dialog(self, summary) -> None:
        previous_dialog = self.move_dialog
        self._close_move_dialog()
        if previous_dialog is not None and not previous_dialog.is_deleted:
            previous_dialog.delete()
        self._pending_move_summary = summary
        epoch = self._epoch
        host_client = self.move_storage_button.client if self.move_storage_button is not None else ui.context.client
        with host_client:
            self.move_dialog = managed_dialog(
                return_focus=self.move_storage_button,
            ).props('persistent no-shake data-testid=native-storage-move-dialog')
            with self.move_dialog, dialog_card('保存済みの作品をまとめて移す', size='md', classes='pv-settings-modal'):
                with ui.column().classes('w-full gap-1').props('data-testid=native-storage-move-summary'):
                    ui.label(f'移動元: {summary.source_parent}').classes('pv-field-hint').props(
                        'data-testid=native-storage-move-source')
                    self.move_dest_label = ui.label(f'移動先: {summary.dest_parent}').classes('pv-field-hint').props(
                        'data-testid=native-storage-move-dest')
                    self.move_count_label = ui.label(
                        f'件数: 保存作品 {summary.work_count} 件（ファイル {summary.file_count} 件）'
                    ).classes('pv-field-hint').props('data-testid=native-storage-move-count')
                    self.move_size_label = ui.label(
                        f'容量: {format_bytes(summary.total_bytes)}（移動先の空き容量: {format_bytes(summary.free_bytes)}）'
                    ).classes('pv-field-hint').props('data-testid=native-storage-move-size')
                ui.label(
                    '既存データを移す場合は、新しいフォルダにコピーし、件数・容量・ファイルの中身を確認してから保存先を切り替えます。'
                    '元のフォルダはそのまま残ります。'
                ).classes('pv-field-hint')
                self.move_dialog_status = ui.label('').classes('pv-subtitle pv-compact-status').props(
                    'data-testid=native-storage-move-status role=status')
                with dialog_actions():
                    self._move_cancel_button = secondary_button(
                        'キャンセル',
                        lambda: self.cancel_storage_move() if self._epoch == epoch else None,
                        testid='native-storage-move-cancel',
                    )
                    self._move_abort_button = secondary_button(
                        '中断',
                        lambda: self.abort_storage_move() if self._epoch == epoch else None,
                        testid='native-storage-move-abort',
                    )
                    self._move_abort_button.set_visibility(False)

                    async def on_confirm():
                        if self._epoch == epoch:
                            await self.confirm_storage_move()

                    self._move_confirm_button = primary_button(
                        'コピーして保存先を切り替える', on_confirm, testid='native-storage-move-confirm',
                    )
        self._sync_move_dialog()
        self.move_dialog.open()

    def _sync_move_dialog(self) -> None:
        summary = self._pending_move_summary
        if summary is None:
            return
        if self._move_confirm_button is not None:
            self._move_confirm_button.set_enabled(
                not self._moving and self._active and not summary.destination_exists
                and summary.free_bytes >= summary.required_bytes)
        if self._move_cancel_button is not None:
            self._move_cancel_button.set_visibility(not self._moving)
        if self._move_abort_button is not None:
            self._move_abort_button.set_visibility(self._moving)
        if not self._moving and self.move_dialog_status is not None:
            if summary.destination_exists:
                self.move_dialog_status.set_text(
                    '移動先にすでに PixivVault-NiceGUI フォルダが存在するため、上書きを防いで移動できません。'
                )
            elif summary.free_bytes < summary.required_bytes:
                self.move_dialog_status.set_text(
                    f'移動先の空き容量が不足しています（必要: {format_bytes(summary.required_bytes)} / '
                    f'空き: {format_bytes(summary.free_bytes)}）。'
                )
            else:
                self.move_dialog_status.set_text('')

    def cancel_storage_move(self) -> None:
        if self._moving:
            self.abort_storage_move()
            return
        self._close_move_dialog()
        if self.snapshot is not None:
            self.draft_parent = self.snapshot.save_parent
            self._sync_values()

    def abort_storage_move(self) -> None:
        if self._move_cancel_event is not None:
            self._move_cancel_event.set()
            if self.move_dialog_status is not None:
                self.move_dialog_status.set_text('移動を中断しています…')

    async def confirm_storage_move(self) -> bool:
        summary = self._pending_move_summary
        if (summary is None or self._moving or not self._can_edit() or self.snapshot is None
                or self.move_profile_storage is None or summary.destination_exists
                or summary.free_bytes < summary.required_bytes):
            return False

        epoch = self._epoch
        self._moving = True
        self._busy = True
        cancel_event = Event()
        self._move_cancel_event = cancel_event
        self._sync_values()
        self._sync_move_dialog()
        if self.move_dialog_status is not None:
            self.move_dialog_status.set_text('既存データをコピーし、中身を確認しています…')

        loop = asyncio.get_running_loop()

        def on_progress(phase: str, done: int, total: int, _done_bytes: int, _total_bytes: int) -> None:
            label = 'コピー中' if phase == 'copy' else 'コピーした中身を確認中'
            text = f'{label}… ({done} / {total} 件)'

            def apply_progress() -> None:
                if self._active and self._moving and self._epoch == epoch and self.move_dialog_status is not None:
                    self.move_dialog_status.set_text(text)

            if not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(apply_progress)
                except RuntimeError:
                    pass

        def on_saved(saved_snapshot):
            self._set_snapshot(saved_snapshot)
            self.draft_parent = saved_snapshot.save_parent

        try:
            code, message = await self.move_profile_storage(
                summary.dest_parent,
                self._expected_revision,
                on_saved=on_saved,
                on_progress=on_progress,
                cancel_event=cancel_event,
            )
        finally:
            if self._active and self._epoch == epoch:
                self._moving = False
                self._busy = False
                self._move_cancel_event = None
                self._sync_values()

        if code == 'applied':
            if self._active and self._epoch == epoch:
                self._close_move_dialog()
                self.status.set_text(message)
                self._sync_values()
                notify_action(message, type='positive', important=True)
            return True

        if self._active and self._epoch == epoch:
            self.draft_parent = self.snapshot.save_parent
            self._sync_values()
            self._sync_move_dialog()
            display_message = _plain_storage_message(message)
            if self.move_dialog_status is not None:
                self.move_dialog_status.set_text(display_message)
            self.status.set_text(display_message)
            if code == 'conflict':
                self._show_conflict()
        return False

    async def _save_folder(self) -> bool:
        if self.draft_parent == self.snapshot.save_parent and not self._activation_pending:
            return True
        destination = self.draft_parent
        persist = lambda **changes: self._persist({'save_parent': destination, **changes})
        if self.save_profile_settings is None:
            saved = persist() is not None
            self._sync_values()
            return saved
        if self.change_save_folder is not None:
            epoch = self._epoch
            self.status.set_text('保存先を確認中…')

            def on_wait():
                if self._active and self._epoch == epoch:
                    self.status.set_text('今後の保存先を変更しました。保存中の作品は元の場所に保存します。')
                    self._sync_values()

            saved = await self._apply_settings(lambda: self.change_save_folder(
                persist, destination=destination, on_wait=on_wait))
        else:
            saved = await self._apply_settings(lambda: self.save_profile_settings(persist))
        if not saved and self._active:
            self.draft_parent = self.snapshot.save_parent
            self._sync_values()
        return saved

    async def choose_model(self) -> None:
        value = await self._choose(self.pick_model)
        if value is not None:
            self.draft_model = value
            self._sync_values()

    def clear_model(self) -> None:
        if self.snapshot is not None and self._active and not self.editing_busy:
            self.draft_model = None
            # モデルを外すと自動解析は動かない（設定の入切は残るが何もしない）。
            # 保存時に旧 profile の「自動」印も外す（save を参照）。
            self._sync_values()

    def clear_cookie(self) -> None:
        if self.snapshot is not None and self._active and not self.editing_busy:
            self._cancel_auth_task()
            self.draft_cookie = None
            self._auth_revision += 1
            self._busy = False
            self._sync_values()

    async def clear_folder(self) -> None:
        if not self.lock_save_parent and self.snapshot is not None and self._active and not self.editing_busy:
            self.draft_parent = None
            await self._save_folder()

    @property
    def editing_busy(self) -> bool:
        return self._busy or self._picking

    def pending_changes(self):
        if self.snapshot is None:
            return {}
        values = dict(cookie_file=self.draft_cookie, save_parent=self.draft_parent,
                      similarity_model_file=self.draft_model,
                      similarity_provider=self.provider_select.value)
        return {key: value for key, value in values.items() if value != getattr(self.snapshot, key)}

    def capture_draft(self):
        return self._expected_revision, self.pending_changes()

    def restore_draft(self, draft):
        revision, changes = draft
        if self.snapshot is None or not changes:
            return
        self.draft_cookie = changes.get('cookie_file', self.draft_cookie)
        self.draft_parent = changes.get('save_parent', self.draft_parent)
        self.draft_model = changes.get('similarity_model_file', self.draft_model)
        if 'similarity_provider' in changes:
            self.provider_select.value = changes['similarity_provider']
        self._sync_values()
        if self.snapshot.revision != revision:
            self._expected_revision = revision
            self._show_conflict()

    def _show_conflict(self):
        self.status.set_text('別の画面で設定が変わりました。入力を確認して再読込してください。')
        if self.reload_button is not None:
            self.reload_button.set_visibility(True)
        if self.on_conflict is not None:
            self.on_conflict()

    def _set_snapshot(self, snapshot):
        self.snapshot = snapshot
        self._expected_revision = snapshot.revision

    def _persist(self, changes):
        if self.snapshot is None or not self._can_edit():
            return None
        if self.lock_save_parent and changes.get('save_parent', self.snapshot.save_parent) != self.snapshot.save_parent:
            self.status.set_text('停止履歴を確認するまで保存先を変更できません。')
            return None
        if changes.get('similarity_model_file', self.snapshot.similarity_model_file) is None:
            # The setting controlling automatic analysis lives in preferences.
            # Remove the old profile flag when removing its model.
            if 'similarity_model_file' in changes or self.snapshot.similarity_auto:
                changes = dict(changes, similarity_auto=False)
        if 'save_parent' in changes and 'previous_save_parents' not in changes:
            changes = dict(changes, previous_save_parents=previous_save_parents_after_change(
                self.snapshot, changes['save_parent']))
        try:
            snapshot = self.store.update(expected_revision=self._expected_revision, **changes)
        except NativeProfileConflict:
            self._show_conflict()
            return None
        except NativeProfileError as exc:
            self.status.set_text(_plain_storage_message(str(exc)))
            return None
        except Exception:
            self.status.set_text('設定を保存できません。入力を保持しています。')
            return None
        self._set_snapshot(snapshot)
        message = ('保存しました。反映中です。' if self.save_profile_settings is not None
                   else '保存しました。再起動後に反映されます。')
        self.status.set_text(message)
        return snapshot

    def save(self) -> bool:
        """Persist local settings for the offline recovery view."""
        if self.editing_busy or not self._active:
            return False
        snapshot = self._persist(self.pending_changes())
        if snapshot is None:
            return False
        if self.on_saved is not None and snapshot.cookie_file is not None:
            try:
                self.on_saved()
            except Exception:
                pass  # A header refresh failure does not undo a saved profile.
        return True

    async def finish_editing(self) -> bool:
        if not self._can_edit() or self.editing_busy:
            return False
        changes = self.pending_changes()
        if changes or self._activation_pending:
            persist = lambda: self._persist(changes)
            if self.save_profile_settings is not None:
                if not await self._apply_settings(lambda: self.save_profile_settings(persist)):
                    return False
            elif not self.save():
                return False
        if self._standalone and self._active:
            self.deactivate()
            self.dialog.close()
        return True

    async def _apply_settings(self, apply) -> bool:
        if not self._can_edit():
            return False
        epoch = self._epoch
        self._busy = True
        self._sync_values()
        try:
            result = await apply()
        finally:
            if self._active and self._epoch == epoch:
                self._busy = False
                self._sync_values()
        succeeded = result in ('applied', 'unchanged', 'folder_pending')
        if not self._active or self._epoch != epoch:
            return succeeded
        if succeeded:
            self._activation_pending = False
        elif result in ('storage', 'cookie', 'failed'):
            self._activation_pending = True
        if result == 'applied':
            ui.navigate.reload()
        elif result == 'folder_pending':
            return True
        elif result == 'conflict':
            self._show_conflict()
        elif isinstance(result, FolderRejection) or result in FOLDER_ERRORS:
            if result != 'folder_restore_failed':
                self._set_snapshot(self.store.snapshot())
                self.draft_parent = self.snapshot.save_parent
                if self.import_cookie is not None:
                    self.draft_cookie = self.snapshot.cookie_file
                self._activation_pending = False
                self._sync_values()
            self.status.set_text(folder_error_message(result))
            notify_action(self.status.text, type='warning', important=True)
        elif result == 'save_failed':
            notify_action(self.status.text, type='warning', important=True)
        else:
            message = {
                'unchanged': '設定の変更はありません。',
                'cookie': '保存しました。Cookieを読み込めません。ファイルを選び直してください。',
                'cookie_rejected': 'Cookieを読み込めません。Pixivにログインし直し、新しい cookies.txt を選んでください。',
                'commit_unconfirmed': '保存結果を確認できません。再選択する前に設定を開き直してください。',
                'selection_failed': 'Cookieまたは保存先を確認できません。保存先とは別のフォルダーにある通常のファイルを選んでください。',
                'storage': '保存しました。停止履歴と保存先の所有を確認してください。',
                'jobs_busy': JOBS_BUSY,
                'closed': '終了処理中のため設定を変更できません。',
            }.get(result, '保存しましたが反映を確認できません。もう一度お試しください。')
            self.status.set_text(message)
            if result in ('cookie_rejected', 'selection_failed', 'commit_unconfirmed', 'storage', 'failed', 'jobs_busy'):
                notify_action(message, type='warning', important=True)
        return succeeded

    async def check_auth(self) -> bool:
        """Only the explicit button invokes the supplied bounded GET callback."""
        if (self.verify_auth is None or self.draft_cookie is None or
                self.snapshot is None or self._busy or not self._can_edit()):
            return False
        self._busy = True
        epoch = self._epoch
        revision = self._auth_revision
        chosen = self.draft_cookie
        if self.auth_button is not None:
            self.auth_button.set_enabled(False)
        self.status.set_text('認証を確認しています…')
        ok = False
        from ..native_auth_result import NativeAuthResult
        result = None
        try:
            operation = (self.verify_auth(chosen) if inspect.iscoroutinefunction(self.verify_auth)
                         else asyncio.to_thread(self.verify_auth, chosen))
            task = self._auth_task = asyncio.create_task(operation)
            try:
                result = await asyncio.wait_for(task, timeout=10)
            finally:
                if self._auth_task is task:
                    self._auth_task = None
            ok = result.ok if type(result) is NativeAuthResult else result is True
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
        except asyncio.TimeoutError:
            result = NativeAuthResult('communication_failed')
        except Exception:
            ok = False  # Transport exceptions/headers may contain credentials.
        finally:
            if (epoch == self._epoch and self._active and
                    revision == self._auth_revision and chosen == self.draft_cookie):
                self._busy = False
                if type(result) is NativeAuthResult and result.code in ('recovered', 'recovered_restart'):
                    # Only the Cookie field was saved. Preserve other unsaved fields.
                    try:
                        current = self.store.snapshot()
                    except NativeProfileError:
                        result = NativeAuthResult('local_unavailable')
                    else:
                        if (current.cookie_file == chosen
                                and replace(current, revision=self.snapshot.revision,
                                            cookie_file=self.snapshot.cookie_file) == self.snapshot):
                            self._set_snapshot(current)
                self.status.set_text(result.message if type(result) is NativeAuthResult else
                    '認証を確認できました。' if ok else '認証を確認できませんでした。')
                self._sync_values()
                if self.recovery_available is not None:
                    await self.refresh_recovery_button()
        if (self.apply_profile_settings is not None and type(result) is NativeAuthResult
                and result.code == 'recovered_restart' and not result.automatic_deferred
                and self._active and self._epoch == epoch
                and self.snapshot.cookie_file == chosen):
            await self._apply_settings(lambda: self.apply_profile_settings(self.snapshot))
        return ok

    def _cancel_auth_task(self) -> None:
        if self._auth_task is not None:
            self._auth_task.cancel()

    def _stop_request_status(self) -> None:
        if self._request_status is not None:
            self._request_status.close()
            self._request_status = None

    def deactivate(self) -> None:
        """Discard late callbacks when the owning dialog closes or rebuilds."""
        if self._recovery_timer is not None:
            self._recovery_timer.cancel()
            self._recovery_timer = None
        if self._move_cancel_event is not None:
            self._move_cancel_event.set()
        self._close_move_dialog()
        self._stop_request_status()
        self._cancel_auth_task()
        self._epoch += 1
        self._picker_revision += 1
        self._auth_revision += 1
        self._active = False
        self._busy = False
        self._picking = False

    def close(self) -> None:
        """Permanently detach this client's controls; the store stays owned by services."""
        if not self._closed:
            self._closed = True
            self.deactivate()
            self.dialog.close()
