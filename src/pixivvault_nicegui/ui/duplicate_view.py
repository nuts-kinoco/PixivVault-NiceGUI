"""Duplicate review with explicit single/group-batch quarantine confirmation."""
from __future__ import annotations
import asyncio
from datetime import datetime
import inspect
import json
from functools import cached_property
from uuid import uuid4
from .view_lifetime import register_view_cleanup
from .image_failure import loading_image
from .manual_toolbar import manual_toolbar

from nicegui import ui
from ..duplicate_inspection import (
    visible_groups, visible_undecidable_groups,
    low_quality_keys, validate_selection, best_item_index,
)
from ..legacy_physical_restore import LEGACY_RESTORE_PREFIX
from .action_controls import danger_button, notify_action, primary_button, refresh_button
from .card_size_control import size_buttons, update_size_buttons
from .management_dialog import focus_after_dialog, managed_dialog

THUMB_SIZES = {'small':88, 'medium':144, 'large':200}
TRASH_LIST_PAGE_SIZE = 20

def format_trash_size(n):
    """Original gui.py:5599 `_format_size`: 95B / 1.5KB / 2.0MB (1024 based)."""
    for unit in ('B','KB','MB','GB'):
        if n<1024 or unit=='GB':
            return f'{n:.0f}{unit}' if unit=='B' else f'{n:.1f}{unit}'
        n/=1024
    return f'{n:.1f}TB'

def _format_quarantine_time(value):
    if not value:
        return '不明'
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed.astimezone().strftime('%Y-%m-%d %H:%M')
    except ValueError:
        return str(value)

def _format_quarantine_pages(pages, total_pages):
    page_list = ', '.join(f'p.{page}' for page in pages)
    if total_pages is not None:
        return f'隔離 {len(pages)} / 全{total_pages}ページ（{page_list}）'
    return f'隔離 {len(pages)}ページ（{page_list}）'

