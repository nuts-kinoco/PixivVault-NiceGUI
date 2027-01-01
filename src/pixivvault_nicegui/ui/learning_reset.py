"""学習状況のリセット（元 gui.py:2183-2297）。判定履歴の全削除＋好みカウントの初期化。

元と同じく、件数を入力するまで実行ボタンは押せない。CSV出力は同じ列・同じファイル名。
"""
import csv
from io import StringIO
from nicegui import ui

from .management_dialog import managed_dialog
from .action_controls import danger_button, secondary_button
from ..legacy.database import DiscoveryResetConflict
from ..learning_service import LearningResetBackupError

DESCRIPTION_EMPTY = 'まだ判定がありません。'
EXPORT_FIELDS = ('work_id', 'title', 'verdict', 'reason', 'tags', 'author_id', 'source',
                 'opened', 'bookmarked', 'judged_at')


def description(judged):
    if not judged:
        return DESCRIPTION_EMPTY
    return (f'これまでの判定（{judged}枚）と、そこから学んだ好みの傾向を消します。'
            'おすすめタブの「あなたがSuperLikeした作品」の一覧と、閲覧履歴に付いている判定バッジ、'
            'ランキングの「合わない を除外」も一緒に空になります。閲覧履歴そのものと、'
            '「出さない」に登録した作品や作者は消えません。')


