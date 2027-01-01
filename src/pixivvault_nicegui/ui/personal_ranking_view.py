"""Original personal ranking operations over the isolated vault search adapter."""
import asyncio
import math
import time
from datetime import datetime
from pathlib import Path
from .view_lifetime import register_view_cleanup, save_generation_retired
from .navigation_labels import PERSONAL_RANKING_LABEL

from nicegui import ui
from ..personal_ranking import (PersonalRankingSource,normalize_personal_filters,apply_personal_filters,
    active_filter_descriptors,_DATE_PRESETS,_SORT_PRESETS,_BOOKMARK_PRESETS)
from ..external_vault import RANKING_CANDIDATES_OPEN_KEY, VaultError
from ..premium_read import (BorrowedReadUnavailable, PremiumSearch, borrow_enabled, borrowed_ready,
                            pool_retry_wait, unavailable_message)
from .network_stop_message import PROCESS_RATE_STOP_MESSAGE, is_network_stop, network_stop_message
from .action_controls import control_tooltip, primary_button, refresh_button, secondary_button
from .library_filter_panel import LibraryFilterPanel
from .ranking_view import RankingView,_ViewServices,_RankingGallery

# 除外条件のキーと、文脈（読み込んだ集合）のキー。集合が無い条件は適用できない（元 ranking_tab.py:1436-1456）。
EXCLUSION_CONTEXT=(('exclude_hated','hated_ids'),('exclude_downloaded','downloaded_ids'),('exclude_hidden_authors','hidden_author_ids'),('exclude_hidden_works','hidden_work_ids'))
_CANDIDATE_TAGS = Path(__file__).with_name('candidate_tags.js').read_text(encoding='utf-8')
EXCLUSION_WARNING='　⚠️一部の除外条件を適用できませんでした'
BORROWED_R18_REASON = '借用検索（原 API）では R-18 絞り込みが適用されません'


def _wire_tag_input(control, submit):
    def accept(event):
        if control.enabled and isinstance(event.args, str):
            submit(tuple(dict.fromkeys(tag for line in event.args.splitlines() if (tag := line.strip()))))
            control.set_value('')

    control.on('keydown.enter', accept, js_handler='''
        event => {
            if (event.isComposing || event.keyCode === 229) return;
            event.preventDefault();
            emit(event.target.value);
        }''')
    control.on('paste', accept, js_handler=r'''
        event => {
            const text = event.clipboardData?.getData('text/plain') ?? '';
            if (!/[\r\n]/.test(text)) return;
            event.preventDefault();
            const input = event.target;
            emit(input.value.slice(0, input.selectionStart) + text + input.value.slice(input.selectionEnd));
        }''')


def _sync_tag_chips(row, chips, tags, remove, testid, entry):
    for tag in chips.keys() - set(tags):
        chips.pop(tag).delete()
    with row:
        for index, tag in enumerate(tags):
            if tag not in chips:
                with ui.row().classes('pv-chip items-center no-wrap gap-1') as chip:
                    ui.label(tag)
                    button = ui.button(icon='close')
                    button.props(f'flat dense round size=xs data-testid={testid}').classes('pv-hit28')
                    button.props['aria-label'] = f'{tag} を解除'
                    def remove_chip(event, value=tag):
                        remove(value)
                        if event.args and entry.client.has_socket_connection:
                            entry.run_method('focus')
                    button.on('click', remove_chip, js_handler='event => emit(event.detail === 0)')
                chips[tag] = chip
            chip = chips[tag]
            if row.default_slot.children[index] is not chip:
                chip.move(target_index=index)


class _ConditionTags:
    def __init__(self, label, testid, values, on_change):
        self._tags = ()
        self._chips = {}
        self._on_change = on_change
        with ui.row().classes('pv-personal-tag-entry items-center gap-1'):
            self.row = ui.row().classes('items-center gap-1')
            self.input = ui.input(label).classes('pv-personal-tag-input').props(f'outlined dense data-testid={testid}')
        self.set_value('\n'.join(values), notify=False)
        _wire_tag_input(self.input, lambda added: self.set_value('\n'.join((*self._tags, *added))))

    @property
    def value(self):
        return '\n'.join(self._tags)

    def set_value(self, text, *, notify=True):
        tags = tuple(dict.fromkeys(tag for line in text.splitlines() if (tag := line.strip())))
        if tags != self._tags:
            self._tags = tags
            _sync_tag_chips(self.row, self._chips, tags, self.remove, 'personal-remove-condition-tag', self.input)
            if notify:
                self._on_change()

    def remove(self, tag):
        self.set_value('\n'.join(value for value in self._tags if tag != value))


