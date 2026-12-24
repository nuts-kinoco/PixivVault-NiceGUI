"""Saved-image similarity dialog; request generations reject stale results."""
from __future__ import annotations
import asyncio
import inspect
import secrets
from threading import Event
from typing import NamedTuple
from nicegui import Client, ui

from .view_lifetime import register_view_cleanup
from .management_dialog import managed_dialog
from .action_controls import retry_button, secondary_button
from .card_grid import CardGrid
from ..managed_download_catalog import managed_card_urls
from ..library_filters import LibraryFilters, normalize_tag
from ..similar_saved import SimilaritySourceError, SearchCancelled

class _Selection(NamedTuple):
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    unread_only: bool = False
    include_ai: bool = False


class _SearchRequest(NamedTuple):
    generation: int
    origin: tuple
    candidates: tuple
    selection: _Selection


class SimilarView:
    PHASE_LABELS = {'idle':'待機中', 'running':'実行中', 'paused':'一時停止中',
                    'failed':'失敗・再開待ち', 'stopped':'停止'}
    ACTIVE_PROVIDERS = {'cuda': 'GPU (CUDA)', 'cpu': 'CPU'}
    REQUESTED_PROVIDERS = {'auto': '自動（GPU優先）', 'cuda': 'GPU (CUDA)', 'cpu': 'CPU'}
    STOP_REASONS = {
        'analysis_error': '解析に失敗しました', 'iterator_error': '解析対象を取得できませんでした',
        'invalid_page': '解析対象が不正です', 'model_error': '解析モデルを利用できませんでした',
    }
    # Only fixed, public summaries. ORT's exception bodies may contain local
    # paths, GPU device details or untrusted inference input; never echo them.
    FALLBACK_REASONS = {
        'EgaraBackendUnavailable': 'GPUを利用できないためCPUへ切替',
        'RuntimeError': 'GPU実行中の問題によりCPUへ切替',
        'Fail': 'GPUの初期化または実行に失敗したためCPUへ切替',
        'RuntimeException': 'GPUの初期化または実行に失敗したためCPUへ切替',
        'EPFail': 'GPU実行プロバイダーの利用に失敗したためCPUへ切替',
        'InvalidArgument': 'GPU推論の入力を受け付けられずCPUへ切替',
        'ModuleNotFoundError': 'GPU関連モジュールを読み込めずCPUへ切替',
        'ImportError': 'GPU関連モジュールを読み込めずCPUへ切替',
        'OSError': 'GPU関連ライブラリを利用できずCPUへ切替',
    }

    def __init__(self,source,on_select,*,image_url=None,work_title=None,analyze=None,
                 analysis_status=None,start_analysis=None,pause_analysis=None,
                 resume_analysis=None,reset_analysis=None,rescan_analysis=None,verified_search=None):
        self.source=source;self.on_select=on_select;self.image_url=image_url
        self.work_title = work_title
        self.verified_search=verified_search
        self._result_pages={}
        self.viewer_origin=None
        self._selection=_Selection()
        self._tag_ai_mode=None
        self._requested_key=None
        self._pending_search=None
        self._search_task=None
        self.analyze=analyze
        self.analysis_status=analysis_status
        self._analysis_controls={'start':start_analysis,'pause':pause_analysis,
                                 'resume':resume_analysis,'reset':reset_analysis,
                                 'rescan':rescan_analysis}
        self.active=True;self.closed=False;self.generation=0;self.origin=None
        self._query_candidates=();self._is_current=None
        self._search_cancel=None
        self._analysis_token=None;self._analysis_busy=False;self._analysis_run=None
        self._analysis_available=False
        self._control_tokens={};self._control_busy=False
        self._status_timer=None;self._status_phase='idle';self._status_errors=0
        self._bulk_started=False
        self.client=ui.context.client
        with managed_dialog() as self.dialog,ui.card().classes('w-full').style('width:900px;max-width:95vw'):
            with ui.row().classes('w-full items-center justify-between'):
                self.title=ui.label().classes('pv-library-heading')
                close_btn=ui.button(icon='close',color=None,on_click=self.invalidate).classes('pv-hit28').props('flat dense round data-testid=similar-close')
                close_btn.props['aria-label']='閉じる'
                with close_btn:
                    ui.tooltip('閉じる')
            self.notice=ui.label().props('role=status data-testid=similar-status')
            ui.label('このページを基準').classes('pv-subtitle')
            with ui.expansion('絞り込み').classes('w-full'):
                self.filter_include=ui.select([],label='含むタグ',multiple=True,on_change=self._receive_filter).props('use-chips use-input')
                self.filter_exclude=ui.select([],label='除外タグ',multiple=True,on_change=self._receive_filter).props('use-chips use-input')
                self.filter_unread=ui.checkbox('未読のみ（閲覧済み除外）',on_change=self._receive_filter)
                self.filter_ai=ui.checkbox('AIタグも検索に含める',on_change=self._receive_filter)
                if self.verified_search is None:self.filter_ai.disable()
            self.clear_filters=ui.button('条件をクリア',on_click=self._receive_clear).props('flat no-caps')
            self.clear_filters.set_visibility(False)
            self.results=CardGrid(self._grid_event).classes('pv-grid w-full').props('layout=library-page data-testid=similar-results')
            with ui.row():
                self.retry=retry_button(self._receive_retry,testid='similar-retry')
                self.analyze_button=ui.button('保存済み画像を解析して検索').props(
                    'flat data-testid=similar-analyze')
                self.analyze_button.on('click',self.analyze_current,js_handler="""event => {
                    const button=event.currentTarget;
                    emit({token:button.dataset.analyzeToken,work:button.dataset.analyzeWork,
                          page:Number(button.dataset.analyzePage),
                          generation:Number(button.dataset.analyzeGeneration)});
                }""")
            ui.label('保存済み全ページの解析').classes('text-subtitle2')
            self.analysis_text=ui.label('未実行（解析ワーカー未接続）').props(
                'role=status data-testid=similar-analysis-status')
            with ui.expansion('解析管理').classes('w-full').props('data-testid=similar-analysis-management'):
                with ui.row():
                    self.start_button=secondary_button('全保存ページの解析', outline=True, testid='similar-analysis-start')
                    self.pause_button=secondary_button('一時停止', outline=True, testid='similar-analysis-pause')
                    self.resume_button=secondary_button('再開', outline=True, testid='similar-analysis-resume')
                    # 元 gui.py の「諦めたぶんを対象へ戻す」「数え直す」。通信はしない。
                    self.reset_button=secondary_button('諦めたぶんを対象へ戻す', outline=True, testid='similar-analysis-reset')
                    self.rescan_button=secondary_button('数え直す', outline=True, testid='similar-analysis-rescan')
            for action,button in (('start',self.start_button),('pause',self.pause_button),
                                  ('resume',self.resume_button),('reset',self.reset_button),
                                  ('rescan',self.rescan_button)):
                button.on('click',lambda event,action=action:self.run_analysis_control(action,event),
                          js_handler="""event => {
                              const button=event.currentTarget;
                              emit({token:button.dataset.controlToken,
                                    generation:Number(button.dataset.controlGeneration)});
                          }""")
                button.set_enabled(False)
        self.dialog.on('hide',self._hide)
        register_view_cleanup(self.client, self.close)
    def _stop_status_timer(self):
        if self._status_timer is not None:
            timer=self._status_timer
            timer.cancel()
            # A reusable view opens many times; remove the NiceGUI element
            # rather than leaving canceled timer nodes on a hidden dialog.
            # NiceGUI may have already removed it during timer._cleanup().
            slot=timer.parent_slot
            if not timer.is_deleted and slot is not None and timer in slot.children:
                timer.delete()
            self._status_timer=None
    def _cancel_inflight_search(self):
        if self._search_cancel is not None:
            self._search_cancel.set()
            self._search_cancel=None
    def _revoke(self):
        self.generation+=1
        self.viewer_origin=None
        self._pending_search=None
        self._requested_key=None
        self._cancel_inflight_search()
        self._analysis_token=None
        self._control_tokens.clear()
        self._analysis_available=False
        self._analysis_run=None
        self._stop_status_timer()
    def _hide(self,*_):
        self._revoke()

    def _receive_filter(self, event):
        self._on_filter_value(event)

    def _on_filter_value(self, event):
        # NiceGUI invokes a synchronous on_change in delivery order. Read the
        # captured event value, not a widget value that a later callback changed.
        sender=getattr(event, 'sender', None)
        for control, field in ((self.filter_include,'include'), (self.filter_exclude,'exclude'),
                               (self.filter_unread,'unread_only'), (self.filter_ai,'include_ai')):
            if sender is control:
                break
        else:
            return self._search_task
        raw=event.value
        value=tuple(raw or ()) if field in ('include','exclude') else bool(raw)
        if value==getattr(self._selection,field):
            return self._search_task  # an echo of the already accepted state
        changes={field:value}
        if field in ('include','exclude'):
            other='exclude' if field=='include' else 'include'
            chosen={normalize_tag(tag) for tag in value}
            changes[other]=tuple(tag for tag in getattr(self._selection,other)
                                 if normalize_tag(tag) not in chosen)
        self._selection=self._selection._replace(**changes)
        self._sync_filter_controls()
        return self._request_search()

    def _sync_filter_controls(self):
        # Publish canonical values before the widgets emit any changes. Their
        # callbacks see the new state already; no timing flag is necessary.
        selection=self._selection
        self.filter_include.set_value(list(selection.include))
        self.filter_exclude.set_value(list(selection.exclude))
        self.filter_unread.set_value(selection.unread_only)
        self.filter_ai.set_value(selection.include_ai)

    def _filter_key(self):
        selection=self._selection
        return (self.origin, self._query_candidates,
                frozenset(filter(None, map(normalize_tag,selection.include))),
                frozenset(filter(None, map(normalize_tag,selection.exclude))),
                selection.unread_only, selection.include_ai)

    @staticmethod
    async def _wait_for_search(task):
        if task is not None:
            await asyncio.shield(task)

    async def _filter_changed(self, event):
        task=self._request_search() if event is None else self._on_filter_value(event)
        await self._wait_for_search(task)

    def _receive_clear(self):
        self._request_clear()

    def _request_clear(self):
        self._selection=_Selection()
        self._sync_filter_controls()
        return self._request_search()

    async def _clear_filters(self):
        await self._wait_for_search(self._request_clear())

    async def _grid_event(self, event):
        args=event.args
        if (not isinstance(args,dict) or args.get('action')!='open'
                or args.get('epoch')!=self.results.render_epoch):return
        page=self._result_pages.get(args.get('work_id'))
        if page is not None:
            await self.select(*page,generation=self.generation)
    def invalidate(self):
        self._revoke()
        self.dialog.close()

    def suspend_for_viewer(self, work_id, page):
        # Keep the cards mounted without Quasar's backdrop, focus trap or Esc
        # handler. Closing the dialog would also revoke this search on hide.
        self.viewer_origin=(self.generation, work_id, page-1)
        self.dialog.props('seamless')
        self.dialog.set_visibility(False)

    def _show_results(self):
        self.viewer_origin=None
        self.dialog.props(remove='seamless')
        self.dialog.set_visibility(True)
        self.dialog.open()

    def resume_from_viewer(self, restore):
        if self.viewer_origin is None:return None
        generation,work_id,page_no=self.viewer_origin
        if not restore or not self._valid(generation):
            self.invalidate()
            return None
        self._show_results()
        return work_id,page_no

    def _valid(self,generation=None):
        return (not self.closed and self.active
                and self.client.id in Client.instances and not self.client.is_deleted
                and self.dialog.value
                and (generation is None or generation==self.generation)
                and (self._is_current is None or self._is_current()))
    def _new_analysis_token(self):
        self._analysis_token=None
        self.analyze_button.set_enabled(False)
        if (not self._analysis_busy and self._analysis_available and self.analyze is not None
                and self.origin is not None and self._valid()):
            work_id,_,page=self.origin
            self._analysis_token=secrets.token_urlsafe(24)
            self.analyze_button.props(
                f'data-analyze-token={self._analysis_token} '
                f'data-analyze-work={work_id} data-analyze-page={page} '
                f'data-analyze-generation={self.generation}')
            self.analyze_button.set_enabled(True)
        self.analyze_button.set_visibility(self._analysis_available and self.analyze is not None)

    def _offer_analysis(self):
        self._analysis_available=True
        self._new_analysis_token()

    @staticmethod
    def _display_number(status,key):
        value=status.get(key)
        return str(value) if type(value) is int and value>=0 else '未確認'
    def _sync_control_buttons(self):
        valid=self._valid() and not self._control_busy and self.analysis_status is not None
        available={'start':self._status_phase=='idle',
                   'pause':self._status_phase=='running' or
                           (self._status_phase=='idle' and self._bulk_started),
                   'resume':self._status_phase in ('paused','failed'),
                   'reset':self._status_phase=='failed' or self._status_errors>0,
                   'rescan':self._status_phase in ('idle','running')}
        self.start_button.set_text('新しい保存を確認' if self._bulk_started else '全保存ページの解析')
        for action,button in (('start',self.start_button),('pause',self.pause_button),
                              ('resume',self.resume_button),('reset',self.reset_button),
                              ('rescan',self.rescan_button)):
            enabled=bool(valid and available[action] and self._analysis_controls[action] is not None)
            if not enabled:
                self._control_tokens.pop(action,None)
            elif action not in self._control_tokens:
                self._control_tokens[action]=secrets.token_urlsafe(24)
            button.set_enabled(enabled)
            if enabled:
                button.props(f'data-control-token={self._control_tokens[action]} '
                             f'data-control-generation={self.generation}')

    async def refresh_analysis_status(self):
        """Read status only while visible; no worker or model is started here."""
        if not self._valid():
            return
        generation=self.generation
        if self.analysis_status is None:
            self._status_phase='idle'
            self.analysis_text.set_text('未実行（解析ワーカー未接続）')
            self._sync_control_buttons()
            return
        try:
            status=await asyncio.to_thread(self.analysis_status)
            if type(status) is not dict:
                raise ValueError('invalid status')
        except Exception:
            if self._valid(generation):
                self.analysis_text.set_text('解析状態を確認できません。')
                self._control_tokens.clear()
                for button in (self.start_button,self.pause_button,self.resume_button,
                               self.reset_button,self.rescan_button):
                    button.set_enabled(False)
            return
        if not self._valid(generation):
            return
        phase=status.get('phase')
        self._status_phase=phase if phase in self.PHASE_LABELS else 'failed'
        self._status_errors=status['errors'] if type(status.get('errors')) is int else 0
        active_provider=self.ACTIVE_PROVIDERS.get(status.get('provider')) if type(status.get('provider')) is str else None
        requested=self.REQUESTED_PROVIDERS.get(status.get('requested')) if type(status.get('requested')) is str else None
        activity=any(type(status.get(key)) is int and status[key]>0
                     for key in ('examined','indexed','resumed','errors'))
        # Idle can also mean a completed scan waiting for newly saved pages.
        # Local explicit start is remembered even if the initial scan was empty.
        if type(status.get('started')) is bool:
            self._bulk_started=status['started']
        elif (activity or self._status_phase in ('running','paused','failed')):
            self._bulk_started=True
        not_started=self._status_phase=='idle' and not self._bulk_started
        phase_text=('未実行' if active_provider is None else '全ページ解析は未開始') if not_started else self.PHASE_LABELS[self._status_phase]
        # Only provider_active proves which engine has actually executed.
        # Requested is a preference, never an execution claim.
        provider_text='実行先 '+(active_provider or '未確定（モデル未ロード）')
        if requested is not None:
            provider_text+=' / 希望 '+requested
        # SimilarityWorker counters persist across wake/rescan during its
        # lifetime. They are not a single scan's progress.
        detail=(f"{phase_text} / "
                f"ワーカー累計: 解析済み {self._display_number(status,'indexed')} / "
                f"再開 {self._display_number(status,'resumed')} / "
                f"エラー {self._display_number(status,'errors')} / "
                f"確認 {self._display_number(status,'examined')} / {provider_text}")
        if (status.get('provider')=='cpu' and status.get('requested')=='auto'
                and type(status.get('fallback_reason')) is str
                and status.get('fallback_reason')):
            reason=self.FALLBACK_REASONS.get(status['fallback_reason'],
                                             'GPUからCPUへ切替（詳細な理由は非表示）')
            detail+=' / フォールバック: '+reason
        # 元 _apply_embed_status: 自動実行の状態を必ず出す（OFF のとき「自動で始まる」と嘘をつかない）。
        if status.get('auto') is True:
            detail+=' / 自動実行は ON（ダウンロード後、続きから自動で解析します）'
        elif status.get('auto') is False:
            detail+=' / 自動実行は OFF です。『全保存ページの解析』で手動実行できます'
        reason = self.STOP_REASONS.get(status.get('last_stopped_reason'))
        if reason:
            if self._status_phase == 'failed':
                detail += ' / ' + reason
            elif status.get('auto') is True:
                detail += f' / 前回は次の理由で止まりました: {reason}。ダウンロードのたびに再挑戦しています'
            else:
                detail += f' / 前回は次の理由で止まりました: {reason}。『いま推論する』で再開できます'
        self.analysis_text.set_text(detail)
        self._sync_control_buttons()

    def _ensure_status_timer(self):
        if self.analysis_status is None or self._status_timer is not None:
            return
        with self.dialog:
            self._status_timer=ui.timer(1.0,self.refresh_analysis_status)

    def control_event(self,action):
        """Current control event shape; useful for synthetic UI assertions."""
        from types import SimpleNamespace
        return SimpleNamespace(args={'token':self._control_tokens.get(action),
                                     'generation':self.generation})

    async def run_analysis_control(self,action,event):
        """Only an explicit, once-issued browser click may change worker state."""
        callback=self._analysis_controls.get(action)
        payload=getattr(event,'args',None)
        if (callback is None or not self._valid() or self._control_busy
                or not isinstance(payload,dict) or
                type(payload.get('generation')) is not int or
                payload['generation']!=self.generation or
                not isinstance(payload.get('token'),str) or
                payload['token']!=self._control_tokens.get(action)):
            return False
        self._control_tokens.pop(action,None)
        self._control_busy=True
        self._sync_control_buttons()
        generation=self.generation
        try:
            await asyncio.to_thread(callback)
            if action=='start' and self._valid(generation):
                self._bulk_started=True
        except Exception:
            if self._valid(generation):
                self.analysis_text.set_text('解析操作に失敗しました。状態を確認して再試行してください。')
            return False
        finally:
            self._control_busy=False
            if self._valid(generation):
                await self.refresh_analysis_status()
        return self._valid(generation)
    async def show(self,work_id,title='',page=1,*,query_candidates=(),is_current=None):
        if self.closed or not self.active or (is_current is not None and not is_current()):return
        origin=(work_id,title,page)
        fresh=self.origin!=origin or not self.dialog.value
        self.origin=origin
        self._query_candidates=tuple(query_candidates)
        self._is_current=is_current
        if fresh:
            self._selection=_Selection()
            self._tag_ai_mode=None
            self._sync_filter_controls()
            self._show_results()
        await self._wait_for_search(self._request_search(force=fresh))

    def _request_search(self, *, force=False):
        if self.origin is None or not self._valid():
            return self._search_task
        key=self._filter_key()
        if not force and key==self._requested_key:
            return self._search_task
        self._requested_key=key
        self._cancel_inflight_search()
        self.generation+=1
        self._pending_search=_SearchRequest(self.generation,self.origin,self._query_candidates,self._selection)
        self._analysis_token=None
        self._analysis_available=False
        self._control_tokens.clear()
        work_id,title,_=self.origin
        self.title.set_text(f'「{title or work_id}」に似た絵')
        self._result_pages={};self.results.publish([]);self.clear_filters.set_visibility(False)
        self.notice.classes(remove='pv-alert-banner');self.notice.set_text('保存済み作品を絞り込み中…');self.retry.set_visibility(False)
        self.analyze_button.set_visibility(False)
        if self._search_task is None:
            self._search_task=asyncio.get_running_loop().create_task(self._drain_searches())
        return self._search_task

    async def _drain_searches(self):
        try:
            while self._pending_search is not None:
                request,self._pending_search=self._pending_search,None
                if self._valid(request.generation):
                    await self._run_search(request)
        finally:
            self._search_task=None

    async def _run_search(self, request):
        generation=request.generation
        work_id,_,page=request.origin
        candidates=request.candidates
        selection=request.selection
        cancel_event=Event()
        self._search_cancel=cancel_event
        def _parameters(fn):
            try:
                return inspect.signature(fn).parameters
            except (TypeError,ValueError):
                return {}
        def _accepts_cancelled(fn):
            params=_parameters(fn)
            return 'cancelled' in params or any(p.kind==inspect.Parameter.VAR_KEYWORD for p in params.values())
        def search(filters,include_ai):
            if self.verified_search is not None:
                kw={'include_ai':include_ai}
                if combine_tags:
                    kw['with_tags']=True
                if _accepts_cancelled(self.verified_search.search):
                    kw['cancelled']=cancel_event.is_set
                if candidates:
                    return self.verified_search.search(work_id,page,filters,
                        author_ids=tuple(wid for wid,_ in candidates),**kw)
                return work_id,self.verified_search.search(work_id,page,filters,**kw)
            if candidates:
                kw={'cancelled':cancel_event.is_set} if _accepts_cancelled(self.source.search_author) else {}
                return self.source.search_author(tuple(wid for wid,_ in candidates),work_id,**kw)
            kw={'cancelled':cancel_event.is_set} if _accepts_cancelled(self.source.search) else {}
            return work_id,self.source.search(work_id,page,**kw)
        try:
            await self.refresh_analysis_status()
            if not self._valid(generation):
                return
            self._ensure_status_timer()
            ai_mode=selection.include_ai
            need_tags=self.verified_search is not None and ai_mode!=self._tag_ai_mode
            combine_tags=need_tags and 'with_tags' in _parameters(self.verified_search.search)
            if need_tags and not combine_tags:
                tags=(await asyncio.to_thread(self.verified_search.available_tags,include_ai=True)
                      if ai_mode else await asyncio.to_thread(self.verified_search.available_tags))
                if not self._valid(generation):
                    return
            filters=LibraryFilters(include=frozenset(selection.include),exclude=frozenset(selection.exclude),
                                   unread_only=selection.unread_only)
            chosen,result=await asyncio.to_thread(search,filters,ai_mode)
            if not self._valid(generation):
                if not self.closed and generation==self.generation:self.invalidate()
                return
            if need_tags:
                if combine_tags:
                    tags=result['tag_options']
                self.filter_include.set_options(tags,value=list(selection.include))
                self.filter_exclude.set_options(tags,value=list(selection.exclude))
                self._tag_ai_mode=ai_mode
            if candidates:self.title.set_text(f'「{dict(candidates).get(chosen) or chosen}」に似た絵')
            if result['status']=='empty_pool':
                self.notice.set_text('保存済みの解析データがありません。')
                if result.get('query_verified',True):self._offer_analysis()
            elif result['status']=='no_query_embedding':
                self.notice.set_text('このページの絵柄データは未作成です')
                if result.get('query_verified',True):self._offer_analysis()
            elif not result['results']:
                self.notice.set_text('条件に合う保存作品がありません')
                self.clear_filters.set_visibility(bool(selection.include or selection.exclude or selection.unread_only or selection.include_ai))
            else:self.notice.set_text(f"絵柄順・保存済み・確認済み {len(result['results'])}枚（確認できない解析 {result.get('omitted_unverified',0)}枚を除外）")
            cards=[]
            with managed_card_urls():
                for (wid,pageno),score in result['results']:
                    url=self.image_url(wid,pageno) if self.image_url is not None else None
                    title=self.work_title(wid) if self.work_title is not None else ''
                    key=f'{wid}/{pageno}'
                    self._result_pages[key]=(wid,pageno)
                    cards.append(dict(work_id=key,artwork_id=wid,page_no=pageno-1,title=title or wid,
                                      src=url,saved_thumb=bool(url),disabled=not url and self.image_url is not None,
                                      open_without_image=self.image_url is None,info=f'p.{pageno}・類似度 {score:.2f}',
                                      downloaded=True,count=None,external=False,similar=False,menu=[]))
            self.results.publish(cards,action_fields=('src','disabled'))
        except SearchCancelled:
            return
        except Exception as exc:
            if self._valid(generation):
                if isinstance(exc, SimilaritySourceError):
                    self.notice.classes(add='pv-alert-banner')
                self.notice.set_text('保存済み解析データを確認できません。再試行してください。');self.retry.set_visibility(True)
        finally:
            if self._search_cancel is cancel_event:
                self._search_cancel=None

    def _receive_retry(self):
        self._on_retry()

    def _on_retry(self):
        # A delayed click from a retired result cannot restart a newer search.
        if self.retry.visible:
            return self._request_search(force=True)
        return self._search_task

    async def retry_search(self):
        await self._wait_for_search(self._on_retry())
    async def analyze_current(self,event):
        payload=getattr(event,'args',None)
        if (self.analyze is None or not self.origin or not self._valid()
                or self._analysis_busy or not self._analysis_available
                or not isinstance(payload,dict)
                or type(payload.get('generation')) is not int
                or type(payload.get('page')) is not int
                or payload.get('generation')!=self.generation
                or payload.get('work')!=self.origin[0]
                or payload.get('page')!=self.origin[2]
                or not isinstance(payload.get('token'),str)
                or payload['token']!=self._analysis_token):
            return False
        self._analysis_token=None  # One-use consumption precedes any await.
        self._analysis_busy=True
        run=object();self._analysis_run=run
        work_id,_,page=self.origin
        generation=self.generation
        origin=self.origin
        self.analyze_button.set_enabled(False)
        self.notice.set_text('保存済みの原画像を解析しています…')
        def current():
            return (self._analysis_run is run and self._valid(generation)
                    and self.origin==origin)
        try:
            # Explicit local job only. No Pixiv GET is initiated by this view.
            await asyncio.to_thread(self.analyze,work_id,page,is_current=current)
        except Exception:
            if self._valid(generation):
                self.notice.set_text('保存済み画像を解析できません。明示的に再試行してください。')
                self._analysis_available=True
            return False
        finally:
            self._analysis_busy=False
            if self._analysis_run is run:self._analysis_run=None
            # A different page can have been opened during the worker call.
            # Offer a *new* token for that current page after the old worker
            # drains; never reuse the old page's token or publish its result.
            if self._valid() and self._analysis_available:
                self._new_analysis_token()
        if self._valid(generation) and self.origin==origin:
            await self._wait_for_search(self._request_search(force=True))
            return True
        return False
    async def select(self,work_id,page,generation=None):
        if self.viewer_origin is not None or not self._valid(generation):return
        if self.verified_search is not None:
            try: available=await asyncio.to_thread(self.verified_search.page_available,work_id,page)
            except Exception: available=False
            if not available or self.viewer_origin is not None or not self._valid(generation):return
        result=self.on_select(work_id,page)
        if inspect.isawaitable(result):await result
    def set_active(self,active):
        self.active=bool(active) and not self.closed
        if not self.active:self.invalidate()
    def close(self):
        if self.closed:return
        self.closed=True;self.active=False;self._is_current=None
        self.invalidate()
