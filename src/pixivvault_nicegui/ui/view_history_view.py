"""Artwork history, with verdict badges from the current DB join."""
import asyncio
import csv
import json
import logging
import math
from io import StringIO
from itertools import islice
from types import SimpleNamespace
from .manual_toolbar import manual_toolbar
from .card_grid import CardGrid
from .grid_layout import MAX_COLUMNS
from .display_time import format_local_time
from ..bookmark_remote_adapter import positive_id, thumbnail_url
from ..library_media_registry import PinnedLibraryImages
from ..models import Artwork
from ..viewer_metadata import pixiv_url, viewer_borrow_enabled

from nicegui import ui

from .image_failure import loading_image
from .management_dialog import managed_dialog

from .action_controls import dialog_actions, notify_action, outlined_input, secondary_button

LABELS = {'like':'いいね','superLike':'SuperLike','skip':'見送り','hate':'合わない'}

class _NoticeStatus:
    """親の status ラベルの代わり。ヘッダー側ではトーストで知らせる。"""

    @staticmethod
    def set_text(text):
        notify_action(text, type='warning')


class HeaderHistoryHost:
    """学習タブの外（ヘッダーの共通部品）から閲覧履歴を出すための親。

    ViewHistoryView が親に求める面（services / root / _images / active / state / discovery / status）だけを
    持つ。現在のタブを保ったまま履歴を表示する。
    """

    def __init__(self, shell, storage):
        self._shell = shell
        self.services = shell.services
        self.root = shell.content
        self._images = shell.services.images
        self.state = SimpleNamespace(generation=0)
        self.discovery = getattr(shell.services, 'discovery', None)
        self.status = _NoticeStatus()
        self.storage = storage
        # ダイアログ（Quasar のオーバーレイ）はビューアーより前面に出るので、作品を開くときは閉じる。
        self.close_dialog_on_open = True

    @property
    def active(self):
        return not self._shell.closed


