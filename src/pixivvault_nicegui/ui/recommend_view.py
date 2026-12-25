"""Recommendation shelves with explicit refresh, paging and sidecar preferences."""
from __future__ import annotations
import asyncio
import inspect
import logging
from base64 import b64encode
from dataclasses import replace
from uuid import uuid4
from types import SimpleNamespace
from .view_lifetime import register_view_cleanup

from nicegui import background_tasks, core, ui

from .image_failure import image_failure_slot, loading_image
from .management_dialog import bind_menu_open_focus, focus_region, managed_dialog
from ..learning_service import notify_shadow
from ..recommendation_state import LABELS, ORDER, RecommendationCancelled, RecommendationWork
from ..recommendation_media import RecommendationDisplayGroup, RecommendationMediaSnapshot, RecommendationVisual
from ..viewer_metadata import pixiv_url
from .action_controls import control_tooltip, notify_action, primary_button, secondary_button
from .card_size_control import size_buttons, update_size_buttons
from .grid_layout import DEFAULT_CARD_SIZE, MAX_COLUMNS
from .recommendation_viewer import RecommendationViewer
from .card_actions import CardActions
from .artwork_status import RETAINED_SAVE_NOTICE
from ..retained_save import RetainedAlreadySaved
from .card_context_menu import MenuEntry, build_context_menu, open_from_keyboard
from .pixiv_action_buttons import PixivActionButtons
from .card_grid import CardGrid

_TREND_TIERS=((16,2.0),(13.5,1.5),(12,1),(11,1))
_LOG=logging.getLogger(__name__)
_SECTION_DESCRIPTIONS={
    'trend_added':'傾向ピルをクリックして追加したタグの候補',
    'trend':'好みの学習結果に基づく候補',
    'certain':'あなたが好んで見ているタグの作品',
    'boosted':'個別に登録した作者の新着',
    'superlike':'自分が強く反応した作品',
}

_MANAGEMENT_LISTS = {
    'works': ('hidden_works', '出さない一覧', '件', '出さない登録された作品はありません。'),
    'boosted': ('boosted', 'もっと見る作者', '人', 'もっと見る登録中の作者はいません。'),
    'authors': ('hidden_authors', '出さない作者一覧', '人', '出さない登録された作者はいません。'),
}


class _CardActionMenuItem(ui.menu_item):
    """Use the existing bookmark/follow controls with a QItem label."""

    text = ''
    _labels = {
        'ブクマ': 'ブックマークする',
        'ブクマ解除': 'ブックマークを解除する',
        'ブクマ結果を確認': 'ブックマーク結果を確認',
        'フォロー': 'pixivでフォローする',
        'フォロー解除': 'pixivでフォローを解除する',
    }

    def set_text(self, text):
        self.text = text
        label = self.default_slot.children[0]
        label.set_text(self._labels.get(text, text))


class _GridActionButtons(PixivActionButtons):
    """One active menu borrows the existing Pixiv action state machine."""

    bookmark_add_icon = 'bookmark_add'
    bookmark_remove_icon = 'bookmark_remove'

    def __init__(self, *args, **kwargs):
        self.on_state = None
        super().__init__(*args, **kwargs)

    def refresh(self):
        super().refresh()
        if self.on_state is not None:
            self.on_state(self)


class _RecommendGridBinding:
    """Fence menu actions to a grid generation, card key and menu session."""

    def __init__(self, view, generation, work_ids, records, notice):
        self.view = view
        self.generation = generation
        self.work_ids = work_ids
        self.records = records
        self.notice = notice
        self.grid = None
        self.sessions = {}
        self.latest = 0
        self.closed = False

    def card_current(self):
        return (not self.closed and self.view.active and not self.view.closed
                and self.view._card_generation_current(self.generation))

    def current(self):
        return self.card_current() and not self.view.busy

    def refresh(self):
        if self.grid is not None and not self.grid.is_deleted:
            self.grid.set_active(self.current())
        if not self.current():
            for sequence, session in tuple(self.sessions.items()):
                session['open'] = False
                if not session['claimed']:
                    self._dispose(sequence)
        for session in tuple(self.sessions.values()):
            session['buttons'].refresh()

    def _dispose(self, sequence):
        session = self.sessions.pop(sequence, None)
        if session is None:
            return
        session['buttons'].on_state = None
        session['buttons'].close()
        if not session['host'].is_deleted:
            session['host'].delete()
        if (not session['claimed'] or not session['notice'].text) and not session['notice'].is_deleted:
            session['notice'].delete()

    def close(self):
        self.closed = True
        for sequence in tuple(self.sessions):
            self._dispose(sequence)

    def _publish(self, sequence, buttons):
        session = self.sessions.get(sequence)
        if session is None or not session['open'] or not self.current() or self.grid.is_deleted:
            return
        def value(button):
            return dict(enabled=button.enabled, label=_CardActionMenuItem._labels.get(button.text, button.text),
                        token=button.props.get('data-action-token', ''), icon=button.props.get('icon'),
                        disabled_reason=button.props.get('data-disabled-reason', ''))
        state = dict(work_id=session['work'].work_id, epoch=session['epoch'], sequence=sequence,
                     bookmark=value(buttons.bookmark), follow=value(buttons.follow))
        if self.grid.props.get('recommend_menu_state') != state:
            self.grid.props['recommend_menu_state'] = state

    def handle(self, event):
        args = event.args
        if (not self.current() or type(args) is not dict or type(args.get('epoch')) is not int
                or args['epoch'] != self.grid.render_epoch):
            return
        key = args.get('card_key')
        record = self.records.get(key) if type(key) is str else None
        if record is None or args.get('work_id') != record[0].work_id:
            return
        work, entries = record
        action, value = args.get('action'), args.get('value')
        if action == 'open':
            if not work.deleted:
                background_tasks.create(self.view.open_work(work.work_id, generation=self.generation,
                                                            work_ids=self.work_ids), context=self.view.client)
            return
        if action == 'menu-open':
            if type(value) is not int or value <= self.latest:
                return
            self.latest = value
            for seq, session in tuple(self.sessions.items()):
                session['open'] = False
                if not session['claimed']:
                    self._dispose(seq)
            with self.notice:
                notice = ui.label().classes('pv-subtitle w-full').style('overflow-wrap:anywhere')
            with self.grid.parent_slot:
                with ui.element('div').classes('hidden') as host:
                    buttons = _GridActionButtons(self.view.services, notice=notice)
            notice.props['data-testid'] = f'recommend-action-{self.generation[0]}-{work.work_id}-status'
            session = dict(work=work, entries=entries, epoch=args['epoch'], key=key,
                           host=host, buttons=buttons, notice=notice, open=True, claimed=False)
            self.sessions[value] = session
            buttons.on_state = lambda current, seq=value: self._publish(seq, current)
            buttons.bind(work.work_id, work.author_id, author_name=work.author_name,
                         is_current=self.current)
            return
        if action == 'menu-close':
            if (type(value) is int and (session := self.sessions.get(value)) is not None
                    and session['key'] == key and session['epoch'] == args['epoch']):
                session['open'] = False
                if not session['claimed']:
                    self._dispose(value)
            return
        if type(value) is not dict or type(value.get('sequence')) is not int:
            return
        sequence = value['sequence']
        session = self.sessions.get(sequence)
        if (session is None or not session['open'] or session['claimed'] or session['key'] != key
                or session['epoch'] != args['epoch']):
            return
        entry = entries.get(action)
        if entry is None or (action not in ('bookmark', 'follow') and not entry.enabled) or entry.href is not None:
            return
        session['claimed'] = True

        async def run():
            try:
                if action in ('bookmark', 'follow'):
                    await session['buttons'].click(action, value.get('token'))
                elif action == 'hide-reason':
                    origin = value.get('origin')
                    expected = f'{self.grid.html_id}-recommend-origin-{sequence}'
                    focus = SimpleNamespace(html_id=origin) if origin == expected else None
                    self.view.ask_hide_reason(work.work_id, card_current=self.card_current, return_focus=focus)
                elif entry.on_click is not None:
                    result = entry.on_click()
                    if inspect.isawaitable(result):
                        await result
            finally:
                self._dispose(sequence)
        background_tasks.create(run(), context=self.view.client)


