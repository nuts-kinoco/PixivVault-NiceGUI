"""Ranking controls reuse the existing card/viewer and lifetime contracts."""
import asyncio
from datetime import date as calendar_date, datetime
import json
from uuid import uuid4
from .view_lifetime import register_view_cleanup
from .manual_toolbar import manual_toolbar

from nicegui import ui

from .management_dialog import focus_after_dialog, managed_dialog
from ..ranking_source import (RankingPage, RankingQuery, RankingReadFailed, RankingUnavailable,
                              MODES, CONTENTS, SORTS, merge_pages, sorted_items)
from ..premium_read import BorrowedReadUnavailable, VaultError
from .artwork_page import PageLabel
from .gallery import GalleryView
from .shared_get_recovery_view import UNCERTAIN_MESSAGE
from .ranking_card_menus import RankingCardMenus
from .network_stop_message import (PROCESS_RATE_STOP_MESSAGE, is_network_stop, network_stop_message,
                                   refusal_kind, refusal_message, stop_message)
from .action_controls import primary_button, refresh_button, secondary_button


_CALENDAR_MONTHS = [f'{month}月' for month in range(1, 13)]
_CALENDAR_LOCALE = {
    'days': [f'{day}曜日' for day in '日月火水木金土'],
    'daysShort': list('日月火水木金土'),
    'months': _CALENDAR_MONTHS,
    'monthsShort': _CALENDAR_MONTHS,
    'firstDayOfWeek': 0,
}

class _ViewServices:
    def __init__(self,parent):
        self.parent = self._pixiv_action_services = parent
        self.artworks = ()
        self.images = parent.images
    def __getattr__(self,name):return getattr(self.parent,name)

class _RankingGallery(GalleryView):
    def __init__(self, services, *, card_size='large', on_size_change=None, defer_empty_viewer=False,
                 toolbar_host=None, collapse_search=False):
        self._unavailable_works = set()
        self.official_ranks = None
        super().__init__(services, card_size=card_size, on_size_change=on_size_change,
                         defer_empty_viewer=defer_empty_viewer, toolbar_host=toolbar_host,
                         collapse_search=collapse_search)

    def _build_viewer(self):
        super()._build_viewer()
        with self.viewer.details_panel:
            title = PageLabel().classes('pv-ranking-detail-title pv-focus-ring').props(
                'tabindex=0 data-testid=ranking-viewer-full-title')
            title.bind_text_from(self.viewer.title, 'text')
        self.viewer.page.bind(title)

    def _card_data(self, art, rank):
        data = super()._card_data(art, rank)
        if self.official_ranks is not None:
            official_rank = self.official_ranks.get(art.work_id)
            data['rank'] = f'#{official_rank}' if official_rank else ''
        if art.work_id in self._unavailable_works:
            data['open_without_image'] = False
        return data

    def _card_source(self, art):
        if art.work_id in self._unavailable_works:
            return None
        return super()._card_source(art)

    def _viewer_work_ids(self):
        return tuple(wid for wid in super()._viewer_work_ids() if wid not in self._unavailable_works)

    def _borrowed_page(self):
        page = self.owner.page
        return page if isinstance(page, RankingPage) and page.route == 'borrowed' else None

    def _uses_stage2(self, work_id):
        return self._borrowed_page() is not None or super()._uses_stage2(work_id)

    def _viewer_source_check(self, work_id):
        page = self._borrowed_page()
        if page is not None:
            self.owner.services.ranking_source.require_current(page)

    def _card_heart(self, art):
        return self.owner.preferred_tags_in(art.tags)
    def _card_menu(self, art):
        if art.work_id in self._unavailable_works:
            return f'ranking-ctx-{art.work_id}', ()
        return self.owner.ranking_card_menu(art)
    def _after_viewer_hide(self,art,hidden):
        owner=getattr(self,'owner',None)
        if owner is None:return super()._after_viewer_hide(art,hidden)
        owner.adopt_hidden(art.work_id,art.title,hidden)
    def render_gallery(self):
        super().render_gallery()
        owner = getattr(self, 'owner', None)
        if owner is not None and owner.page is not None:self.more_cell.set_visibility(not owner.page.exhausted)
    def refresh_hearts(self):
        updated = False
        for work_id, card in self.cards.items():
            heart = self._card_heart(self._card_artworks[work_id])
            if card.data['heart'] != heart:
                card.data = dict(card.data, heart=heart)
                updated = True
        if updated:
            self.grid.props['cards'] = [card.data for card in self.cards.values()]
    def more(self):
        if self.owner.active and not self.owner.busy:asyncio.create_task(self.owner.load(append=True))
    def close_viewer(self, *, restore_focus=True):
        owner=getattr(self,'owner',None)
        if owner is not None:owner._open_generation+=1
        super().close_viewer(restore_focus=restore_focus)
        if self._viewer_state is not self.state:
            self._viewer_state.close()
            self._viewer_state = self.state
    def open(self,work_id,page_no=0):
        if work_id in self._unavailable_works:
            return
        try:
            self._viewer_source_check(work_id)
        except VaultError as error:
            from ..premium_read import unavailable_message
            self.owner.notice.set_text(self.owner._retained_notice(
                unavailable_message(error.code) or '取得・更新してから開いてください。'))
            return
        if self._viewer_state is not self.state:self.close_viewer(restore_focus=False)
        self.owner._open_generation+=1
        request=self.owner._open_generation
        if not self.services.images.can_open(work_id):
            self.owner.notice.set_text('この形式のビューアは未接続です。保存後のライブラリで確認してください。')
            return
        if not self._uses_stage2(work_id) and self.services.images.needs_metadata(work_id):
            provider = self.services.images
            cached = getattr(provider, 'cached_artwork', None)
            artwork = cached(work_id) if cached is not None else None
            if artwork is None:
                asyncio.create_task(self.owner.open_unknown(work_id,provider,self.owner.epoch,request))
            else:
                self.open_resolved_artwork(artwork)
            return
        super().open(work_id,page_no)