class LearningResetView:
    def __init__(self, parent, storage, *, is_open=None, ensure_parent=None):
        if parent is None and (is_open is None or ensure_parent is None):
            raise ValueError('a lazy reset needs a dialog guard and a learning view factory')
        self.parent, self.storage = parent, storage
        self._ensure_parent = ensure_parent
        self.is_open = is_open if is_open is not None else lambda: parent.active
        self.closed = self.busy = False
        self.judged = 0
        self._open_reset_revision = None
        self.generation = 0
        with ui.column().classes('w-full gap-1').props('data-testid=learning-reset'):
            self.item_label = ui.label('学習状況のリセット').classes('pv-card-title')
            self.desc = ui.label(DESCRIPTION_EMPTY).classes('pv-subtitle').props('data-testid=learning-reset-desc')
            self.button = secondary_button('学習状況をリセット', icon='restart_alt', on_click=self.open,
                                           outline=True, testid='learning-reset-open').classes('pv-warning-action')
            self.notice = ui.label().props('role=status data-testid=learning-reset-status')
        self.button.set_enabled(False)
        with managed_dialog(return_focus=self.button).props(
            'no-backdrop-dismiss transition-duration=150 data-testid=learning-reset-dialog '
            'aria-label=学習状況のリセット') as self.dialog, \
                ui.card().classes('pv-dialog-card w-full').style('max-width:520px'):
            self.title = ui.label().classes('pv-view-title pv-dialog-title')
            self.warning = ui.label(
                '削除すると元に戻せません。件数を入力すると「学習状況をリセット」が押せます。').classes('pv-subtitle')
            self.readiness = ui.label('').props('role=status data-testid=learning-reset-readiness')
            self.confirm = ui.input(label='件数を入力').props('outlined dense autofocus inputmode=numeric data-testid=learning-reset-confirm')
            with ui.row().classes('w-full justify-end'):
                self.export_button = ui.button('CSV出力', icon='file_download', on_click=self.export).props(
                    'flat no-caps data-testid=learning-reset-export')
                self.close_button = ui.button('閉じる', on_click=self.dialog.close).props(
                    'flat no-caps data-testid=learning-reset-close')
                self.execute_button = danger_button('学習状況をリセット', self.execute, testid='learning-reset-execute')
        self.execute_button.set_enabled(False)
        self.confirm.on_value_change(lambda _: self.sync())
        self.dialog.on('hide', self.hide)
        self.initial = ui.timer(.1, self.refresh, once=True)
        self.readiness_timer = None

    def hide(self):
        self.generation += 1
        if self.readiness_timer is not None:
            self.readiness_timer.cancel()
            self.readiness_timer = None

    def _confirmed(self):
        try:
            return self.judged > 0 and int(self.confirm.value) == self.judged
        except (TypeError, ValueError):
            return False

    def sync(self):
        available = self._available()
        self.execute_button.set_enabled(available and self._confirmed())
        parent = self.parent
        if parent is None or available:
            message = ''
        elif not parent._storage_ready and parent._storage_busy:
            message = '保存状態を読み込んでいます…'
        elif not parent._storage_ready:
            message = '学習タブで「保存状態を再読込」してください。'
        else:
            message = '学習処理の完了を待ってください。'
        self.readiness.set_text(message)
        self.export_button.set_enabled(not self.busy)
        self.close_button.set_enabled(not self.busy)

    def _can_open(self):
        p = self.parent
        return (not self.closed and not self.busy and self.is_open()
                and (p is None or (not p.state.closed and not p.services.closing)))

    def _available(self):
        p = self.parent
        return (p is not None and self._can_open() and p._storage_ready and not p._storage_busy
                and not p.state.saving and not p._review_busy and not getattr(p, '_review_mutating', False))

    async def refresh(self):
        """開くたびに数え直す（元 §3-1）。古い件数のままだと解錠の期待値がずれる。"""
        if self.closed:
            return 0
        try:
            judged = await self.storage.judged_count()
        except Exception:
            judged = 0
        if self.closed:
            return 0
        self.judged = judged
        self.desc.set_text(description(judged))
        self.button.set_enabled(judged > 0 and not self.busy)
        self.sync()
        return judged

    async def open(self):
        # The count and CSV are available while the inactive Learning view
        # is still restoring its session. Execution still requires that session.
        if not self._can_open():
            return
        # Settings can show the count without constructing an unrelated tab.
        # Mount the shared Learning state only for the explicit reset flow.
        if self.parent is None:
            self.parent = self._ensure_parent()
        self._open_reset_revision = getattr(self.storage, 'reset_revision', None)
        judged = await self.refresh()
        if judged <= 0 or not self._can_open():
            return
        self.notice.set_text('')
        self.title.set_text(f'学習状況のリセット（判定 {judged}枚）')
        self.confirm.set_value('')
        self.sync()
        self.dialog.open()
        if self.readiness_timer is not None:
            self.readiness_timer.cancel()
        with self.dialog:
            self.readiness_timer = ui.timer(.1, self.sync)

    async def export(self):
        try:
            rows = await self.storage.judgment_export_rows()
        except Exception:
            self.notice.set_text('CSV出力に失敗しました。')
            return
        output = StringIO(newline='')
        writer = csv.writer(output)
        writer.writerow(EXPORT_FIELDS)
        for row in rows:
            writer.writerow([row['work_id'], row.get('title') or '', row.get('verdict'),
                             row.get('reason') or '', row.get('tags'), row.get('author_id') or '',
                             row.get('source') or '', row.get('opened'), row.get('bookmarked'),
                             row.get('judged_at')])
        ui.download.content(output.getvalue().encode('utf-8-sig'), 'discovery_judgment_history_export.csv')

    async def execute(self):
        if not self._available() or not self._confirmed():
            return
        self.busy = True
        self.dialog.close()
        parent = self.parent
        parent._storage_busy = True      # 完了まで判定を締める（元 §3-3-8）
        if parent._review_open:
            parent.review_dialog.close()
        parent._update_buttons()
        self.sync()
        failed = False
        changed = False
        backup_failed = None
        try:
            await self.storage._wait(self.storage.submit_reset(expected_count=self.judged))
        except DiscoveryResetConflict:
            changed = True
        except LearningResetBackupError as error:
            backup_failed = error.phase
        except Exception:
            failed = True
        finally:
            self.busy = False
            parent._storage_busy = False
        if self.closed or parent.state.closed:
            return
        if changed:
            if (self._open_reset_revision is not None
                    and self.storage.reset_revision != self._open_reset_revision):
                parent.reset_superlike_count()
            self.notice.set_text('判定件数が変更されました。件数を確認して、もう一度お試しください。')
            parent.reload_storage()
            parent._update_buttons()
            await self.refresh()
            return
        if backup_failed:
            reason = {'create': '作成', 'verify': '内容の検証', 'save': '保存'}.get(backup_failed, '作成')
            self.notice.set_text(f'リセット前のバックアップの{reason}に失敗したため、判定履歴は消していません。学習データの保存先の空き容量・書き込み権限・バックアップ名の衝突を確認し、再試行してください。中断時に learning-reset-backup.pending.sqlite3 とその関連ファイルが残った場合は、安全な場所に退避してから再試行してください。')
            parent._update_buttons()
            await self.refresh()
            return
        if failed:
            self.notice.set_text('学習状況: リセットに失敗しました。保存先を確認して、もう一度お試しください。')
            parent._update_buttons()
            await self.refresh()
            return
        self.notice.set_text('学習状況: リセットしました')
        parent.reset_superlike_count()
        parent.reload_storage(notice='学習状況: リセットしました')
        await self.refresh()

    def close(self):
        self.closed = True
        self.generation += 1
        self.initial.cancel()
        if self.readiness_timer is not None:
            self.readiness_timer.cancel()
            self.readiness_timer = None
        self.dialog.close()