class DuplicateView:
    def __init__(self,source,*,open_trash=None,event_services=None):
        self.source=source;self.active=False;self.closed=False;self.busy=False
        self.event_services=event_services
        self.generation=0;self.selection_revision=0;self.scan_result=None;self.selections={};self.query=''
        self.thumb_size='medium';self.thumbnails=[]
        self.group_move_buttons={};self._confirmation=None;self._last_result=None
        self.group_low_buttons={}
        self.selection_boxes={};self._updating_selection_boxes=False
        self._planning_selection=False
        self._confirm_opener=None;self._restore_opener=None
        self._confirm_focus_target=None;self._restore_focus_target=None
        self._pending_restore_focus=None;self._pending_confirm_focus=None
        self._pending_quarantines=set()
        self._open_trash_callback=open_trash
        self._trash_epoch=0;self._trash_state='unloaded';self._trash_snapshot=None
        self._trash_reading=False;self._trash_opening=False;self._trash_emptying=False
        self._trash_moves=();self._trash_restore_buttons=[]
        self._trash_list_epoch=0;self._trash_list_state='unloaded';self._trash_listing=None
        self._trash_list_reading=False;self._trash_list_page=0;self._trash_issues_page=0
        self._opening_trash_list=False;self._trash_list_task=None
        self._restore_candidate=None
        self.mode='undecidable'  # Original gui.py:5022, 5445-5469.
        self.undecidable_groups=None
        self.undecidable_state='unloaded'
        self.undecidable_epoch=0
        self._undecidable_task=None
        self.client=ui.context.client
        with ui.column().classes('pv-metadata-view pv-tone-dedup w-full').props('data-testid=duplicate-view') as self.root:
            with ui.row().classes('pv-nav-fixed-tools pv-tone-toolbar w-full') as tools:
                ui.label('重複整理').classes('pv-library-heading pv-serif-heading')
                self.search=ui.input(placeholder='作者名・IDで絞り込む',on_change=lambda e:self.filter(e.value)).props('outlined dense clearable debounce=200 data-testid=duplicate-search')
                self.search.props['aria-label'] = '重複整理で作者名・IDを検索'
                self.mode_buttons={};self.mode_counts={}
                for label,key in (('自動判定できないもの','undecidable'),('似た画像の候補','near')):
                    button=ui.button(color=None,on_click=lambda _,value=key:self.set_mode(value)).props(
                        f'flat dense no-caps aria-pressed=false data-testid=duplicate-mode-{key}').classes('pv-dedup-chip').style('width:min(190px, 24vw)')
                    self.mode_buttons[key]=button
                    with button, ui.element('div').classes('pv-dedup-chip-content'):
                        ui.label(label)
                        self.mode_counts[key]=ui.label('–').classes('pv-dedup-chip-count')
                self.scan_button=primary_button('スキャンして更新',on_click=self.scan,icon='refresh',testid='duplicate-scan')
                self.scan_button.props('aria-label=スキャンして更新')
                self.trash_button=ui.button('ごみ箱',on_click=self.open_trash).props('flat dense no-caps data-testid=duplicate-trash')
                self.size_buttons=size_buttons(self.change_thumb_size, prefix='duplicate', small_first=False)
                update_size_buttons(self.size_buttons,self.thumb_size)
                self.low_button=ui.button('画質の低い方を一括で選ぶ',on_click=self.select_low).props('flat dense no-caps data-testid=duplicate-bulk-low')
            _, _, dedup_options = manual_toolbar(tools, 'dedup', (), title='注意事項')
            with ui.row().classes('pv-dedup-status w-full items-center gap-2'):
                self.notice=ui.label('まだスキャンしていません。').classes('pv-subtitle').props('role=status data-testid=duplicate-status')
                self.scan_progress=ui.label('').classes('pv-subtitle').props('role=status data-testid=duplicate-progress')
                if getattr(source, 'legacy', None) is not None:
                    self.legacy_notice = ui.label('旧フォルダ・ZIPも走査します。').classes('pv-subtitle')
                    with dedup_options:
                        ui.label('旧フォルダ・ZIPでは、確認後に画像を実移動して元ZIPを更新します。'
                                 '元の画像と同じドライブに控えを残すため、空き容量が必要です。').classes('pv-subtitle w-full')
            self.scan_bar=ui.linear_progress(value=0).props('data-testid=duplicate-progress-bar')
            self.skipped_notice=ui.label('').classes('whitespace-pre-line').props('role=alert data-testid=duplicate-skipped-authors')
            self.scan_progress.set_visibility(False);self.scan_bar.set_visibility(False);self.skipped_notice.set_visibility(False)
            self.recovery_notice=ui.label('').classes('pv-subtitle').props('role=status data-testid=duplicate-recovery-status')
            self.legacy_recover_button=ui.button('未完了の操作を復旧・再確認',on_click=self.recover_legacy).props('flat dense no-caps data-testid=duplicate-legacy-recover')
            self.legacy_recover_button.set_visibility(False)
            with ui.column().classes('w-full gap-1').props('data-testid=duplicate-undecidable-panel') as self.undecidable_panel:
                with ui.row().classes('w-full items-center gap-2'):
                    with ui.column().classes('flex-1 min-w-0 gap-0'):
                        ui.label('元のファイルに対応する作品を特定できなかった候補です。').classes('pv-subtitle')
                        self.undecidable_notice=ui.label('一覧を確認しています…').classes('pv-subtitle').props(
                            'role=status data-testid=duplicate-undecidable-status')
                    self.undecidable_refresh=refresh_button(self.refresh_undecidable,label='一覧を再読込',testid='duplicate-undecidable-refresh')
                self.undecidable_rows=ui.column().classes('w-full').props('data-testid=duplicate-undecidable-rows')
            with dedup_options:
                ui.label('似た画像は作者ごとに比較し、各組に1枚以上残します。移動前に対象を確認できます。'
                         '控えを残すため空き容量は増えません。').classes('pv-subtitle w-full')
            with ui.column().classes('pv-dedup-near w-full gap-1').props('data-testid=duplicate-near-panel') as self.near_panel:
                self.near_panel.style(f'--pv-dedup-thumbnail-size:{THUMB_SIZES[self.thumb_size]}px')
                with ui.column().classes('pv-dedup-list w-full gap-1'):
                    self.rows=ui.column().classes('w-full gap-2')
                    self.result_rows=ui.column().classes('w-full gap-1').props('data-testid=duplicate-item-results')
                with ui.row().classes('pv-dedup-selection w-full items-center gap-2'):
                    self.summary=ui.label('0枚選択中').classes('pv-subtitle').props('data-testid=duplicate-selection')
                    ui.space()
                    self.plan_button=ui.button('移動する対象を確認',on_click=self.plan).props('outline dense no-caps data-testid=duplicate-plan')
                    self.move_button=primary_button('選んだものをごみ箱へ移す…',on_click=lambda _:self.confirm(),testid='duplicate-move')
                    self.move_button.props['data-pv-focus-key'] = 'duplicate-move'
        register_view_cleanup(self.client, self.close)
        self._progress_timer=ui.timer(.2,self.refresh_scan_progress)
        self.render_undecidable()
        self.sync()
    @cached_property
    def trash_dialog(self):
        with self.root:
            with managed_dialog(return_focus=self.trash_button).props('transition-duration=150 data-testid=duplicate-trash-dialog') as dialog:
                with ui.card().classes('w-full').style('max-width:720px') as trash_card:
                    self.trash_title=ui.label('ごみ箱').classes('text-lg pv-dialog-title').props('data-testid=duplicate-trash-title')
                    dialog.props['aria-labelledby']=f'c{self.trash_title.id}'
                    # Original gui.py:5604-5702: title, one warning line, the typed count, 閉じる / 空にする.
                    self.trash_warning=ui.label('空にすると元に戻せません。件数を入力すると「空にする」が押せます。').classes('pv-subtitle')
                    self.trash_confirm_count=ui.input(label='件数を入力',on_change=lambda _:self.sync()).classes('pv-trash-count-input').props(
                        'outlined dense inputmode=numeric data-testid=duplicate-trash-confirm-count').style('width:140px')
                    # Only shown while loading, on errors or when something needs attention.
                    self.trash_status=ui.label('ごみ箱の内容は未確認です。').props(
                        'role=status data-testid=duplicate-trash-status')
                    with ui.expansion('ごみ箱の作品を見る',value=False,
                            on_value_change=self._on_trash_list_toggle).classes(
                            'w-full pv-trash-list-expansion').props(
                            'dense header-class=pv-focus-ring data-testid=duplicate-trash-list') as self.trash_list_section:
                        self.trash_list_status=ui.label('開くとごみ箱の作品を読み込みます。').classes('pv-subtitle').props(
                            'role=status data-testid=duplicate-trash-list-status')
                        self.trash_list_rows=ui.column().classes('pv-trash-list-rows w-full gap-1').props(
                            'data-testid=duplicate-trash-list-rows')
                        with ui.row().classes('pv-trash-pager w-full').props(
                                'data-testid=duplicate-trash-list-pager') as self.trash_list_pager:
                            self.trash_list_prev_button=ui.button('前のページ',
                                on_click=lambda:self.set_trash_list_page(self._trash_list_page-1)).props(
                                'flat dense no-caps data-testid=duplicate-trash-list-prev')
                            self.trash_list_page_label=ui.label('').classes('pv-subtitle').props(
                                'data-testid=duplicate-trash-list-page')
                            self.trash_list_next_button=ui.button('次のページ',
                                on_click=lambda:self.set_trash_list_page(self._trash_list_page+1)).props(
                                'flat dense no-caps data-testid=duplicate-trash-list-next')
                        self.trash_list_pager.set_visibility(False)
                        with ui.column().classes('pv-trash-issues w-full').props(
                                'data-testid=duplicate-trash-issues') as self.trash_issues_section:
                            self.trash_issues_title=ui.label('').classes('pv-trash-issues-title').props(
                                'data-testid=duplicate-trash-issues-title')
                            self.trash_issues_rows=ui.column().classes('pv-trash-issues-rows w-full gap-1').props(
                                'data-testid=duplicate-trash-issues-rows')
                            with ui.row().classes('pv-trash-pager w-full').props(
                                    'data-testid=duplicate-trash-issues-pager') as self.trash_issues_pager:
                                self.trash_issues_prev_button=ui.button('前のページ',
                                    on_click=lambda:self.set_trash_issues_page(self._trash_issues_page-1)).props(
                                    'flat dense no-caps data-testid=duplicate-trash-issues-prev')
                                self.trash_issues_page_label=ui.label('').classes('pv-subtitle').props(
                                    'data-testid=duplicate-trash-issues-page')
                                self.trash_issues_next_button=ui.button('次のページ',
                                    on_click=lambda:self.set_trash_issues_page(self._trash_issues_page+1)).props(
                                    'flat dense no-caps data-testid=duplicate-trash-issues-next')
                            self.trash_issues_pager.set_visibility(False)
                        self.trash_issues_section.set_visibility(False)
                    # Not in the original: kept (earlier requirements) but folded away by default.
                    with ui.expansion('詳細・復元').props('dense data-testid=duplicate-trash-details') as self.trash_details:
                        self.trash_copy_count=ui.label('ごみ箱の正常なファイル: 未確認').props(
                            'data-testid=duplicate-trash-copy-count')
                        self.trash_copy_bytes=ui.label('正常なファイルの容量: 未確認').props(
                            'data-testid=duplicate-trash-copy-bytes')
                        self.trash_excluded=ui.label('通常の一覧から除外中: 未確認').props(
                            'data-testid=duplicate-trash-excluded')
                        ui.label('作業中のファイルは件数と容量に含みません。'
                                 '元の保存記録と一覧から隠した記録は残ります。').classes('pv-subtitle')
                        self.trash_restore_rows=ui.column().classes('w-full').props(
                            'data-testid=duplicate-trash-move-recovery')
                        with ui.row().classes('w-full justify-end'):
                            self.trash_refresh_button=ui.button('再読込',on_click=self.refresh_trash).props(
                                'flat data-testid=duplicate-trash-refresh')
                            self.trash_open_button=ui.button('保存先を開く',on_click=self.open_trash_location).props(
                                'flat data-testid=duplicate-trash-open')
                            self.trash_original_open_button=ui.button('旧ごみ箱を開く',
                                on_click=self.open_original_trash_location).props('flat data-testid=duplicate-trash-open-original')
                            self.trash_original_open_button.set_visibility(
                                self._open_trash_callback is not None and getattr(self.source, 'legacy', None) is not None)
                            self.trash_open_button.tooltip('このアプリ専用のごみ箱フォルダをOSで開きます。'
                                if self._open_trash_callback is not None else
                                'この起動ではOSで開く操作を利用できません。')
                    with ui.row().classes('w-full justify-end'):
                        ui.button('閉じる',on_click=self.close_trash).classes('pv-focus-ring').props(
                            'flat autofocus data-testid=duplicate-trash-close')
                        self.trash_empty_button=danger_button('空にする',self.empty_trash,testid='duplicate-trash-empty')
        return dialog

    @cached_property
    def confirm_dialog(self):
        with self.root:
            with managed_dialog(focus_after_update=True, cancel=self.cancel_confirmation).props('persistent transition-duration=150 data-testid=duplicate-confirm-dialog') as dialog:
                with ui.card().classes('w-full').style('max-width:640px') as confirm_card:
                    self.confirm_title=ui.label().classes('text-lg pv-dialog-title').props('data-testid=duplicate-confirm-title')
                    dialog.props['aria-labelledby']=f'c{self.confirm_title.id}'
                    self.confirm_impact=ui.label().props('data-testid=duplicate-confirm-impact')
                    ui.label('各組に1枚以上残ります。').classes('pv-subtitle')
                    self.confirm_method=ui.label().classes('pv-subtitle')
                    self.relocation_choice=ui.checkbox(
                        '元の場所からも画像を移す（元の場所には残しません）',
                        value=False).props('data-testid=duplicate-physical-move')
                    ui.label('移してもごみ箱と退避先に控えが残るため、空き容量が増えるとは限りません。').classes('pv-subtitle')
                    self.confirm_rows=ui.column().classes('w-full').style('max-height:320px;overflow:auto')
                    with ui.row().classes('w-full justify-end'):
                        ui.button('キャンセル',on_click=self.cancel_confirmation).classes('pv-focus-ring').props('flat autofocus data-testid=duplicate-confirm-cancel')
                        self.confirm_button=danger_button('ごみ箱へ移す',self.execute_confirmation,testid='duplicate-confirm-execute')
                    self.relocation_choice.on_value_change(lambda _:self._sync_relocation_choice())

            dialog.on('hide',self._focus_after_quarantine)
        self.confirm_button.disable()
        return dialog

    @cached_property
    def restore_dialog(self):
        with self.root:
            with managed_dialog(focus_after_update=True, cancel=self.cancel_restore).props('persistent transition-duration=150 data-testid=duplicate-restore-dialog') as dialog:
                with ui.card().classes('w-full').style('max-width:560px') as restore_card:
                    self.restore_title=ui.label().classes('pv-dialog-title').props('data-testid=duplicate-restore-title')
                    dialog.props['aria-labelledby']=f'c{self.restore_title.id}'
                    ui.label('管理領域の検証済み隔離データから元ページを復元し、通常一覧の除外を解除します。'
                             '復元先が変更されている場合は上書きせず停止します。').classes('pv-subtitle')
                    with ui.row().classes('w-full justify-end'):
                        ui.button('キャンセル',on_click=self.cancel_restore).classes('pv-focus-ring').props(
                            'flat autofocus data-testid=duplicate-restore-cancel')
                        self.restore_button=ui.button('復元を確認して実行',on_click=self.execute_restore).classes('pv-focus-ring').props(
                            'data-testid=duplicate-restore-execute')

            dialog.on('hide',self._focus_after_restore)
        self.restore_button.disable()
        return dialog

    def refresh_scan_progress(self):
        if self.closed:return
        self.scan_progress.set_visibility(self.busy);self.scan_bar.set_visibility(self.busy)
        if not self.busy:return
        read=getattr(self.source,'progress_snapshot',None)
        value=read() if callable(read) else dict(phase='スキャンしています',done=0,total=0,author_id='')
        total=value['total'];done=value['done'];author=value.get('author_id','')
        text=value['phase']+(f' · 作者ID {author}' if author else '')+(f' · {done}/{total}' if total else '')
        self.scan_progress.set_text(text)
        self.scan_bar.set_value(min(1,done/total) if total else 0)
        self.scan_bar.props('indeterminate' if not total else 'indeterminate=false')
    def sync(self):
        legacy=getattr(self.source,'legacy',None)
        notice=getattr(legacy,'recovery_notice',None)
        self.recovery_notice.set_text(notice() if callable(notice) else '')
        recovery_status=getattr(legacy,'recovery_status',None)
        if callable(recovery_status) and recovery_status()['blocked_sources']:
            self.legacy_recover_button.set_visibility(True)
        enabled=self.active and not self.closed and not self.busy
        self.legacy_recover_button.set_enabled(enabled)
        self.scan_button.set_enabled(enabled and self.source is not None)
        self.trash_button.set_enabled(enabled and not self._trash_reading
            and callable(getattr(self.source,'quarantine_snapshot',None)))
        if 'trash_dialog' in self.__dict__:
            self.trash_refresh_button.set_enabled(enabled and self.trash_dialog.value
                and not self._trash_reading and not self._trash_opening)
            self.trash_open_button.set_enabled(enabled and self.trash_dialog.value
                and not self._trash_reading and not self._trash_opening
                and self._trash_state in ('ready','uncreated') and self._trash_snapshot is not None
                and (self._trash_state=='uncreated' or self._trash_snapshot.location is not None)
                and self._open_trash_callback is not None)
            self.trash_original_open_button.set_enabled(enabled and self.trash_dialog.value
                and not self._trash_reading and not self._trash_opening
                and self._open_trash_callback is not None and legacy is not None)
        self.low_button.set_enabled(enabled and self.mode=='near' and self.scan_result is not None)
        for button in self.size_buttons.values():button.set_enabled(enabled)
        self.plan_button.set_enabled(enabled and self.mode=='near' and any(self.selections.values()))
        self.move_button.set_enabled(enabled and self.mode=='near' and any(self.selections.values()))
        for gid,button in self.group_move_buttons.items():
            button.set_enabled(enabled and self.mode=='near' and bool(self.selections.get(gid)))
        for button in self.group_low_buttons.values():button.set_enabled(enabled and self.mode=='near')
        # The read-only planner does not own the selection. Other busy
        # operations (scan / accepted move) must not accept checkbox events.
        for box in self.selection_boxes.values():
            box.set_enabled(self.active and not self.closed and self.mode=='near'
                            and (not self.busy or self._planning_selection))
        if 'confirm_dialog' in self.__dict__:
            self.confirm_button.set_enabled(enabled and self._confirmation is not None)
        if 'restore_dialog' in self.__dict__:
            self.restore_button.set_enabled(enabled and self._restore_candidate is not None)
        if 'trash_dialog' in self.__dict__:
            can_empty=(enabled and self.trash_dialog.value and not self._trash_reading
                and not self._trash_opening and self._trash_state=='ready'
                and callable(getattr(self.source,'empty_trash',None))
                and getattr(self._trash_snapshot,'purgeable_count',0)>0)
            self.trash_confirm_count.set_enabled(bool(can_empty))
            self.trash_empty_button.set_enabled(bool(can_empty and self._trash_count_confirmed()))
            for button in self._trash_restore_buttons:
                button.set_enabled(enabled and self.trash_dialog.value and not self._trash_reading)
            list_ready=(enabled and self.trash_dialog.value and not self._trash_reading
                and not self._trash_list_reading and self._trash_list_state=='ready'
                and self._trash_listing is not None)
            works_count=len(self._trash_listing.works) if list_ready else 0
            works_pages=max(1,(works_count+TRASH_LIST_PAGE_SIZE-1)//TRASH_LIST_PAGE_SIZE)
            self.trash_list_prev_button.set_enabled(list_ready and self._trash_list_page>0)
            self.trash_list_next_button.set_enabled(list_ready and self._trash_list_page+1<works_pages)
            issues_count=len(self._trash_listing.issues) if list_ready else 0
            issues_pages=max(1,(issues_count+TRASH_LIST_PAGE_SIZE-1)//TRASH_LIST_PAGE_SIZE)
            self.trash_issues_prev_button.set_enabled(list_ready and self._trash_issues_page>0)
            self.trash_issues_next_button.set_enabled(list_ready and self._trash_issues_page+1<issues_pages)
        self.undecidable_refresh.set_enabled(enabled and self._has_undecidable_source()
            and self.undecidable_state!='loading')
        for name,button in self.mode_buttons.items():
            count=(len(self.undecidable_groups) if self.undecidable_state=='ready'
                   else None) if name=='undecidable' else (
                       len(self.scan_result.groups) if self.scan_result is not None else None)
            self.mode_counts[name].set_text(str(count) if count is not None else '–')
            text='自動判定できないもの' if name=='undecidable' else '似た画像の候補'
            button.props['aria-label']=f'{text}（{count if count is not None else "–"}）'
            button.props(f'aria-pressed={str(name==self.mode).lower()}')
            button.classes(add='pv-size-selected' if name==self.mode else 'pv-size-button',
                           remove='pv-size-button' if name==self.mode else 'pv-size-selected')
            button.set_enabled(enabled and (name!='near' or self.scan_result is not None))
        self.undecidable_panel.set_visibility(self.mode=='undecidable')
        self.near_panel.set_visibility(self.mode=='near')

    def _trash_current(self,epoch,generation):
        return (not self.closed and self.active and self.trash_dialog.value
            and epoch==self._trash_epoch and generation==self.generation)

    def _trash_list_current(self,list_epoch,trash_epoch,generation):
        return (self._trash_current(trash_epoch,generation)
            and list_epoch==self._trash_list_epoch)

    def _set_trash_link(self,snapshot):
        """Entry link like the original (gui.py:5612): ごみ箱 N件・容量."""
        text='ごみ箱'
        if snapshot is not None and getattr(snapshot,'state',None)=='ready' and hasattr(snapshot,'purgeable_count'):
            text=f'ごみ箱 {snapshot.purgeable_count}件・{format_trash_size(snapshot.purgeable_bytes)}'
        self.trash_button.set_text(text)

    async def refresh_trash_summary(self):
        reader=getattr(self.source,'quarantine_snapshot',None)
        if self.closed or not callable(reader):return
        try:snapshot=await asyncio.to_thread(reader)
        except Exception:return
        if not self.closed:self._set_trash_link(snapshot)

    def _schedule_trash_summary(self):
        task=getattr(self,'_summary_task',None)
        if self.closed or not self.active or (task is not None and not task.done()):return
        if not callable(getattr(self.source,'quarantine_snapshot',None)):return
        try:self._summary_task=asyncio.get_running_loop().create_task(
            self.refresh_trash_summary(),name='duplicate trash summary read')
        except RuntimeError:pass

    def _trash_count_confirmed(self):
        count=getattr(self._trash_snapshot,'purgeable_count',0)
        try:return count>0 and int(self.trash_confirm_count.value)==count
        except (TypeError,ValueError):return False

    def _render_trash(self):
        snapshot=self._trash_snapshot
        empty=(self._trash_state in ('ready','uncreated') and snapshot is not None
               and getattr(snapshot,'purgeable_count',None)==0
               and getattr(snapshot,'copy_count',None)==0
               and not getattr(snapshot,'excluded_pages',0) and not self._trash_moves
               and not any(getattr(snapshot,key,0) for key in ('missing_count','corrupt_count','unconfirmed_count')))
        for element in (self.trash_warning,self.trash_confirm_count,self.trash_empty_button):
            element.set_visibility(not empty and snapshot is not None and getattr(snapshot,'purgeable_count',0)>0)
        self.trash_list_section.set_visibility(not empty)
        self.trash_details.set_visibility(not empty)
        if snapshot is not None and hasattr(snapshot,'purgeable_count'):
            self.trash_title.set_text(f'ごみ箱 {snapshot.purgeable_count}件・{format_trash_size(snapshot.purgeable_bytes)}')
        else:
            self.trash_title.set_text('ごみ箱')
        if snapshot is not None:self._set_trash_link(snapshot)
        if snapshot is None:
            self.trash_copy_count.set_text('ごみ箱の正常なファイル: 未確認')
            self.trash_copy_bytes.set_text('正常なファイルの容量: 未確認')
            self.trash_excluded.set_text('通常の一覧から除外中: 未確認')
        else:
            self.trash_copy_count.set_text(f'ごみ箱の正常なファイル: {snapshot.copy_count}件')
            self.trash_copy_bytes.set_text(f'正常なファイルの容量: {format_trash_size(snapshot.copy_bytes)}')
            if (getattr(snapshot,'corrupt_count',0) or getattr(snapshot,'missing_count',0)
                    or getattr(snapshot,'unconfirmed_count',0)):
                self.trash_copy_bytes.set_text(f'正常なファイルの実測容量: {format_trash_size(snapshot.copy_bytes)}')
            self.trash_excluded.set_text(f'通常の一覧から除外中: {snapshot.excluded_pages}ページ')
        messages={
            'unloaded':'ごみ箱の内容は未確認です。',
            'loading':'ごみ箱を確認しています…',
            'uncreated':'ごみ箱はまだ作成されていません。初めてごみ箱に入れると作成されます。保存先を開くと親フォルダを表示します。',
            'error':'ごみ箱の内容を読み取れませんでした。再読込してください。',
        }
        self.trash_status.set_text(messages.get(self._trash_state,
            'ごみ箱にファイルはありません。' if snapshot is not None
            and snapshot.copy_count==0 else 'ごみ箱の内容を確認しました。'))
        if (snapshot is not None and snapshot.copy_count==0
                and (getattr(snapshot,'missing_count',0) or getattr(snapshot,'corrupt_count',0)
                     or getattr(snapshot,'unconfirmed_count',0))):
            self.trash_status.set_text('正常なファイルはありません。')
        if snapshot is not None and getattr(snapshot,'missing_count',0):
            self.trash_status.set_text(self.trash_status.text
                + f' ファイルが見つからない項目: {snapshot.missing_count}件（除外状態は維持しています）。')
        if snapshot is not None and getattr(snapshot,'corrupt_count',0):
            self.trash_status.set_text(self.trash_status.text
                + f' 破損・内容不一致の項目: {snapshot.corrupt_count}件（件数・容量には含めず、除外状態は維持しています）。')
        if snapshot is not None and getattr(snapshot,'unconfirmed_count',0):
            self.trash_status.set_text(self.trash_status.text
                + f'（確認できない項目: {snapshot.unconfirmed_count}件）')
        if (snapshot is not None and hasattr(snapshot,'purgeable_count')
                and snapshot.purgeable_count!=snapshot.copy_count):
            # The title and the typed count are what "empty" deletes (like the original,
            # every copy still present); the healthy-copy lines below count fewer.
            self.trash_status.set_text(self.trash_status.text
                + f' ごみ箱の件数（{snapshot.purgeable_count}件）には、壊れたファイルや復元済みの控えも含み、空にするとすべて削除されます。')
        self.trash_status.set_visibility(self.trash_status.text not in (
            'ごみ箱の内容を確認しました。','ごみ箱にファイルはありません。'))
        if empty:
            self.trash_status.set_text('ごみ箱は空です。')
            self.trash_status.set_visibility(True)
        if snapshot is None:
            self.trash_list_section.set_text('ごみ箱の作品を見る')
        else:
            issues_total=(getattr(snapshot,'corrupt_count',0)+getattr(snapshot,'missing_count',0)
                +getattr(snapshot,'unconfirmed_count',0))
            if issues_total:
                self.trash_list_section.set_text(
                    f'ごみ箱の作品を見る（除外中 {snapshot.excluded_pages}ページ・要確認 {issues_total}件）')
            elif snapshot.excluded_pages:
                self.trash_list_section.set_text(f'ごみ箱の作品を見る（除外中 {snapshot.excluded_pages}ページ）')
            else:
                self.trash_list_section.set_text('ごみ箱の作品を見る（0件）')
        self.trash_restore_rows.clear()
        self._trash_restore_buttons=[]
        if self._trash_state=='ready' and self._trash_moves:
            with self.trash_restore_rows:
                ui.label('元の場所に戻す').classes('pv-subtitle')
                for index, record in enumerate(self._trash_moves, 1):
                    operation_id,state,count,revision=record
                    legacy = operation_id.startswith(LEGACY_RESTORE_PREFIX)
                    label = '旧ライブラリ' if legacy else 'アプリ管理'
                    unit = operation_id.removeprefix(LEGACY_RESTORE_PREFIX)
                    with ui.row().classes('w-full items-start'):
                        with ui.expansion(f'{index}. {count}ページ（{label}）', value=False).classes('flex-1 min-w-0').props(
                                'dense header-class=pv-focus-ring data-testid=duplicate-restore-details'):
                            ui.label(f'{state} · 操作 {unit[:8]}').classes('pv-field-hint')
                        button=ui.button('元に戻す…',on_click=lambda e,v=record:self.confirm_restore(v,e.sender)).props(
                            'flat data-testid=duplicate-restore-choice')
                        button.props['data-operation-id'] = str(operation_id)
                        button.props['data-pv-focus-key'] = f'duplicate-restore:{operation_id}'
                        button.props['aria-label'] = f'{index}. {label}の{count}ページを元に戻す…'
                        self._trash_restore_buttons.append(button)

    def _render_trash_list(self):
        if 'trash_dialog' not in self.__dict__:
            return
        self.trash_list_rows.clear()
        self.trash_issues_rows.clear()
        self.trash_list_pager.set_visibility(False)
        self.trash_issues_pager.set_visibility(False)
        self.trash_issues_section.set_visibility(False)
        messages={
            'unloaded':'開くとごみ箱の作品を読み込みます。',
            'loading':'ごみ箱の作品を読み込んでいます…',
            'error':'ごみ箱の作品一覧を読み取れませんでした。再読込してください。',
            'unavailable':'ごみ箱の作品一覧はこの保存先では利用できません。',
        }
        listing=self._trash_listing
        if self._trash_list_state!='ready' or listing is None:
            self.trash_list_status.set_text(messages.get(self._trash_list_state,messages['unloaded']))
            return
        works=listing.works
        issues=listing.issues
        if not works and not issues:
            self.trash_list_status.set_text('ごみ箱の作品はありません。')
            return
        if works:
            self.trash_list_status.set_text(
                f'隔離中の作品: {len(works)}作品（通常の一覧から除外中: {listing.excluded_pages}ページ）')
            total_pages=max(1,(len(works)+TRASH_LIST_PAGE_SIZE-1)//TRASH_LIST_PAGE_SIZE)
            self._trash_list_page=max(0,min(self._trash_list_page,total_pages-1))
            start=self._trash_list_page*TRASH_LIST_PAGE_SIZE
            visible_works=works[start:start+TRASH_LIST_PAGE_SIZE]
            with self.trash_list_rows:
                for entry in visible_works:
                    author=entry.author_name or (f'作者ID {entry.author_id}' if entry.author_id else '作者不明')
                    page_text=_format_quarantine_pages(entry.excluded_pages,entry.total_pages)
                    time_text=_format_quarantine_time(entry.quarantined_at)
                    notes=[]
                    if entry.corrupt_count:notes.append(f'破損 {entry.corrupt_count}件')
                    if entry.missing_count:notes.append(f'実体不明 {entry.missing_count}件')
                    if entry.unconfirmed_count:notes.append(f'確認不可 {entry.unconfirmed_count}件')
                    if entry.purged_count:notes.append(f'コピー削除済み（除外維持） {entry.purged_count}件')
                    meta=f'{author} · {page_text} · 隔離日時: {time_text}'
                    if notes:meta+=' · '+' / '.join(notes)
                    with ui.column().classes('pv-trash-work-row w-full').props(
                            f'data-testid=duplicate-trash-work-row data-work-id={entry.work_id}'):
                        with ui.row().classes('w-full items-baseline justify-between gap-2'):
                            ui.label(entry.title or '（無題）').classes('pv-trash-work-title')
                            ui.label(f'ID: {entry.work_id}').classes('pv-trash-work-id')
                        ui.label(meta).classes('pv-subtitle pv-trash-work-meta')
            if total_pages>1:
                self.trash_list_page_label.set_text(
                    f'{self._trash_list_page+1} / {total_pages} ページ（全 {len(works)} 作品）')
                self.trash_list_pager.set_visibility(True)
        else:
            self.trash_list_status.set_text('通常の一覧から除外中の作品はありません（問題のある隔離コピーを確認してください）。')
        if issues:
            parts=[]
            if listing.corrupt_count:parts.append(f'破損 {listing.corrupt_count}件')
            if listing.missing_count:parts.append(f'実体不明 {listing.missing_count}件')
            if listing.unconfirmed_count:parts.append(f'確認不可 {listing.unconfirmed_count}件')
            breakdown=': '+'・'.join(parts) if parts else ''
            self.trash_issues_title.set_text(f'問題のある隔離コピー（計 {len(issues)}件{breakdown}）')
            issue_pages=max(1,(len(issues)+TRASH_LIST_PAGE_SIZE-1)//TRASH_LIST_PAGE_SIZE)
            self._trash_issues_page=max(0,min(self._trash_issues_page,issue_pages-1))
            start=self._trash_issues_page*TRASH_LIST_PAGE_SIZE
            visible_issues=issues[start:start+TRASH_LIST_PAGE_SIZE]
            kind_labels={'corrupt':'破損','missing':'実体不明','unconfirmed':'確認不可'}
            with self.trash_issues_rows:
                for issue in visible_issues:
                    badge=kind_labels.get(issue.kind,issue.kind)
                    author=issue.author_name or (f'作者ID {issue.author_id}' if issue.author_id else '作者不明')
                    meta=f'{author} · 隔離日時: {_format_quarantine_time(issue.quarantined_at)}'
                    with ui.column().classes('pv-trash-issue-row w-full').props(
                            f'data-testid=duplicate-trash-issue-row data-issue-kind={issue.kind} data-work-id={issue.work_id}'):
                        with ui.row().classes('w-full items-center gap-2'):
                            ui.label(badge).classes('pv-trash-issue-badge')
                            ui.label(issue.title or '（無題）').classes('pv-trash-work-title')
                            ui.label(f'ID: {issue.work_id} / p.{issue.page}').classes('pv-trash-work-id')
                        ui.label(meta).classes('pv-subtitle pv-trash-work-meta')
                        ui.label(f'理由: {issue.reason}').classes('pv-trash-issue-reason')
            if issue_pages>1:
                self.trash_issues_page_label.set_text(
                    f'{self._trash_issues_page+1} / {issue_pages} ページ（全 {len(issues)} 件）')
                self.trash_issues_pager.set_visibility(True)
            self.trash_issues_section.set_visibility(True)

    def _on_trash_list_toggle(self,event):
        if not event.value or self._opening_trash_list:
            return
        if (self.closed or not self.active or 'trash_dialog' not in self.__dict__
                or not self.trash_dialog.value or self._trash_reading or self._trash_list_reading):
            return
        if self._trash_list_state in ('unloaded','error'):
            try:
                self._trash_list_task=asyncio.get_running_loop().create_task(
                    self.refresh_trash_list(),name='duplicate trash list read')
            except RuntimeError:
                pass

    async def open_trash_list(self):
        if (self.closed or not self.active or 'trash_dialog' not in self.__dict__
                or not self.trash_dialog.value):
            return
        self._opening_trash_list=True
        try:
            self.trash_list_section.set_value(True)
        finally:
            self._opening_trash_list=False
        await self.refresh_trash_list()

    async def refresh_trash_list(self):
        if (self.closed or not self.active or self.busy or self._trash_reading
                or self._trash_list_reading or 'trash_dialog' not in self.__dict__
                or not self.trash_dialog.value):
            return
        reader=getattr(self.source,'quarantine_entries',None)
        if not callable(reader):
            self._trash_list_state='unavailable'
            self._trash_listing=None
            self._render_trash_list();self.sync()
            return
        self._trash_list_epoch+=1
        list_epoch,trash_epoch,generation=self._trash_list_epoch,self._trash_epoch,self.generation
        self._trash_list_reading=True
        self._trash_listing=None
        self._trash_list_state='loading'
        self._render_trash_list();self.sync()
        try:
            listing=await asyncio.to_thread(reader)
            if self._trash_list_current(list_epoch,trash_epoch,generation):
                self._trash_listing=listing
                self._trash_list_state='ready'
                self._render_trash_list()
        except Exception:
            if self._trash_list_current(list_epoch,trash_epoch,generation):
                self._trash_listing=None
                self._trash_list_state='error'
                self._render_trash_list()
        finally:
            self._trash_list_reading=False
            if not self.closed:self.sync()

    def set_trash_list_page(self,page):
        if self._trash_list_state!='ready' or self._trash_listing is None:
            return
        total=max(1,(len(self._trash_listing.works)+TRASH_LIST_PAGE_SIZE-1)//TRASH_LIST_PAGE_SIZE)
        target=max(0,min(int(page),total-1))
        if target==self._trash_list_page:
            return
        self._trash_list_page=target
        self._render_trash_list();self.sync()

    def set_trash_issues_page(self,page):
        if self._trash_list_state!='ready' or self._trash_listing is None:
            return
        total=max(1,(len(self._trash_listing.issues)+TRASH_LIST_PAGE_SIZE-1)//TRASH_LIST_PAGE_SIZE)
        target=max(0,min(int(page),total-1))
        if target==self._trash_issues_page:
            return
        self._trash_issues_page=target
        self._render_trash_list();self.sync()

    async def open_trash(self):
        if self.closed or not self.active or self.busy or self._trash_reading:return
        self.trash_dialog.open()
        await self.refresh_trash()

    def close_trash(self):
        self._trash_epoch+=1
        self._trash_list_epoch+=1
        if 'trash_dialog' in self.__dict__:
            if not self.closed:
                self.trash_confirm_count.set_value('')
                self.trash_list_section.set_value(False)
            self.trash_dialog.close()
        self.cancel_restore()
        self._trash_snapshot=None
        self._trash_moves=()
        self._trash_state='unloaded'
        self._trash_listing=None
        self._trash_list_state='unloaded'
        self._trash_list_page=0
        self._trash_issues_page=0
        if not self.closed:self.sync()

    async def refresh_trash(self):
        if (self.closed or not self.active or self.busy or self._trash_reading
                or 'trash_dialog' not in self.__dict__ or not self.trash_dialog.value):return
        self._trash_epoch+=1
        self._trash_list_epoch+=1
        epoch,generation=self._trash_epoch,self.generation
        self._trash_reading=True
        self._trash_snapshot=None
        self._trash_moves=()
        self._trash_state='loading'
        self._trash_listing=None
        self._trash_list_state='unloaded'
        self._trash_list_page=0
        self._trash_issues_page=0
        self.trash_confirm_count.set_value('')
        self._render_trash();self._render_trash_list();self.sync()
        try:
            reader=getattr(self.source,'quarantine_snapshot',None)
            if not callable(reader):raise RuntimeError('quarantine overview unavailable')
            snapshot=await asyncio.to_thread(reader)
            recoverable=getattr(self.source,'recoverable_moves',None)
            moves=await asyncio.to_thread(recoverable) if callable(recoverable) else ()
            if self._trash_current(epoch,generation):
                self._trash_snapshot=snapshot
                self._trash_moves=moves
                self._trash_state=snapshot.state
                self._render_trash()
        except Exception:
            if self._trash_current(epoch,generation):
                self._trash_snapshot=None
                self._trash_moves=()
                self._trash_state='error'
                self._render_trash()
        finally:
            self._trash_reading=False
            if not self.closed:self.sync()
        if (not self.closed and self._trash_current(epoch,generation)
                and self._trash_state in ('ready','uncreated')
                and self.trash_list_section.value):
            await self.refresh_trash_list()

    async def empty_trash(self):
        """Original gui.py:5640-5669: permanent deletion after the typed count matched."""
        emptier=getattr(self.source,'empty_trash',None)
        if (self.closed or not self.active or self.busy or self._trash_reading
                or 'trash_dialog' not in self.__dict__ or not self.trash_dialog.value
                or self._trash_state!='ready' or not callable(emptier)
                or not self._trash_count_confirmed()):return
        count=self._trash_snapshot.purgeable_count
        self.busy=True;self.sync()
        result=None
        def perform():
            from ..shared_events import emit_shared
            try:
                outcome=emptier(expected_count=count,confirmed=True)
            except Exception:
                emit_shared(self.event_services, 'ごみ箱を空にした結果を確認できません。', level='error')
                raise
            emit_shared(self.event_services, f'ごみ箱: {outcome.removed}件を完全に削除しました。失敗{outcome.failed}件。',
                        level='error' if outcome.failed else 'success')
            return outcome
        try:
            result=await asyncio.to_thread(perform)
        except Exception:
            result=None
        finally:
            self.busy=False
        if self.closed:return
        self.close_trash()
        if result is None:
            message='ごみ箱を空にできませんでした。内容が変わった可能性があります。ごみ箱を開き直して件数を確認してください。'
            notify_action(message,type='warning',important=True)
        else:
            self.scan_result=getattr(self.source,'latest_scan',None);self.selections={};self.render()
            # Original gui.py:5683: the same sentence, with the failure count appended.
            message=f'ごみ箱: {result.removed}件を完全に削除しました（除外の記録は残ります）'
            if result.failed:message+=f'・失敗 {result.failed}件'
            notify_action(message,type='warning' if result.failed else 'positive',important=bool(result.failed))
        self._schedule_trash_summary()
        self.notice.set_text(message)
        self.sync()

    def confirm_restore(self,record,opener=None):
        if (self.closed or not self.active or self.busy
                or 'trash_dialog' not in self.__dict__ or not self.trash_dialog.value
                or self._trash_reading or record not in self._trash_moves):return
        dialog = self.restore_dialog
        self._restore_candidate=record
        self._restore_opener=opener
        op_ids = [item[0] for item in self._trash_moves]
        neighbors = ()
        if record[0] in op_ids:
            idx = op_ids.index(record[0])
            neighbors = tuple(op_ids[i] for i in (idx + 1, idx - 1) if 0 <= i < len(op_ids))
        self._restore_focus_target = (record[0], neighbors)
        dialog.props['data-pv-focus-origin-key'] = f'duplicate-restore:{record[0]}'
        label = '旧ライブラリ' if record[0].startswith(LEGACY_RESTORE_PREFIX) else '管理領域'
        self.restore_title.set_text(f'{record[2]}ページを{label}のごみ箱から復元しますか？')
        dialog.open()
        self.sync()

    def cancel_restore(self):
        self._restore_candidate=None
        if 'restore_dialog' in self.__dict__:
            self.restore_dialog.close()
        if not self.closed:self.sync()

    def _restore_focus_selectors(self, target, opener=None):
        selectors = []
        if target is not None:
            op_id, neighbors = target
            selectors.append(f'[data-testid="duplicate-restore-choice"][data-operation-id={json.dumps(str(op_id))}]')
            for other_id in neighbors:
                selectors.append(f'[data-testid="duplicate-restore-choice"][data-operation-id={json.dumps(str(other_id))}]')
            selectors.append('[data-testid="duplicate-restore-choice"]')
        if opener is not None:
            selectors.append(f'#{opener.html_id}')
        selectors.append('[data-testid=duplicate-trash-close]')
        return tuple(selectors)

    def _focus_after_restore(self):
        opener,self._restore_opener=self._restore_opener,None
        target,self._restore_focus_target=self._restore_focus_target,None
        if self._pending_restore_focus is not None:
            return
        if (opener is not None or target is not None) and self.active and not self.closed and self.trash_dialog.value:
            focus_after_dialog(self.client, *self._restore_focus_selectors(target, opener),
                               dialog=self.restore_dialog)

    async def execute_restore(self):
        record=self._restore_candidate
        if (record is None or self.closed or not self.active or self.busy
                or record not in self._trash_moves):return
        self._restore_candidate=None
        self._pending_restore_focus = self._restore_focus_selectors(self._restore_focus_target, self._restore_opener)
        self.restore_dialog.close()
        self.busy=True;self.sync()
        completed=False;refresh_warning=False
        operation_id,_,_,revision=record
        legacy = operation_id.startswith(LEGACY_RESTORE_PREFIX)
        try:
            restorer=getattr(self.source,'restore_move',None)
            if not callable(restorer):raise RuntimeError('restore unavailable')
            await asyncio.to_thread(restorer,operation_id,expected_revision=revision)
            completed=True
            callback=getattr(self.source,'on_changed',None)
            if callable(callback):
                try:
                    value=callback()
                    if inspect.isawaitable(value):await value
                except Exception:
                    refresh_warning=True
            if not self.closed:
                self.scan_result=None;self.selections={};self.render()
                self._schedule_trash_summary()
                label = '旧ライブラリ' if legacy else '管理領域'
                self.notice.set_text(f'{label}の復元が完了しました。再スキャンしてください。'
                                     +(' ライブラリ表示も再読込してください。' if refresh_warning else ''))
        except Exception:
            if not completed and not self.closed:
                if legacy:
                    self.scan_result=None;self.selections={};self.render()
                    self.legacy_recover_button.set_visibility(True)
                    self.notice.set_text('復元を確定できませんでした。ごみ箱を閉じて「未完了の操作を復旧・再確認」を押してください。')
                else:
                    self.notice.set_text('復元を確定できませんでした。ごみ箱を再読込して状態を確認してください。')
        finally:
            self.busy=False
            pending_focus, self._pending_restore_focus = self._pending_restore_focus, None
            if not self.closed:
                self.sync()
                if self.trash_dialog.value:
                    await self.refresh_trash()
                    if pending_focus is not None and self.active and not self.closed and self.trash_dialog.value:
                        focus_after_dialog(self.client, *pending_focus, dialog=self.restore_dialog)

    async def open_original_trash_location(self):
        await self.open_trash_location(original=True)

    async def open_trash_location(self, *, original=False):
        if 'trash_dialog' not in self.__dict__:
            return
        button = self.trash_original_open_button if original else self.trash_open_button
        if not button.enabled:
            return
        epoch,generation=self._trash_epoch,self.generation
        self._trash_opening=True;self.sync()
        try:
            if original:
                await self._open_trash_callback(original=True)
            elif self._trash_state=='uncreated':
                await self._open_trash_callback(parent_if_uncreated=True)
            else:
                await self._open_trash_callback()
        except Exception:
            if self._trash_current(epoch,generation):
                message = ('旧ごみ箱を開けませんでした。画像保存先と同じ階層の quarantine を確認してください。'
                           if original else 'ごみ箱の保存先を開けませんでした。再読込して確認してください。')
                self.trash_status.set_text(message)
                self.trash_status.set_visibility(True)
        finally:
            self._trash_opening=False
            if not self.closed:self.sync()

    def _has_undecidable_source(self):
        reader=getattr(self.source,'undecidable_groups',None)
        return callable(reader) and bool(getattr(self.source,'undecidable_available',True))

    def set_mode(self,mode):
        if mode not in ('undecidable','near'):
            raise ValueError('invalid duplicate review mode')
        if self.closed or not self.active or self.busy or (
                mode=='near' and self.scan_result is None) or mode==self.mode:return
        self.mode=mode
        self.sync()  # Original switches mounted sections without rebuilding cards.

    async def refresh_undecidable(self):
        if self.closed or not self.active or self.undecidable_state=='loading':return
        if not self._has_undecidable_source():
            self.undecidable_state='unavailable';self.undecidable_groups=None
            self.render_undecidable();self.sync();return
        self.undecidable_epoch+=1;epoch=self.undecidable_epoch
        self.undecidable_state='loading';self.render_undecidable();self.sync()
        try:
            groups=await asyncio.to_thread(self.source.undecidable_groups)
            if self.closed or not self.active or epoch!=self.undecidable_epoch:return
            if groups is None:
                self.undecidable_groups=None;self.undecidable_state='unavailable'
            else:
                self.undecidable_groups=tuple(groups);self.undecidable_state='ready'
        except Exception:
            if self.closed or not self.active or epoch!=self.undecidable_epoch:return
            self.undecidable_groups=None;self.undecidable_state='error'
        finally:
            if not self.closed and self.active and epoch==self.undecidable_epoch:
                self.render_undecidable();self.sync()

    def render_undecidable(self):
        self.undecidable_rows.clear()
        if self.undecidable_state=='unavailable':
            self.undecidable_notice.set_text(
                '整理する保存作品はありません。' if self.source is None else
                '以前の保存履歴が未接続のため、この一覧は表示できません。')
            return
        if self.undecidable_state=='error':
            self.undecidable_notice.set_text('一覧を読み込めませんでした。再読込できます。')
            return
        if self.undecidable_state in ('unloaded','loading'):
            self.undecidable_notice.set_text('一覧を読み込んでいます…')
            return
        groups=visible_undecidable_groups(self.undecidable_groups,self.query,limit=None)
        shown=groups[:50]
        can_resolve=bool(getattr(self.source, 'can_resolve_undecidable', False))
        self.undecidable_notice.set_text(
            f'{len(shown)} / {len(groups)} 組を表示（全 {len(self.undecidable_groups)} 組）。'
            + ('' if can_resolve else '以前の履歴は読み取り専用です。作品を確定するには今の保存先をスキャンしてください。'))
        with self.undecidable_rows:
            if not groups:
                with ui.column().classes('pv-empty pv-dedup-undecidable-empty'):
                    ui.label('一致する候補はありません' if self.query else '自動判定できないものはありません').props(
                        'data-testid=duplicate-undecidable-empty')
                    if not self.query:
                        ui.label('手で判断が要る重複はありません').classes('pv-subtitle')
            for group in shown:
                candidates=group['candidates']
                sample=candidates[0] if candidates else {'author_name':'','title':''}
                with ui.card().classes('w-full').props('data-testid=duplicate-undecidable-group'):
                    ui.label(f"{sample.get('author_name') or ''} / {sample.get('title') or ''}")
                    ui.label('候補: '+' / '.join(str(c['work_id']) for c in candidates)).classes('pv-subtitle')
                    for candidate in candidates:
                        if can_resolve:
                            ui.button(f"{candidate.get('title') or ''}（{candidate['work_id']}）のものにする",
                                      on_click=lambda _e, g=group, wid=candidate['work_id']:
                                      self.resolve_undecidable(g, wid)).props('dense no-caps')
                        else:
                            ui.label(f"{candidate.get('title') or ''}（{candidate['work_id']}）")
            if len(groups)>len(shown):
                ui.label(f'先頭{len(shown)}件のみ表示・残り{len(groups)-len(shown)}件').classes('pv-subtitle')

    async def resolve_undecidable(self, group, work_id):
        if self.closed or not self.active or self.busy or self.undecidable_state != 'ready':
            return
        self.busy=True
        self.sync()
        try:
            groups=await asyncio.to_thread(self.source.resolve_undecidable, group, work_id)
            if not self.closed and self.active:
                self.undecidable_groups=tuple(groups)
                self.render_undecidable()
        except Exception:
            if not self.closed and self.active:
                self.undecidable_notice.set_text('対応付けを保存できませんでした。再読込して確認してください。')
        finally:
            self.busy=False
            if not self.closed:self.sync()
    async def scan(self):
        if self.source is None or self.closed or not self.active or self.busy:return
        self.busy=True;self.generation+=1;generation=self.generation;self.sync();self.notice.set_text('スキャンしています…')
        self.skipped_notice.set_text('');self.skipped_notice.set_visibility(False)
        self.refresh_scan_progress()
        def perform_scan():
            from ..shared_events import emit_shared
            try:
                result=self.source.scan()
            except Exception:
                if not self.closed:
                    emit_shared(self.event_services, '重複整理スキャンの結果を確認できません。', level='error')
                raise
            unreadable=len(result.unreadable); skipped=len(result.skipped_authors)
            if unreadable or skipped:
                emit_shared(self.event_services,
                            f'重複整理スキャン: 読取失敗{unreadable}件・上限超過{skipped}作者。',
                            level='error' if unreadable else 'normal')
            return result
        try:
            result=await asyncio.to_thread(perform_scan)
            if self.closed or not self.active or generation!=self.generation:return
            self.scan_result=result;self.selections={}
            self.skipped_notice.set_text('\n'.join(f'上限超過: 作者ID {aid} · {count}枚（上限2000枚）'
                                                  for aid,count in result.skipped_authors))
            self.skipped_notice.set_visibility(bool(result.skipped_authors))
            self.notice.set_text(f'{len(result.groups)}組・{result.scanned_files}枚を確認／読取失敗{len(result.unreadable)}枚／上限超過{len(result.skipped_authors)}作者')
            self.render()
            # The two sections have distinct sources. A managed scan cannot
            # synthesize undecidable file_ledger rows; refresh only if supplied.
            if self._has_undecidable_source():
                await self.refresh_undecidable()
        except Exception:
            if not self.closed and self.active and generation==self.generation:
                self.scan_result=None;self.selections={};self.render();self.notice.set_text('保存済み画像の整合性を確認できません。再試行してください。')
        finally:self.busy=False;self.refresh_scan_progress();self.sync()
    def filter(self,value):
        self.query=str(value or '')
        self.render()
        self.render_undecidable()
    def render(self):
        self.selection_revision+=1;revision=self.selection_revision
        groups=visible_groups(self.scan_result,self.query) if self.scan_result is not None else ()
        self.selections={g.group_id:self.selections.get(g.group_id,set()) for g in groups}
        self.rows.clear();self.thumbnails=[];self.group_move_buttons={};self.group_low_buttons={};self.selection_boxes={}
        with self.rows:
            if not groups:
                if self.scan_result is None:
                    ui.label('似た画像はまだスキャンしていません。').classes('pv-empty').props('data-testid=duplicate-near-empty')
                elif self.query and self.scan_result.groups:
                    ui.label('一致する候補はありません').classes('pv-empty').props('data-testid=duplicate-near-empty')
                else:
                    ui.label('似た画像の候補はありません').classes('pv-empty').props('data-testid=duplicate-near-empty')
            for group in groups:
                with ui.card().classes('pv-dedup-card w-full').props('data-testid=duplicate-near-group') as card:
                    card.props['data-author-id'] = str(group.author_id)
                    with ui.column().classes('pv-dedup-card-heading gap-1'):
                        group_heading = f'{group.author_name or group.author_id} · {len(group.items)}枚'
                        heading_label = ui.label(group_heading).classes('pv-card-title')
                        heading_label.props['title'] = group_heading
                        ui.label('見た目の差 '+ '/'.join(str(d) for _,_,d in group.edges)).classes('pv-subtitle')
                    visible_items = group.items[:5]
                    with ui.row().classes('pv-dedup-card-thumbnails gap-2').style(
                        f'--pv-dedup-visible-tiles:{len(visible_items)}'
                    ):
                        for item in visible_items:
                            with ui.column().classes('pv-dedup-tile gap-0'):
                                with ui.element('div').classes('relative max-w-full'):
                                    if item.thumb_b64:thumb=loading_image('data:image/jpeg;base64,'+item.thumb_b64).props('fit=contain')
                                    else:thumb=ui.label('サムネイルを表示できません').classes('pv-empty pv-dedup-thumb-empty')
                                    pixels=THUMB_SIZES[self.thumb_size]
                                    thumb.style(f'width:{pixels}px;height:{pixels}px').classes('max-w-full').props('data-testid=duplicate-thumbnail')
                                    self.thumbnails.append(thumb)
                                filename = item.filename or f'作品 {item.work_id}・{item.page}ページ'
                                with ui.row().classes('pv-dedup-caption w-full items-center no-wrap'):
                                    cb=ui.checkbox(value=item.key in self.selections[group.group_id]).classes('pv-dedup-candidate pv-hit28').props(
                                        f'dense size=xs aria-label=隔離候補 data-testid=duplicate-select-{group.author_id}-{item.work_id}-{item.page}')
                                    cb.tooltip('隔離候補')
                                    self.selection_boxes[(group.group_id,item.key)]=cb
                                    cb.on_value_change(lambda e,gid=group.group_id,key=item.key,revision=revision:self.toggle(gid,key,e.value,revision))
                                    title=ui.label(filename).classes('pv-card-title')
                                    title.props['title'] = filename
                                quality = 'この組で最大' if group.items.index(item)==best_item_index(group.items) else '低画質候補'
                                quality_class = 'pv-dedup-quality-best' if quality == 'この組で最大' else 'pv-dedup-quality-low'
                                ui.badge(quality, color=None).classes(f'pv-dedup-quality {quality_class}').props('data-testid=duplicate-quality')
                                ui.label(f'{item.width}×{item.height} · {item.file_size} bytes').classes('pv-subtitle')
                        if len(group.items)>5:ui.label(f'+{len(group.items)-5}枚（非表示の画像は選択しません）')
                    with ui.column().classes('pv-dedup-card-actions gap-1'):
                        group_btn = ui.button(
                            'この組の選択画像をごみ箱へ移す…',
                            on_click=lambda _,gid=group.group_id,rev=revision:self.confirm(gid,rev),
                        ).props('outline dense no-caps data-testid=duplicate-group-move')
                        group_btn.props['data-group-id'] = str(group.group_id)
                        group_btn.props['data-pv-focus-key'] = f'duplicate-group-move:{group.group_id}'
                        self.group_move_buttons[group.group_id] = group_btn
                        self.group_low_buttons[group.group_id]=ui.button('この組の画質の低い方を選ぶ',
                            on_click=lambda _,gid=group.group_id,rev=revision:self.select_group_low(gid,rev)).props('flat dense no-caps data-testid=duplicate-group-low')
            total=len(visible_groups(self.scan_result,self.query,limit=None)) if self.scan_result is not None else 0
            if total>len(groups):ui.label(f'先頭{len(groups)}件のみ表示・残り{total-len(groups)}件')
        self.update_summary()
    def change_thumb_size(self,size):
        if size not in THUMB_SIZES:raise ValueError('invalid thumbnail size')
        if self.closed or not self.active or self.busy or size==self.thumb_size:return
        self.thumb_size=size
        pixels=THUMB_SIZES[size]
        self.near_panel.style(f'--pv-dedup-thumbnail-size:{pixels}px')
        for thumb in self.thumbnails:thumb.style(f'width:{pixels}px;height:{pixels}px')
        update_size_buttons(self.size_buttons,size)
    def update_summary(self):
        if self.notice.text.startswith('移動対象 '):
            self.notice.set_text('選択が変わりました。移動する対象をもう一度確認してください。')
        selected={key for keys in self.selections.values() for key in keys}
        items=tuple(p for g in self.scan_result.groups for p in g.items if p.key in selected) if self.scan_result else ()
        groups=sum(bool(keys) for keys in self.selections.values())
        size = format_trash_size(sum(p.file_size for p in items))
        self.summary.set_text(f'{groups}組・{len(items)}枚選択中・{size}');self.sync()
    async def recover_legacy(self):
        if self.closed or not self.active or self.busy:return
        callback=getattr(self.source,'recover_legacy',None)
        if not callable(callback):return
        generation=self.generation;self.busy=True;self.sync()
        try:
            result=await asyncio.to_thread(callback)
            refresh_warning=False
            changed=getattr(self.source,'on_changed',None)
            if callable(changed):
                try:
                    value=changed()
                    if inspect.isawaitable(value):await value
                except Exception:
                    refresh_warning=True
            if self.closed or not self.active or generation!=self.generation:return
            self.scan_result=result;self.render()
            self.legacy_recover_button.set_visibility(False)
            self._schedule_trash_summary()
            self.notice.set_text('保存状態を確認しました。残る項目を確認してください。'
                                 +(' ライブラリ表示も再読込してください。' if refresh_warning else ''))
        except Exception:
            if not self.closed:self.notice.set_text('復旧を確認できません。退避を保持しています。保存先の状態を確認してください。')
        finally:self.busy=False;self.sync()
    def toggle(self,gid,key,value,revision):
        if self._updating_selection_boxes:return
        if self.closed or not self.active or revision!=self.selection_revision or self.scan_result is None:return
        if self.busy and not self._planning_selection:
            # A client event may already be queued when the controls disable.
            self._refresh_selection_boxes()
            return
        changed={g:set(v) for g,v in self.selections.items()};chosen=changed.setdefault(gid,set())
        chosen.add(key) if value else chosen.discard(key)
        try:validate_selection(self.scan_result,changed,self.query)
        except ValueError:self.notice.set_text('全選択を戻しました。各組に1枚以上残します。');self.render();return
        self.selections=changed;self.update_summary()
    def select_low(self):
        if self.closed or not self.active or self.busy or self.scan_result is None:return
        self.selections={g.group_id:set(low_quality_keys(g)) for g in visible_groups(self.scan_result,self.query)}
        self._refresh_selection_boxes()
    def select_group_low(self,gid,revision):
        if self.closed or not self.active or self.busy or revision!=self.selection_revision or self.scan_result is None:return
        group=next((g for g in visible_groups(self.scan_result,self.query) if g.group_id==gid),None)
        if group is None:return
        self.selections[gid]=set(low_quality_keys(group));self._refresh_selection_boxes()
    def _refresh_selection_boxes(self):
        self._updating_selection_boxes=True
        try:
            for (gid,key),box in self.selection_boxes.items():
                box.set_value(key in self.selections.get(gid,()))
        finally:
            self._updating_selection_boxes=False
        self.update_summary()
    async def plan(self):
        if self.closed or not self.active or self.busy or self.scan_result is None:return
        selected=self._selected()
        self._planning_selection=True;self.busy=True;generation=self.generation;revision=self.selection_revision;self.sync()
        try:
            plan=await asyncio.to_thread(self.source.plan,self.scan_result,selected,self.query)
            if self.closed or not self.active or generation!=self.generation or revision!=self.selection_revision:return
            if self._selected()!=selected:
                self.notice.set_text('選択が変わりました。移動する対象をもう一度確認してください。')
                return
            self.summary.set_text(f'{len(plan.remaining)}組・{len(plan.items)}枚・{format_trash_size(plan.bytes_count)} の隔離候補。ファイルは移動していません。')
            self.notice.set_text(f'移動対象 {len(plan.items)}枚・ファイルは移動していません。')
        except Exception:
            if not self.closed and self.active and generation==self.generation:self.notice.set_text('選択または保存結果が変わりました。再スキャンしてください。')
        finally:self._planning_selection=False;self.busy=False;self.sync()

    def _selected(self,group_id=None):
        return {gid:frozenset(keys) for gid,keys in self.selections.items()
                if keys and (group_id is None or gid==group_id)}

    def cancel_confirmation(self):
        self._confirmation=None
        if 'confirm_dialog' in self.__dict__:
            self.confirm_dialog.close()
            self.relocation_choice.set_value(False)
        if not self.closed:self.sync()

    def _confirm_focus_selectors(self, target, opener=None):
        selectors = []
        root = f'#{self.root.html_id}'
        if target is not None:
            group_id, neighbors = target
            if group_id is not None:
                selectors.append(f'{root} [data-testid="duplicate-group-move"][data-group-id={json.dumps(str(group_id))}]')
                for other_id in neighbors:
                    selectors.append(f'{root} [data-testid="duplicate-group-move"][data-group-id={json.dumps(str(other_id))}]')
                selectors.append(f'{root} [data-testid="duplicate-group-move"]')
            else:
                selectors.append(f'#{self.move_button.html_id}')
        if opener is not None:
            selectors.append(f'#{opener.html_id}')
        selectors.extend((f'#{self.search.html_id} input', f'{root} .pv-library-heading'))
        return tuple(selectors)

    def _focus_after_quarantine(self):
        opener,self._confirm_opener=self._confirm_opener,None
        target,self._confirm_focus_target=self._confirm_focus_target,None
        if self._pending_confirm_focus is not None:
            return
        if (opener is not None or target is not None) and self.active and not self.closed:
            focus_after_dialog(self.client, *self._confirm_focus_selectors(target, opener),
                               dialog=self.confirm_dialog)
    def _sync_relocation_choice(self):
        move=self.relocation_choice.value is True
        if move:
            self.confirm_button.set_text('元の場所からごみ箱へ移す')
        else:
            self.confirm_button.set_text('ごみ箱にコピーして一覧から隠す')
        if self._confirmation is not None:
            plan=self._confirmation[0]
            if all(item.source=='legacy' for item in plan.items):
                method='元フォルダから実移動し、元ZIPから対象画像を除いて更新します。操作前のデータは退避先に保持します。'
            elif move:
                method='画像をごみ箱へ移し、一覧から隠します。元の場所には残りません。'
            else:
                method='画像をごみ箱にコピーし、一覧から隠します。元の画像はそのまま残ります。'
            self.confirm_method.set_text(method)

    async def confirm(self,group_id=None,expected_revision=None):
        if (self.closed or not self.active or self.busy or self.mode!='near'
                or self.scan_result is None
                or expected_revision is not None and expected_revision!=self.selection_revision):return
        selected=self._selected(group_id)
        if not selected:return
        generation=self.generation;revision=self.selection_revision;scan=self.scan_result
        self._planning_selection=True;self.busy=True;self.sync()
        try:
            plan=await asyncio.to_thread(self.source.plan,scan,selected,self.query)
            if self.closed or not self.active or generation!=self.generation or revision!=self.selection_revision:return
            if self._selected(group_id)!=selected:
                self.notice.set_text('選択が変わりました。移動する対象をもう一度確認してください。')
                return
            if not plan.mutation_allowed:
                self.notice.set_text(plan.blocked_reason)
                return
            dialog = self.confirm_dialog
            self._confirmation=(plan,generation,revision,uuid4().hex,group_id,selected)
            legacy=all(item.source=='legacy' for item in plan.items)
            self.relocation_choice.set_text('旧フォルダの実移動・元ZIPの更新を行う'
                if legacy else '元の場所からも画像を移す（元の場所には残しません）')
            self.relocation_choice.set_value(legacy)
            self._sync_relocation_choice()
            self.relocation_choice.set_enabled(all(item.source=='managed' for item in plan.items))
            self.confirm_title.set_text(f'{len(plan.items)}枚をごみ箱に入れますか？（{len(plan.remaining)}組）')
            self.confirm_impact.set_text(
                f'対象 {plan.bytes_count} bytes。元データの退避対象 {plan.backup_bytes} bytes。'
                '旧ZIPは対象画像だけを除いて更新し、フォルダ画像は実移動します。'
                '退避・再構築・検証コピー分の追加容量が必要です。失敗項目は元へ戻し、未処理候補を残します。'
                if legacy else f'対象 {plan.bytes_count} bytes。選択した管理画像だけに適用します。')
            self.confirm_rows.clear()
            chosen={item.key for item in plan.items}
            with self.confirm_rows:
                for group in plan.groups:
                    with ui.column().classes('w-full'):
                        ui.label(group.author_name or f'作者ID {group.author_id}').classes('text-weight-medium')
                        for item in group.items:
                            if item.key in chosen:
                                ui.label(f'{item.filename or item.work_id} · 元の{item.page}ページ · {item.file_size} bytes')
                                if item.store_name:ui.label(f'対象の保存ファイル: {item.store_name}')
            self._confirm_opener=self.move_button if group_id is None else self.group_move_buttons.get(group_id)
            group_order = list(self.group_move_buttons.keys())
            neighbors = ()
            if group_id is not None and group_id in group_order:
                idx = group_order.index(group_id)
                neighbors = tuple(group_order[i] for i in (idx + 1, idx - 1) if 0 <= i < len(group_order))
            self._confirm_focus_target = (group_id, neighbors)
            dialog.props['data-pv-focus-origin-key'] = ('duplicate-move' if group_id is None
                                                        else f'duplicate-group-move:{group_id}')
            dialog.open()
        except Exception:
            if not self.closed and self.active and generation==self.generation:
                self.notice.set_text('選択や保存世代が変わりました。再スキャンして確認してください。')
        finally:
            self._planning_selection=False;self.busy=False
            if not self.closed:self.sync()

    async def _execute_accepted(self,plan,operation_id,physical_move=False):
        from ..shared_events import emit_shared
        try:
            if physical_move:
                result=await asyncio.to_thread(self.source.execute,plan,operation_id=operation_id,
                                               mode='move',confirmed_move=True)
            else:
                result=await asyncio.to_thread(self.source.execute,plan,operation_id=operation_id)
        except Exception:
            emit_shared(self.event_services, '重複整理の結果を確認できません。', level='error')
            callback=getattr(self.source,'on_changed',None)
            if callable(callback):
                try:
                    update=callback()
                    if inspect.isawaitable(update):await update
                except Exception:
                    pass
            raise
        unprocessed = len(getattr(result, 'unprocessed', ()))
        recovery_required = bool(getattr(result, 'recovery_required', False))
        message = f'重複整理: {len(result.committed)}件を隔離しました。失敗{len(result.failed)}件。'
        if unprocessed:
            message += f'未処理{unprocessed}件。'
        if recovery_required:
            message += '保存状態の再確認が必要です。'
        emit_shared(self.event_services, message,
                    level='error' if result.failed or unprocessed or recovery_required else 'success')
        self._last_result=result
        refresh_warning=False
        if result.committed:
            callback=getattr(self.source,'on_changed',None)
            if callable(callback):
                try:
                    update=callback()
                    if inspect.isawaitable(update):await update
                except Exception:
                    refresh_warning=True
        return result,refresh_warning

    async def execute_confirmation(self):
        pending=self._confirmation
        if pending is None or self.closed or not self.active or self.busy:return
        physical_move=self.relocation_choice.value is True
        plan,generation,revision,operation_id,group_id,selected=pending
        if (self.mode!='near' or self.scan_result is None
                or generation!=self.generation or revision!=self.selection_revision
                or self.scan_result.scan_id!=plan.scan_id or self._selected(group_id)!=selected):
            self.cancel_confirmation()
            self.notice.set_text('選択が変わりました。確認を開き直してください。')
            return
        self._pending_confirm_focus = self._confirm_focus_selectors(self._confirm_focus_target, self._confirm_opener)
        self._confirmation=None;self.confirm_dialog.close();self.busy=True
        self.summary.set_text('隔離処理中です。結果を確認してください。')
        self.sync()
        result=None;cancelled=False
        accepted=asyncio.create_task(self._execute_accepted(plan,operation_id,physical_move),
                                     name='accepted managed quarantine')
        self._pending_quarantines.add(accepted)
        accepted.add_done_callback(self._pending_quarantines.discard)
        try:
            while True:
                try:
                    result,refresh_warning=await asyncio.shield(accepted)
                    break
                except asyncio.CancelledError:
                    if accepted.cancelled():raise
                    cancelled=True
                    # Another cancel may arrive while draining. Keep every
                    # await shielded, including the post-commit refresh.
                    continue
            if not cancelled and not self.closed and self.active and generation==self.generation:
                self.scan_result=self.source.latest_scan
                remaining={p.key for p in (*result.failed,*getattr(result,'unprocessed',()))}
                self.selections={g.group_id:{p.key for p in g.items if p.key in remaining} for g in self.scan_result.groups}
                self.render();self.result_rows.clear()
                self.legacy_recover_button.set_visibility(getattr(result,'recovery_required',False)
                                                         and any(item.source=='legacy' for item in plan.items))
                with self.result_rows:
                    for item in getattr(result,'item_results',()):
                        label={'success':'成功','failed':'失敗','unprocessed':'未処理'}[item.status]
                        ui.label(f'{item.filename or item.key}: {label} {item.reason}')
                    for item, status in getattr(result,'relocation_results',()):
                        ui.label(f'{item.key}: {status}')
                message=f'{len(result.committed)}枚を隔離しました・失敗{len(result.failed)}枚。'
                if getattr(result,'relocation_results',()):
                    message=f'{len(result.committed)}枚の隔離コピーを保存しました・コピー失敗{len(result.failed)}枚。'
                message+=('物理移動は途中で停止しました。ごみ箱の詳細・復元で状態を確認してください。'
                          if getattr(result,'relocation_results',()) else
                          '元ZIPを更新し、画像を移動しました。操作前の退避を保持しています。未処理候補は一覧に残しています。'
                          if any(item.source=='legacy' for item in result.committed) else
                          '元ページを隔離先へ物理移動しました。' if physical_move and result.committed
                          else '隔離コピーを保存して一覧から除外しました。' if result.committed
                          else '完了した項目はありません。失敗・未処理の項目を確認してください。')
                if getattr(result,'unprocessed',()):message+=f' 未処理{len(result.unprocessed)}枚。復旧状態を確認してください。'
                if getattr(result,'recovery_required',False) and not getattr(result,'relocation_results',()):message+=' 保存状態の再確認が必要です。復旧ボタンから確認してください。'
                if result.cleanup_warning:message+=' 一時領域の後始末を確認してください。'
                if refresh_warning:message+=' ライブラリ表示を再読込してください。'
                self.notice.set_text(message)
                self._schedule_trash_summary()
                needs_attention=bool(result.failed or getattr(result,'unprocessed',())
                                     or getattr(result,'recovery_required',False)
                                     or result.cleanup_warning or refresh_warning)
                notify_action(message,type='warning' if needs_attention else 'positive',important=needs_attention)
            if cancelled:raise asyncio.CancelledError()
        except asyncio.CancelledError:
            raise
        except Exception:
            if cancelled:raise asyncio.CancelledError()
            if not self.closed and self.active:
                self.render()
                if generation==self.generation:
                    if result is not None and result.committed:
                        self.notice.set_text(f'{len(result.committed)}枚の隔離は完了しています。表示を再読込してください。')
                    else:
                        self.notice.set_text('隔離対象の状態を確認できません。再スキャンし、ごみ箱の詳細・復元も確認してください。')
        finally:
            self.busy=False
            pending_focus, self._pending_confirm_focus = self._pending_confirm_focus, None
            if not self.closed:
                if self.active and generation!=self.generation:self.render()
                self.sync()
                if pending_focus is not None and self.active:
                    focus_after_dialog(self.client, *pending_focus, dialog=self.confirm_dialog)
    def set_active(self,active):
        next_active=bool(active) and not self.closed
        if self.active!=next_active:
            self.generation+=1
            self.undecidable_epoch+=1
            if not next_active and self.undecidable_state=='loading':
                self.undecidable_state='unloaded'
        self.active=next_active
        if not self.active:
            self.cancel_confirmation()
            self.close_trash()
        if self.active:
            latest=getattr(self.source,'latest_scan',None)
            if latest is not None and latest is not self.scan_result:
                self.scan_result=latest;self.selections={};self.render()
        if self.active and self.undecidable_state=='unloaded':
            if self._has_undecidable_source():
                self._undecidable_task=asyncio.create_task(
                    self.refresh_undecidable(),name='duplicate undecidable ledger read')
            else:
                self.undecidable_state='unavailable'
            self.render_undecidable()
        if self.active:self._schedule_trash_summary()
        self.sync()
    def close(self):
        self._progress_timer.deactivate()
        self.closed=True;self.active=False;self.generation+=1;self.undecidable_epoch+=1
        # Accepted tasks retain their own source/result and remain tracked until
        # copying and refresh finish. Deleting the client must not cancel them.
        self.cancel_confirmation();self.close_trash();self.sync()