class RecommendView:
    def __init__(self,services,*,on_open=None,on_enqueue=None,on_queue=None,card_size="large",on_size_change=None,on_navigate_to_learning=None,on_search_tag=None):
        self.services=services
        self._on_search_tag=on_search_tag
        self._on_navigate_to_learning=on_navigate_to_learning
        self.card_size=card_size;self._on_size_change=on_size_change
        self.controller=getattr(services,'recommendations',None)
        self.on_open=on_open;self.on_enqueue=on_enqueue;self.on_queue=on_queue
        self.active=False;self.closed=False;self.busy=False;self.epoch=0
        self._acquisition_refusal=None
        # Each shelf initially displays two rows at the selected card size.
        self.data=None;self.undo=None;self.visible={}
        self._certain_buttons={}
        self._pending_hide=None
        self._save_operations={};self._saving=set();self._busy_buttons=[];self._refresh_pending=None
        self._action_bindings={};self._render_generation=0
        self._shelf_boxes={};self._shelf_media={};self._shelf_generations={}
        self._reorder_pending = False
        self._order_controls_key=None
        self._viewer_lists = {}
        self._media=None;self._selection_media=None;self._open_generation=0;self._opening=None
        self._resolved_details={}
        self._visual_display=None;self._visual_shadow=None
        self._author_browser=None
        self.client=ui.context.client
        self._card_actions=CardActions(services,self._set_notice,lambda:self.active and not self.closed)
        with ui.column().classes('pv-metadata-view pv-tone-recommend w-full').props('data-testid=recommend-view data-busy=false') as self.root:
            with ui.row().classes('pv-nav-fixed-tools pv-tone-toolbar w-full'):
                ui.label('おすすめ').classes('pv-library-heading pv-serif-heading')
                ui.space()
                self.update_button=primary_button('おすすめを更新',on_click=self.update,testid='recommend-update')
                self._build_management()
                self.settings_toggle = secondary_button('表示・棚の設定', self._toggle_settings,
                                                       testid='toolbar-toggle-recommend')
            self.notice=ui.label().classes('pv-subtitle pv-focus-ring w-full').props(
                'role=status tabindex=0 data-testid=recommend-notice').style('white-space:normal;overflow-wrap:anywhere')
            self._open_actions=ui.row().classes('items-center gap-2')
            self._open_actions.set_visibility(False)
            self.busy_notice=ui.label('処理中…').classes('pv-subtitle w-full').props(
                'role=status data-testid=recommend-busy-status').style('white-space:normal;overflow-wrap:anywhere')
            self.busy_notice.set_visibility(False)
            with ui.column().classes('pv-manual-panel w-full').props('data-testid=toolbar-controls-recommend') as self.settings_panel:
                with ui.row().classes('w-full items-center gap-2'):
                    self.size_buttons=size_buttons(self.change_card_size, prefix='recommend')
                    update_size_buttons(self.size_buttons,self.card_size)
                    self.reset_button = secondary_button('順序を既定に戻す', self.reset_order,
                                                         testid='recommend-order-reset')
                self.order_rows = ui.column().classes('w-full gap-1')
            self.settings_toggle.props['aria-controls'] = self.settings_panel.html_id
            self.settings_toggle.props['aria-expanded'] = 'false'
            self.settings_panel.set_visibility(False)
            self.settings_panel.style('max-height:40vh;overflow:auto')
            self.undo_button=ui.button('出さないを取り消す',on_click=self.undo_hide).props('flat dense no-caps data-testid=recommend-undo')
            self.undo_button.set_visibility(False)
            self.body=ui.column().classes('pv-recommend-shelves w-full')
            with managed_dialog().props('data-testid=recommend-hide-reason-dialog') as self.hide_dialog:
                self.hide_dialog.on_value_change(self._hide_reason_visibility_changed)
                with ui.card():
                    ui.label('出さない理由（任意）').classes('pv-dialog-title')
                    ui.label('次回からこの作品を表示しません。理由があれば教えてください。').classes('pv-subtitle')
                    for label,reason in (('ジャンルが好みでない','genre'),
                                         ('絵柄が好みでない','style'),
                                         ('理由を選ばない',None)):
                        ui.button(label,on_click=lambda e,r=reason:self.choose_hide_reason(r)).props('flat')
                    ui.button('キャンセル',on_click=self.hide_dialog.close).props('flat')
        # Like ranking/library, the overlay is a sibling in the shell content;
        # it is never deleted when a shelf's body is re-rendered.
        self._recommend_viewer=RecommendationViewer(services,self.root,
            on_close=self._viewer_closed,on_hidden=self._viewer_hidden,on_author=self._show_author_page)
        self._recommend_viewer.viewer.root.style('position:fixed')
        register_view_cleanup(self.client, self.close)
        self.update_button.disable()
        self.reset_button.disable()
        if self.controller is None:self._set_notice('おすすめの保存結果が未接続です。')

    def _toggle_settings(self):
        opened = not self.settings_panel.visible
        self.settings_panel.set_visibility(opened)
        self.settings_toggle.props['aria-expanded'] = str(opened).lower()
        if not opened and self._order_controls_key is not None:
            # A closed panel is not a mutation target. Drop only its ephemeral
            # sort controls; reopening materializes the latest order/capability.
            self.order_rows.clear()
            self._order_controls_key = None
            if self.busy:
                self._busy_buttons = [(button, enabled) for button, enabled in self._busy_buttons
                                      if not button.is_deleted]
        if opened and self.data is not None:
            self._render_order_controls(self.data, self._has_material(self.data))
            if self.busy:
                self._lock_rendered_buttons()

    def _set_notice(self, text):
        if hasattr(self, '_open_actions'):
            self._open_actions.clear()
            self._open_actions.set_visibility(False)
        refusal = self._acquisition_refusal
        if refusal and text != refusal:
            text = f'{refusal} {text}' if text else refusal
        self.notice.set_text(text)

    def _render_order_controls(self, data, has_material):
        # These rows live in a closed-by-default panel. Building their buttons
        # and tooltips on first paint delays publication of every visible shelf.
        if not self.settings_panel.visible:
            return
        key = (tuple(data['order']), bool(data['writable'])) if has_material else ()
        if key == self._order_controls_key:
            return
        self._order_controls_key = None
        self.order_rows.clear()
        if not has_material:
            self._order_controls_key = key
            return
        with self.order_rows:
            for index, kind in enumerate(data['order']):
                with ui.row().classes('w-full items-center gap-1'):
                    ui.label(LABELS[kind]).classes('pv-subtitle')
                    ui.space()
                    for direction, icon, delta in (('up', 'arrow_upward', -1), ('down', 'arrow_downward', 1)):
                        button = secondary_button('', lambda e, k=kind, d=delta: self.move(k, d), icon=icon,
                                                  testid=f'recommend-order-{kind}-{direction}')
                        label = '上へ移動' if delta < 0 else '下へ移動'
                        control_tooltip(button, f'{LABELS[kind]}を{label}')
                        button.set_enabled(data['writable'] and 0 <= index + delta < len(data['order']))
        self._order_controls_key = key

    def _lock_rendered_buttons(self):
        # Preserve capability restrictions when restoring after a mutation.
        previous = dict(self._busy_buttons)
        self._busy_buttons = [(b, previous.get(b, b.enabled))
                              for host in (self.body, self._management_body, self.order_rows) for b in host.descendants()
                              if isinstance(b, ui.button)]
        for button,_ in self._busy_buttons:button.disable()

    def _set_busy(self,value, *, text='処理中…'):
        self.busy=value
        if self.closed:return
        self.root.props['data-busy']='true' if value else 'false'
        self.root.update()
        self.busy_notice.set_visibility(value)
        if value:
            self.busy_notice.set_text(text)
            self.busy_notice.props['title'] = text
        if value:
            self._lock_rendered_buttons()
            self.update_button.disable()
            self.undo_button.disable()
            self.reset_button.disable()
        elif not self.closed:
            for button,enabled in self._busy_buttons:button.set_enabled(enabled)
            self._busy_buttons=[]
            self.undo_button.set_enabled(self.undo is not None)
            self.update_button.set_enabled(bool(not self._acquisition_refusal
                                                and self.data and self.data.get('can_acquire',False)))
            self.reset_button.set_enabled(bool(self.data and self.data.get('writable')
                                               and tuple(self.data['order'])!=ORDER))
        for bindings in self._action_bindings.values():
            for controls in bindings:
                controls.refresh()

    def _finish_operation(self):
        try:self._set_busy(False)
        finally:
            pending = self._refresh_pending
            self._refresh_pending = None
            if pending is not None:
                self._queue_refresh(preserve_viewer=pending)

    def _queue_refresh(self, *, preserve_viewer=False):
        if not self.active or self.closed or self.controller is None:
            return
        if self.busy:
            if self._refresh_pending is None or not preserve_viewer:
                self._refresh_pending = preserve_viewer
        else:
            background_tasks.create(self.refresh(preserve_viewer=preserve_viewer))

    def _protected_works(self):
        protected = set(self._saving)
        if self._opening is not None:
            protected.add(self._opening[0])
        if self.hide_dialog.value and self._pending_hide is not None:
            protected.add(self._pending_hide[0])
        selection = self._recommend_viewer.selection
        if selection is not None and not selection.closed:
            protected.add(selection.artwork.work_id)
        return protected

    def _resume_reorder(self):
        # Read current scores and media again, never replay a stale projection.
        if self._reorder_pending and not self._protected_works():
            self._reorder_pending = False
            self._queue_refresh(preserve_viewer=True)

    def set_active(self,active):
        active=bool(active) and not self.closed
        if active==self.active:return
        self.active=active;self.epoch+=1
        for bindings in self._action_bindings.values():
            for binding in bindings:
                if isinstance(binding, _RecommendGridBinding):
                    binding.refresh()
        if active and self._acquisition_refusal:
            self._acquisition_refusal = None
            self._set_notice('')
        self._recommend_viewer.set_viewer_active(active)
        if not active:
            self._reorder_pending = False
            self._management_menu.close()
            self._management_dialog.close()
            self._cancel_shelf_prefetch(self._shelf_media)
            self._visual_display=None
            if self._author_browser is not None:self._author_browser.hide()
            self._pending_hide=None
            self.hide_dialog.close()
        if self.active:
            self._queue_refresh()

    async def refresh(self, *, preserve_viewer=False):
        if not self.active or self.closed or self.controller is None:return
        if self.busy:
            self._queue_refresh(preserve_viewer=preserve_viewer)
            return
        epoch=self.epoch
        try:
            self._set_busy(True, text='保存済み結果を読み込んでいます…')
            data, preparation = await self._read_publication(self.controller.refresh)
            if self.active and self.epoch==epoch:
                if self._opening is not None:
                    # Even an unrelated shelf can replace the media snapshot
                    # checked by open_work. Keep its identity fence intact.
                    changed = self._changed_shelves(data)
                    generation = self._opening[1]
                    if changed is not None and (not isinstance(generation, tuple) or generation[0] not in changed):
                        self._reorder_pending = True
                        return
                if not self._publish(data,epoch,preparation,preserve_viewer=preserve_viewer):return
                unavailable=data.get('unavailable', ())
                if unavailable:
                    message = '保存結果を確認できない項目があります：' + '・'.join(LABELS.get(k,k) for k in unavailable)
                    if data.get('acquisition_connected') is False:
                        message = '更新用の取得元が未接続です。' + message + '。接続設定を確認してください。'
                else:
                    message = '保存済み結果を読み込みました。'
                self._set_notice(message)
        except Exception:
            if self.active and self.epoch==epoch:self._set_notice('保存済み結果を確認できません。前の一覧を保持しました。')
        finally:
            self._finish_operation()
    async def _change(self,callback, *, busy_text='処理中…', show_count=False, is_current=None, reveal=None,
                      undo_predecessor=None, saved_message=None):
        if not self.active or self.busy or self.controller is None:return
        epoch=self.epoch

        from ..request_policy import read_operation_owner

        def current():
            return (self.active and not self.closed and self.epoch == epoch
                    and not getattr(getattr(self, 'services', None), 'closing', False)
                    and (is_current is None or is_current()))

        if not current():
            return False
        try:
            self._set_busy(True, text=busy_text)
            with read_operation_owner(current, cancelled=RecommendationCancelled) as checkpoint:
                def apply():
                    checkpoint()
                    return callback()

                data, preparation = await self._read_publication(apply)
            if data is not None and current():
                shelves = None
                if reveal is not None and not data.get('errors'):
                    key, count = reveal
                    self.visible[key] = count
                    shelves = (key[0],)
                if not self._publish(data,epoch,preparation,shelves=shelves,
                                     undo_predecessor=undo_predecessor):return False
                message = saved_message
                if message is None:
                    message = ('一部を取得できませんでした。保存済み結果を保持しています。再操作で再試行できます。'
                               if data.get('errors') else '専用設定に保存しました。')
                if show_count:
                    groups = [group for rows in data['sections'].values() for group in rows]
                    message += f" {'保持中' if data.get('errors') else '表示中'}: {len(groups)}群・{sum(len(group.works) for group in groups)}件。"
                self._set_notice(message)
                return True
            return False
        except Exception as error:
            if current():
                from .network_stop_message import refusal_kind, refusal_message
                kind = refusal_kind(error)
                message = refusal_message(error) if kind else None
                if kind in ('stopped', 'unknown'):
                    self._acquisition_refusal = message
                self._set_notice(message or
                    '取得または保存に失敗しました。前の結果とページを保持しています。画面を開き直して再試行できます。')
                try:
                    data, preparation = await self._read_publication(self.controller.snapshot)
                    if current():
                        self._publish(data,epoch,preparation)
                except Exception:
                    if kind in ('stopped', 'unknown') and self.data is not None and current():
                        self._publish(self.data,epoch,None)
            return False
        finally:
            self._finish_operation()
    async def dismiss_superlike(self,work_id,*,generation):
        if (self.closed or not self.active or self.busy or self.data is None
                or not self._card_generation_current(generation)):return
        if not any(w.work_id==work_id for g in self.data['sections'].get('superlike',()) for w in g.works):return
        revision=self.data['revision']
        if await self._change(lambda:self.controller.dismiss_superlike(work_id,revision),
                busy_text='SuperLikeのおすすめから取り下げています…'):
            self._set_notice('おすすめから取り下げました。作品の判定は変更していません。')
            if self.data is not None and self.data['revision']!=revision:
                self._offer_superlike_undo(work_id, self.data['revision'])

    def _offer_superlike_undo(self, work_id, revision):
        self.undo = ('superlike', work_id, revision)
        self.undo_button.set_text('SuperLikeの取り下げを取り消す')
        self.undo_button.set_visibility(True)
        self.undo_button.set_enabled(not self.busy)

    async def update(self):
        if self.data is None:return
        revision=self.data['revision']
        options = self._acquisition_options()
        if await self._change(lambda:self.controller.update(revision, **options), busy_text='おすすめを読み込んでいます…') and self.data is not None:
            data=self.data
            sections=len([k for k in data['order'] if k not in data['unavailable']])
            works=sum(len(g.works) for rows in data['sections'].values() for g in rows)
            count=f'（{sections}節・{works}作品）。' if works else f'（{sections}節・0作品）。表示できる作品はありません。'
            if data.get('errors'):
                self._set_notice(f'おすすめを更新しました{count}一部を取得できませんでした。保存済み結果を保持しています。再操作で再試行できます。')
            else:self._set_notice(f'おすすめを更新しました{count}専用設定に保存しました。')
    async def toggle_trend(self,tag,display):
        if self.data is None:return
        revision=self.data['revision']
        exists=any(r['tag']==tag for r in self.data['added_tags'])
        if exists:
            await self._change(lambda: self.controller.remove_trend(tag, revision))
        elif await self._change(lambda: self.controller.add_trend(tag, display, revision), show_count=True):
            if not any(row['tag'] == tag for row in self.data['added_tags']):
                self._set_notice('追加できる作品はありませんでした。')
    async def next_page(self,kind,tag):
        if self.data is None:return
        revision=self.data['revision']
        await self._change(lambda:self.controller.next_page(kind,tag,revision), show_count=True)
    async def more_author(self,author_id,count):
        if self.data is None:return
        revision=self.data['revision']
        options = self._acquisition_options()
        await self._change(lambda:self.controller.more_author(author_id,count,revision,**options), show_count=True,
                           reveal=(('boosted', author_id), count))
    async def boost(self,author_id,name,enabled,*,is_current=None):
        if self.data is None:return
        revision=self.data['revision']
        message = (f'「{name or author_id}」をもっと見るに登録しました。' if enabled
                   else f'「{name or author_id}」のもっと見る登録を解除しました。')
        await self._change(lambda:self.controller.boost(author_id,name,enabled,revision,fetch_works=False),
                           is_current=is_current, saved_message=message)
    def ask_hide_reason(self,work_id,*,card_current=None,return_focus=None):
        if not self.active or self.closed or self.busy or self.data is None:return
        if not self._has_action_card(work_id,card_current):return
        self._pending_hide=(work_id,self.epoch,card_current)
        if return_focus is not None:
            focus_region(self.hide_dialog, return_focus)
            self.hide_dialog.props('no-refocus')
        else:
            self.hide_dialog.props(remove='data-pv-focus-origin no-refocus')
        self.hide_dialog.open()
    def _hide_reason_visibility_changed(self,event):
        # Quasar updates the same value for Escape, the backdrop and close().
        if not event.value and self._pending_hide is not None:
            self._pending_hide = None
            self._resume_reorder()
    async def choose_hide_reason(self,reason):
        pending=self._pending_hide;self._pending_hide=None
        self.hide_dialog.close()
        try:
            if pending is None or not self.active or self.closed or self.epoch!=pending[1]:return
            if pending[2] is not None and not pending[2]():return
            await self.hide('work',pending[0],True,reason=reason,is_current=pending[2])
        finally:
            self._resume_reorder()
    async def hide(self,kind,target,hidden=True,*,reason=None,is_current=None):
        if self.data is None:return
        revision=self.data['revision']
        accepted = await self._change(lambda:self.controller.hide(kind,target,hidden,revision,reason=reason),
                                      is_current=is_current, undo_predecessor=None if hidden else revision)
        if not accepted or self.data is None or self.data['revision'] == revision:
            return
        new_revision = self.data['revision']
        if hidden:
            self.undo=(kind,target,new_revision)
            self.undo_button.set_text('出さないを取り消す')
            self.undo_button.set_visibility(True)
            self.undo_button.set_enabled(True)
        else:
            self._set_notice('出さないを取り消しました。')

    async def _restore_hidden_row(self, kind, target, revision):
        def current():
            return self.data is not None and self.data['revision'] == revision

        if current():
            await self.hide(kind, target, False, is_current=current)

    def _clear_undo(self):
        self.undo = None
        self.undo_button.set_visibility(False)

    def _sync_undo(self, data, predecessor):
        if self.undo is None:
            return
        kind, target, revision = self.undo
        new_revision = data['revision']
        if new_revision <= revision:
            return
        # Advance only across the exact revision produced by our own edit.
        # A refresh can observe an intervening edit to the same target.
        still_hidden = (kind == 'superlike'
                        or target in data['hidden_works' if kind == 'work' else 'hidden_authors'])
        if revision == predecessor and new_revision == revision + 1 and still_hidden:
            self.undo = kind, target, new_revision
        else:
            self._clear_undo()

    async def undo_hide(self):
        if self.undo is None or self.busy or self.closed or not self.active:return
        kind,target,revision=self.undo
        accepted=await self._change(lambda:self.controller.hide(kind,target,False,revision))
        if accepted and kind != 'superlike' and self.data is not None and self.data['revision'] != revision:
            self._set_notice('元に戻しました。')
    async def collapse(self,kind):
        if self.data is None:return
        values=set(self.data['collapsed'])
        values.remove(kind) if kind in values else values.add(kind)
        revision=self.data['revision']
        await self._change(lambda:self.controller.configure('recommend_section_collapsed',sorted(values),revision),
                           undo_predecessor=revision)
    async def move(self,kind,delta):
        if self.data is None:return
        order=list(self.data['order']);index=order.index(kind);target=index+delta
        if not 0<=target<len(order):return
        order[index],order[target]=order[target],order[index]
        revision=self.data['revision']
        await self._change(lambda:self.controller.configure('recommend_section_order',order,revision),
                           undo_predecessor=revision)
    async def collapse_certain_group(self,tag):
        if self.data is None:return
        values=set(self.data['certain_group_collapsed'])
        values.remove(tag) if tag in values else values.add(tag)
        revision=self.data['revision']
        if await self._change(lambda:self.controller.configure('recommend_certain_group_collapsed',sorted(values),revision),
                              undo_predecessor=revision):
            button=self._certain_buttons.get(tag)
            if button is not None and self.active and not self.closed and self.client.has_socket_connection:
                self.client.run_javascript(f"""(() => {{
                    const focus = window.pvFocus;
                    const atViewport = focus?.viewportVersion();
                    requestAnimationFrame(() => {{
                        const opener = document.getElementById('{button.html_id}');
                        if (focus?.valid(opener)) focus.restore({{origin: opener, atViewport}});
                    }});
                }})()""")
    async def reset_order(self):
        """Restore the original five shelf order using the same revisioned settings."""
        if (self.data is None or not self.data.get('writable')
                or tuple(self.data['order'])==ORDER):return
        revision=self.data['revision']
        await self._change(lambda:self.controller.configure('recommend_section_order',list(ORDER),revision),
                           undo_predecessor=revision)
    @property
    def step(self):
        return MAX_COLUMNS[self.card_size] * 2

    def _acquisition_options(self):
        # The default two rows use the controller's existing call signature.
        return {} if self.card_size == DEFAULT_CARD_SIZE else {'visible_limit': self.step}

    def more(self,key):
        if not self.active:return
        self.visible[key]=max(self.step, self.visible.get(key, 0))+self.step
        self.render(shelves=(key[0],))
    def fold(self,key):
        if not self.active or self.closed:return
        self.visible.pop(key,None)
        self.render(shelves=(key[0],))

    def _invalidate_open(self):
        self._open_generation+=1
        self._opening=None

    def _viewer_closed(self):
        self._invalidate_open()
        if self._reorder_pending:
            # The viewer clears its selection after this callback returns.
            asyncio.get_running_loop().call_soon(self._resume_reorder)
        media=self._selection_media
        self._selection_media=None
        if media is not None and media is not self._media and media not in self._shelf_media.values():
            media.close()

    def _visible_groups(self, data, *, visible=None):
        if data is None:return ()
        visible = self.visible if visible is None else visible
        result=[]
        for kind in data['order']:
            if kind=='trend' or kind in data['collapsed'] or kind in data['unavailable']:continue
            for group in data['sections'].get(kind,()):
                if kind=='certain' and group.key in data.get('certain_group_collapsed',()):continue
                count=max(self.step, visible.get((kind,group.key),0))
                if group.works:
                    result.append(RecommendationDisplayGroup(kind,group.key,group.works[:count]))
        return tuple(result)

    def _visible_works(self):
        return tuple(work for group in self._visible_groups(self.data) for work in group.works)

    def _visual_binding(self):
        if self.closed:return None
        visual=getattr(self.services,'recommendation_visual',None)
        if visual is not None:return visual
        observer=getattr(getattr(self.services,'discovery',None),'shadow_observer',None)
        if observer is None:
            self._visual_shadow=None
            return None
        if self._visual_shadow is None or self._visual_shadow.observer is not observer:
            enabled=getattr(self.services,'visual_preference_enabled',None)
            self._visual_shadow=(RecommendationVisual(observer,enabled=enabled) if callable(enabled)
                                 else RecommendationVisual(observer))
        return self._visual_shadow

    async def _read_publication(self, callback):
        visual = self._visual_binding()
        media = self._media
        generation = self._render_generation
        visible = dict(self.visible)

        def read():
            data = callback()
            if (data is None or visual is None or media is None
                    or not notify_shadow(visual.enabled, route='recommendation_enabled')):
                return data, None
            groups = self._visible_groups(data, visible=visible)
            works = tuple(work for group in groups for work in group.works)
            if not notify_shadow(media.matches, works, route='recommendation_media'):
                return data, None

            def prepare_display():
                exposure_epoch = visual.exposure_epoch()
                captured = media.capture_display(groups, view_lookup=visual.observed_view_sha)
                return exposure_epoch, captured, visual.prepare(captured)

            result = notify_shadow(prepare_display, route='recommendation_prepare')
            return data, (generation, (visual, media, groups, *result)) if result is not None else None

        return await asyncio.to_thread(read)

    def _publish(self,data,epoch,prepared,*,preserve_viewer=False,shelves=None,undo_predecessor=None):
        if self.closed or not self.active or self.epoch != epoch:
            return False
        if self._acquisition_refusal:
            data = dict(data, can_acquire=False)
        visual=self._visual_binding()
        media=self._media
        if (shelves is None and visual is None and self._visual_display is None and data == self.data
                and media is not None and media.projection_source_current()):
            if not preserve_viewer:
                self._recommend_viewer.close_viewer(restore_focus=False)
            self._prefetch_shelves(self._shelf_media)
            return True
        changed = self._changed_shelves(data)
        shelves = tuple(dict.fromkeys((*changed, *(shelves or ())))) if changed is not None else None
        self._sync_undo(data, undo_predecessor)
        self.data=data
        render_options = {'preserve_viewer': preserve_viewer}
        if shelves or (shelves is not None and self._protected_works()):
            render_options['shelves'] = shelves
        if (prepared is not None and prepared[0] == self._render_generation
                and prepared[1][0] is visual and prepared[1][1] is media):
            render_options['visual_preparation'] = prepared[1]
        self.render(**render_options)
        return True

    def _visual_slots(self, visual, groups, old_media, protected, preparation, stamp):
        prior,self._visual_display=self._visual_display,None
        if visual is None or not self.active:return {}, ()
        current_source=self._media is not None and self._media.projection_source_current()
        if (current_source and preparation is not None and stamp is not None
                and preparation[:4]==(visual,self._media,groups,stamp[0])):
            captured,prepared=preparation[4:]
        else:
            captured=(notify_shadow(lambda:self._media.capture_display(groups,view_lookup=visual.observed_view_sha),
                                    route='recommendation_capture') if current_source else None)
            prepared=None
        if captured is None:captured=RecommendationMediaSnapshot.empty_display(groups)
        previous=()
        operation_protected=frozenset(protected)
        prior_current=None
        prior_fence=None
        same_sources=(current_source and old_media is not None
                      and self._media.local_token==old_media.local_token
                      and self._media.remote_reader is old_media.remote_reader)
        if prior is not None and same_sources and prior[0] is visual:
            previous=prior[2]
            prior_fence=prior[1]
            if prior_fence is not None and notify_shadow(visual.is_current,prior_fence[0],route='recommendation_generation'):
                prior_current=prior_fence
            if preparation is None and prior_current is not None and prior[3] is self.data:
                prepared=prior_current
                protected.update(slot.work.work_id for unit in previous for slot in unit.slots)
        if (prior_current is None and (prepared is None or prior_fence is not None)
                and notify_shadow(visual.enabled,route='recommendation_enabled') is not False):
            previous=()
        slate=notify_shadow(lambda:visual.project(captured,prepared,previous=previous,protected=protected),
                            route='recommendation_project')
        if slate is None:slate=captured
        registered=dict(self.data.get('boosted',()))
        slate=tuple(unit if self._visual_unit_current(unit,registered) else base
                    for base,unit in zip(captured,slate))
        fence=prepared or (prior_current if previous and protected else None)
        generation_current=(fence is None or
                            notify_shadow(visual.is_current,fence[0],route='recommendation_generation'))
        binding_current=self._visual_binding() is visual
        source_current=current_source and self._media.projection_source_current()
        if not generation_current or not binding_current or not source_current:
            # A generation or binding can change during the source checks.
            # OFF can preserve a still-authorized card already being operated.
            slate=captured if source_current else RecommendationMediaSnapshot.empty_display(groups)
            if (binding_current and source_current
                    and notify_shadow(visual.enabled,route='recommendation_enabled') is False):
                anchored=notify_shadow(lambda:visual.project(
                    captured,None,previous=previous,protected=operation_protected),route='recommendation_restore')
                if anchored is not None:
                    slate=tuple(unit if self._visual_unit_current(unit,registered) else base
                                for base,unit in zip(captured,anchored))
            fence=None
        if source_current:
            slate=self._media.check_saved_display_access(slate,captured)
        retained=tuple(unit if any(slot.base!=slot.work for slot in unit.slots)
                       else replace(unit,slots=tuple(replace(slot,image=None) for slot in unit.slots))
                       for unit in slate)
        self._visual_display=(visual,fence,retained,self.data)
        return {(unit.kind,unit.key,tuple(slot.base for slot in unit.slots)):unit.slots for unit in slate}, slate

    def _record_visual(self, visual, slate, stamp):
        if stamp is None or not self.active or self._visual_binding() is not visual:
            return
        try:
            if self._media is not None:
                slate=self._media.check_saved_display_access(slate,slate)
            visual.queue_exposure(visual.exposure(slate),stamp)
        except Exception as error:
            _LOG.warning('recommendation exposure could not be queued (%s)',type(error).__name__)

    def _visual_unit_current(self, unit, registered):
        moved=tuple(slot for slot in unit.slots if slot.base!=slot.work)
        if not moved:return True
        # A wrapped action row changes the vertical position of later lazy
        # loaders. Dynamic Pixiv action labels cannot promise stable geometry.
        if (self._media is None or not self._media.projection_source_current()
                or getattr(self.services,'pixiv_actions',None) is not None):
            return False
        def layout(work):
            return (bool(work.author_id), bool((work.author_name or work.author_id).strip()),
                    work.author_id in registered)
        for slot in moved:
            if layout(slot.base)!=layout(slot.work):
                return False
            if not notify_shadow(self._media.thumbnail_url,slot.work.work_id,route='recommendation_held_source'):
                return False
        return True

    def open_saved_work(self,work_id,*,generation):
        if (self.closed or not self.active or self.busy or self.on_open is None
                or not self._card_generation_current(generation)
                or not any(w.work_id==work_id for w in self._visible_works())):return
        self.on_open(work_id)

    async def open_author_page(self,work_id,*,generation):
        if (self.closed or not self.active or self.busy
                or not self._card_generation_current(generation)):return
        work=next((w for w in self._visible_works() if w.work_id==work_id),None)
        if work is None or not work.author_id:return
        await self._show_author_page(work.author_id,work.author_name)

    async def _show_author_page(self,author_id,author_name, *, origin_viewer=None):
        from ..viewer_metadata import author_browse_available
        reader=self._recommend_viewer._viewer_reader()
        if not author_browse_available(self.services, reader, author_id):
            self._set_notice('作者ページには読取接続の設定が必要です。');return
        if self._author_browser is not None and self._author_browser.reader is not reader:
            self._author_browser.close();self._author_browser=None
        if self._author_browser is None:
            from .author_browse_view import AuthorBrowseView
            with self.client:
                self._author_browser=AuthorBrowseView(self.services,reader,card_size=self.card_size,
                    build_card_menu=self._author_card_menu)
        await self._author_browser.show(author_id,author_name, origin_viewer=origin_viewer)

    def _author_card_menu(self,art,browser):
        epoch = browser.epoch
        render_epoch = browser.gallery.grid.render_epoch
        def current():
            return (browser.visible and not browser.closed and browser.reader is self._recommend_viewer._viewer_reader()
                    and browser.epoch == epoch and browser.gallery._viewer_active
                    and browser.gallery.grid.render_epoch == render_epoch
                    and art.work_id in browser.gallery.cards)
        work=RecommendationWork(art.work_id,art.title,art.author_id,art.author,tags=art.tags)
        return self._card_menu_entries('author-overlay',work,None,self.data,card_current=current,
                                       queue_current=browser._queue_selection_current(art))

    async def open_work(self,work_id,*,generation,work_ids=None,navigating=False):
        if (self.closed or not self.active or self.busy
                or not self._card_generation_current(generation) or self._media is None):return
        if work_ids is None:
            work_ids = next((ids for ids in self._viewer_lists.values() if work_id in ids), ())
        if work_id not in work_ids:
            return
        viewer = self._recommend_viewer
        if (self._opening is None and self._selection_media is self._media
                and viewer.has_selection(work_id, work_ids)):
            return
        opening=(work_id,generation,self.epoch)
        if self._opening==opening:return
        if navigating:
            # Keep the old selection open so Esc can cancel a pending move.
            self._invalidate_open()
        else:
            viewer.close_viewer(restore_focus=False)
        self._opening=opening
        request=self._open_generation
        epoch=self.epoch;media=self._media
        reader = getattr(self.services, 'live_client', None) or getattr(self.services, '_vault_images', None)

        def current():
            return (self.active and not self.closed and epoch==self.epoch
                and self._card_generation_current(generation) and request==self._open_generation
                and not getattr(self.services, 'closing', False) and self._media is media
                and reader is (getattr(self.services, 'live_client', None) or getattr(self.services, '_vault_images', None)))
        selection=None
        identity_changed = False
        saved = work_id in getattr(media, 'reserved', ())
        try:
            resolved=None
            select_borrowed = getattr(media, 'select_borrowed_viewer', None)
            if callable(select_borrowed):
                selection = select_borrowed(work_id)
            if selection is None and media.needs_detail(work_id):
                cached_reader, resolved = self._resolved_details.get(work_id, (None, None))
                if cached_reader is not reader:
                    resolved = None
                if resolved is None:
                    self._set_notice('作品のページ情報を確認しています…')
                    resolved=await asyncio.to_thread(media.read_detail,work_id)   # original recommend_tab.py:1025: default (background) lane
                    if not current():return
                    self._resolved_details[work_id] = (reader, resolved)
            if selection is None:
                selection=media.select(work_id,resolved)
            if selection.artwork.work_id != work_id:
                identity_changed = True
                raise ValueError('recommendation selection changed')
            if selection.images is not None and selection.images.needs_metadata(work_id):
                self._set_notice('作品のページ情報を確認しています…')
                artwork=await asyncio.to_thread(selection.images.prepare_artwork,work_id)
                if not current():return
                if artwork is None or artwork.work_id!=work_id:
                    identity_changed = True
                    raise ValueError('recommendation page identity changed')
                from dataclasses import replace
                selection.artwork=replace(artwork,x_restrict=selection.artwork.x_restrict)
            if not current():return
            media.ensure_source(work_id)
            self._recommend_viewer.show(
                selection, card_size=self.card_size, work_ids=work_ids,
                source_check=media.ensure_source if selection.images is None else None,
                view_observer=media.borrowed_view_observer if selection.images is None else None,
                on_select_work=lambda target: self.open_work(
                    target, generation=generation, work_ids=work_ids, navigating=True),
            )
            old_media, self._selection_media = self._selection_media, media
            if (old_media is not None and old_media is not media
                    and old_media not in self._shelf_media.values()):
                old_media.close()
            selection=None  # Viewer owns this lease until close/replacement.
            self._set_notice('')
        except Exception as error:
            if current():
                from .network_stop_message import refusal_kind, refusal_message
                from ..recommendation_media import RecommendationMediaUnavailable
                refusal = refusal_kind(error)
                if refusal:
                    message = refusal_message(error)
                elif saved and not identity_changed:
                    message = '保存済みの作品を開けませんでした。保存先のフォルダーや ZIP を確認してください。'
                elif identity_changed or isinstance(error, RecommendationMediaUnavailable):
                    self._resolved_details.pop(work_id, None)
                    message = '作品情報が変わりました。おすすめを更新し、作品を選び直してください。'
                else:
                    message = '作品情報を取得できませんでした。通信状態を確認して再試行してください。'
                self._set_notice(message)

                async def retry():
                    if current():
                        await self.open_work(work_id, generation=generation, work_ids=work_ids, navigating=navigating)

                with self._open_actions:
                    if not identity_changed and refusal not in ('stopped', 'unknown'):
                        ui.button('再試行', on_click=retry).props('outline data-testid=recommend-open-retry')
                    if url := pixiv_url(work_id):
                        ui.link('Pixiv の作品ページ', url, new_tab=True).props('rel="noopener noreferrer"')
                self._open_actions.set_visibility(True)
        finally:
            if selection is not None:selection.close()
            if self._opening==opening and request==self._open_generation:
                self._opening=None
                self._resume_reorder()

    @staticmethod
    def _has_material(data):
        return bool(data.get('trends') or data.get('added_tags') or data.get('boosted')
                    or any(group.works for groups in data['sections'].values() for group in groups))

    def _card_generation_current(self, generation):
        if isinstance(generation, tuple):
            kind, revision = generation
            return self._shelf_generations.get(kind) == revision
        return generation == self._render_generation

    @staticmethod
    def _shelf_populated(data, kind):
        return bool((kind == 'trend' and data.get('trends'))
                    or any(group.works for group in data['sections'].get(kind, ()))
                    or kind == 'trend_added' and data.get('added_tags')
                    or kind == 'boosted' and data.get('boosted'))

    def _changed_shelves(self, data):
        previous = self.data
        if previous is None or self._media is None or not self._media.projection_source_current():
            return None
        shell = ('order', 'writable', 'can_acquire', 'hidden_works', 'hidden_authors')
        if (any(previous.get(field) != data.get(field) for field in shell)
                or not self._has_material(previous) or not self._has_material(data)):
            return None
        changed = []
        boost_changed = (set(dict(previous.get('boosted', ())))
                         ^ set(dict(data.get('boosted', ()))))
        for kind in data['order']:
            # The menu is published with the grid. Use its currently rendered
            # identities, not the base shelf: visual ordering can move a card
            # from a different author into this shelf.
            boost_menu_changed = boost_changed and any(
                work.author_id in boost_changed
                for binding in self._action_bindings.get(kind, ())
                for work, _menu in binding.records.values()
            )
            extras = {'trend': ('trends', 'added_tags'), 'trend_added': ('added_tags',),
                      'boosted': ('boosted',), 'certain': ('certain_group_collapsed',)}.get(kind, ())
            before = {k: v for k, v in previous.get('errors', {}).items() if k.startswith(kind + ':')}
            after = {k: v for k, v in data.get('errors', {}).items() if k.startswith(kind + ':')}
            if (boost_menu_changed
                    or previous['sections'].get(kind) != data['sections'].get(kind)
                    or (kind in previous['collapsed']) != (kind in data['collapsed'])
                    or (kind in previous['unavailable']) != (kind in data['unavailable'])
                    or any(previous.get(field) != data.get(field) for field in extras)
                    or before != after):
                changed.append(kind)
        return tuple(changed)

    def _reordered_shelves(self, groups, slots):
        # A projection can change even when the source section is unchanged.
        # Compare with the cards still on screen, including disabled cards.
        projected = {}
        for group in groups:
            unit = slots.get((group.kind, group.key, group.works))
            works = projected.setdefault(group.kind, [])
            if unit is None:
                works.extend(group.works)
            else:
                works.extend(slot.work for slot in unit)
        for kind, works in projected.items():
            rendered = [work for binding in self._action_bindings.get(kind, ())
                        for work, _menu in binding.records.values()]
            if works != rendered:
                yield kind

    def _cancel_shelf_prefetch(self, shelves):
        cancel = getattr(getattr(self.services, 'images', None), 'cancel_thumbnail_prefetch', None)
        if cancel is not None:
            for kind in shelves:
                cancel((self, kind))

    def _prefetch_shelves(self, shelves):
        from ..library_media_registry import PinnedLibraryImages

        if not self.active:
            return
        groups = self._visible_groups(self.data)
        for kind in reversed(tuple(shelves)):
            media = self._shelf_media.get(kind)
            pin = media.remote_pin if media is not None else None
            if isinstance(pin, PinnedLibraryImages):
                pin.prefetch_thumbnails((self, kind), (work.work_id for group in groups if group.kind == kind
                                                       for work in group.works))
            else:
                self._cancel_shelf_prefetch((kind,))

    def render(self, *, preserve_viewer=False, visual_preparation=None, shelves=None):
        if self.data is None or self.closed:return
        self._render_management_count()
        if not preserve_viewer:self._recommend_viewer.close_viewer(restore_focus=False)
        protected = self._protected_works()
        old_media=self._media
        groups=self._visible_groups(self.data)
        if shelves is not None and any(kind not in self._shelf_boxes for kind in shelves):
            shelves = None
        visual=self._visual_binding()
        # Bind the exposure before any projection, so a purge during this
        # draw cannot reclassify it as a post-purge event.
        stamp=(notify_shadow(visual.exposure_stamp,route='recommendation_exposure_epoch')
               if visual is not None and self.active else None)
        try:
            visible=tuple(work for group in groups for work in group.works)
            if old_media is None or not old_media.matches(visible):
                self._media=RecommendationMediaSnapshot(self.services,visible,previous=old_media)
        except Exception:
            # An unavailable catalog must not authorize remote fallback for an
            # identity whose saved/excluded state could not be inspected.
            self._media=None
            # A partial repaint would leave other shelves backed by the old
            # snapshot after the new catalog could not be checked.
            shelves=None
        if self._media is not None and (visual is not None or self._visual_display is not None):
            media=self._media
            observer=(lambda wid,page,image: visual.observe_view(media,wid,page,image)
                      if not self.closed and media.projection_source_current() and self._visual_binding() is visual else None) if visual is not None else None
            notify_shadow(media.bind_view_observer,observer,route='recommendation_image_binding')
        previous_media = set(self._shelf_media.values()) | {old_media}
        if old_media is not self._media:
            self._resolved_details.clear()
        self._render_generation += 1
        slots,slate=self._visual_slots(visual,groups,old_media,protected.copy(),visual_preparation,stamp)
        data=self.data
        if shelves is not None:
            # A real source change must invalidate stale cards. A change in
            # projected order alone can wait for the card's action to finish.
            for kind in self._reordered_shelves(groups, slots):
                if kind in shelves:
                    continue
                if any(work.work_id in protected for binding in self._action_bindings.get(kind, ())
                       for work, _menu in binding.records.values()):
                    self._reorder_pending = True
                    continue
                shelves = (*shelves, kind)
            for kind in shelves:
                self._shelf_boxes[kind].clear()
                self._render_shelf(kind, slots)
            retained = set(self._shelf_media.values()) | {None, self._media, self._selection_media}
            for media in previous_media - retained:
                media.close()
            self._prefetch_shelves(shelves)
            if self.busy:
                self._lock_rendered_buttons()
            self._record_visual(visual, tuple(unit for unit in slate if unit.kind in shelves), stamp)
            return
        self._reorder_pending = False
        has_material = self._has_material(data)
        self._cancel_shelf_prefetch(kind for kind in self._shelf_media if kind not in data['order'] or not has_material)
        self._shelf_media.clear()
        self._shelf_boxes.clear()
        self._shelf_generations.clear()
        for bindings in self._action_bindings.values():
            for controls in bindings:
                controls.close()
        self._action_bindings.clear()
        for media in previous_media - {None, self._media, self._selection_media}:
            media.close()
        self.body.clear();self._certain_buttons={}
        self._viewer_lists = {}
        self.update_button.set_enabled(data.get('can_acquire',False))
        self.reset_button.set_enabled(bool(data.get('writable') and tuple(data['order'])!=ORDER and not self.busy))
        self._render_order_controls(data, has_material)
        connection = ''
        if not data['writable']:
            connection = 'おすすめの登録設定は閲覧のみです。専用設定の保存先が未指定です。'
        elif data.get('acquisition_connected') is False:
            connection = '取得元が未接続です。保存済み結果と登録設定を操作できます。'
        with self.body:
            if not has_material:
                with ui.column().classes('pv-empty w-full items-center gap-2').props(
                        'data-testid=recommend-empty-all').style('text-align:center;overflow-wrap:anywhere'):
                    ui.label('おすすめの材料がまだありません').classes('pv-library-heading pv-serif-heading')
                    if connection:
                        ui.label(connection).classes('pv-subtitle')
                    ui.label('学習タブで好み・嫌いを判定すると、ここにおすすめが表示されます。').classes('pv-subtitle')
                    if self._on_navigate_to_learning is not None:
                        primary_button('学習タブへ', self._on_navigate_to_learning, testid='recommend-go-learning')
            else:
                if connection:
                    ui.label(connection).classes('pv-subtitle')
                for kind in data['order']:
                    with self.body:
                        self._shelf_boxes[kind] = ui.column().classes('pv-recommend-shelf w-full').props(
                            f'data-testid=recommend-section-{kind}')
                    self._render_shelf(kind, slots)
        if self.busy:
            self._lock_rendered_buttons()
            self.update_button.disable()
        self._prefetch_shelves(data['order'])
        self._record_visual(visual,slate,stamp)

    def _build_management(self):
        label = '出さない一覧・もっと見る作者・出さない作者一覧の管理'
        button = ui.button(icon='tune', color=None, on_click=lambda: self._management_menu.open()).props(
            'flat round data-testid=recommend-management-open aria-haspopup=menu')
        tooltip = control_tooltip(button, label)
        with button:
            self._management_badge = ui.badge('').props('floating data-testid=recommend-management-badge')
            self._management_badge.set_visibility(False)
            with bind_menu_open_focus(ui.menu()).props('no-parent-event data-testid=recommend-management-menu') as self._management_menu:
                self._management_menu.on('before-show', js_handler=f'''() => {{
                    getElement({tooltip.id})?.hide?.();
                    const origin = document.getElementById('{button.html_id}');
                    if (origin) delete origin.pvManagementEscape;
                }}''')
                # This manually opened menu must own Esc even when Quasar's
                # desktop window-level handler does not see the key.
                self._management_menu.on('keydown', js_handler=f'''event => {{
                    if (event.key !== 'Escape' || event.defaultPrevented || event.isComposing ||
                        event.keyCode === 229 || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
                    const closing = event.currentTarget;
                    const menu = getElement({self._management_menu.id});
                    if (!closing?.contains(document.activeElement) || typeof menu?.hide !== 'function') return;
                    const origin = document.getElementById('{button.html_id}');
                    if (origin) origin.pvManagementEscape = {{closing, atViewport: window.pvFocus.viewportVersion()}};
                    event.preventDefault();
                    event.stopPropagation();
                    menu.hide(event);
                }}''')
                self._management_menu.on('hide', js_handler=f'''() => {{
                    const origin = document.getElementById('{button.html_id}');
                    const recent = origin?.pvManagementEscape;
                    if (!recent) return;
                    delete origin.pvManagementEscape;
                    requestAnimationFrame(() => {{
                        // QBtn's late pointer refocus may target its focus helper.
                        // Do not override any focus subsequently chosen elsewhere.
                        const active = document.activeElement;
                        if (active !== origin && origin.contains(active) && window.pvFocus.valid(origin))
                            origin.focus({{preventScroll:true}});
                        else
                            window.pvFocus.restore({{origin, excluded: recent.closing, retiring:true,
                                                    atViewport:recent.atViewport}});
                    }});
                }}''')
                self._management_items = {}
                for kind, (_, title, unit, _) in _MANAGEMENT_LISTS.items():
                    with ui.menu_item(on_click=lambda _, k=kind: self._open_management(k)).props(
                            f'data-testid=recommend-management-{kind}'):
                        self._management_items[kind] = ui.item_section(f'{title}（0{unit}）')
        with managed_dialog(return_focus=button).props(
                'data-testid=recommend-management-dialog') as self._management_dialog:
            with ui.card().classes('w-full'):
                with ui.row().classes('w-full items-center'):
                    self._management_title = ui.label().props('role=heading aria-level=2')
                    self._management_dialog.props['aria-labelledby'] = self._management_title.html_id
                    ui.space()
                    close_btn = ui.button(icon='close', color=None, on_click=self._management_dialog.close).classes('pv-hit28').props(
                        'flat dense round data-testid=recommend-management-close')
                    close_btn.props['aria-label'] = '閉じる'
                    control_tooltip(close_btn, '閉じる')
                self._management_body = ui.column().classes('w-full')

    def _open_management(self, kind):
        self._management_kind = kind
        self._render_management_list(kind)
        self._management_dialog.open()
        if self.busy:
            self._lock_rendered_buttons()

    def _render_management_count(self):
        count = 0
        for kind, (key, title, unit, _) in _MANAGEMENT_LISTS.items():
            size = len(self.data.get(key, ()))
            self._management_items[kind].set_text(f'{title}（{size}{unit}）')
            count += size
        self._management_badge.set_text(str(count))
        self._management_badge.set_visibility(count > 0)
        if self._management_dialog.value:
            self._render_management_list(self._management_kind)

    def _render_management_list(self, kind):
        key, title, _, empty = _MANAGEMENT_LISTS[kind]
        self._management_title.set_text(title)
        self._management_body.clear()
        data = self.data or {}
        rows = data.get(key, ())
        with self._management_body:
            if not rows:
                ui.label(empty).classes('pv-subtitle')
            for row in rows:
                if kind == 'boosted':
                    author_id, name = row
                    label = name or author_id
                    action = '取り下げる'
                    callback = lambda _, a=author_id, n=name: self.boost(a, n, False)
                else:
                    if kind == 'works':
                        label = data.get('hidden_work_titles', {}).get(row) or f'作品 {row}'
                    else:
                        label = data.get('hidden_author_names', {}).get(row) or f'作者 {row}'
                    action = '取り消す'
                    target_kind = 'work' if kind == 'works' else 'author'
                    callback = lambda _, k=target_kind, t=row, r=data['revision']: self._restore_hidden_row(k, t, r)
                with ui.row().classes('items-center'):
                    ui.label(label)
                    ui.button(action, on_click=callback).props(
                        'flat data-testid=recommend-management-restore').set_enabled(data['writable'])

    def _render_shared_grid(self, kind, generation, work_ids, visible_works, unit, data):
        notice = ui.column().classes('w-full gap-0')
        records = {}
        cards = []
        for rank, base in enumerate(visible_works):
            slot = unit[rank] if unit is not None else None
            work = slot.work if slot is not None else base
            card_key = f'{generation[1]}:{kind}:{rank}:{work.work_id}'
            testid, entries = self._card_menu_entries(kind, work, generation, data)
            records[card_key] = (work, {entry.key: entry for entry in entries})
            thumbnail = None
            visual_src = None
            missing_label = 'サムネイル未取得'
            try:
                if self._media is not None:
                    thumbnail = self._media.thumbnail_url(base.work_id)
                if thumbnail and work != base:
                    if self._media.saved_display_current(work.work_id):
                        visual_src = 'data:image/png;base64,' + b64encode(slot.image.data).decode('ascii')
                    else:
                        self._visual_display = None
            except Exception:
                thumbnail = None
                missing_label = '画像を表示できません'
            menu = [dict(key=entry.key, label=entry.label, icon=entry.icon, enabled=entry.enabled,
                         href=entry.href, disabled_reason=entry.disabled_reason,
                         testid=(f'recommend-action-{kind}-{work.work_id}-{entry.key}'
                                 if entry.key in ('bookmark', 'follow') else
                                 entry.testid or f'{testid}-{entry.key}')) for entry in entries]
            cards.append(dict(key=card_key, work_id=work.work_id, kind=kind,
                              title=work.title or 'ID ' + work.work_id,
                              author=work.author_name or work.author_id, src=thumbnail,
                              visual_src=visual_src, hide_original=bool(thumbnail and work != base),
                              missing_label=missing_label,
                              disabled=work.deleted, open_without_image=True,
                              menu_id=testid, menu=menu))
        binding = _RecommendGridBinding(self, generation, work_ids, records, notice)
        grid = CardGrid(binding.handle).classes('pv-grid w-full').style(
            f'--pv-max-cols:{MAX_COLUMNS[self.card_size]}')
        binding.grid = grid
        grid.props['layout'] = 'recommend'
        # Recommendation cards already expose their own loading/error state.
        # Do not introduce the grid's aggregate progress wording here.
        grid.props.pop('progress_slot', None)
        grid.publish(cards, context=generation)
        self._action_bindings[kind].append(binding)

    def _render_shelf(self, kind, slots):
        data = self.data
        groups = data['sections'].get(kind, ())
        trends = data.get('trends', ()) if kind == 'trend' else ()
        for controls in self._action_bindings.get(kind, ()):
            controls.close()
        self._action_bindings[kind] = []
        self._shelf_generations[kind] = self._render_generation
        self._shelf_media[kind] = self._media
        generation = (kind, self._render_generation)
        for key in tuple(self._viewer_lists):
            if key[0] == kind:
                self._viewer_lists.pop(key)
        if kind == 'certain':
            self._certain_buttons.clear()
        with self._shelf_boxes[kind]:
            with ui.row().classes('pv-recommend-shelf-header items-center w-full gap-1'):
                ui.label(LABELS[kind]).classes('pv-library-heading pv-serif-heading')
                if kind not in data['collapsed']:
                    description = _SECTION_DESCRIPTIONS[kind]
                    ui.label(description).classes('pv-subtitle pv-recommend-description').props['title'] = description
                    if kind in data['unavailable']:
                        ui.label('保存済み結果がありません。').classes('pv-subtitle')
                    elif not self._shelf_populated(data, kind):
                        ui.label('今日は該当なし').classes('pv-subtitle')
                if kind=='trend' and len(data.get('trends',()))>40:
                    ui.label(f"+{len(data['trends'])-40}").classes('pv-subtitle')
                ui.space()
                collapsed=kind in data['collapsed']
                toggle_label='この節を開く' if collapsed else 'この節を閉じる'
                button=ui.button(icon='expand_more' if collapsed else 'expand_less',color=None,on_click=lambda e,k=kind:self.collapse(k)).classes('pv-hit28').props('flat dense round')
                button.props['aria-label']=toggle_label
                control_tooltip(button, toggle_label)
                button.set_enabled(data['writable'])
            if kind in data['collapsed']:return
            if kind=='trend':
                with ui.row().classes('pv-recommend-trends gap-1 w-full') as trend_box:
                    added={r['tag'] for r in data.get('added_tags',())}
                    for index,trend in enumerate(trends[:40]):
                        tag=trend['tag'];display=trend.get('display') or tag
                        size,border=_TREND_TIERS[min(index,3)]
                        selected=tag in added
                        b=ui.button(display,on_click=lambda e,t=tag,d=display:self.toggle_trend(t,d),color=None).props(f'unelevated data-testid=recommend-trend-pill-{index}')
                        if selected:b.props('icon-right=close')
                        b.style(f'font-size: {size}px; border: {1.5 if selected else border}px solid var(--pv-pixiv-blue)' if selected else f'font-size: {size}px; border: {border}px solid var(--pv-border-vault)')
                        b.style('border-radius: 999px; color: var(--pv-text-main) !important; background: var(--pv-pixiv-blue-glow) !important' if selected else 'border-radius: 999px; color: var(--pv-text-main) !important; background: var(--pv-bg-card) !important')
                        b.set_enabled(data['writable'] if tag in added else data.get('can_acquire',False))
                if trends and core.loop is not None:self.client.run_javascript(f"""requestAnimationFrame(() => {{
                      const box=document.getElementById('{trend_box.html_id}'); if(!box) return;
                      const update=() => {{ if(!box.isConnected) {{ observer.disconnect(); return; }}
                        const bottom=box.getBoundingClientRect().bottom;
                        for(const b of box.querySelectorAll('button'))
                          b.tabIndex=b.disabled || b.getBoundingClientRect().bottom > bottom + 0.5 ? -1 : 0;
                      }};
                      const observer=new ResizeObserver(update); observer.observe(box); update();
                    }});""")
                return
            if kind=='trend_added':
                for row in data.get('added_tags',()):
                    b=ui.button(row['display']+' を外す',on_click=lambda e,t=row['tag'],d=row['display']:self.toggle_trend(t,d)).props('flat dense no-caps')
                    b.set_enabled(data['writable'])
            if kind=='boosted':
                for aid,name in data.get('boosted',()):
                    b=ui.button((name or aid)+' のもっと見る登録を解除',on_click=lambda e,a=aid,n=name:self.boost(a,n,False)).props('flat dense no-caps')
                    b.set_enabled(data['writable'])
            if kind in data['unavailable']:
                return
            for group in groups:
                if not group.works and kind == 'superlike':
                    continue
                closed=kind=='certain' and group.key in data.get('certain_group_collapsed',())
                with ui.row().classes('items-center gap-1'):
                    if group.title != LABELS[kind]:
                        ui.label(group.title).classes('pv-card-title' if kind in ('certain','trend_added','boosted') else 'pv-subtitle')
                    if kind in ('certain','trend_added','boosted'):
                        subtitle=(f'あなたが好んで見ている『{group.title}』の作品' if kind=='certain'
                                  else f'『{group.title}』の作品' if kind=='trend_added'
                                  else f'「{group.title}」の新着')
                        ui.label(subtitle).classes('pv-subtitle pv-recommend-description').props['title'] = subtitle
                    if kind=='certain':
                        tag_label='このタグを開く' if closed else 'このタグを閉じる'
                        b=ui.button(icon='expand_more' if closed else 'expand_less',color=None,on_click=lambda e,t=group.key:self.collapse_certain_group(t)).classes('pv-hit28').props('flat dense round')
                        b.props['aria-label']=tag_label
                        control_tooltip(b, tag_label)
                        self._certain_buttons[group.key]=b
                        b.set_enabled(data['writable'])
                if closed:continue
                key=(kind,group.key);count=max(self.step,self.visible.get(key,0))
                visible_works=group.works[:count]
                unit=slots.get((*key,visible_works))
                displayed = tuple(slot.work for slot in unit) if unit is not None else visible_works
                work_ids = tuple(dict.fromkeys(work.work_id for work in displayed if not work.deleted))
                self._viewer_lists[key] = work_ids
                self._render_shared_grid(kind, generation, work_ids, visible_works, unit, data)
                if count>self.step:
                    ui.button('畳む',on_click=lambda e,k=key:self.fold(k)).props(
                        'flat dense no-caps data-testid=recommend-collapse')
                if len(group.works)>count:
                    ui.button('もっと見る',on_click=lambda e,k=key:self.more(k)).props(
                        'outline dense no-caps data-testid=recommend-expand')
                elif kind=='boosted' and count < self.step * 3:
                    limit=self.step
                    next_limit=limit*2 if count<limit*2 else limit*3
                    b=ui.button('もっと見る',on_click=lambda e,a=group.key,n=next_limit:self.more_author(a,n)).props('outline')
                    b.set_enabled(data.get('can_acquire',False))
                elif kind in ('certain','trend_added') and not group.exhausted:
                    failed=(not self._acquisition_refusal and
                            data.get('errors',{}).get(kind+':'+group.key)=='fetch_failed_retry_same_page')
                    b=ui.button('取得に失敗しました。再試行' if failed else 'もっと見る',on_click=lambda e,k=kind,t=group.key:self.next_page(k,t)).props('outline')
                    b.set_enabled(data.get('can_acquire',False))

    def _viewer_hidden(self,work_id):
        # ビューアの右クリックで出さないにした。保存済みの結果を読み直して棚から外す。
        self._queue_refresh(preserve_viewer=True)
    def _card_menu(self,kind,work,generation,card,data):
        with ui.element('div').classes('pv-recommend-menu-anchor').style(
                'position:absolute;top:4px;right:4px;z-index:1'):
            button = ui.button(icon='more_vert', color=None).classes(
                'pv-hit28 pv-focus-ring pv-recommend-menu-trigger').props(
                    'flat dense round aria-haspopup=menu aria-expanded=false')
        testid, entries = self._card_menu_entries(kind,work,generation,data)
        button.props['data-testid'] = f'{testid}-open'
        # A pointerdown may be cancelled without opening a menu. Record only
        # activation so a later card-context key cannot inherit a stale opener.
        button.on('click', lambda: menu.open(), js_handler=f'''() => {{
            const opener = document.getElementById('{button.html_id}');
            if (opener) opener.pvButtonOpen = true;
            emit();
        }}''')
        entries = [replace(entry, on_click=None, disabled_reason=None)
                   if entry.key in ('bookmark', 'follow', 'hide-reason') else entry for entry in entries]
        menu, items = build_context_menu(entries, testid=testid, item_type=_CardActionMenuItem)
        bind_menu_open_focus(menu)
        menu.props('anchor="top right" self="top right" no-refocus')
        open_from_keyboard(card,menu)
        feedback = ui.label().classes('pv-subtitle w-full').style('overflow-wrap:anywhere')
        controls = PixivActionButtons(self.services, bookmark_button=items['bookmark'], follow_button=items['follow'],
                                      notice=feedback, prefix=f'recommend-action-{kind}-{work.work_id}')
        controls.bind(work.work_id, work.author_id, author_name=work.author_name,
                      is_current=lambda: (self.active and not self.closed and not self.busy
                                          and self._card_generation_current(generation)))
        self._action_bindings[kind].append(controls)
        tooltip = control_tooltip(button, f'「{work.title or work.work_id}」の操作')
        menu.on('before-show', js_handler=f"""() => {{
            getElement({tooltip.id})?.hide?.();
            const opener = document.getElementById('{button.html_id}');
            opener.pvMenuOrigin = opener.pvButtonOpen || document.activeElement === opener ? opener :
                document.getElementById('{card.html_id}');
            opener.pvButtonOpen = false;
        }}""")
        menu.on('show', js_handler=f"""() => {{
            const opener = document.getElementById('{button.html_id}');
            opener?.setAttribute('aria-expanded', 'true');
            const popup = document.getElementById('{menu.html_id}');
            const active = document.activeElement;
            // Pointer activation can blur the QBtn's focus helper without
            // Quasar placing focus in the portal. Leave any chosen item alone.
            if (popup && !popup.contains(active) && (
                active === document.body || active === opener?.pvMenuOrigin ||
                opener?.contains(active))) {{
                popup.focus({{preventScroll: true}});
            }}
        }}""")
        menu.on('hide', js_handler=f"""() => {{
            const opener = document.getElementById('{button.html_id}');
            opener?.setAttribute('aria-expanded', 'false');
            const dialog = document.getElementById('{self.hide_dialog.html_id}');
            if (!dialog?.querySelector('.q-dialog__inner'))
                window.pvFocus?.restore({{origin: opener?.pvMenuOrigin}});
        }}""")
        epoch = self.epoch

        def open_reason(event):
            def current():
                return self.active and not self.closed and self.epoch == epoch and self._card_generation_current(generation)

            if current():
                origin = card if getattr(event, 'args', None) is True else button
                self.ask_hide_reason(work.work_id, card_current=current, return_focus=origin)

        items['hide-reason'].on('click', open_reason, js_handler=f"""() => {{
            const opener = document.getElementById('{button.html_id}');
            emit(opener?.pvMenuOrigin?.id === '{card.html_id}');
        }}""")
        return menu

    def _card_menu_entries(self,kind,work,generation,data,*,card_current=None,queue_current=None):
        """元 recommend_tab.py:815-876 の右クリック 12 項目（取り下げるは SuperLike の棚だけ）。"""
        wid=work.work_id;aid=work.author_id;name=work.author_name
        writable=bool(data['writable']);actions=self._card_actions
        tag=work.tags[0] if work.tags else None
        target=pixiv_url(wid)
        epoch = self.epoch

        def current():
            return (not self.closed and self.active and self.epoch == epoch
                    and (card_current() if card_current is not None
                         else self._card_generation_current(generation)))

        def guard(action):
            def invoke():
                if current():
                    return action()
            return invoke
        def open_author():
            if card_current is not None:return self._show_author_page(aid,name)
            return self.open_author_page(wid,generation=generation)
        def queue():
            call = getattr(self, 'on_queue', None)
            if call is None:
                return self.save_work(wid, card_current=current, wait_for_save=False)
            eligible = queue_current if card_current is not None else lambda: self._card_generation_current(generation)
            return actions.enqueue(wid, is_current=current,
                                   queue_current=lambda: not self.closed and self.on_queue is call
                                   and eligible is not None and eligible(),
                                   source='おすすめ' if card_current is None else 'おすすめ・作者ページ',
                                   submit_queue=call)

        from .pixiv_action_buttons import pixiv_actions_unavailable_reason
        write_reason=(None if actions.can_write() and bool(aid) else
                      pixiv_actions_unavailable_reason(self.services) if not actions.can_write() else
                      '作者IDが不明なため操作できません。')
        entries=[
            MenuEntry('bookmark','ブックマークする','bookmark_add',guard(lambda:actions.bookmark(wid,aid,name,is_current=current)),
                      enabled=actions.can_write() and bool(aid),disabled_reason=write_reason),
            MenuEntry('prefer','好み（保存してSuperLikeから取り下げる）' if kind == 'superlike' else '好み（保存する）',
                      'favorite_border',guard(lambda:self.save_preferred(wid,kind,card_current=current)),
                      enabled=self.on_enqueue is not None),
        ]
        if self.on_open is not None and card_current is None:
            entries.append(MenuEntry('open-saved', '保存済みを開く', 'folder_open',
                                     guard(lambda:self.open_saved_work(wid,generation=generation))))
        if self.on_enqueue is not None and kind == 'superlike':
            entries.append(MenuEntry('save', '保存する', 'save',
                                     guard(lambda:self.save_work(wid,card_current=current))))
        if kind=='superlike':
            entries.append(MenuEntry('dismiss','取り下げる','undo',
                lambda:self.dismiss_superlike(wid,generation=generation),enabled=writable,
                testid=f'recommend-ctx-dismiss-superlike-{wid}'))
        registered = card_current is None and any(author_id == aid for author_id, _ in data.get('boosted', ()))
        entries+=[
            MenuEntry('hide','出さない','visibility_off',guard(lambda:self.hide('work',wid,is_current=current)),enabled=writable),
            MenuEntry('hide-reason','出さない（理由をつける）','edit_note',
                      guard(lambda:self.ask_hide_reason(wid,card_current=current)),enabled=writable),
            MenuEntry('queue','ダウンロードキューへ積む','download_for_offline',guard(queue),
                      enabled=self.on_enqueue is not None),
            MenuEntry('boost','もっと見る登録を解除' if registered else 'この作者をもっと見る',
                      'person_remove' if registered else 'person_add_alt',
                      guard(lambda:self.boost(aid,name,not registered,is_current=current)),
                      enabled=writable and bool(aid)),
            MenuEntry('hide-author','この作者を出さない','person_off',guard(lambda:self.hide('author',aid,is_current=current)),
                      enabled=writable and bool(aid)),
            MenuEntry('tag','このタグで検索','search',guard(lambda:self._search_tag(tag)),
                      enabled=bool(tag) and self._on_search_tag is not None),
            MenuEntry('author','作者の作品一覧へ飛ぶ','person_outline',
                      guard(open_author),enabled=bool(aid),
                      testid=f'recommend-author-{kind}-{wid}'),
            MenuEntry('follow','pixivでフォローする','person_add_alt_1',guard(lambda:actions.follow(aid,name,is_current=current)),
                      enabled=actions.can_write() and bool(aid),disabled_reason=write_reason),
            MenuEntry('pixiv','pixivで作品ページを開く','open_in_new',href=target,enabled=target is not None,
                      testid=f'recommend-pixiv-link-{kind}-{wid}'),
        ]
        return f'recommend-pixiv-context-{kind}-{wid}', entries
    def _search_tag(self,tag):
        if tag and self._on_search_tag is not None and self.active and not self.closed:self._on_search_tag(tag)
    async def save_preferred(self,work_id,kind,*,card_current=None):
        retained = False

        def mark_retained():
            nonlocal retained
            retained = True

        if await self.save_work(work_id, card_current=card_current, on_retained=mark_retained) and kind == 'superlike':
            await self._dismiss_saved_superlike(work_id, retained=retained)

    async def _dismiss_saved_superlike(self, work_id, *, retained=False):
        try:
            data = await asyncio.to_thread(self.controller.dismiss_superlike, work_id, None)
        except Exception:
            if self.active and not self.closed:
                prefix = RETAINED_SAVE_NOTICE if retained else '作品を保存しました。'
                self._set_notice(prefix + 'SuperLikeからの取り下げに失敗しました。')
        else:
            if not self.closed:
                self._offer_superlike_undo(work_id, data['revision'])
                if self.active:
                    with self.client:
                        result = (RETAINED_SAVE_NOTICE + 'SuperLikeから取り下げました。' if retained else
                                  '作品を保存し、SuperLikeから取り下げました。')
                        notify_action(result, type='positive')
            self._queue_refresh(preserve_viewer=True)

    def _has_action_card(self,work_id,card_current):
        if card_current is not None:return card_current()
        return self.data is not None and any(w.work_id==work_id for groups in self.data['sections'].values()
                                            for group in groups for w in group.works)

    async def save_work(self,work_id,*,card_current=None,wait_for_save=True,on_retained=None):
        if not self.active or self.closed or self.on_enqueue is None or work_id in self._saving:return False
        if not self._has_action_card(work_id,card_current):return False
        operation=self._save_operations.setdefault(work_id,uuid4().hex)
        epoch=self.epoch;self._saving.add(work_id)
        reader = getattr(self.services, 'live_client', None)

        def current():
            return (self.active and not self.closed and self.epoch == epoch
                    and getattr(self.services, 'live_client', None) is reader
                    and (card_current is None or card_current()))

        try:
            job=await self.on_enqueue(work_id,operation,is_current=current)
            if job is None:
                if current():
                    self._set_notice('キューへ積めませんでした。')
                return False
            if not wait_for_save:
                if current():
                    self._set_notice('ダウンロードキューへ積みました。')
                return True
            if current():
                self._set_notice('作品を保存しています…')
            saved = await self.services.wait_for_explicit_save(job)
            if saved:
                self._save_operations.pop(work_id, None)
            if self.active and not self.closed:
                self._set_notice((f'作品を保存しました。保存先: {saved}' if isinstance(saved, str) else '作品を保存しました。') if saved else '作品を保存できませんでした。')
                if getattr(saved, 'refresh_failed', False):
                    self._set_notice('\u4fdd\u5b58\u306f\u3067\u304d\u305f\u304c\u4e00\u89a7\u306e\u66f4\u65b0\u3092\u78ba\u8a8d\u3067\u304d\u307e\u305b\u3093' + (f'\u3002\u4fdd\u5b58\u5148: {saved}' if saved and str(saved) else ''))
            return bool(saved)
        except RetainedAlreadySaved:
            self._save_operations.pop(work_id, None)
            if current():
                self._set_notice(RETAINED_SAVE_NOTICE)
                if on_retained is not None:
                    on_retained()
                return True
            return False
        except Exception:
            if current():
                self._set_notice('保存またはライブラリの更新を確認できません。キューとライブラリを確認してください。')
        finally:
            self._saving.discard(work_id)
            self._resume_reorder()
        return False
    def change_card_size(self,size):
        if self.closed or not self.active:return
        if self._on_size_change is not None:self._on_size_change(size)
        else:self.apply_card_size(size)
    def apply_card_size(self,size):
        if size not in MAX_COLUMNS:raise ValueError("invalid card size")
        self.card_size=size
        update_size_buttons(self.size_buttons,size)
        self.render()
    def close(self):
        if self.closed:return
        self.closed=True;self.active=False;self.epoch+=1;self._pending_hide=None
        self._visual_display=self._visual_shadow=None
        self._recommend_viewer.close()
        if self._author_browser is not None:self._author_browser.close()
        self._cancel_shelf_prefetch(self._shelf_media)
        # Several shelves can own the same media object.
        media_to_close = {id(media): media for media in (*self._shelf_media.values(), self._media)
                          if media is not None}
        for media in media_to_close.values():
            media.close()
        self._shelf_media.clear()
        self._media = None
        self._resolved_details.clear()
        for bindings in self._action_bindings.values():
            for controls in bindings:
                controls.close()
        self._action_bindings.clear()
        self.hide_dialog.close()
        self._management_menu.close()
        self._management_dialog.close()
