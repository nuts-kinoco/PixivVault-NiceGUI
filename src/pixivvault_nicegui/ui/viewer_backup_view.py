"""Latest saved authors across the old DB, managed works and individual exports."""
from contextlib import ExitStack
import inspect
from nicegui import ui, background_tasks
from .action_controls import refresh_button, secondary_button
from .card_size_control import size_buttons,update_size_buttons
from .grid_layout import MAX_COLUMNS
from ..desktop_integration import ExternalViewerError


class BackupGrid(ui.element, component='viewer_backup_grid.js'):
    pass


class ViewerBackupView:
    def __init__(self,services,*,card_size='large',on_size_change=None,on_open_preferences=None):
        self.services=services;self.client=ui.context.client
        self.active=False;self.closed=False;self.busy=False;self.epoch=0
        self.card_size=card_size;self.on_size_change=on_size_change;self.rows=()
        self._on_open_preferences=on_open_preferences
        self._pins=ExitStack()
        self._tiles_revision = 0
        self._rows_by_author = {}
        with ui.column().classes('pv-gallery w-full').props('data-testid=backup-history') as self.root:
            with ui.row().classes('pv-toolbar'):
                ui.label('直近のバックアップ').classes('pv-library-heading pv-serif-heading')
                self.size_buttons=size_buttons(self.change_size,prefix='backup')
                for size_button in self.size_buttons.values():
                    size_button.classes('pv-hit28')
                self.refresh_button=refresh_button(self.refresh, label='更新', testid='backup-refresh')
            ui.label('作者ごとに直近の保存を新しい順に表示します。クリックで保存先を開きます。').classes('pv-subtitle')
            with ui.row().classes('w-full items-center gap-2'):
                self.status=ui.label('').classes('pv-empty pv-backup-status').props('role=status data-testid=backup-status')
                self.external_viewer_settings_button = secondary_button(
                    '外部ビューアを設定', self._open_external_viewer_settings,
                    icon='settings', testid='backup-external-viewer-settings')
                self.external_viewer_settings_button.set_visibility(False)
            with ui.element('div').classes('pv-gallery-scroll'):
                self.grid = BackupGrid().classes('pv-grid').props('data-testid=backup-grid')
                self.grid.on('open-tile', self._open_tile)
        self.apply_card_size(card_size)

    def change_size(self,size):
        if self.closed or not self.active:return
        if self.on_size_change:self.on_size_change(size)
        else:self.apply_card_size(size)

    def apply_card_size(self,size):
        if size not in MAX_COLUMNS:raise ValueError('invalid card size')
        if self.closed:return
        self.card_size=size;self.grid.style(f'--pv-max-cols:{MAX_COLUMNS[size]}')
        update_size_buttons(self.size_buttons,size)

    async def refresh(self):
        if self.closed or not self.active or self.busy:return
        self.external_viewer_settings_button.set_visibility(False)
        epoch=self.epoch;self.busy=True;self.refresh_button.disable()
        self.status.set_text('バックアップ一覧を読み込んでいます…')
        incoming=ExitStack()
        try:
            load_tiles = getattr(self.services, 'recent_backup_tiles', None)
            if load_tiles is not None:
                rows,missing=await load_tiles(incoming)
            else:
                rows,errors=await self.services.recent_viewer_backups()
                missing = len(errors)
            if self.closed or not self.active or epoch!=self.epoch:return
            self._publish_tiles(rows)
            self._pins.close()
            self._pins=incoming.pop_all()
            self.status.set_text((f'{len(rows)} 作者' + (f'・確認できない履歴 {missing} 件' if missing else ''))
                                 if rows or missing else 'まだバックアップ済みの作者がありません。')
            from ..shared_events import emit_shared
            suffix = ' 確認できない履歴があります。' if missing else ''
            emit_shared(self.services, f'直近のバックアップ: {len(rows)}件の履歴を表示しました。{suffix}',
                        level='error' if missing else 'normal')
        except Exception:
            if not self.closed and self.active and epoch==self.epoch:
                self.status.set_text('直近バックアップ履歴を確認できません。')
                from ..shared_events import emit_shared
                emit_shared(self.services, '直近バックアップ履歴を確認できません。', level='error')
        finally:
            incoming.close()
            self.busy=False
            if not self.closed:
                self.refresh_button.enable()
                if self.active and epoch!=self.epoch:background_tasks.create(self.refresh())

    def _publish_tiles(self, rows):
        tiles, by_author = [], {}
        for row in rows:
            author_id = row['author_id']
            author_name = row['author_name'] or author_id
            thumbnail = row['thumbnail']
            by_author[author_id] = row
            tiles.append(dict(author_id=author_id, author_name=author_name, thumbnail=thumbnail,
                              title=f'{author_name} ({author_id})\nクリックして開く',
                              label=f'保存先を開く：{author_name} ({author_id})…'))
        self.rows = rows
        self._rows_by_author = by_author
        self._tiles_revision += 1
        self.grid.props.update(tiles=tiles, revision=self._tiles_revision,
                               can_open=getattr(self.services, 'desktop', None) is not None)

    async def _open_tile(self, event):
        args = event.args
        if (self.closed or not self.active or getattr(self.services, 'desktop', None) is None
                or type(args) is not dict or type(args.get('revision')) is not int
                or args['revision'] != self._tiles_revision or type(args.get('author_id')) is not str):
            return
        row = self._rows_by_author.get(args['author_id'])
        if row is None:
            return
        await self.open_saved(row, self.epoch)

    def _open_external_viewer_settings(self):
        callback = getattr(self, '_on_open_preferences', None)
        if not callable(callback):
            return
        try:
            params = inspect.signature(callback).parameters
        except (TypeError, ValueError):
            params = {}
        if 'focus_key' in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
            callback(focus_key='external_viewer_path')
        else:
            callback()

    async def open_saved(self,row,epoch):
        if (self.closed or not self.active or epoch!=self.epoch
                or self._rows_by_author.get(row['author_id']) is not row):return
        try:
            if 'legacy' in row:
                await self.services.open_legacy_backup_author(row['legacy'], row['images'])
            elif 'catalog_token' in row:
                await self.services.open_external_saved(
                    row['work_id'], catalog_token=row['catalog_token'], author_id=row['author_id'],
                    containing_folder=True,
                    is_current=lambda: not self.closed and self.active and epoch == self.epoch
                    and self._rows_by_author.get(row['author_id']) is row)
            else:
                await self.services.open_viewer_backup(row['manifest'])
        except ExternalViewerError as error:
            if not self.closed and self.active and epoch==self.epoch:
                self.status.set_text(str(error))
                self.external_viewer_settings_button.set_visibility(callable(self._on_open_preferences))
        except Exception:
            if not self.closed and self.active and epoch==self.epoch:
                self.external_viewer_settings_button.set_visibility(False)
                self.status.set_text('作者の保存先を開けませんでした。フォルダ・ZIPの状態を確認してください。')
        else:
            if not self.closed and self.active and epoch==self.epoch:
                self.external_viewer_settings_button.set_visibility(False)

    def set_active(self,active):
        if self.closed:return
        changed=self.active!=bool(active);self.active=bool(active)
        if changed:
            self.epoch += 1
            self._publish_tiles(())
        if not self.active:
            self.external_viewer_settings_button.set_visibility(False)
            self._pins.close()
        if self.active and changed:background_tasks.create(self.refresh())

    def close(self):
        self.closed=True;self.active=False;self.epoch+=1
        self._pins.close()
