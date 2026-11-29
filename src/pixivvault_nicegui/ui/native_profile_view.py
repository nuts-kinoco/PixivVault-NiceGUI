"""S01/S04 native startup profile controls; local picker/auth are injected.

Embed ``build()`` in the existing PreferencesView card, or call ``open()``
from the first-run settings button. The application owns live activation.
"""
from __future__ import annotations

import asyncio
import inspect
from dataclasses import replace
from pathlib import Path

from nicegui import background_tasks, ui

from .management_dialog import managed_dialog

from .action_controls import dialog_actions, dialog_card, outlined_select, primary_button, secondary_button

from ..native_profile import NativeProfileConflict, NativeProfileError


class NativeProfileView:
    def __init__(self, store, *, pick_file=None, pick_folder=None,
                 pick_database=None, pick_images=None, pick_model=None,
                 verify_auth=None):
        self.store = store
        self.pick_file = pick_file
        self.pick_folder = pick_folder
        self.pick_database = pick_database
        self.pick_images = pick_images
        self.pick_model = pick_model
        self.draft_model = None
        self.model_value = None
        self.model_button = None
        self.provider_select = None
        self.auto_switch = None
        self.verify_auth = verify_auth
        self.reserve_auth_button = False
        # Called (no arguments) after a successful save; the application then
        # rechecks the saved Cookie and updates the header login status.
        self.on_saved = None
        self.save_profile_settings = None
        self.apply_profile_settings = None
        self.dialog = managed_dialog().props('persistent no-shake data-testid=native-profile-dialog')

        self.dialog.on('keyup.esc.stop', self.cancel)
        self.snapshot = None
        self.draft_cookie = None
        self.draft_parent = None
        self.draft_database = None
        self.draft_images = None
        self.status = None
        self.cookie_value = None
        self.folder_value = None
        self.database_value = None
        self.images_value = None
        self.cookie_button = None
        self.folder_button = None
        self.database_button = None
        self.images_button = None
        self.auth_button = None
        self.save_button = None
        self._epoch = 0
        self._busy = False
        self._picking = False
        self._picker_revision = 0
        self._auth_revision = 0
        self._auth_task = None
        self._active = False
        self._closed = False
        self._standalone = False
        self._request_status = None
        self.migration_factory = None
        self.migration_view = None

    def open(self) -> None:
        if self._closed:
            return
        self.dialog.clear()
        with self.dialog, dialog_card(size='lg', classes='pv-settings-modal'):
            title = ui.label('起動と保存先の設定').classes('pv-dialog-title').props(
                'role=heading aria-level=1 tabindex=-1 data-autofocus')
            self.dialog.props['aria-labelledby'] = title.html_id
            self.build(standalone=True)
        self.dialog.open()

    def build(self, *, standalone: bool = False, embedded: bool = False) -> None:
        """Inline view, suitable for the application's existing settings card."""
        if self._closed:
            return
        self._cancel_auth_task()
        self._epoch += 1
        self._picker_revision += 1
        self._auth_revision += 1
        self._standalone = standalone
        self._active = True
        self._busy = False
        self._picking = False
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
        async def choose_database():
            if self._active and self._epoch == epoch:
                await self.choose_database()
        async def choose_images():
            if self._active and self._epoch == epoch:
                await self.choose_images()
        async def check_auth():
            if self._active and self._epoch == epoch:
                await self.check_auth()
        async def choose_model():
            if self._active and self._epoch == epoch:
                await self.choose_model()
        try:
            self.snapshot = self.store.snapshot()
        except NativeProfileError:
            self.snapshot = None
        self.draft_cookie = self.snapshot.cookie_file if self.snapshot else None
        self.draft_parent = self.snapshot.save_parent if self.snapshot else None
        self.draft_database = self.snapshot.library_readonly_db if self.snapshot else None
        self.draft_images = self.snapshot.library_image_root if self.snapshot else None
        self.draft_model = self.snapshot.similarity_model_file if self.snapshot else None
        self.model_value = self.model_button = self.provider_select = self.auto_switch = None
        # A previous PreferencesView generation may have destroyed its widgets.
        self.cookie_button = None
        self.folder_button = None
        self.database_button = None
        self.images_button = None
        self.auth_button = None
        self.save_button = None
        with ui.column().classes('w-full pv-native-profile gap-2'):
            with ui.element('div').classes('pv-settings-fields'):
                with ui.column().classes('pv-settings-field'):
                    ui.label('Pixiv Cookieファイル').classes('pv-section-heading pv-serif-heading')
                    self.cookie_value = ui.label().classes('pv-field-hint').props('data-testid=native-profile-cookie-value')
                    self.folder_value = None
                    self._sync_values()
                    with ui.row().classes('pv-toolbar pv-compact-toolbar'):
                        self.cookie_button = secondary_button('Cookieファイルを選択', choose_cookie, icon='upload_file',
                            testid='native-profile-pick-cookie')
                        self.cookie_button.set_enabled(self.pick_file is not None and self.snapshot is not None)
                        secondary_button('選択解除', lambda:self.clear_cookie() if self._epoch == epoch else None,
                            testid='native-profile-clear-cookie').set_enabled(self.snapshot is not None)
                with ui.column().classes('pv-settings-field'):
                    ui.label('作品の保存先（親フォルダ）').classes('pv-section-heading pv-serif-heading')
                    self.folder_value = ui.label().classes('pv-field-hint').props('data-testid=native-profile-folder-value')
                    self._sync_values()
                    with ui.row().classes('pv-toolbar pv-compact-toolbar'):
                        self.folder_button = secondary_button('保存先を選択', choose_folder, icon='folder_open',
                            testid='native-profile-pick-folder')
                        self.folder_button.set_enabled(self.pick_folder is not None and self.snapshot is not None)
                        secondary_button('選択解除', lambda:self.clear_folder() if self._epoch == epoch else None,
                            testid='native-profile-clear-folder').set_enabled(self.snapshot is not None)
            with ui.expansion('旧ライブラリ（任意・読取専用）', icon='folder_open',
                              value=self.draft_database is not None or self.draft_images is not None).classes(
                                  'w-full pv-settings-expansion').props('dense header-class=pv-focus-ring').props(
                                  'data-testid=native-profile-library-section'):
                ui.label('旧DBは凍結コピー、画像は読取専用の参照先を選択してください。元データの移行や変更は行いません。').classes('pv-field-hint')
                self.database_value = ui.label().classes('pv-field-hint').props('data-testid=native-profile-database-value')
                self.images_value = ui.label().classes('pv-field-hint').props('data-testid=native-profile-images-value')
                self._sync_values()
                with ui.row().classes('pv-toolbar pv-compact-toolbar'):
                    self.database_button = secondary_button('旧DBコピーを選択', choose_database, testid='native-profile-pick-database')
                    self.database_button.set_enabled(self.pick_database is not None and self.snapshot is not None)
                    self.images_button = secondary_button('旧画像rootを選択', choose_images, testid='native-profile-pick-images')
                    self.images_button.set_enabled(self.pick_images is not None and self.snapshot is not None)
                    secondary_button('旧ライブラリ参照を解除',
                        lambda:self.clear_library() if self._epoch == epoch else None, testid='native-profile-clear-library').set_enabled(self.snapshot is not None)
            with ui.expansion('画像解析・GPU', icon='memory', value=self.draft_model is not None).classes(
                    'w-full pv-settings-expansion').props('dense header-class=pv-focus-ring data-testid=native-gpu-section'):
                self.model_value = ui.label().classes('pv-field-hint').props('data-testid=native-gpu-model')
                with ui.row().classes('pv-toolbar pv-compact-toolbar'):
                    self.model_button = secondary_button('EgaraNetモデルを選択', choose_model, testid='native-gpu-pick-model')
                    self.model_button.set_enabled(self.pick_model is not None and self.snapshot is not None)
                    secondary_button('解析モデルの選択解除',
                        lambda:self.clear_model() if self._epoch == epoch else None, testid='native-gpu-clear-model')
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
            if self.snapshot is not None and self.snapshot.library_readonly_db is not None:
                ui.label('旧ライブラリを読み取り、新しい作品は選択した専用保存先へ保存します。Cookie接続と併用できます。').classes('pv-field-hint')
            self.auth_button = None
            with dialog_actions():
                if self.verify_auth is not None or self.reserve_auth_button:
                    self.auth_button = secondary_button('選択したCookieの認証を確認', check_auth,
                        testid='native-profile-auth-check')
                    self.auth_button.set_visibility(self.verify_auth is not None)
                    self.auth_button.set_enabled(self.verify_auth is not None and self.draft_cookie is not None)
                secondary_button('取消', lambda:self.cancel() if self._epoch == epoch else None,
                                 testid='native-profile-cancel')
                @background_tasks.await_on_shutdown
                async def save():
                    if self._epoch != epoch or self._busy or self._picking:
                        return
                    if self.save_profile_settings is None:
                        self.save()
                        return
                    await self._apply_settings(lambda: self.save_profile_settings(self._persist))

                if embedded:
                    self.save_button = secondary_button('起動設定を保存', save, icon='save',
                                                        testid='native-profile-save', outline=True)
                else:
                    self.save_button = primary_button('保存', save, icon='save', testid='native-profile-save')
                self.save_button.set_enabled(self.snapshot is not None)
            if self.migration_factory is not None:
                with ui.column().classes('w-full gap-2'):
                    ui.label('停止履歴の引き継ぎ').classes('pv-section-heading pv-serif-heading')
                    ui.label('以前の保存元を確認し、停止履歴を安全に引き継ぎます。通信・認証は行いません。').classes('pv-subtitle')
                    secondary_button('正式移行を実行する', self.open_migration, outline=True, testid='native-profile-migration')

    def open_migration(self):
        if self._closed or not self._active or self.migration_factory is None:return
        if self.migration_view is None:
            self.migration_view = self.migration_factory()
        self.migration_view.open()

    def set_auth_verifier(self, verify_auth):
        self.verify_auth = verify_auth
        if self.auth_button is not None:
            self.auth_button.set_visibility(verify_auth is not None)
        self._sync_values()

    def _sync_values(self) -> None:
        if self.cookie_value is not None:
            self.cookie_value.set_text(str(self.draft_cookie) if self.draft_cookie else '未設定')
        if self.folder_value is not None:
            self.folder_value.set_text(str(self.draft_parent) if self.draft_parent else '未設定')
        if self.database_value is not None:
            self.database_value.set_text('旧DB: '+(str(self.draft_database) if self.draft_database else '未設定'))
        if self.images_value is not None:
            self.images_value.set_text('旧画像: '+(str(self.draft_images) if self.draft_images else '未設定'))
        if self.model_value is not None:
            self.model_value.set_text(str(self.draft_model) if self.draft_model else '解析モデル未設定')
        if self.model_button is not None:
            self.model_button.set_enabled(self.pick_model is not None and not self._picking and not self._busy and self._active)
        if self.auth_button is not None:
            self.auth_button.set_enabled(self.verify_auth is not None and self.draft_cookie is not None
                                         and not self._busy and not self._picking and self._active)
        if self.cookie_button is not None:
            self.cookie_button.set_enabled(self.pick_file is not None and not self._picking and not self._busy and self._active)
        if self.folder_button is not None:
            self.folder_button.set_enabled(self.pick_folder is not None and not self._picking and not self._busy and self._active)
        if self.database_button is not None:
            self.database_button.set_enabled(self.pick_database is not None and not self._picking and not self._busy and self._active)
        if self.images_button is not None:
            self.images_button.set_enabled(self.pick_images is not None and not self._picking and not self._busy and self._active)
        if self.save_button is not None:
            self.save_button.set_enabled(self.snapshot is not None and not self._picking and not self._busy and self._active)

    async def _choose(self, callback):
        if callback is None or self.snapshot is None or self._busy or self._picking or not self._active:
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
                    or not self._active or result is None or result == ''):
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
        if value is not None:
            self.draft_cookie = value
            self._auth_revision += 1
            self._sync_values()

    async def choose_folder(self) -> None:
        value = await self._choose(self.pick_folder)
        if value is not None:
            self.draft_parent = value
            self._sync_values()

    async def choose_database(self) -> None:
        value = await self._choose(self.pick_database)
        if value is not None:
            self.draft_database = value
            self._sync_values()

    async def choose_images(self) -> None:
        value = await self._choose(self.pick_images)
        if value is not None:
            self.draft_images = value
            self._sync_values()

    async def choose_model(self) -> None:
        value = await self._choose(self.pick_model)
        if value is not None:
            self.draft_model = value
            self._sync_values()

    def clear_model(self) -> None:
        if self.snapshot is not None and self._active:
            self.draft_model = None
            # モデルを外すと自動解析は動かない（設定の入切は残るが何もしない）。
            # 保存時に旧 profile の「自動」印も外す（save を参照）。
            self._sync_values()

    def clear_cookie(self) -> None:
        if self.snapshot is not None and self._active:
            self._cancel_auth_task()
            self.draft_cookie = None
            self._auth_revision += 1
            self._busy = False
            self._sync_values()

    def clear_folder(self) -> None:
        if self.snapshot is not None and self._active:
            self.draft_parent = None
            self._sync_values()

    def clear_library(self) -> None:
        if self.snapshot is not None and self._active:
            self.draft_database = None
            self.draft_images = None
            self._sync_values()

    def save(self) -> bool:
        if self.snapshot is None or self._busy or self._picking or not self._active:
            return False
        return self._persist() is not None

    def _persist(self):
        if self.snapshot is None or not self._active:
            return None
        try:
            snapshot = self.store.update(cookie_file=self.draft_cookie,
                save_parent=self.draft_parent, expected_revision=self.snapshot.revision,
                library_readonly_db=self.draft_database,
                library_image_root=self.draft_images,
                similarity_model_file=self.draft_model,
                similarity_provider=self.provider_select.value if self.provider_select else 'auto',
                # 自動実行の入切は設定の embed_auto_on_download が持つ。モデルを外すときだけ、
                # 旧 profile の「自動」印も外す（モデル無しの自動は profile として不正なため）。
                **({'similarity_auto': False} if self.draft_model is None else {}))
        except NativeProfileConflict:
            self.status.set_text('別の画面で設定が変わりました。取消して開き直してください。')
            return None
        except NativeProfileError as exc:
            self.status.set_text(str(exc))
            return None
        except Exception:
            self.status.set_text('保存できませんでした。旧設定は保持されています。')
            return None
        self.snapshot = snapshot
        message = ('保存しました。反映中です。' if self.save_profile_settings is not None
                   else '保存しました。再起動後に反映されます。')
        self.status.set_text(message + (
            'Pixiv作品の管理保存にはCookieと保存先の両方を設定してください。'
            if snapshot.cookie_file is None or snapshot.save_parent is None else ''))
        if self.on_saved is not None and snapshot.cookie_file is not None:
            try:
                self.on_saved()
            except Exception:
                pass  # The header check must never turn a saved setting into a failure.
        return snapshot

    async def _apply_settings(self, apply):
        epoch = self._epoch
        self._busy = True
        self._sync_values()
        try:
            result = await apply()
        finally:
            if self._active and self._epoch == epoch:
                self._busy = False
                self._sync_values()
        if not self._active or self._epoch != epoch:
            return
        if result == 'applied':
            ui.navigate.reload()
        elif result != 'save_failed':
            self.status.set_text({
                'unchanged': '設定の変更はありません。',
                'restart': '保存しました。使用中の保存先を変更するにはアプリを起動し直してください。',
                'cookie': '保存しました。Cookieを読み込めません。ファイルを選び直してください。',
                'storage': '保存しました。停止履歴と保存先の所有を確認してください。',
                'jobs_busy': '処理中のジョブがあります。完了後に設定を保存してください。',
                'closed': '設定は保存しました。終了処理中です。',
            }.get(result, '保存しましたが反映を確認できません。「起動設定を保存」で再試行できます。'))

    def cancel(self) -> None:
        if not self._active or (self._busy and self._auth_task is None):
            return
        # Cancel touches neither the profile database nor the current runtime.
        # Inline controls must keep their mounted handlers' _epoch. Invalidate
        # only pending picker/auth work, so a delayed OS result cannot restore
        # a discarded draft or overwrite a new selection.
        self._cancel_auth_task()
        self._picker_revision += 1
        self._auth_revision += 1
        self._busy = False
        self._picking = False
        self.draft_cookie = self.snapshot.cookie_file if self.snapshot else None
        self.draft_parent = self.snapshot.save_parent if self.snapshot else None
        self.draft_database = self.snapshot.library_readonly_db if self.snapshot else None
        self.draft_images = self.snapshot.library_image_root if self.snapshot else None
        self.draft_model = self.snapshot.similarity_model_file if self.snapshot else None
        if self.provider_select is not None:
            self.provider_select.set_value(self.snapshot.similarity_provider if self.snapshot else 'auto')
        self._sync_values()
        if self.status is not None:
            self.status.set_text('変更を破棄しました。')
        if self._standalone:
            # Standalone has no containing PreferencesView; closing invalidates
            # all old event handlers until the next explicit open()/build().
            self.deactivate()
            self.dialog.close()

    async def check_auth(self) -> bool:
        """Only the explicit button invokes the supplied bounded GET callback."""
        if (self.verify_auth is None or self.draft_cookie is None or
                self.snapshot is None or self._busy or not self._active):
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
                            self.snapshot = current
                self.status.set_text(result.message if type(result) is NativeAuthResult else
                    '認証を確認できました。' if ok else '認証を確認できませんでした。')
                self._sync_values()
        if (self.apply_profile_settings is not None and type(result) is NativeAuthResult
                and result.code == 'recovered_restart' and self._active and self._epoch == epoch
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
            if self.migration_view is not None:self.migration_view.close()
            self.deactivate()
            self.dialog.close()