class PersonalRankingView(RankingView):
    def _build_borrow_choice(self):
        self._borrow_choice = None
        self._borrow_retry_button = None
        self._borrow_controls = ui.column().classes('w-full gap-1').style('flex:none;min-width:0').props(
            'data-testid=borrow-read-choice')
        self._borrow_controls.set_visibility(False)

    def _clear_borrow_choice(self):
        self._borrow_choice = None
        self._borrow_retry_button = None
        controls = getattr(self, '_borrow_controls', None)
        if controls is not None:
            controls.set_visibility(False)
            controls.clear()

    def _show_borrow_choice(self,error,*,append):
        controls = getattr(self, '_borrow_controls', None)
        if controls is None:
            return
        self._borrow_choice = error
        if error.retry_seconds:
            self._borrow_wait_until = getattr(self.vault, 'clock', time.time)() + error.retry_seconds
        retry = not error.retry_seconds and (error.reason or error.code) != 'oauth-failed'
        epoch, page = self.epoch, self.page
        restart = (error.code in ('locked','stale-page','restart-borrowed-read')
                   or (error.code == 'paging-account-unavailable' and error.retry_seconds is None))

        async def choose(own=False):
            if (self._borrow_choice is not error or self.epoch != epoch or self.page is not page
                    or not self.active or self.closed or self.busy or (own and not error.may_use_own)
                    or (not own and not self._borrow_retry_button.enabled)):
                return
            self._clear_borrow_choice()
            if own:
                await self.load(own_once=True)
            else:
                await self._retry_borrowed(append and not restart)

        with controls:
            # Timed waits are shown once, live, in the access panel.
            if not error.retry_seconds and (wait := error.wait_message()):
                ui.label(wait).classes('pv-subtitle')
            note = error.own_note
            if append and restart and retry:
                note = '借用で再試行すると先頭から開きます。 ' + note
            elif append and error.may_use_own:
                note = '本人の経路を選ぶと、先頭から開きます。 ' + note
            if note:
                ui.label(note).classes('pv-subtitle w-full').style('overflow-wrap:anywhere')
            with ui.row().classes('w-full items-center gap-2'):
                if retry:
                    self._borrow_retry_button = ui.button('借用で再試行', on_click=choose).props(
                        'outline no-caps data-testid=borrow-read-retry')
                if error.may_use_own:
                    async def choose_own():
                        await choose(own=True)
                    ui.button('今回だけ自分の Cookie で開く',on_click=choose_own).props(
                        'outline no-caps data-testid=borrow-read-own')
        controls.set_visibility(bool(retry or error.may_use_own or error.own_note))

    async def _retry_borrowed(self,append):
        await self.load(append=append,borrow_only=True)

    def preferred_tags_in(self,tags):return False  # 青ハート印は世間ランキングだけ（元 ranking_tab.py:822）
    def _schedule_first_load(self):pass  # original auto-fetch is only the public ranking tab
    def __init__(self,services,*,card_size='large',on_size_change=None, initially_active=False):
        self.services=services;self.proxy=_ViewServices(services);self.vault=getattr(services,'external_vault',None)
        reader=getattr(services,'live_client',None)
        self.source=PersonalRankingSource(PremiumSearch(self.vault,reader,preserve_expiry=True)) if self.vault or reader else None
        self.active=False;self.closed=False;self.busy=False;self.epoch=0;self._open_generation=0;self.page=None;self.pin=None
        self._image_records = {}
        self._fetched_at = None
        self._image_reader = None
        self._failed_vault_epoch=None
        self._borrow_wait_until = None
        self._search_failure_notice = None
        self._network_stop_notice = None
        self._stop_observation_task = None
        # This subclass bypasses RankingView.__init__ but inherits its lifetime cleanup.
        self._condition_task=None;self._condition_pending=False
        self._calendar_token=None;self.calendar_dialog=None;self.calendar_picker=None
        self.client=ui.context.client
        if not getattr(self.client, '_pv_candidate_tags', False):
            self.client._pv_candidate_tags = True
            if self.client.has_socket_connection:
                self.client.run_javascript(_CANDIDATE_TAGS)
            else:
                ui.add_head_html(f'<script>{_CANDIDATE_TAGS}</script>')

        self.exclusions = {}
        self._context_snapshot = {}
        self._context_base = {}
        self._context_revision = None
        self._context_request = 0
        self._context_task = None
        self._context_refresh_pending = False
        saved=self.vault.ranking_preferences() if self.vault else {}
        self.saved_filters=normalize_personal_filters(saved.get('filters'));self.filters=dict(self.saved_filters)
        self._selected_tags = tuple(dict.fromkeys(saved.get('tags', ())))
        self._tag_chip_nodes = {}
        self._filter_chip_nodes = {}
        self._r18_value = True
        with ui.column().classes('pv-gallery pv-ranking-view pv-personal-ranking w-full').props('data-testid=personal-ranking-view') as self.root:
            with ui.row().classes('pv-nav-fixed-tools w-full') as fixed:
                ui.label(PERSONAL_RANKING_LABEL).classes('pv-library-heading pv-serif-heading')
                self.fetch_button=refresh_button(self.refresh,label='取得・更新',testid='personal-fetch')
                self.fetch_button.set_text('取得・更新').props('no-caps')
                self.fetch_button.props['aria-label'] = '取得・更新'
            self._candidates_open=saved.get(RANKING_CANDIDATES_OPEN_KEY,True) is not False
            with ui.row().classes('pv-tone-toolbar items-center w-full') as toolbar:
                with ui.row().classes('pv-personal-tag-entry items-center no-wrap gap-1'):
                    self.tag_chips = ui.row().classes('items-center no-wrap gap-1')
                    self.tags = ui.input('選択タグ', placeholder='タグを追加してEnter（AND 検索）').classes('pv-personal-tag-input').props(
                        'outlined dense data-testid=personal-tags aria-label="追加するタグ"')
                    _wire_tag_input(self.tags, self.add_tags)
                self._render_selected_tags()
                with ui.row().classes('items-center') as r18_control:
                    self.r18=ui.switch('R-18',value=True).classes('pv-filter-switch pv-focus-ring').props('data-testid=personal-r18')
                self.r18_reason = ui.label(BORROWED_R18_REASON).props('hidden')
                self.r18_tooltip = control_tooltip(r18_control, BORROWED_R18_REASON)
                self.ai=ui.switch('AI を除外',value=False).classes('pv-filter-switch pv-focus-ring').props('data-testid=personal-ai')
                self.filter_toggle=ui.button('絞り込み',icon='filter_list',on_click=self._toggle_filters).props(
                    'flat dense no-caps aria-expanded=false data-testid=personal-filter-toggle')
                self._build_hide_manager()
            self._candidate_tags = ()
            with ui.row().classes('pv-personal-candidates items-center no-wrap w-full gap-2').props('data-testid=personal-candidates-row data-has-candidates=false') as self.candidates_row:
                self.candidates_label=ui.label('よく効くタグ:').classes('pv-subtitle').props('data-testid=personal-candidates-label')
                with ui.element('div').classes('pv-candidates-box').props('data-testid=personal-candidates-box') as self.candidates_box:
                    self.trend_row = ui.row().classes('pv-candidate-row no-wrap items-center gap-1')
                    with ui.element('button').classes('pv-candidate-more pv-hit28 pv-focus-ring').props(
                            'type=button hidden aria-expanded=false data-testid=personal-candidates-more') as self.candidates_more:
                        ui.label('').classes('pv-candidate-count')
                    self.candidates_menu = ui.column().classes('pv-candidate-menu').props(
                        'hidden popover=manual role=group aria-label=ほかのよく効くタグ data-testid=personal-candidates-menu')
                    self.candidates_more.props['aria-controls'] = self.candidates_menu.html_id
                self.candidates_toggle = secondary_button('', self.toggle_candidates, testid='personal-candidates-toggle')
                self.candidates_toggle.style('flex:none;margin-left:auto')
                self.candidates_toggle.props['aria-controls'] = self.candidates_box.html_id
            self._apply_candidates_open()
            # 有効条件(NOW)チップ行（元 ranking_tab.py:2315-2356・filter_panel.py:350-379）。
            self.chips_row=ui.row().classes('items-center gap-2 w-full').props('data-testid=personal-chips')
            with ui.row().classes('pv-personal-status items-center gap-2 w-full'):
                self.notice=ui.label('').classes('pv-subtitle').props('role=status data-testid=personal-notice')
                self._build_hide_status()
            self._build_borrow_choice()
            with ui.row().classes('w-full justify-center') as self.access_panel:
                with ui.card().classes('items-center').style('max-width:100%;text-align:center'):
                    self.access_notice = ui.label().props('role=status data-testid=personal-access-notice')
            with ui.row().classes('pv-library-body pv-personal-body w-full no-wrap'):
                self.filter_panel = LibraryFilterPanel.container(
                    testid='personal-filter-panel', label=f'{PERSONAL_RANKING_LABEL}の絞り込み')
                self.filter_panel.set_visibility(False)
                self.filter_toggle.props['aria-controls'] = self.filter_panel.html_id
                self.gallery = _RankingGallery(self.proxy, card_size=card_size, on_size_change=on_size_change,
                                               defer_empty_viewer=True, toolbar_host=toolbar, collapse_search=True)
                self.gallery.search_section.set_visibility(False)
                self.tags.on_value_change(lambda e: self.gallery.search(e.value))
                self.gallery.owner = self
                self.gallery.empty.set_text('検索結果はまだありません。')
                self.gallery.empty.set_visibility(True)
                self.gallery.counter.set_text('未取得')
        self.r18.on_value_change(self._r18_changed)
        self.ai.on_value_change(lambda _: self.server_changed())
        self._local_revision_timer=ui.timer(1.0, self._sync_local_context) if getattr(services, 'local_tag_view', None) is not None else None
        register_view_cleanup(self.client, self.close)
        self._refresh_chips()
        if initially_active:
            self.set_active(True)
        else:
            self.availability()

    def _build_filter_controls(self):
        if self.filter_panel.default_slot.children:
            return
        with self.filter_panel:
            ui.label('絞り込み').classes('pv-library-heading pv-serif-heading')
            self.bookmarks=ui.select(dict(_BOOKMARK_PRESETS),value=self.filters['bookmark_min'],label='ブクマ数下限').props('outlined dense data-testid=personal-bookmarks')
            self.sort=ui.select(dict(_SORT_PRESETS),value=self.filters['sort'],label='並び順').props('outlined dense data-testid=personal-sort')
            self.start_date=ui.input('検索開始日 YYYY-MM-DD').props('outlined dense data-testid=personal-start-date')
            self.end_date=ui.input('検索終了日 YYYY-MM-DD').props('outlined dense data-testid=personal-end-date')
            self.date=ui.select({k:label for k,label,_ in _DATE_PRESETS},value=self.filters['date_preset'],label='投稿日').props('outlined dense data-testid=personal-date-preset')
            self.include = _ConditionTags('含むタグ', 'personal-tags-include', self.filters['tags_include'], self.local_changed)
            self.exclude = _ConditionTags('除外タグ', 'personal-tags-exclude', self.filters['tags_exclude'], self.local_changed)
            self.author_max=ui.number('1 作者の上限（0 は無制限）',value=self.filters['per_author_max'],min=0,precision=0).props('outlined dense data-testid=personal-author-max')
            ui.label('タグ・投稿日・作者上限は取得済み結果に反映します。ブクマ数と並び順を変えると再検索します。').classes('pv-subtitle')
            for key,label in (('exclude_downloaded','保存済みを除外'),('exclude_hidden_authors','非表示作者を除外'),('exclude_hidden_works','非表示作品を除外'),('exclude_hated','嫌いな作品を除外')):
                testid = 'personal-' + key.replace('_', '-')
                self.exclusions[key]=ui.checkbox(label,value=self.filters[key]).props(f'dense data-testid={testid}')
        with self.filter_panel, ui.row().classes('pv-filter-actions gap-1'):
            self.save_button = primary_button('この条件を保存', self.save, testid='personal-save-filters')
            secondary_button('条件をクリア', self.clear_filters, testid='personal-clear-filters')
        for control in (self.start_date,self.end_date):control.on_value_change(lambda _:self.changed())
        # 元 ranking_tab.py:1935-1947, 2012-2022, 2036-2038: サーバー側条件（ブクマ数下限・並び順・R-18）と条件クリアは再検索する。
        for control in (self.bookmarks,self.sort):control.on_value_change(lambda _:self.server_changed())
        for control in (self.date,self.author_max,*self.exclusions.values()):control.on_value_change(lambda _:self.local_changed())
        self._update_exclusion_controls()

    def _toggle_filters(self):
        if self.closed or not self.active:
            return
        opened = not self.filter_panel.visible
        if opened:
            self._build_filter_controls()
        self.filter_panel.set_visibility(opened)
        self.filter_toggle.props['aria-expanded'] = str(opened).lower()

    def local_tags_changed(self):
        self._context_revision = None
        self._start_context_refresh()

    def _sync_local_context(self):
        if save_generation_retired(self.services):
            self._local_revision_timer.cancel()
            return
        local = getattr(self.services, 'local_tag_view', None)
        if self.closed or not self.active or local is None or self._context_revision == local.revision():
            return
        # A passive poll during a read is covered by its revision check.
        if self._context_task is None or self._context_task.done():
            self._start_context_refresh()
    def _apply_candidates_open(self):
        opened=self._candidates_open
        has_candidates = bool(self._candidate_tags)
        self.candidates_row.props['data-has-candidates'] = 'true' if has_candidates else 'false'
        self.candidates_row.set_visibility(has_candidates)
        self.candidates_row.update()
        self.candidates_label.set_visibility(opened);self.candidates_box.set_visibility(opened)
        self.candidates_toggle.set_text('よく効くタグを隠す' if opened else 'よく効くタグを表示')
        self.candidates_toggle.props['aria-expanded'] = str(opened).lower()

    def toggle_candidates(self):
        self._candidates_open=not self._candidates_open
        # 保存は画面反映の前（元 ranking_tab.py:1861-1863）。保存に失敗しても、いまの画面は切り替える。
        save=getattr(self.vault,'save_ranking_candidates_open',None)
        if save is not None:
            try:save(self._candidates_open)
            except Exception:
                import logging
                logging.getLogger(__name__).warning('よく効くタグの開閉を保存できませんでした。',exc_info=True)
        self._apply_candidates_open()
    def _render_candidate_tags(self, context):
        tags = []
        for candidate in context.get('trend_rows', ())[:24]:
            if isinstance(candidate, dict):
                tag = candidate.get('tag')
                if isinstance(tag, str) and tag.strip():
                    tags.append((tag, str(candidate.get('display') or candidate.get('name') or tag)))
        projection = tuple(tags)
        if projection == self._candidate_tags:
            return
        self.trend_row.clear()
        self.candidates_menu.clear()
        self._candidate_tags = projection
        for host in (self.trend_row, self.candidates_menu):
            with host:
                for index, (tag, label) in enumerate(tags):
                    label_text = str(label)
                    button = ui.button(label_text, color=None, on_click=lambda _, tag=tag: self.add_tag(tag)).classes(
                        'pv-hit28 pv-focus-ring').props(f'flat dense no-caps data-candidate-index={index}')
                    button.props['title'] = f'{label_text} — クリックでタグへ追加'
                    control_tooltip(button, 'クリックでタグへ追加')
                    button.props['aria-label'] = f'{label_text} — タグへ追加'
        self._apply_candidates_open()

    def add_tag(self, tag):
        tag = str(tag or '').strip()
        if tag:
            self.add_tags((tag,))

    def add_tags(self, tags):
        combined = tuple(dict.fromkeys((*self._selected_tags, *tags)))
        if not self.closed and combined != self._selected_tags:
            self._commit_tags(combined)

    def remove_tag(self, tag):
        if tag in self._selected_tags:
            self._commit_tags(tuple(value for value in self._selected_tags if value != tag))

    def open_with_tag(self, tag):
        """Preselect an explicitly opened search without starting a request."""
        self._condition_pending = False
        self.tags.set_value('')
        self._selected_tags = (tag,)
        self._render_selected_tags()
        self.changed()

    def _commit_tags(self, tags):
        self._selected_tags = tags
        self._render_selected_tags()
        self.server_changed()

    def _render_selected_tags(self):
        _sync_tag_chips(self.tag_chips, self._tag_chip_nodes, self._selected_tags,
                        self.remove_tag, 'personal-remove-tag', self.tags)

    def selected_tags(self):
        return self._selected_tags
    def _server_dates(self):
        return tuple(str(getattr(getattr(self,name,None),'value','') or '').strip() for name in ('start_date','end_date'))
    def _server_key(self):
        filters=self.current_filters()
        return (self.selected_tags(),bool(self.r18.value),bool(self.ai.value),
                filters['bookmark_min'],filters['sort'])+((self._server_dates(),) if any(self._server_dates()) else ())
    def _current_page(self):
        return self.page is not None and self.page.key==self._server_key()
    def _search_available(self):
        if self._failed_vault_epoch is not None:return False
        if self.source is not None and hasattr(self.source.vault,'available'):
            return self.source.vault.available()
        try:
            status=self.vault.status() if self.vault is not None else {}
        except Exception:
            status={}
        return bool(status.get('open') and status.get('mode')=='nana7mi'
                    and status.get('transport_available'))
    def _can_request_search(self):
        if self._stop_guidance() or self._borrow_wait_until is not None:
            return False
        adapter = getattr(self.source,'vault',None)
        if isinstance(adapter,PremiumSearch) and adapter.requestable():
            return True
        return self._search_available()
    def _show_unfetched(self):
        """Reset the display when there is no usable search context."""
        self.gallery.replace_artworks(())
        self.gallery.empty.set_text('検索結果はまだありません。')
        self.gallery.empty.set_visibility(True)
        self.gallery.more_cell.set_visibility(False)
        self.gallery.counter.set_text('未取得')
    def current_filters(self):
        if not self.filter_panel.default_slot.children:
            return normalize_personal_filters(self.filters)
        return normalize_personal_filters(dict(bookmark_min=self.bookmarks.value,sort=self.sort.value,date_preset=self.date.value,
            tags_include=str(self.include.value or '').splitlines(),tags_exclude=str(self.exclude.value or '').splitlines(),per_author_max=self.author_max.value,
            **{k:bool(v.value) for k,v in self.exclusions.items()}))
    def context(self):
        local = getattr(self.services, 'local_tag_view', None) or getattr(getattr(self.services, 'discovery', None), 'local_tag_view', None)
        if local is not None and self._context_revision != local.revision():
            return self._context_base
        return self._context_snapshot
    def _after_hidden_change(self):
        # 除外集合は文脈（保存済みの読み込み）から来る。読み直してから描き直す。
        self._refresh_hide_ui()
        self._start_context_refresh()
    def _read_context(self):
        callback=getattr(self.services,'personal_ranking_context',None)
        if callback:return callback()
        context={}
        rec=getattr(self.services,'recommendations',None)
        if rec is not None:
            snapshot=rec.snapshot();context.update(hidden_work_ids=set(snapshot['hidden_works']),hidden_author_ids=set(snapshot['hidden_authors']))
        library=getattr(self.services,'library',None)
        if library is not None:context['downloaded_ids']={w.work_id for w in library.artworks}
        return context
    def _start_context_refresh(self):
        if self.closed or not self.active:
            return None
        self._context_refresh_pending = True
        if self._context_task is None or self._context_task.done():
            from nicegui import background_tasks
            self._context_task = background_tasks.create(self._drain_context_refresh())
        return self._context_task

    async def _drain_context_refresh(self):
        while self.active and not self.closed and not save_generation_retired(self.services):
            self._context_refresh_pending = False
            context = await self._refresh_context()
            if context is not None and not self._context_refresh_pending:
                return context
        return None

    async def _refresh_context(self):
        self._context_request+=1;request=self._context_request;epoch=self.epoch
        discovery = getattr(self.services, 'discovery', None)
        local = getattr(self.services, 'local_tag_view', None) or getattr(discovery, 'local_tag_view', None)
        base_reader = getattr(self.services, 'personal_ranking_context_base', None)
        paired_reader = getattr(self.services, 'personal_ranking_contexts', None)

        def read():
            if save_generation_retired(self.services):
                return None
            before = local.revision() if local is not None else None
            if local is not None and discovery is not None and callable(paired_reader):
                base, context = paired_reader()
            else:
                base = base_reader() if local is not None and callable(base_reader) else None
                if save_generation_retired(self.services):
                    return None
                context = self._read_context()
            if save_generation_retired(self.services):
                return None
            after = local.revision() if local is not None else None
            return before, after, base, context

        try:
            result = await asyncio.to_thread(read)
            if result is None:
                return None
            before, after, base, context = result
            if before != after:
                return None
            revision = after
        except Exception:
            context, base, revision = {}, {}, None
        if (self.closed or not self.active or self.epoch != epoch or save_generation_retired(self.services)
                or request != self._context_request or self._context_refresh_pending):
            return None
        self._context_base = context if base is None else base
        self._context_revision = revision
        self._context_snapshot=context
        context=self.context()
        self._render_candidate_tags(context)
        self.availability()
        if self.page is not None:self.render()
        if self.busy:self.notice.set_text('取得中…')
        return context
    @staticmethod
    def _missing_exclusions(filters,context):
        return any(filters.get(key) and context_key not in context for key,context_key in EXCLUSION_CONTEXT)
    def _stop_guidance(self):
        if getattr(getattr(self.services, '_request_retry', None), '_rate_stopped', False):
            return PROCESS_RATE_STOP_MESSAGE
        return self._network_stop_notice

    def _header_gate(self):
        # DemoShell uses the service gate, or vault.open when no gate is installed.
        return getattr(self.services, 'premium_authorization', getattr(self.vault, 'premium_authorization', None))

    def _schedule_network_stop(self, status):
        if self.closed or not self.active or self.busy:
            return None
        transport = getattr(self.vault, 'transport', None)
        inspect = getattr(transport, 'inspect_network_stop', None)
        # A clear shared STOP alone cannot resolve an uncertain vault outcome.
        previous = self._network_stop_notice
        if (previous == unavailable_message('pixiv-outcome-uncertain')
                and status.get('oauth_review_required') is not False):
            return None
        if not callable(inspect):
            return None
        task = self._stop_observation_task
        if task is not None and not task.done():
            return task
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        # The shell's one-second sync must keep running while a display holds the gate.
        self._stop_observation_task = loop.create_task(
            self._observe_network_stop(inspect, transport, self.epoch, previous))
        return self._stop_observation_task

    async def _observe_network_stop(self, inspect, transport, epoch, previous):
        try:
            state = (await asyncio.to_thread(inspect))['state']
        except Exception:
            state = 'unavailable'
        if (self.closed or not self.active or self.epoch != epoch
                or self.vault.transport is not transport or self._network_stop_notice != previous):
            return False
        if state == 'clear':
            if previous and self._search_failure_notice == previous:
                self._search_failure_notice = None
            self._network_stop_notice = None
        elif state == 'stopped':
            self._network_stop_notice = unavailable_message('pixiv-network-stopped')
        else:
            self._network_stop_notice = unavailable_message('borrow-stop-unverified')
        self.availability(update_notice=False, observe_stop=False)
        return True

    def _wait_guidance(self):
        # The regular shell sync can only update the UI. Never initiate a retry here.
        if self._borrow_wait_until is None:
            return None
        now = getattr(self.vault, 'clock', time.time)()
        if now >= self._borrow_wait_until:
            try:
                remaining = pool_retry_wait(self.vault)
            except Exception:
                return '借用の待ち時間を確認できません。接続状態を確認してください。'
            if remaining <= 0:
                self._borrow_wait_until = None
                if self._borrow_choice is not None:
                    self._clear_borrow_choice()
                    self._search_failure_notice = '待機時間が経過しました。必要なら「取得・更新」で再検索してください。'
                return None
            self._borrow_wait_until = now + remaining
        return f'借用アカウントでの再試行まであと {math.ceil(self._borrow_wait_until - now)} 秒。自動で再送しません。'

    def availability(self, *, update_notice=True, gate_status=None, observe_stop=True):
        try:status=self.vault.status() if self.vault else {}
        except Exception:status={}
        if self._failed_vault_epoch is not None and status.get('auto_unlock_epoch')!=self._failed_vault_epoch:
            self._failed_vault_epoch=None
        if gate_status is None:
            gate = self._header_gate()
            gate_status = gate.status() if gate is not None else {}
        observation = self._schedule_network_stop(status) if observe_stop else None
        borrowing = gate_status.get('enabled', status.get('open'))
        ready = bool(borrowing and status.get('open') and status.get('mode') == 'nana7mi'
                     and status.get('transport_available') and self._failed_vault_epoch is None)
        guidance = self._stop_guidance()
        if guidance and self._borrow_choice is not None:
            self._clear_borrow_choice()
        if not guidance and gate_status.get('pending'):
            guidance = '借用アカウントの資格を確認中です。'
        elif not guidance and gate_status.get('error'):
            guidance = '借用アカウントの状態を確認できません。API切り替えの案内を確認してください。'
        elif not guidance and not ready:
            if (borrowing and status.get('open') and status.get('mode') == 'fallback'
                    and status.get('transport_available')):
                # No live account. A refresh must succeed; elapsed time alone is not evidence.
                guidance = '借用アカウントが利用可能になったら「取得・更新」で再検索してください。'
            elif borrowing:
                guidance = '借用アカウントを利用できません。接続状態を確認してください。'
            elif status.get('crypto_available'):
                guidance = '借用アカウントはOFFです。ヘッダーの「API切り替え」をONにしてください。'
            else:
                guidance = '借用アカウント検索を利用できません。設定を確認してください。'
        if not guidance:
            guidance = self._wait_guidance()
        requestable = ready and not guidance
        # Reuse the shell's local snapshot; do not attempt a search to check recovery.
        retry_button = self._borrow_retry_button
        if retry_button is not None:
            if requestable and not retry_button.enabled and self._borrow_choice.code == 'token-unavailable':
                self._search_failure_notice = '前回の検索では借用アカウントを利用できませんでした。'
            retry_button.set_enabled(requestable)
        self.tags.set_enabled(self._failed_vault_epoch is None)
        r18_enabled = self._r18_route_supported() and not self._stop_guidance()
        if self.r18.enabled != r18_enabled:
            self.r18.set_enabled(r18_enabled)
        if self.r18.enabled:
            if 'aria-describedby' in self.r18.props:
                self.r18.props.pop('aria-describedby')
            self.r18_tooltip.set_text('R-18を含める')
        else:
            if self.r18.props.get('aria-describedby') != self.r18_reason.html_id:
                self.r18.props['aria-describedby'] = self.r18_reason.html_id
            self.r18_tooltip.set_text(BORROWED_R18_REASON)
        has_tags = bool(self.selected_tags())
        availability_changed = self.access_panel.visible != bool(guidance)
        self.access_notice.set_text(guidance or '')
        self.access_notice.set_visibility(bool(guidance))
        self.access_panel.set_visibility(bool(guidance))
        usable=requestable and has_tags and self.active and not self.closed and not self.busy
        self.fetch_button.set_enabled(usable)
        # When exhausted the original gallery hides the entire more-cell.
        # Retain its existing enabled state for a future replacement page;
        # forged append is still rejected by load()'s exhausted guard.
        self.gallery.more_button.set_enabled(usable and self._current_page() and self._search_failure_notice is None)
        if update_notice or (availability_changed and not self.busy):
            if self._search_failure_notice is not None:
                self._render_search_failure()
            elif not requestable:
                self.notice.set_text('')
            elif not has_tags:
                self.notice.set_text('タグを選び、取得してください。')
            elif self.page is None:
                self.notice.set_text('取得で検索します。まだ結果はありません。')
        has_error = self._search_failure_notice is not None or (
            self.page is not None and bool(self.page.remote_error) and self._current_page())
        if bool(self.notice.props.get('data-error')) != bool(has_error):
            self.notice.props.set_bool('data-error', has_error)
        self._update_exclusion_controls()
        return observation

    def _update_exclusion_controls(self):
        if self.exclusions:
            context = self.context()
            for key, context_key in EXCLUSION_CONTEXT:
                self.exclusions[key].set_enabled(context_key in context)

    def changed(self):
        self.epoch+=1;self._refresh_chips()
        self._queue_selection_revision = getattr(self, '_queue_selection_revision', 0) + 1
        self._clear_borrow_choice()
        self._search_failure_notice = None
        if self.page is not None:
            self.render()
        self.availability(update_notice=False)
        if self.vault is not None:
            try:self.vault.save_ranking_preferences(self.selected_tags(),self.saved_filters)
            except Exception:self.notice.set_text('タグ選択を保存できませんでした。');return
        self.notice.set_text('検索条件が変わりました。「取得・更新」で新しい条件を反映します。' if self.selected_tags() else 'タグを選択してください。')
    def server_changed(self):
        self.changed();self._research()

    def _r18_route_supported(self):
        adapter = getattr(self.source, 'vault', None)
        if not isinstance(adapter, PremiumSearch) or adapter.reader is None or any(self._server_dates()):
            return False
        try:
            return not borrow_enabled(adapter.vault)
        except VaultError:
            return False

    def _r18_changed(self, event):
        if not self.r18.enabled or not self._r18_route_supported():
            self.r18.set_value(self._r18_value)
        elif event.value != self._r18_value:
            self._r18_value = event.value
            self.server_changed()
    def _research(self):
        """サーバー側条件が変わったら、取得ボタンと同じ load() で検索し直す（元 _ensure_personal_loaded）。

        タグが無い・借用検索が使えない（取得停止中など）ときは通信しない。連続した変更は
        継承した _load_changed_conditions が 1 本にまとめる。load() の中で取得停止ゲートを通る。
        """
        if self.closed or not self.active or not self.selected_tags() or not self._can_request_search():return
        self._condition_pending=True
        self.notice.set_text('条件が変わりました。最新の一覧を取得します。')
        if self._condition_task is None or self._condition_task.done():
            try:self._condition_task=asyncio.get_running_loop().create_task(self._load_changed_conditions())
            except RuntimeError:self._condition_pending=False
    def _refresh_chips(self):
        row = self.chips_row
        found = active_filter_descriptors(self.current_filters())
        nodes = self._filter_chip_nodes
        if 'clear' not in nodes:
            with row:
                nodes['clear'] = ui.button('すべて解除', on_click=self.clear_filters).props(
                    'flat dense no-caps data-testid=personal-chips-clear')
        for key in nodes.keys() - {'clear', *(key for key, _ in found)}:
            nodes.pop(key).delete()
        self.filter_toggle.set_text(f'絞り込み（{len(found)}）' if found else '絞り込み')
        with row:
            for index, (key, label) in enumerate(found):
                if key not in nodes:
                    with ui.element('div').classes('pv-chip pv-focus-ring').props('role=button tabindex=0') as chip:
                        ui.label(label)
                        ui.label('✕').classes('pv-chip-x')
                    chip.props['data-chip-key'] = key
                    chip.on('click', lambda _, k=key: self.remove_condition(k))
                    chip.on('keydown.enter', lambda _, k=key: self.remove_condition(k))
                    nodes[key] = chip
                chip = nodes[key]
                chip.default_slot.children[0].set_text(label)
                chip.props['aria-label'] = f'{label} を解除'
                if row.default_slot.children[index] is not chip:
                    chip.move(target_index=index)
        row.set_visibility(bool(found))
    def remove_condition(self,key):
        """チップ 1 つぶんの条件だけを既定へ戻す（元 ranking_tab.py:2323-2354）。"""
        if self.closed:return
        self._build_filter_controls()
        if key=='bookmark_min':self.bookmarks.set_value(0)
        elif key=='date_preset':self.date.set_value('all')
        elif key=='per_author_max':self.author_max.set_value(0)
        elif key.startswith(('tags_include:','tags_exclude:')):
            which,tag=key.split(':',1);control=self.include if which=='tags_include' else self.exclude
            control.remove(tag)
        elif key in self.exclusions:self.exclusions[key].set_value(False)
    def local_changed(self):
        self._refresh_chips()
        if self.page is not None:self.render()
        elif not self.closed:self.notice.set_text('取得済み結果がありません。タグを選んで取得してください。')
    def clear_filters(self):
        if self.closed:
            return
        self._build_filter_controls()
        defaults=normalize_personal_filters({})
        self.start_date.set_value('')
        self.end_date.set_value('')
        self.bookmarks.set_value(defaults['bookmark_min']);self.sort.set_value(defaults['sort'])
        self.date.set_value(defaults['date_preset']);self.include.set_value('');self.exclude.set_value('');self.author_max.set_value(0)
        for key,control in self.exclusions.items():control.set_value(defaults[key])
        self.local_changed()
        self._research()  # 元 ranking_tab.py:2022: ブクマ数下限も既定へ戻るので再検索が要る
    def save(self):
        if self.vault is None:return
        try:
            candidate=self.current_filters()
            self.vault.save_ranking_preferences(self.selected_tags(),candidate)
            self.saved_filters=candidate
            self.notice.set_text('現在の条件を次回起動用に保存しました。')
        except Exception:self.notice.set_text('条件を保存できませんでした。')
    async def refresh(self):
        # The original personal search replaces its card cache on explicit refresh.
        await self.load(retry_thumbnails=True)

    async def load(self,*,append=False,retry_thumbnails=False,own_once=False,borrow_only=False):
        if not self.active or self.closed or self.busy or self.source is None:return
        epoch = self.epoch
        observation = self.availability(update_notice=False)
        while observation is not None:
            applied = await asyncio.shield(observation)
            if self.closed or not self.active or self.busy or self.epoch != epoch:
                return
            if applied:
                break
            observation = self.availability(update_notice=False)
        if self._stop_guidance() or (not own_once and self._borrow_wait_until is not None):
            return
        if append and (not self._current_page() or self.page.exhausted
                or (self._search_failure_notice is not None and not borrow_only)):return
        tags=self.selected_tags();filters=self.current_filters()
        if not tags:self.notice.set_text('タグを選択してください。');return
        if not (own_once or borrow_only or self._can_request_search()):
            self.availability()
            return
        self._condition_pending = False  # An explicit fetch satisfies the same queued conditions.
        self._search_failure_notice = None
        self._clear_borrow_choice()
        r18, exclude_ai = bool(self.r18.value), bool(self.ai.value)
        dates = {key: value for key, value in zip(('start_date','end_date'), self._server_dates()) if value}
        self.busy=True;self.fetch_button.disable();self.gallery.more_button.disable();self.notice.set_text('取得中…')
        provider=None;old_pin,old_page,old_images=self.pin,self.page,self.proxy.images
        old_fetched_at = self._fetched_at
        try:
            pending = self._context_task
            if pending is None or pending.done():
                pending = self._start_context_refresh()
            context = await asyncio.shield(pending)
            if context is None or self.closed or not self.active or epoch != self.epoch:
                return
            if self._stop_guidance() or not (own_once or borrow_only or self._can_request_search()):
                self._show_search_failure('検索中に借用アカウント検索を利用できなくなりました。接続状態を確認してください。')
                return
            candidate=await asyncio.to_thread(self.source.fetch,tags,filters,r18=r18,exclude_ai=exclude_ai,
                previous=self.page if append else None,author_counts=context.get('author_counts'), **dates,
                **({'own_once':True} if own_once else {}), **({'borrow_only':True} if borrow_only else {}))
            if self.closed or not self.active or epoch != self.epoch:
                return
            available = self._search_available()
            if candidate.remote_error == 'pixiv-outcome-uncertain':
                self._network_stop_notice = unavailable_message(candidate.remote_error)
            if candidate.remote_error and (self._network_stop_notice or not available or (old_page is not None and not old_page.remote_error)):
                message = unavailable_message(candidate.remote_error) or '通信障害のため検索を完了できませんでした。'
                if candidate.source_warning:
                    message = unavailable_message(candidate.source_warning) + ' ' + message
                self._show_search_failure(message)
                return
            if not available or (candidate.route == 'borrowed' and not borrowed_ready(self.vault)):
                self._show_search_failure('検索中に借用アカウント検索を利用できなくなりました。接続状態を確認してください。')
                return
            records = {r['item'].record.work_id: r['item'].record for r in candidate.rows}
            provider, reader = self._ranking_image_candidate(records)
            if provider is not None:
                self.pin = self.proxy.images = provider
            self.page = candidate
            self._fetched_at = None if candidate.remote_error else datetime.now()
            self.render()
            if retry_thumbnails:
                self.gallery.grid.retry_failed_images()
            if provider is not None and old_pin is not None:
                old_pin.close()
            self._image_records, self._image_reader = records, reader
            provider = None
        except Exception as error:
            # The failure notice below describes the retained results.
            self.page, self._fetched_at = old_page, old_fetched_at
            if not self.closed and self.active and epoch==self.epoch:
                code=getattr(error,'code',None)
                gate = self._header_gate()
                import logging
                logging.getLogger(__name__).warning('personal search failed: %s',type(error).__name__)
                if is_network_stop(error) or code in ('pixiv-network-stopped', 'borrow-stop-unverified',
                                                       'shared-get-outcome-uncertain', 'pixiv-outcome-uncertain',
                                                       'shared-stop-migration-required'):
                    message = network_stop_message(error) if is_network_stop(error) else (
                        unavailable_message(code) or network_stop_message())
                    if not getattr(error, 'process_rate_stopped', False):
                        self._network_stop_notice = message
                    self.notice.set_text(message)
                elif (code in ('locked', 'vault-unlock-required', 'premium-disabled')
                      and gate is not None and gate.status().get('enabled')):
                    # The header is already ON. Authorization must become usable before retrying.
                    self.notice.set_text('借用アカウントを利用できません。接続状態を確認してください。')
                elif isinstance(error,BorrowedReadUnavailable):
                    self.notice.set_text(error.message())
                    self._show_borrow_choice(error,append=append)
                elif code in ('invalid-grant','token-unavailable') and self.vault is not None:
                    self._failed_vault_epoch=self.vault.status().get('auto_unlock_epoch',0)
                    self.notice.set_text('借用アカウントを利用できません。借用プレミアムを一度OFFにしてから再度ONにし、アカウントを確認してください。')
                else:
                    message=unavailable_message(code,reason=getattr(error,'reason',None))
                    if message is None:
                        message='\u691c\u7d22\u3092\u5b8c\u4e86\u3067\u304d\u307e\u305b\u3093\u3067\u3057\u305f\u3002\u5916\u90e8\u9023\u643a\u306e\u72b6\u614b\u3092\u78ba\u8a8d\u3057\u3001\u518d\u8a66\u884c\u3057\u3066\u304f\u3060\u3055\u3044\u3002'
                    self.notice.set_text(message)
                if getattr(error,'warning',None)=='expired-payout':
                    self.notice.set_text(unavailable_message('expired-payout')+' '+self.notice.text)
                self._show_search_failure(self.notice.text)
        finally:
            if provider is not None:
                self.pin,self.proxy.images=old_pin,old_images;provider.close()
            self.busy=False
            if not self.closed:self.availability(update_notice=False)
    def _show_search_failure(self, message):
        self._search_failure_notice = message
        self._render_search_failure()

    def _render_search_failure(self):
        message = self._search_failure_notice
        if self.page is not None and not self.page.remote_error:
            message += f' 直前の検索結果を表示しています。{self._timed_order_label("借用アカウント")}'
            self.gallery.counter.set_text('前の検索結果')
            self.gallery.more_cell.set_visibility(False)
        self.notice.set_text(message)

    def render(self):
        if self.closed or self.page is None:return
        current = self._current_page()
        if not self.selected_tags() or (not current and self.page.remote_error):
            self._show_unfetched()
            self.availability(update_notice=False)
            return
        context=self.context();filters=self.current_filters()
        rows,dropped=apply_personal_filters(self.page.rows,filters,**{k:context.get(k) for k in ('hidden_work_ids','hidden_author_ids','downloaded_ids','hated_ids')})
        self.gallery.replace_artworks(tuple(r['item'].record.as_artwork() for r in rows))
        self.gallery.more_cell.set_visibility(current and not self.page.exhausted)
        self.gallery.empty.set_text('条件に一致する作品は0件です。条件を変更してください。')
        self.notice.set_text(f'{self._timed_order_label("借用アカウント")}・{len(rows)}件表示 / {dropped}件を条件で除外'+('・これで全部' if self.page.exhausted else ''))
        if self.page.remote_error:
            self.notice.set_text((unavailable_message(self.page.remote_error) or 'pixivの検索結果を取得できませんでした。')
                +' pixiv側は0件として扱います。ローカルライブラリは引き続き利用できます。')
        if self.page.source_warning:
            self.notice.set_text(unavailable_message(self.page.source_warning)+' '+self.notice.text)
        # 元 ranking_tab.py:1640-1642: ON の除外条件の集合が読めていないときは、読めた分だけ適用して警告を添える。
        if self._missing_exclusions(filters,context):self.notice.set_text(self.notice.text+EXCLUSION_WARNING)
        if not current:
            self.gallery.counter.set_text('前の検索結果')
            self.notice.set_text('検索条件が変わりました。「取得・更新」で新しい条件を反映します。')
        if self._search_failure_notice is not None:
            self._render_search_failure()
        self.availability(update_notice=False)
    def set_active(self,active):
        super().set_active(active)
        # A hidden tab may still receive forged or late events; keep visible
        # button state aligned with the existing load() lifetime guard.
        self.availability(update_notice=self.active)
        if self.active:
            self._start_context_refresh()