class ViewHistoryView:
    def __init__(self, parent, storage):
        self.parent, self.storage = parent, storage
        self.closed = self.opened = self._clearing = False
        self._read_lock = asyncio.Lock()
        self.error = ''
        self._read_failed = False
        self.rows = []
        self._history_return_order = ()
        self._list_shape = ()
        self._list_labels = {}
        self.shown = 50
        self.generation = 0
        self._open_serial = 0
        self._close_serial = 0
        self._resume = None
        self._resume_focus = None
        self._dialog_hidden = asyncio.Event()
        self._dialog_hidden.set()
        self._selected_record = None
        self._revision = None
        self._thumb_rows = ()
        self._thumb_pin = None
        self.preferences = getattr(parent.services, 'preferences', None)
        self.mode = 'list' if self._setting('view_history_layout', 'grid') == 'list' else 'grid'
        self.on_count = None
        self.button = ui.button('閲覧履歴', on_click=self.open).props('flat data-testid=view-history-inner')
        self.button.set_visibility(False)
        self.button.set_enabled(storage is not None)
        with managed_dialog().props('data-testid=view-history-dialog') as self.dialog, ui.card().classes('pv-tone-b-history-card w-full gap-2') as card:
            with ui.row().classes('w-full items-center justify-between'):
                heading = ui.label('閲覧履歴').classes('pv-dialog-title text-base font-semibold')
                self.dialog.props['aria-labelledby'] = heading.html_id
                self.layout_button = ui.button(icon='view_list', color=None, on_click=self.toggle_layout).props(
                    'flat dense round data-testid=view-history-layout').classes('pv-hit28')
                self._sync_layout_button()
            self.notice = ui.label().classes('pv-subtitle pv-tone-b-notice').props('role=status data-testid=view-history-status')
            self._open_actions = ui.row().classes('items-center gap-2')
            self._open_actions.set_visibility(False)
            with ui.column().classes('pv-tone-b-history-list pv-tone-b-list w-full gap-2') as self.body:
                self.grid = CardGrid(self._open_grid_card).classes('pv-grid w-full').props('layout=history')
                self.list_body = ui.column().classes('w-full gap-2')
                self.empty = ui.label('閲覧履歴はありません。').classes('pv-empty')
            self.more = secondary_button('もっと見る', self.load_more, testid='view-history-more')
            with ui.column().classes('w-full').props('data-testid=view-history-danger') as danger:
                self.delete_summary = ui.label().classes('pv-subtitle')
                ui.label('削除すると元に戻せません。件数を入力すると「全件削除」が押せます。').classes('pv-subtitle')
                with ui.row().classes('w-full items-center gap-2'):
                    self.confirm = outlined_input('削除する履歴の件数を入力').props(
                        'inputmode=numeric data-testid=view-history-confirm')
                    self.clear_button = ui.button('全件削除', on_click=self.clear, color='amber').classes('pv-hit28').props(
                        'unelevated dense no-caps text-color=black data-testid=view-history-clear')
                    self.confirm.on_value_change(lambda _: self.sync())
            manual_toolbar(card, 'view-history', (danger,), title='履歴の削除')
            with dialog_actions().classes('justify-end'):
                self.export_button = secondary_button('CSV出力', self.export, icon='file_download',
                                                      outline=True, testid='view-history-export')
                secondary_button('閉じる', self.dialog.close, outline=True, testid='view-history-close').props('autofocus')
        self.dialog.on('hide', self.hide)
        self.dialog.on('show', self._history_shown)
        dialog_id = json.dumps(self.dialog.html_id)
        self.dialog.on('before-show', js_handler=f"""() => {{
            window.pvHistoryFocusClaims?.delete({dialog_id});
        }}""")
        for event in ('pointerdown.capture', 'keydown.capture', 'wheel.capture'):
            self.dialog.on(event, js_handler=f"""event => {{
                if (event.isTrusted) (window.pvHistoryFocusClaims ??= new Set()).add({dialog_id});
            }}""")
        from .recommendation_viewer import RecommendationViewer
        self.viewer = RecommendationViewer(parent.services, parent.root, on_close=self._viewer_closed,
                                           test_id='view-history-viewer')
        self.viewer._before_author_navigation = self.forget_resume
        self.viewer._history_storage = storage
        self.timer = ui.timer(1, self.poll)
        self.initial = ui.timer(.1, self.refresh, once=True)
        self.render()

    def _setting(self, key, default):
        try:
            return self.preferences.get_setting(key, default) if self.preferences is not None else default
        except Exception:
            return default

    def _sync_layout_button(self):
        target = '格子表示' if self.mode == 'list' else '一覧表示'
        self.layout_button.props['aria-label'] = target
        self.layout_button.props['title'] = target
        self.layout_button.set_icon('grid_view' if self.mode == 'list' else 'view_list')

    def toggle_layout(self):
        mode = 'grid' if self.mode == 'list' else 'list'
        if self.preferences is not None:
            try:
                self.preferences.set_setting('view_history_layout', mode)
            except Exception:
                notify_action('表示方法を保存できませんでした。', type='warning')
                return
        self.mode = mode
        self._history_return_order = ()
        self._sync_layout_button()
        self.render()

    async def _open_grid_card(self, event):
        args = event.args
        if (isinstance(args, dict) and self.opened and self.mode != 'list' and args.get('epoch') == self.grid.render_epoch
                and args.get('action') == 'open'
                and any(row['work_id'] == args.get('work_id') for row in self.rows[:self.shown])):
            await self.open_work(args['work_id'])

    def _viewer_closed(self):
        self._open_serial += 1
        self._close_serial += 1
        self._selected_record = None
        # 元(Flet)は履歴ダイアログの上にビューアを重ねるため、閉じると同じ位置の履歴へ戻る。
        resume, self._resume = self._resume, None
        if resume is not None and not self.closed and self.parent.active:
            from nicegui import background_tasks
            background_tasks.create(self._resume_history(resume), name='view history resume')

    def forget_resume(self):
        """別タブへ移るなど、ビューアを閉じても履歴へ戻さない場合に呼ぶ。"""
        self._resume = None

    def _scroll_chain_js(self):
        return f"const n=document.getElementById({json.dumps(self.body.html_id)});"

    @staticmethod
    def _valid_scroll(tops):
        if not isinstance(tops, (list, tuple)) or len(tops) != 1:
            return []
        value = tops[0]
        if type(value) not in (int, float) or value < 0 or value > 1_000_000_000 or not math.isfinite(value):
            return []
        return [value]

    async def _capture_scroll(self):
        client = self.dialog.client
        if not client.has_socket_connection:
            return []
        try:
            result = await client.run_javascript(
                f"(()=>{{{self._scroll_chain_js()}return n ? [n.scrollTop] : [];}})()", timeout=1.0)
            return self._valid_scroll(result)
        except Exception as error:
            logging.getLogger(__name__).warning('history scroll stage=capture type=%s', type(error).__name__)
            return []

    def _history_shown(self):
        if self._resume_focus is not None:
            self._resume_focus['visible'] = True
            self._finish_history_resume()

    def _finish_history_resume(self):
        request = self._resume_focus
        if (request is None or not request['visible'] or not request['refreshed']
                or self.closed or not self.opened or not self.dialog.value
                or request['close_serial'] != self._close_serial):
            return
        self._resume_focus = None
        client = self.dialog.client
        if not client.has_socket_connection:
            return
        tops = self._valid_scroll(request['scroll'])
        work_id = json.dumps(request['work_id'])
        preserve_scroll = json.dumps(bool(tops and request.get('return_order')))
        # Quasar has finished applying its autofocus; the refresh may have
        # recreated or reordered the rows. Resolve the opener in this dialog,
        # not from the old DOM node or from the new first row.
        client.run_javascript(f"""(() => {{
            const body = document.getElementById({json.dumps(self.body.html_id)});
            const dialog = body?.closest('.q-dialog__inner');
            if (!dialog || !body.isConnected || !body.getClientRects().length) return;
            const active = document.activeElement;
            // Quasar may focus either the footer or another in-dialog
            // fallback. Only trusted input makes that focus the user's choice.
            if (window.pvHistoryFocusClaims?.has({json.dumps(self.dialog.html_id)}) ||
                (active !== document.body && !dialog.contains(active))) return;
            const scrollTop = {json.dumps(tops, allow_nan=False)}[0];
            if (scrollTop !== undefined) body.scrollTop = scrollTop;
            const row = Array.from(body.querySelectorAll('[data-testid=view-history-row]'))
                .find(node => node.dataset.workId === {work_id});
            const opener = row?.matches('[role=button][tabindex="0"]')
                ? row : row?.querySelector('[data-testid=view-history-row-open]');
            if (opener) window.pvFocus.focusVisible(opener, {{scope: dialog, preserveScroll: {preserve_scroll}}});
        }})()""")

    async def _resume_history(self, resume):
        close_serial = self._close_serial
        # A quick Escape can close the viewer before Quasar finishes the old
        # history dialog's hide animation. Its delayed hide must not retire
        # (or refocus over) the new dialog.
        try:
            await asyncio.wait_for(self._dialog_hidden.wait(), timeout=3.0)
        except asyncio.TimeoutError:
            return
        if self.closed or not self.parent.active or self.dialog.value or close_serial != self._close_serial:
            return
        mode = resume.get('mode')
        if mode in ('grid', 'list') and mode != self.mode:
            self.mode = mode
            self._sync_layout_button()
        request = dict(resume, close_serial=close_serial, visible=False, refreshed=False)
        await self.open(shown=resume['shown'], resume_focus=request)
        if self._resume_focus is request:
            request['refreshed'] = True
            self._finish_history_resume()

    def hide(self):
        self._open_actions.clear()
        self._open_actions.set_visibility(False)
        self.opened = False
        self.generation += 1
        self.grid.set_active(False)
        self._dialog_hidden.set()

    def sync(self):
        self.delete_summary.set_text('最新の履歴を読めません。' if self._read_failed else
                                     f'閲覧履歴{len(self.rows)}件が対象です。作品や判定は削除しません。')
        readable = not self._clearing and not self._read_failed
        self.confirm.set_enabled(readable)
        self.clear_button.set_enabled(readable and bool(self.rows) and self.confirm.value == str(len(self.rows)))
        self.export_button.set_enabled(readable)
        self.more.set_visibility(self.shown < len(self.rows))

    def _show_notice(self, text, *, error=False):
        self.notice.set_text(text)
        self.notice.classes(add='pv-tone-b-error' if error else None, remove=None if error else 'pv-tone-b-error')

    async def open(self, *, shown=50, resume_focus=None):
        self._resume_focus = resume_focus
        self._history_return_order = resume_focus.get('return_order', ()) if resume_focus else ()
        self.error = ''
        self.opened = True
        self.shown = shown
        self.grid.set_active(True)
        self.grid.retry_failed_images()
        self.render()
        self.dialog.open()
        if resume_focus is None:
            await self.refresh()
        else:
            # Unlike polling, restoration needs the fresh rows even when a
            # read started before re-opening is still holding the lock.
            async with self._read_lock:
                if (self._resume_focus is resume_focus and self.opened and not self.closed
                        and not self._clearing and self.storage is not None):
                    await self._read_history()

    async def poll(self):
        updated = getattr(self.storage, 'view_history_revision', None) != self._revision
        if (self.opened or updated) and self.parent.active:
            await self.refresh()

    async def refresh(self):
        if self.closed or self._clearing or self.storage is None or self._read_lock.locked():
            return
        async with self._read_lock:
            await self._read_history()

    async def _read_history(self):
        epoch = self.generation
        revision = getattr(self.storage, 'view_history_revision', None)
        try:
            rows = await self.storage.view_history()
            if self.closed or epoch != self.generation:return
            self._revision = revision
            self._read_failed = False
            self.empty.set_visibility(not rows)
            self.button.set_text(f'閲覧履歴 · {len(rows)}件')
            if self.on_count is not None:self.on_count(len(rows))
            if rows != self.rows:
                self.rows = rows
                self.confirm.set_value('')
                self.render()
            self._show_notice(self.error or f'{len(rows)}件', error=bool(self.error))
        except Exception:
            # Reads are serialized. A reopen during a pending read still has
            # no newer snapshot when this read fails.
            if not self.closed:
                self._read_failed = True
                self.confirm.set_value('')
                self.empty.set_visibility(False)
                self._show_notice('最新の履歴を読めません。保存先を確認して再度開いてください。', error=True)
        finally:
            if not self.closed:self.sync()

    def _thumbnail_sources(self, visible):
        images = getattr(self.parent.services, 'images', None)
        local_url = getattr(images, 'local_url', None)
        provider = getattr(self.parent, '_images', None)
        acquire = getattr(self.parent.services, 'acquire_history_thumbnails', None)
        sources, remote = {}, []
        for row in visible:
            wid = row['work_id']
            try:
                source = local_url(wid) if local_url else provider.url(wid, 0, 'thumb')
            except (AttributeError, KeyError, ValueError, RuntimeError):
                source = None
            if source:
                sources[wid] = source
            elif acquire is not None and row.get('thumbnail_url'):
                try:
                    thumbnail_url(row['thumbnail_url'])
                except ValueError:
                    continue
                remote.append(row)
        key = tuple((row['work_id'], row['thumbnail_url']) for row in remote)
        if key != self._thumb_rows:
            pin = acquire(remote) if remote else None
            if isinstance(pin, PinnedLibraryImages):
                pin.reuse_list_thumbnails(self._thumb_pin)
            if self._thumb_pin is not None:
                self._thumb_pin.close()
            self._thumb_pin, self._thumb_rows = pin, key if pin is not None else ()
        if remote and self._thumb_pin is not None:
            sources.update((row['work_id'], self._thumb_pin.url(row['work_id'], 0, 'thumb')) for row in remote)
        return sources

    @staticmethod
    def _facts(row):
        opened_at = format_local_time(row.get('last_opened_at'), missing='—')
        return f'開いた回数: {row["open_count"]}　最終: {opened_at}'

    def _visible_rows(self):
        if not self._history_return_order:
            return self.rows[:self.shown]
        # A view makes the stored MRU row jump to the head. Continue the same
        # history visit in place, with fresh row values and no stale IDs.
        # A separately opened visit starts with the canonical MRU order.
        by_id = {row['work_id']: row for row in self.rows}
        retained = [by_id.pop(wid) for wid in self._history_return_order[:self.shown] if wid in by_id]
        retained.extend(islice(by_id.values(), self.shown - len(retained)))
        return retained

    def render(self):
        visible = self._visible_rows() if self.opened else ()
        sources = self._thumbnail_sources(visible) if visible else {}
        size = self._setting('grid_card_size_mode', 'large')
        self.grid.style(f'--pv-max-cols:{MAX_COLUMNS.get(size, MAX_COLUMNS["large"])}')
        self.empty.set_visibility(not self.rows and not self._read_failed)
        self.grid.set_visibility(self.mode != 'list' and bool(visible))
        if self.mode != 'list':
            self.list_body.clear()
            self._list_shape = ()
            self._list_labels.clear()
            self.grid.publish([
                dict(work_id=row['work_id'], src=sources.get(row['work_id']), title=row['title'],
                     author=row.get('author_name') or '', facts=self._facts(row),
                     badge=LABELS.get(row.get('discovery_verdict'), ''),
                     pixiv=pixiv_url(row['work_id']), open_without_image=True)
                for row in visible
            ], action_fields=('src',))
            self.sync()
            return
        self.grid.publish([])
        shape = tuple((row['work_id'], sources.get(row['work_id'])) for row in visible)
        kept = len(self._list_shape)
        # Existing widgets are reusable only for the exact same ordered IDs and
        # image sources. A reorder, removal or thumbnail change needs a rebuild.
        if kept and shape[:kept] == self._list_shape and (len(shape) > kept or self._history_return_order):
            for row in visible[:kept]:
                self._update_list_labels(row, *self._list_labels[row['work_id']])
        else:
            kept = 0
            self._list_labels.clear()
            self.list_body.clear()
        # An interrupted build must not advertise a complete, reusable prefix.
        self._list_shape = ()
        for row in visible[kept:]:
            wid = row['work_id']
            with self.list_body, ui.row().classes('pv-tone-b-history-row').props(
                    'data-testid=view-history-row') as item:
                item.props['data-work-id'] = wid
                source = sources.get(wid)
                if source:
                    picture = loading_image(source).classes('pv-tone-b-thumb').props('fit=cover loading=lazy')
                    picture.on('click', lambda _, w=wid: self.open_work(w))
                    with picture.add_slot('error'):
                        ui.icon('image_not_supported').classes('pv-subtitle pv-tone-b-history-placeholder')
                else:
                    ui.icon('image_not_supported').classes('pv-tone-b-thumb pv-tone-b-history-placeholder').props(
                        'role=img aria-label=画像なし')
                with secondary_button('', lambda _, w=wid: self.open_work(w),
                                      testid='view-history-row-open').props('align=left').classes('pv-tone-b-history-title') as opener:
                    opener.props['data-work-id'] = wid
                    with ui.column().classes('gap-0 min-w-0'):
                        title = ui.label().classes('pv-tone-b-history-title-text')
                        title.bind_text_to(opener.props, 'aria-label', lambda text: f'作品詳細を開く：{text}', strict=False)
                        author = ui.label().classes('pv-tone-b-history-title-text pv-subtitle')
                facts = ui.label().classes('pv-subtitle pv-tone-b-history-facts')
                badge = ui.label().props('data-testid=view-history-badge').classes('pv-subtitle pv-tone-b-history-badge')
                self._list_labels[wid] = (title, author, facts, badge)
                self._update_list_labels(row, title, author, facts, badge)
                target = pixiv_url(wid)
                if target:
                    ui.button('Pixivで開く…', color=None, on_click=lambda _, url=target: ui.navigate.to(url, new_tab=True)).props(
                        'flat dense no-caps').classes('pv-tone-b-history-external pv-hit28')
        self._list_shape = shape
        self.sync()

    def _update_list_labels(self, row, title, author, facts, badge):
        title.set_text(row['title'])
        title.props['title'] = row['title']
        author_name = row.get('author_name') or ''
        author.set_text(author_name)
        author.set_visibility(bool(author_name))
        facts.set_text(self._facts(row))
        badge.set_text(LABELS.get(row.get('discovery_verdict'), ''))

    def load_more(self):
        self.shown += 50
        self.render()

    def export(self):
        if self.closed or self._clearing or self._read_failed:return
        output = StringIO(newline='')
        writer = csv.writer(output)
        fields = ('work_id','title','open_count','first_opened_at','last_opened_at')
        writer.writerow(fields)
        for row in self.rows:writer.writerow(row.get(k,'') for k in fields)
        ui.download.content(output.getvalue().encode('utf-8-sig'),'discovery_view_history_export.csv')

    async def clear(self):
        if (self.closed or self._clearing or self._read_failed or not self.rows
                or self.confirm.value != str(len(self.rows))):return
        rows, epoch = self.rows, self.generation
        self._clearing = True
        self.sync()
        try:
            # A click during polling can proceed only if the read confirms the
            # same snapshot. The storage layer checks it again before deleting.
            async with self._read_lock:
                if self.closed or epoch != self.generation or self._read_failed or self.rows is not rows:
                    return
                self.confirm.set_value('')
                try:
                    await self.storage.clear_view_history(rows)
                except Exception:
                    self.error = '閲覧履歴が変更されたか、削除できませんでした。再読込して件数を確認してください。'
                else:
                    self.error = ''
                if not self.closed:
                    await self._read_history()
        finally:
            self._clearing = False
            if not self.closed:self.sync()

    async def record_open(self, wid, *, is_current=None):
        work_generation = self.parent.state.generation

        def current():
            return (not self.closed and self.parent.state.generation == work_generation
                    and self.parent._can_open_learning_work()
                    and (is_current is None or is_current()))

        if self.storage is None or not current():
            return
        try:
            await self.storage.record_view(wid, is_current=current)
        except Exception:
            if current():
                self.parent.status.set_text('閲覧履歴を記録できませんでした。')
        else:
            if not current():
                return
            if self.opened:
                await self.refresh()
            else:
                from nicegui import background_tasks
                background_tasks.create(self.refresh(), name='view history refresh')

    async def open_work(self, wid, record=False, *, work_ids=None):
        if self.closed or not self.parent.active:return
        self._open_actions.clear()
        self._open_actions.set_visibility(False)
        epoch = self.generation
        self._open_serial += 1
        open_serial = self._open_serial
        close_serial = self._close_serial
        work_generation = self.parent.state.generation
        services = self.parent.services
        source = self.parent.discovery
        reader = getattr(services, 'live_client', None) or getattr(services, '_vault_images', None)
        borrowed = None

        def origin_current():
            return (not self.closed and self.parent.active and not getattr(services, 'closing', False)
                    and close_serial == self._close_serial and self.parent.discovery is source
                    and reader is (getattr(services, 'live_client', None) or getattr(services, '_vault_images', None))
                    and (not record or (self.parent.state.generation == work_generation
                                        and self.parent._can_open_learning_work())))

        def current():
            return (origin_current() and (work_ids is not None or epoch == self.generation)
                    and open_serial == self._open_serial
                    and (borrowed is None or borrowed == viewer_borrow_enabled(services, wid)))

        if not current():
            return
        from ..recommendation_media import RecommendationSelection, read_remote_viewer_record
        from ..request_policy import request_scope

        def check():
            if not current():
                raise RuntimeError('history selection changed')

        def read_current(read, *args):
            with request_scope(checkpoint=check):
                check()
                return read(*args)

        if work_ids is None:
            history_ids = tuple(dict.fromkeys(row['work_id'] for row in self._visible_rows()
                                              if row.get('work_id'))) if not record else ()
            nav_ids = history_ids if wid in history_ids and len(history_ids) > 1 else ()
        else:
            nav_ids = work_ids
        selection = None
        try:
            display_record = None
            local_url = getattr(getattr(services, 'images', None), 'local_url', None)
            library = getattr(services, 'library_snapshot', None)
            local_artwork = None
            if local_url is not None and local_url(wid, variant='view') and library is not None:
                work = library().work_for_id(wid)
                local_artwork = work.artwork if work is not None else None
            if local_artwork is not None:
                selected_record = local_artwork
                pin = services.acquire_library_images()
                selection = RecommendationSelection(local_artwork, pin, owns_pin=True)
            elif not record and (reader is not None or viewer_borrow_enabled(services, wid)):
                borrowed = viewer_borrow_enabled(services, wid)
                selected_record = (reader, wid, borrowed)
                if self._selected_record != selected_record or not self.viewer.has_selection(wid, nav_ids):
                    if borrowed:
                        row = next((r for r in self.rows if r['work_id'] == wid), {})
                        try:
                            preview = thumbnail_url(row.get('thumbnail_url'))
                        except ValueError:
                            preview = None
                        artwork = Artwork(wid, row.get('title') or '', row.get('author_name') or '',
                                          author_id=positive_id(row.get('author_id')), thumbnail_url=preview)
                        selection = RecommendationSelection(artwork, None)
                    else:
                        # Bookmarks and other viewers can write history without creating a discovery candidate.
                        display_record = await asyncio.to_thread(read_current, read_remote_viewer_record, reader, wid)
                        if not current():
                            return
            elif source is not None:
                resolved = None
                cached = getattr(source, '_candidates', {}).get(wid)
                if cached is not None:
                    candidate = source._record_for(cached)
                else:
                    candidate = None
                    if not viewer_borrow_enabled(services, wid):
                        resolved = await source.resolve_history_candidate(wid, is_current=current)
                        if not current():
                            return
                        if getattr(source, 'reader', None) is not reader:
                            resolved = None
                        def resolve():return source._record_for(source._candidates[wid])
                        candidate = await source._wait(source._submit(resolve))
                if not current():
                    return
                selected_record = (reader, candidate)
                if self._selected_record != selected_record or not self.viewer.has_selection(wid, nav_ids):
                    if candidate is None:
                        row = next((r for r in self.rows if r['work_id'] == wid), {})
                        artwork = Artwork(wid, row.get('title') or '', row.get('author_name') or '',
                                          author_id=row.get('author_id'), thumbnail_url=row.get('thumbnail_url'))
                        selection = RecommendationSelection(artwork, None)
                    else:
                        display_record = resolved or candidate
            else:
                selected_record = None
                artwork = next(a for a in self.parent.services.artworks if a.work_id == wid)
                selection = RecommendationSelection(artwork, self.parent.services.images)
            if display_record is not None:
                artwork = display_record.as_artwork()
                pin = services.acquire_ranking_images((display_record,))
                selection = RecommendationSelection(artwork, pin, owns_pin=True,
                    deferred_view_pages=bool(display_record.first_view_url and artwork.page_count > 1))
                needs = getattr(pin, 'needs_metadata', None)
                if (not viewer_borrow_enabled(services, wid) and callable(needs) and needs(wid)):
                    selection.artwork = await asyncio.to_thread(read_current, pin.prepare_artwork, wid)
                    if not current():
                        return
            resume = None
            if selection is not None and work_ids is None and getattr(self.parent, 'close_dialog_on_open', False):
                scroll = await self._capture_scroll()
                if not current():
                    return
                resume = dict(shown=self.shown, mode=self.mode, scroll=scroll, work_id=wid,
                              return_order=history_ids)
            if selection is not None:
                self.viewer.show(
                    selection, card_size='large',
                    work_ids=nav_ids,
                    on_select_work=(lambda target: self.open_work(target, work_ids=nav_ids)) if nav_ids else None,
                )
                self._selected_record = selected_record
                selection = None  # The viewer owns the pin.
            if work_ids is None and getattr(self.parent, 'close_dialog_on_open', False):
                self._resume = resume
                self._dialog_hidden.clear()
                self.dialog.close()
        except Exception as error:
            if current():
                from ..pixiv_read_client import ArtworkUnavailable, HTTPStatusRejected, PixivReadError
                from .artwork_status import DETAIL_UNCONFIRMED
                from .network_stop_message import refusal_kind, refusal_message
                if refusal_kind(error):
                    message = refusal_message(error)
                elif isinstance(error, ArtworkUnavailable):
                    message = '非公開または削除済みの作品'
                elif isinstance(error, HTTPStatusRejected) and error.status_code == 404:
                    message = DETAIL_UNCONFIRMED
                elif isinstance(error, PixivReadError):
                    message = '作品を開けませんでした。画面に取得停止の表示がないか、通信状態を確認してください。'
                else:
                    message = '作品を表示できません。取得状態を確認してください。'
                self.parent.status.set_text(message)
                if self.opened and not record:
                    from ..viewer_metadata import pixiv_url
                    self._show_notice(message, error=True)
                    async def retry():
                        if self.opened and current():
                            await self.open_work(wid, work_ids=work_ids)
                    with self._open_actions:
                        if refusal_kind(error) not in ('stopped', 'unknown'):
                            ui.button('再試行', on_click=retry).props('outline data-testid=history-open-retry')
                        if url := pixiv_url(wid):
                            ui.link('Pixiv の作品ページ', url, new_tab=True).props('rel="noopener noreferrer"')
                    self._open_actions.set_visibility(True)
        finally:
            if selection is not None:
                selection.close()

    def close(self):
        self.closed = True
        self.hide()
        self.timer.cancel()
        self.initial.cancel()
        if self._thumb_pin is not None:
            self._thumb_pin.close()
            self._thumb_pin = None
        self.viewer.close()
        self.dialog.close()