class RankingView(RankingCardMenus):
    # PersonalRankingView shares the task and image lifecycle, but always fetches.
    _reuse_conditions = False
    _cached_thumbnails_only = False
    _auto_loaded=False;_auto_task=None  # first-open fetch state (see _schedule_first_load)
    _preferred=frozenset();_preferred_built=False  # 好みタグ印の集合（元 ranking_tab.py:453, 519-544）
    _date_before_apply = ()  # A one-item tuple preserves the previous date, including the default None.
    def __init__(self,services,*,card_size='large',on_size_change=None):
        self.services=services;self.proxy=_ViewServices(services)
        self._auto_loaded=False;self._auto_task=None
        self._preferred=frozenset();self._preferred_base=frozenset();self._preferred_revision=None
        self.active=False;self.closed=False;self.busy=False;self.epoch=0;self._open_generation=0;self.page=None;self.pin=None
        self._condition_task=None;self._condition_pending=False;self._syncing_controls=False
        self._ranking_stop_notice = None
        self._calendar_token=None;self.calendar_dialog=None;self.calendar_picker=None
        self._ranking_date = None
        self._fetched_at = None
        self._official_pages = {}
        self._official_scope = None
        self._image_records = {}
        self._image_reader = None
        self.client=ui.context.client
        with ui.column().classes('pv-gallery pv-ranking-view w-full').props('data-testid=ranking-view') as self.root:
            with ui.row().classes('pv-nav-fixed-tools w-full') as fixed:
                ui.label('ランキング').classes('pv-library-heading pv-serif-heading')
            with ui.row().classes('pv-toolbar') as conditions:
                self.mode=ui.toggle(MODES,value='daily').props(
                    'unelevated no-caps rounded data-testid=ranking-mode').classes('pv-period-chips')
                self.content=ui.select(CONTENTS,value='illust',label='作品種別').props(
                    'outlined dense data-testid=ranking-content').style('min-width:165px')
                self.date_button=ui.button('今日…',icon='calendar_month',on_click=self.open_calendar).props(
                    'flat no-caps data-testid=ranking-date-calendar aria-label="ランキングの日付を選ぶ…" aria-haspopup=dialog').classes('pv-hit28').style('flex:none;min-width:max-content')
                self.r18=ui.switch('R-18',value=False).props('data-testid=ranking-r18').classes('pv-filter-switch pv-focus-ring')
                self.ai=ui.switch('AIを除外',value=False).props('data-testid=ranking-exclude-ai').classes('pv-filter-switch pv-focus-ring')
                self.tag=ui.input('Pixivタグ検索', placeholder='タグを入力してEnter').props(
                    'outlined dense data-testid=ranking-tag')
                self.fetch_button=refresh_button(self.refresh,label='取得・更新',testid='ranking-fetch')
                self.fetch_button.set_text('取得・更新').props('no-caps')
                self.sort=ui.select(SORTS,value='rank',label='並び順',on_change=lambda _:self.render()).props('outlined dense data-testid=ranking-sort')
                self._build_hide_manager()
            self.fetch_button.move(fixed)
            _, _, filter_controls = manual_toolbar(self.root, 'ranking', tuple(conditions.default_slot.children), opened=True, index=1)
            conditions.delete()
            self.notice=ui.label('条件を選び、取得してください。').props('role=status data-testid=ranking-notice')
            self._own_controls = ui.row().classes('items-center gap-2')
            self._clear_ranking_choice()
            self._build_hide_status()
            self.gallery=_RankingGallery(self.proxy, card_size=card_size, on_size_change=on_size_change,
                                        toolbar_host=filter_controls)
            self.gallery.owner=self
            # Initial no-request state is not a successful empty response.
            self.gallery.empty.set_text('ランキングは未取得です。条件を選び「取得・更新」を押してください。')
        for control in (self.mode,self.content,self.r18):
            control.on_value_change(lambda _:self.changed(refresh=True))
        self.ai.on_value_change(lambda _:self.changed(refresh=True, force=True))
        # Original tag entry is a submit operation, unlike selecting a date,
        # category or checkbox. Do not send a request for every typed letter.
        self.tag.on_value_change(lambda _:self.changed())
        self.tag.on('keydown.enter',lambda _:self.changed(refresh=True))
        self._local_revision_task=None
        self._local_revision_timer = (ui.timer(1.0, self._sync_local_revision)
            if getattr(services, 'local_tag_view', None) is not None or getattr(services, '_request_retry', None) is not None
            else None)
        self._sync_ranking_stop()
        register_view_cleanup(self.client, self.close)

    def local_tags_changed(self):
        self._preferred_revision = None
        self._sync_local_revision()

    def _sync_local_revision(self):
        if self.active and not self.closed:
            self._sync_ranking_stop()
        local = getattr(self.services, 'local_tag_view', None)
        if self.closed or not self.active or local is None or not self._preferred_built:
            return
        if self._preferred_revision == local.revision():
            return
        if self._local_revision_task is None or self._local_revision_task.done():
            self.gallery.refresh_hearts()
            self._local_revision_task = asyncio.create_task(self._refresh_local_preferred())

    async def _refresh_local_preferred(self):
        await asyncio.to_thread(self._rebuild_preferred)
        if not self.closed and self.active and self.page is not None:
            self.gallery.refresh_hearts()

    def changed(self,*,refresh=False,force=False):
        if self.closed or self._syncing_controls:return
        self.epoch+=1
        self._queue_selection_revision = getattr(self, '_queue_selection_revision', 0) + 1
        self._clear_ranking_choice()
        self._condition_pending=False
        self._close_calendar()
        self._sync_date_button()
        self.notice.set_text('条件を変更しました。最新の一覧を取得します。' if refresh else
                             '条件が変わりました。Enterまたは取得で反映します。現在の一覧は前の条件です。')
        supported=self.mode.value in ('daily','weekly') or bool(self.tag.value)
        # 元 ranking_tab.py:1109-1110, 1219-1227: 借用プレミアムのタグ検索でも R-18 切替は操作でき、値も保つ
        # （借用検索は R-18 を API にも結果の絞り込みにも使わないので、結果は変わらない）。
        self.r18.set_enabled(supported)
        self._syncing_controls=True
        try:
            if not supported:self.r18.set_value(False)
        finally:
            self._syncing_controls=False
        if not supported:self.notice.set_text('このランキングでは R-18 指定を利用できません。日間・週間またはタグ検索で指定してください。')
        self._sync_result_controls()
        if refresh and self.active and not self._ranking_stop_notice:
            self._condition_pending=True
            self._reuse_conditions = not force
            if self._condition_task is None or self._condition_task.done():
                self._condition_task=asyncio.create_task(self._load_changed_conditions())
    async def _load_changed_conditions(self):
        # One serializer per view. Canceling a to_thread coroutine would not
        # cancel its GET and could let a second request overlap it; instead
        # retain the active request until its stale result is discarded.
        while self.active and not self.closed and self._condition_pending:
            epoch=self.epoch
            await asyncio.sleep(.12)
            if self.closed or not self.active or not self._condition_pending:return
            if epoch!=self.epoch:continue
            if self.busy:
                await asyncio.sleep(.025)
                continue
            self._condition_pending=False
            if self._reuse_conditions:
                await self.load(reuse_conditions=True)
            else:
                await self.load()
    def _sync_date_button(self):
        selected = self._ranking_date
        self.date_button.set_text(f'{selected.isoformat()}…' if selected else '今日…')
    def _close_calendar(self):
        dialog=self.calendar_dialog
        self._calendar_token=None
        self.calendar_dialog=self.calendar_picker=None
        if dialog is not None and not dialog.is_deleted:
            dialog.close();dialog.delete()
        return dialog
    def _dismiss_calendar(self,token):
        if token==self._calendar_token:
            dialog = self._close_calendar()
            focus_after_dialog(self.client, f'#{self.date_button.html_id}', dialog=dialog)
    def open_calendar(self):
        if self.closed or not self.active:return
        self._close_calendar()
        token=(self.epoch,uuid4().hex);self._calendar_token=token
        initial = self._ranking_date
        today=calendar_date.today()
        with self.root:
            dialog=managed_dialog(focus_after_update=True).props(
                'data-testid=ranking-date-dialog aria-label=ランキングの日付を選択 transition-duration=150')
        self.calendar_dialog=dialog
        with dialog,ui.card():
            ui.label('ランキングの日付を選択').classes('pv-dialog-title')
            picker=ui.date(initial.isoformat() if initial else None,mask='YYYY-MM-DD').props(
                'minimal role=group aria-label=ランキングの日付を選択 data-testid=ranking-date-picker')
            self.calendar_picker=picker
            picker.props['locale'] = _CALENDAR_LOCALE
            picker.props['navigation-min-year-month']='2007/01'
            picker.props['navigation-max-year-month']=today.strftime('%Y/%m')
            picker.props['default-year-month']=(initial or today).strftime('%Y/%m')
            picker.props[':options']=("value => {const day=String(value).replaceAll('/', '-');"
                f"return day>='2007-01-01' && day<='{today.isoformat()}';}}")
            with ui.row().classes('items-start w-full'):
                manual = ui.input('日付 YYYY-MM-DD（空欄は今日）',
                                  value=initial.isoformat() if initial else '').props(
                    'outlined dense autofocus data-testid=ranking-date').classes('w-full')
            with ui.row().classes('w-full items-center gap-2'):
                secondary_button('今日', lambda: self._apply_calendar_date(None)
                                 if self._calendar_is_current(token) else None,
                                 testid='ranking-date-today')
                ui.space()
                secondary_button('キャンセル', lambda: self._dismiss_calendar(token),
                                 testid='ranking-date-cancel')
                primary_button('適用', lambda: self._submit_calendar_text(token, manual),
                               testid='ranking-date-apply')
        manual.on('keydown.enter', lambda: self._submit_calendar_text(token, manual))
        manual.on_value_change(lambda event: self._sync_calendar_draft(token, manual, event.value))
        pinned=json.dumps(dict(epoch=token[0],nonce=token[1]),separators=(',',':'))
        picker.on('update:model-value',lambda event:self._calendar_pick(token,event.args,manual),
            js_handler=f'value => {{const opened={pinned};emit({{...opened,value}});}}')
        dialog.on('hide',lambda _e,t=token:self._dismiss_calendar(t))
        dialog.open()
    def _calendar_is_current(self, token):
        dialog = self.calendar_dialog
        return (not self.closed and self.active and token == self._calendar_token
                and dialog is not None and not dialog.is_deleted and dialog.value and token[0] == self.epoch)

    @staticmethod
    def _date_in_range(selected):
        return calendar_date(2007, 1, 1) <= selected <= calendar_date.today()

    def _parse_calendar_text(self, raw):
        raw = raw.strip()
        if not raw:
            return None
        selected = calendar_date.fromisoformat(raw)
        if raw not in (selected.isoformat(), selected.strftime('%Y%m%d')) or not self._date_in_range(selected):
            raise ValueError
        return selected

    def _sync_calendar_draft(self, token, field, value):
        if not self._calendar_is_current(token):
            return
        try:
            selected = self._parse_calendar_text(value or '')
        except ValueError:
            return
        field.props(remove='error error-message')
        self.calendar_picker.set_value(selected.isoformat() if selected else None)

    def _submit_calendar_text(self, token, field):
        if not self._calendar_is_current(token):
            return
        try:
            selected = self._parse_calendar_text(field.value or '')
        except ValueError:
            field.props('error error-message="2007年1月1日から今日までの日付を YYYY-MM-DD で入力してください。"')
            return
        self._apply_calendar_date(selected)

    def _calendar_pick(self, token, args, field):
        if (not self._calendar_is_current(token) or not isinstance(args, dict)
                or args.get('epoch') != token[0] or args.get('nonce') != token[1] or 'value' not in args):
            return
        value = args['value']
        selected = None
        if value is not None:
            if type(value) is not str or len(value) != 10:
                return
            try:
                selected = calendar_date.fromisoformat(value)
            except ValueError:
                return
            if selected.isoformat() != value or not self._date_in_range(selected):
                return
        field.set_value(selected.isoformat() if selected else '')

    def _apply_calendar_date(self, selected):
        if not self._date_before_apply:
            self._date_before_apply = (self._ranking_date,)
        self._ranking_date = selected
        dialog = self._close_calendar()
        focus_after_dialog(self.client, f'#{self.date_button.html_id}', dialog=dialog)
        self.changed(refresh=True)

    def query(self):
        selected = self._ranking_date
        return RankingQuery(self.mode.value,self.content.value,selected.strftime('%Y%m%d') if selected else None,
                            bool(self.r18.value),bool(self.ai.value),str(self.tag.value or '').strip())
    def _result_matches_conditions(self):
        if self.page is None:return False
        try:return self.page.query==self.query()
        except ValueError:return False
    def _sync_process_stop(self):
        if not getattr(getattr(self.services, '_request_retry', None), '_rate_stopped', False):
            return False
        self.fetch_button.disable()
        self.gallery.more_button.disable()
        if self.page is None:
            self.gallery.empty.set_text(PROCESS_RATE_STOP_MESSAGE)
        else:
            self.notice.set_text(self._retained_notice(PROCESS_RATE_STOP_MESSAGE))
        return True

    def _observe_ranking_stop(self, previous):
        # See the exact Native/CLI owners already bound to the reader. This is
        # observation only; never run admission, clear a stop, or make a GET.
        scopes = tuple(getattr(self.services, '_pixiv_actions_stop_scopes', ()) or ())
        scopes += (getattr(self.services, 'managed_network_stop', None),)
        if previous == UNCERTAIN_MESSAGE:
            profile = getattr(self.services, 'native_profile', None)
            scopes += (getattr(profile, 'managed_network_stop_scope', None),
                       getattr(profile, 'shared_network_stop_scope', None))
            # A standalone shared reader can own the only stop record.
            if not any(scopes):
                reader = getattr(self.services.ranking_source, 'reader', None)
                scopes = (getattr(getattr(reader, '_transport', None), 'scope', None),)
        seen = set()
        statuses = set()
        uncertain = unreadable = busy = observed = False
        for scope in scopes:
            if scope is None:
                continue
            try:
                gate = scope.gate
                owner_check = getattr(scope, '_check_owner', None)
                if callable(owner_check):
                    owner_check()
                if id(gate) in seen:
                    continue
                seen.add(id(gate))
                state = gate.snapshot()
                observed = True
                if state.blocked:
                    statuses.add(state.status_code)
            except Exception as error:
                if getattr(error, 'code', None) == 'shared-get-outcome-uncertain':
                    uncertain = True
                elif refusal_kind(error) == 'busy':
                    busy = True
                else:
                    unreadable = True
        if 403 in statuses:
            return stop_message('network_stopped', 403), False
        if 429 in statuses:
            return stop_message('network_stopped', 429), False
        if unreadable:
            return stop_message('network_gate_unavailable'), False
        if uncertain:
            return previous or UNCERTAIN_MESSAGE, False
        if previous == UNCERTAIN_MESSAGE and 401 in statuses:
            return stop_message('network_stopped', 401), False
        # Contention, an unrelated stop, and missing observations never prove recovery.
        if not observed or busy or statuses:
            return previous, busy
        return None, False

    def _remember_ranking_stop(self, message):
        self._ranking_stop_notice = message
        if message:
            self._condition_pending = False
            # Opening after an observed refusal is not permission to auto-fetch.
            self._auto_loaded = True

    def _sync_ranking_stop(self):
        if self._sync_process_stop():
            self.notice.set_text(self._retained_notice(PROCESS_RATE_STOP_MESSAGE))
            return True
        message = getattr(self, '_ranking_stop_notice', None)
        if not message:
            return False
        self.fetch_button.disable()
        self.gallery.more_button.disable()
        self.notice.set_text(self._retained_notice(message))
        if self.page is None:
            self.gallery.empty.set_text(message)
        return True

    def _sync_result_controls(self):
        # Keep the last successful cards on a failed request, but never offer
        # append or sorting as though those cards matched the new conditions.
        matches=not self.closed and not self.busy and self._result_matches_conditions()
        self.gallery.more_button.set_enabled(matches)
        self.sort.set_enabled(matches and not self.page.query.tag)
        self.gallery.empty.set_visibility(not self.busy and not self.gallery.cards)
        self.gallery.counter.set_visibility(not self.busy or bool(self.gallery.cards))
        self._sync_ranking_stop()
    def _timed_order_label(self):
        fetched_at = getattr(self, '_fetched_at', None)
        if fetched_at is None:
            return self.page.order_label
        return f'取得時刻: {fetched_at:%H:%M} · {self.page.order_label}'

    def _retained_notice(self,text):
        return text+(f' 前の一覧を保持しています。{self._timed_order_label()}' if self.page is not None else '')

    def _restore_date_after_failure(self):
        if self._date_before_apply:
            (self._ranking_date,) = self._date_before_apply
            self._date_before_apply = ()
            self._close_calendar()
            self._sync_date_button()

    def _load_failure_notice(self, query, message, *, published):
        if published or not self._date_before_apply:
            return self._retained_notice(message)
        self._restore_date_after_failure()
        if not query.date or query.tag:
            return self._retained_notice(message)
        day = calendar_date.fromisoformat(query.date).isoformat()
        retained = '（前の結果を表示中）' if self.page is not None else ''
        detail = f' {message}' if message else ''
        timing = f' {self._timed_order_label()}' if self.page is not None else ''
        return f'指定日 {day} は取得できませんでした{retained}。{detail}{timing}'

    async def refresh(self):
        """「取得・更新」: 好みの集合を引き直してから取得する（元 _on_refresh, ranking_tab.py:1275-1277）。"""
        await self.load(refresh_preferences=True)
    def preferred_tags_in(self,tags):
        from ..library_filters import normalize_tag
        local = getattr(self.services, 'local_tag_view', None) or getattr(getattr(self.services, 'discovery', None), 'local_tag_view', None)
        preferred = self._preferred
        if local is not None and getattr(self, '_preferred_revision', None) != local.revision():
            preferred = getattr(self, '_preferred_base', frozenset())
        return any(normalize_tag(t) in preferred for t in tags or ())
    def preferred_work(self,work_id):
        return False if self.page is None else any(i.record.work_id==work_id and self.preferred_tags_in(i.record.tags) for i in self.page.items)
    def _ranking_image_candidate(self, records, *, cached_only=False):
        from ..library_media_registry import PinnedLibraryImages

        reader = getattr(self.services, 'live_client', None) or getattr(self.services, '_vault_images', None)
        previous = self.pin
        if (previous is not None and not previous.closed and reader is self._image_reader
                and records == self._image_records and cached_only == self._cached_thumbnails_only):
            return None, reader
        pin = self.services.acquire_ranking_images(tuple(records.values()))
        try:
            if isinstance(pin, PinnedLibraryImages):
                pin.reuse_ranking_thumbnails(previous, cached_only=cached_only)
        except BaseException:
            pin.close()
            raise
        return pin, reader

    def _clear_ranking_choice(self):
        controls = getattr(self, '_own_controls', None)
        if controls is not None:
            self._own_choice = None
            controls.clear()
            controls.set_visibility(False)

    def _offer_ranking_choice(self, error, query):
        from ..premium_read import WAIT_CODES
        if (not error.may_use_own or (error.reason or error.code) in WAIT_CODES
                or self._ranking_stop_notice or not hasattr(self, '_own_controls')):
            return
        epoch, page, source = self.epoch, self.page, self.services.ranking_source
        reader, vault = source.reader, source.vault
        auth_epoch = getattr(reader, '_auth_epoch', None)
        visible_query = self.query()
        self._own_choice = error

        async def choose():
            if (self._own_choice is not error or not self.active or self.closed or self.busy
                    or self.epoch != epoch or self.page is not page or self.query() != visible_query
                    or source is not self.services.ranking_source or source.reader is not reader
                    or source.vault is not vault or getattr(reader, '_auth_epoch', None) != auth_epoch
                    or self._sync_ranking_stop()):
                return
            self._clear_ranking_choice()
            if query.date != visible_query.date:
                self._date_before_apply = (self._ranking_date,)
                self._ranking_date = calendar_date.fromisoformat(query.date) if query.date else None
                self._sync_date_button()
            await self.load(own_once=True)

        with self._own_controls:
            ui.label(error.own_note).classes('pv-subtitle')
            ui.button('自分のアカウントで先頭から開く').on('click', choose).props(
                'outline no-caps data-testid=ranking-own-once')
        self._own_controls.set_visibility(True)

    async def load(self,*,append=False,refresh_preferences=False,own_once=False,borrow_only=False,
                   reuse_conditions=False):
        if not self.active or self.closed or self.busy:return
        if self.services.ranking_source is None:
            return
        self._clear_ranking_choice()
        epoch=self.epoch
        if self._ranking_stop_notice == UNCERTAIN_MESSAGE:
            await self.reconcile_shared_get_recovery()
            if self.closed or not self.active or self.busy or self.epoch != epoch:
                return
        if self._sync_ranking_stop():
            return
        try:query=self.query()
        except ValueError:
            self._restore_date_after_failure()
            self.notice.set_text(self._retained_notice('日付・モード・検索条件を確認してください。'))
            self._sync_result_controls();return
        if append and (self.page is None or self.page.query!=query or self.page.exhausted):return
        self._condition_pending=False
        self.busy = True
        self.fetch_button.disable()
        self._sync_result_controls()
        if append:self.gallery.more_button.set_text('読み込み中…')
        self.notice.set_text('取得中…')
        candidate_provider=None
        rebuild_preferences = refresh_preferences or not self._preferred_built
        published = False
        old_pin,old_page,old_images=self.pin,self.page,self.proxy.images
        source = self.services.ranking_source
        reader = getattr(source, 'reader', None)
        auth_epoch = getattr(reader, '_auth_epoch', None)
        vault = getattr(source, 'vault', None)
        scope = (source, reader, vault, getattr(self.services, 'live_client', None),
                 getattr(self.services, '_vault_images', None))
        if (self._official_scope is None or self._official_scope[1] != auth_epoch
                or any(a is not b for a, b in zip(scope, self._official_scope[0]))):
            self._official_pages.clear()
            self._official_scope = (scope, auth_epoch)

        def check_current():
            if (self.closed or not self.active or epoch!=self.epoch or getattr(self.services,'closing',False)
                    or source is not self.services.ranking_source or getattr(source, 'reader', None) is not reader
                    or getattr(reader, '_auth_epoch', None) != auth_epoch):
                raise VaultError('stale-page')

        try:
            cached = self._official_pages.get(query) if reuse_conditions and not query.tag else None
            if cached is None:
                candidate=await asyncio.to_thread(self._fetch_with_hidden,query,self.page.page+1 if append else 1,
                    read_checkpoint=check_current,
                    **({'previous':self.page} if append else {}), **({'own_once':True} if own_once else {}),
                    **({'borrow_only':True} if borrow_only else {}))
            else:
                candidate, fetched_at = cached
            if self.closed or not self.active or epoch!=self.epoch:return
            check_current()
            require_current = getattr(self.services.ranking_source, 'require_current', None)
            if require_current is not None:
                try:
                    require_current(candidate)
                except VaultError:
                    self._official_pages.pop(query, None)
                    raise
            merged=candidate if cached else merge_pages(self.page if append else None,candidate)
            records = {item.record.work_id: item.record for item in merged.items}
            candidate_provider, image_reader = self._ranking_image_candidate(records, cached_only=bool(cached))
            if candidate_provider is not None:
                self.pin = self.proxy.images = candidate_provider
            self.page=merged
            visible_items = self.render()
            if candidate_provider is not None and old_pin is not None:
                old_pin.close()
            self._image_records, self._image_reader = records, image_reader
            self._cached_thumbnails_only = bool(cached)
            candidate_provider=None
            published = True
            self._date_before_apply = ()
            # The mode change announces that R-18 cannot be selected for
            # monthly/rookie, but the async fetch used to overwrite that
            # explanation immediately. Keep the reason visible with results.
            r18_note=(' · このランキングでは R-18 指定を利用できません。日間・週間またはタグ検索で指定してください。'
                      if query.mode in ('monthly','rookie') and not query.tag else '')
            if cached:
                self._fetched_at = fetched_at
            elif query.tag:
                self._fetched_at = None
            elif not append:
                self._fetched_at = datetime.now()
            elif merged.items != old_page.items:
                previous_items = {item.record.work_id: item for item in old_page.items}
                if any(previous_items.get(item.record.work_id) != item for item in visible_items or ()):
                    self._fetched_at = datetime.now()
            if merged.route == 'own-once':
                self._official_pages.pop(query, None)
            elif not query.tag:
                self._official_pages[query] = (merged, self._fetched_at)
            self.notice.set_text(f'{self._timed_order_label()} · {len(merged.items)} 件'
                +(' · これ以上のページはありません' if merged.exhausted and not query.tag else '')
                +r18_note + self._borrowed_ranking_note(merged))
            if rebuild_preferences:
                # Cards already have their gated media URLs. Preference
                # bookkeeping can finish while the browser requests images.
                await asyncio.to_thread(self._rebuild_preferred)
                if not self.closed and self.active and epoch == self.epoch:
                    self.gallery.refresh_hearts()
        except RankingUnavailable as error:
            if not self.closed and self.active and epoch==self.epoch:
                message = '' if self._date_before_apply and query.date and not query.tag and error.code is None else str(error)
                self.notice.set_text(self._load_failure_notice(query, message, published=published))
        except Exception as error:
            if not self.closed and self.active and epoch==self.epoch:
                from ..premium_read import unavailable_message
                code = getattr(error, 'code', None)
                display_error = error.display_refusal if isinstance(error, RankingReadFailed) else None
                refusal = display_error if display_error is not None else error
                kind = refusal_kind(refusal)
                if is_network_stop(error):
                    message = network_stop_message(error)
                    if self.page is None:
                        self.gallery.empty.set_text(message)
                elif code == 'shared-get-outcome-uncertain':
                    message = UNCERTAIN_MESSAGE
                elif isinstance(display_error, VaultError) and code == 'pixiv-network-stopped':
                    # Borrowed transport can surface this code for a stop or an unreadable record.
                    message = '取得できません。取得停止の状態を確認してください。'
                elif (display_error is not None and kind) or kind == 'unknown':
                    message = refusal_message(refusal)
                elif isinstance(error,BorrowedReadUnavailable):
                    message = error.message()
                else:
                    message = unavailable_message(code, reason=getattr(error, 'reason', None)) or '取得できませんでした。再試行してください。'
                if (kind == 'unknown' or code == 'shared-get-outcome-uncertain'
                        or (kind == 'stopped' and (getattr(refusal, 'status_code', None) in (403, 429)
                                                  or code == 'pixiv-network-stopped'))):
                    self._remember_ranking_stop(message)
                self.notice.set_text(self._load_failure_notice(query, message, published=published))
                if isinstance(error, BorrowedReadUnavailable) and not kind and not published:
                    self._offer_ranking_choice(error, query)
        finally:
            if candidate_provider is not None:
                self.pin,self.proxy.images=old_pin,old_images
                candidate_provider.close()
            if self.page is not old_page and not published:
                self.page = old_page
            self.busy=False
            if not self.closed:
                self.gallery.more_button.set_text('もっと見る')
                self.fetch_button.set_enabled(not self._ranking_stop_notice)
                self._sync_result_controls()
    def _fetch_with_hidden(self,*args,**kwargs):
        # 取得と同じ作業スレッドで、保存済みの「出さない」集合も読む（通信は取得の 1 回だけ）。
        value=self.services.ranking_source.fetch(*args,**kwargs)
        self._load_hidden_now()
        return value
    def _rebuild_preferred(self):
        # 失敗しても印を諦めるだけで、ランキング本体は止めない（元 ranking_tab.py:519-530）。作った扱いにして取得ごとに引かない。
        try:
            discovery = getattr(self.services, 'discovery', None)
            local = getattr(self.services, 'local_tag_view', None) or getattr(discovery, 'local_tag_view', None)
            combined = getattr(discovery, 'ranking_preferred_tag_sets', None)
            before = local.revision() if local is not None else None
            if local is not None and callable(combined):
                self._preferred_base, self._preferred = combined()
            else:
                base = (getattr(self.services, 'preferred_ranking_tags_base', None)
                        or getattr(discovery, 'base_preferred_tags', None))
                self._preferred_base = frozenset(base()) if local is not None and callable(base) else None
                self._preferred = frozenset(self.services.preferred_ranking_tags())
                if self._preferred_base is None:
                    self._preferred_base = self._preferred
            after = local.revision() if local is not None else None
            self._preferred_revision = after if before == after else None
        except Exception:
            import logging
            logging.getLogger(__name__).warning('ランキング: 好みタグの集合を読めませんでした。',exc_info=True)
            self._preferred=frozenset()
        self._preferred_built=True
    @staticmethod
    def _borrowed_ranking_note(page):
        if page.route != 'borrowed' or page.query.tag:
            return ''
        missing = [label for field,label in (
            ('rating_count','評価数'), ('view_count','閲覧数'), ('previous_rank','前回順位・伸びしろ'))
            if any(getattr(item,field) is None for item in page.items)]
        note = f' · {"・".join(missing)}に未取得の項目あり' if missing else ''
        return note + (' · AI判定が不明な作品も除外' if page.query.exclude_ai else '')

    def render(self):
        if self.closed or self.page is None:return
        if not self._result_matches_conditions():
            self._sync_result_controls();return
        viewer_state=self.gallery._viewer_state
        hidden=self.hidden_work_ids()
        keep_viewer=viewer_state.viewer_open and viewer_state.selected_id in hidden
        items=self.page.items if self.page.query.tag else sorted_items(
            self.page.items,self.sort.value,borrowed=self.page.route=='borrowed')
        if hidden:items=tuple(i for i in items if i.record.work_id not in hidden)
        self.gallery.official_ranks = {item.record.work_id: item.rank for item in items if item.rank}
        self.gallery._unavailable_works = {item.record.work_id for item in items if item.unavailable}
        self.gallery.empty.set_text('取得した条件に該当する作品がありません。')
        # The hidden work leaves the ranking while its open viewer retains the selection.
        self.gallery.replace_artworks(tuple(i.record.as_artwork() for i in items), keep_viewer=keep_viewer)
        self.gallery.more_cell.set_visibility(not self.page.exhausted)
        self._sync_result_controls()
        return items
    async def open_unknown(self,work_id,provider,epoch,request):
        from ..request_policy import request_scope

        def current():
            return (self.active and not self.closed and epoch == self.epoch
                    and self.pin is provider and request == self._open_generation)

        def check():
            if not current():
                raise RuntimeError('ranking selection changed')

        def resolve():
            with request_scope(checkpoint=check):
                check()
                return provider.prepare_artwork(work_id)

        try:artwork=await asyncio.to_thread(resolve)
        except Exception as error:
            if current():
                self.notice.set_text(refusal_message(error) if refusal_kind(error) else
                                     'ページ情報を取得できませんでした。通信状態を確認し、作品を選び直してください。')
            return
        if not current():return
        if artwork is None or artwork.work_id != work_id:
            self.notice.set_text('作品情報が変わりました。「取得・更新」から作品を選び直してください。')
            return
        self.gallery.open_resolved_artwork(artwork)
    async def reconcile_shared_get_recovery(self):
        if self._ranking_stop_notice == UNCERTAIN_MESSAGE:
            await self._refresh_ranking_stop(self.epoch, UNCERTAIN_MESSAGE)

    async def _refresh_ranking_stop(self, epoch, previous):
        def current():
            return (not self.closed and self.active and self.epoch == epoch
                    and self._ranking_stop_notice == previous)

        for _ in range(20):
            if not current():
                return
            message, busy = await asyncio.to_thread(self._observe_ranking_stop, previous)
            if not current() or self._sync_process_stop():
                return
            if not (previous and busy):
                break
            await asyncio.sleep(0.25)
        else:
            return
        self._remember_ranking_stop(message)
        if previous and not message:
            self.notice.set_text('取得停止は確認されませんでした。必要なら「取得・更新」で検索してください。')
            if self.page is None:
                self.gallery.empty.set_text('ランキングは未取得です。')
            self.fetch_button.set_enabled(not self.busy)
            self._sync_result_controls()
        else:
            self._sync_ranking_stop()
        if not previous:
            self._schedule_first_load()

    def set_viewer_active(self,active):self.set_active(active)
    def set_active(self,active):
        reopening = bool(active) and not self.active and not self.closed
        if self.active!=bool(active):self.epoch+=1
        self.active=bool(active) and not self.closed;self.gallery.set_viewer_active(self.active)
        if not self.active:
            self._clear_ranking_choice()
            self._condition_pending=False;self._close_calendar()
            self._restore_date_after_failure()
        else:
            if reopening and hasattr(self, '_ranking_stop_notice') and not self._sync_process_stop():
                try:
                    self._stop_observation_task = asyncio.get_running_loop().create_task(
                        self._refresh_ranking_stop(self.epoch, self._ranking_stop_notice))
                except RuntimeError:
                    pass
            else:
                self._schedule_first_load()
            self._schedule_hidden_refresh()
    def _schedule_hidden_refresh(self):
        # おすすめ側の「出さない」変更を、タブを開いたときに取り込む（保存済みの読み込みだけ）。
        try:self._hm().task=asyncio.get_running_loop().create_task(self.refresh_hidden())
        except RuntimeError:pass
    def _schedule_first_load(self):
        # Original ranking_tab.on_tab_open: the first time the tab becomes
        # visible and nothing is cached, fetch once. Only with a live reader.
        if (self._sync_ranking_stop() or self._auto_loaded or self.page is not None or self.closed
                or getattr(self.services,'live_client',None) is None
                or (self._auto_task is not None and not self._auto_task.done())):return
        try:self._auto_task=asyncio.get_running_loop().create_task(self._first_load())
        except RuntimeError:pass
    async def _first_load(self):
        # Header authentication check first, so the two requests are not
        # contending for the shared GET fence. Same load() as the button.
        profile=getattr(self.services,'native_profile',None)
        pending=getattr(profile,'startup_auth_task',None)
        if pending is not None and not pending.done():
            try:await asyncio.wait_for(asyncio.shield(pending),timeout=20)
            except Exception:pass
        # FL-A08: the readers still hold the launch Cookie after a browser
        # replacement. Do not send an automatic GET with the stale one.
        replaced=getattr(profile,'cookie_replaced_since_launch',None)
        if callable(replaced) and replaced():return
        if self.closed or not self.active or self.busy or self.page is not None:return
        self._auto_loaded=True
        await self.load()
    def apply_card_size(self,size):self.gallery.apply_card_size(size)
    def close(self):
        if self.closed:return
        self.closed=True;self.active=False;self.epoch+=1;self._condition_pending=False
        self._official_pages = {}
        self._official_scope = None
        timer=getattr(self, '_local_revision_timer', None)
        if timer is not None:timer.cancel()
        self._close_calendar();self.gallery.close()
        if self.pin is not None:self.pin.close()
