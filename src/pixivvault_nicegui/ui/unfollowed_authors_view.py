"""Dialog-local U15 comparison and bounded representative thumbnails."""
import asyncio
import base64
from io import BytesIO
import logging
from threading import Event, Lock
from time import monotonic
from uuid import uuid4
from nicegui import ui

from ..image_budget import open_bounded_image
from .view_lifetime import register_view_cleanup
from .management_dialog import managed_dialog
from .network_stop_message import is_network_stop, network_stop_message
from ..pixiv_read_client import HTTPStatusRejected, IMAGE_LIMIT, ReadDeadlineExceeded, read_display_image
from ..unfollowed_authors import (
    UnfollowedAuthorFetchError,
    UnfollowedAuthorsCancelled,
    classify_unfollowed_error,
    fetch_unfollowed_authors,
)
from .action_controls import dialog_actions, outlined_select, primary_button, secondary_button
from .pixiv_action_buttons import PixivActionButtons, pixiv_actions_unavailable_reason

UNFOLLOWED_FETCH_TIMEOUT = 45.0  # Maximum time without a completed page or stage change.
_STAGE_LABELS = {
    'validate': '条件確認',
    'identity': '認証確認',
    'bookmarks': 'ブックマーク取得',
    'following': 'フォロー一覧取得',
    'filter': '一覧照合',
    'render': '一覧表示',
}


def _failure_notice(category, stage, error_type, status_code):
    stage_label = _STAGE_LABELS.get(stage, '処理中')
    if category == 'stopped':
        return f'取得停止中のため取得できませんでした（{stage_label}）。「取得停止の確認・回復」が使える場合は、状態を確認してください。'
    if category == 'gate_busy':
        return f'他の通信の完了待ちが上限に達し取得できませんでした（{stage_label}）。しばらく待ってから再度操作してください。'
    if category == 'gate_storage':
        return f'取得停止の状態を確認できず取得できませんでした（{stage_label}）。「取得停止の確認・回復」で状態を確認してください。'
    if category == 'auth':
        return f'認証を確認できないため取得できませんでした（{stage_label}）。Cookieの設定を確認してください。'
    if category == 'limit':
        return f'取得件数の上限に達したため取得できませんでした（{stage_label}）。条件を見直してください。'
    if category == 'timeout':
        return f'進捗のない時間が上限に達したため取得を中断しました（{stage_label}）。'
    if category == 'cancelled':
        return f'取得を中断しました（{stage_label}）。'
    return f'全件を取得できませんでした（{stage_label}）。接続・利用枠を確認してから再度操作してください。'


def _row_image(testid):
    # Up to 100 images arrive together. QImg's per-image transitions force
    # repeated layouts and can starve the NiceGUI heartbeat on this dialog.
    return ui.image().props(f'tag=img alt="" data-testid={testid}').style('object-fit:cover')


def _thumbnail(reader,url):
    raw=read_display_image(reader,url)
    if type(raw) is not bytes or not 0<len(raw)<=IMAGE_LIMIT:raise ValueError()
    with open_bounded_image(raw) as opened:
        opened.thumbnail((180,180));image=opened.convert('RGB')
    out=BytesIO();image.save(out,format='JPEG',quality=80)
    return 'data:image/jpeg;base64,'+base64.b64encode(out.getvalue()).decode('ascii')


class _UnfollowedActions(PixivActionButtons):
    """Only an explicit confirmation of this row may start a new follow."""

    def __init__(self, services, *, prefix):
        self._pending_follow = None
        super().__init__(services, prefix=prefix)
        with ui.row().classes('pv-tone-b-author-follow items-center no-wrap gap-1') as controls:
            self.follow.move(controls)
            self.confirm = ui.button('確定', color=None)
            self.cancel = ui.button('やめる', color=None)
            for button, name in ((self.confirm, 'confirm'), (self.cancel, 'cancel')):
                button.props(f'flat dense no-caps data-testid={prefix}-follow-{name}')
                button.set_visibility(False)
                button.on('click', self._finish_confirmation, js_handler=f"""event => {{
                    const button = document.getElementById('{button.html_id}');
                    if (button) emit(button.dataset.actionToken);
                }}""")

    def _dismiss_confirmation(self):
        self._pending_follow = None
        self.confirm.set_visibility(False)
        self.cancel.set_visibility(False)
        self.follow.set_visibility(True)
        self._message('')

    def refresh(self):
        super().refresh()
        if (not self._closed and self._pending_follow is not None
                and self._pending_follow is not self._selections.get('follow')):
            self._dismiss_confirmation()

    async def click(self, kind, token):
        self.refresh()
        selection = self._selections.get(kind)
        if kind != 'follow' or selection is None or selection.action != 'follow':
            return await super().click(kind, token)
        if (token != selection.token or not self.follow.enabled or self._pending_follow is not None
                or not self._visible(selection.epoch)):
            return False
        self._pending_follow = selection
        self.follow.set_visibility(False)
        # A delayed click from a cancelled prompt cannot confirm a later one.
        prompt = uuid4().hex
        for button in (self.confirm, self.cancel):
            button.props['data-action-token'] = prompt
            button.set_visibility(True)
        self._message('「確定」でpixivへフォローします')
        return False

    async def _finish_confirmation(self, event):
        self.refresh()
        selection = self._pending_follow
        if self._closed or selection is None or event.args != self.confirm.props['data-action-token']:
            return False
        self._dismiss_confirmation()
        if event.sender is not self.confirm:
            return False
        return await super().click('follow', selection.token)


class UnfollowedAuthorsView:
    def __init__(self,services):
        self.services=services;self.client=ui.context.client
        self.closed=False;self.visible=False;self.busy=False;self.epoch=0
        self.authors=();self.shown=50;self._cancel=Event();self._wakeup=None
        self._semaphore=asyncio.Semaphore(8)
        self._images_stopped = Event()
        self._account=None;self._reader=None
        self.follow_actions=[]
        with managed_dialog().props('data-testid=unfollowed-dialog') as self.dialog:
            with ui.card().classes('pv-tone-b-unfollowed-card w-full gap-2'):
                ui.label('ブックマークの未フォロー作者').classes('pv-dialog-title text-base font-semibold')
                ui.label('選んだ媒体・公開範囲から、公開・非公開のどちらでもフォローしていない作者を確認します。').classes('pv-subtitle')
                with ui.row().classes('pv-toolbar'):
                    self.kind = outlined_select({'both': '全媒体', 'illustration': 'イラスト・漫画・うごいら', 'novel': '小説'},
                                                value='both', label='媒体')
                    self.visibility = outlined_select({'both': '公開・非公開', 'show': '公開', 'hide': '非公開'},
                                                      value='both', label='ブックマーク')
                    self.fetch_button = primary_button('取得して確認', self.refresh, testid='unfollowed-fetch')
                self.notice = ui.label('未取得です。').classes('pv-subtitle pv-empty').props(
                    'role=status data-testid=unfollowed-status')
                self.actions_hint = ui.label('').classes('pv-subtitle').props(
                    'role=status data-testid=unfollowed-actions-hint')
                self.actions_hint.set_visibility(False)
                self.rows = ui.column().classes('pv-tone-b-unfollowed-list pv-tone-b-list w-full gap-2')
                with dialog_actions():
                    self.more = secondary_button('次の50作者を表示', self.show_more).classes('mr-auto')
                    self.more.set_visibility(False)
                    secondary_button('閉じる', self.hide)
        self.dialog.on('hide',self.hide)
        register_view_cleanup(self.client, self.close)

    def _set_notice(self, text, *, empty=False, error=False):
        self.notice.set_text(text)
        self.notice.classes(add='pv-empty' if empty else None, remove=None if empty else 'pv-empty')
        self.notice.classes(add='pv-tone-b-error' if error else None, remove=None if error else 'pv-tone-b-error')

    def _sync_actions_hint(self):
        if getattr(self.services, 'pixiv_actions', None) is None:
            self.actions_hint.set_text(pixiv_actions_unavailable_reason(self.services))
            self.actions_hint.set_visibility(True)
        else:
            self.actions_hint.set_text('')
            self.actions_hint.set_visibility(False)

    def show(self):
        if self.closed:return
        self.visible=True;self._sync_actions_hint();self.dialog.open()

    def hide(self):
        self._cancel.set()
        if self._wakeup is not None:
            self._wakeup.set()
            self._wakeup = None
        self.epoch+=1;self.visible=False;self.busy=False
        self.authors=();self._account=None;self._reader=None
        self._clear_rows();self.more.set_visibility(False)
        self._set_notice('未取得です。', empty=True)
        self.fetch_button.set_enabled(True)
        if self.dialog.value:self.dialog.close()

    def _current(self,epoch,reader,account=None):
        try:
            return (not self.closed and self.visible and self.epoch==epoch
                    and not getattr(self.services,'closing',False)
                    and self.services.live_client is reader
                    and (account is None or reader.require_identity()==account))
        except Exception:
            return False

    def _clear_rows(self):
        for binding in self.follow_actions:
            binding.close()
        self.follow_actions.clear()
        self.rows.clear()

    def _follow_current(self,epoch,reader,account):
        # The shared action hub polls on the UI thread. Its validity check
        # must use cached identity and never wait for a reader's HTTP lock.
        actions=getattr(self.services,'pixiv_actions',None)
        return (self._current(epoch,reader) and self._reader is reader
                and self._account==account and actions is not None
                and actions.cached_verified_account_id==account)

    async def refresh(self):
        if self.closed or not self.visible or self.busy:return False
        reader=getattr(self.services,'live_client',None)
        if reader is None:
            self._set_notice('認証済みの読取接続が必要です。', error=True);return False
        self.epoch+=1;epoch=self.epoch
        self._images_stopped = Event()
        self._cancel.set();cancel=Event();wakeup=asyncio.Event();self._cancel=cancel;self._wakeup=wakeup
        kinds=('illustration','novel') if self.kind.value=='both' else (self.kind.value,)
        rests=('show','hide') if self.visibility.value=='both' else (self.visibility.value,)
        self.busy=True;self.authors=();self._clear_rows();self.more.set_visibility(False)
        self.fetch_button.set_enabled(False);self._set_notice('取得しています…')
        loop = asyncio.get_running_loop()
        activity = asyncio.Event()
        activity_lock = Lock()
        last_progress = monotonic()
        current_stage = 'identity'
        pages_completed = 0

        def is_still_current():
            return not cancel.is_set() and self.services.live_client is reader

        def checkpoint():
            if not is_still_current():
                raise UnfollowedAuthorsCancelled()
            with activity_lock:
                if monotonic() - last_progress >= UNFOLLOWED_FETCH_TIMEOUT:
                    raise ReadDeadlineExceeded()

        def progress(stage_event):
            nonlocal last_progress, current_stage, pages_completed
            with activity_lock:
                if stage_event == 'page':
                    pages_completed += 1
                    last_progress = monotonic()
                elif stage_event != current_stage:
                    current_stage = stage_event
                    last_progress = monotonic()
                stage_snapshot = current_stage
                page_count = pages_completed

            def apply():
                if self._current(epoch, reader) and self.busy and not cancel.is_set():
                    label = _STAGE_LABELS.get(stage_snapshot, '処理中')
                    suffix = (f'（{page_count}頁取得）'
                              if stage_snapshot in ('bookmarks', 'following') and page_count else '')
                    self._set_notice(f'取得しています：{label}{suffix}')

            try:
                loop.call_soon_threadsafe(apply)
                loop.call_soon_threadsafe(activity.set)
            except RuntimeError:
                if not loop.is_closed():
                    raise

        checkpoint.page_progress = lambda: progress('page')
        worker = asyncio.create_task(asyncio.to_thread(
            fetch_unfollowed_authors, reader, kinds=kinds, visibilities=rests,
            is_current=is_still_current, checkpoint=checkpoint, progress=progress,
            network_stop=getattr(self.services, 'managed_network_stop', None),
        ))
        waiter = asyncio.create_task(wakeup.wait())
        activity_waiter = asyncio.create_task(activity.wait())

        def finished(task):
            if not task.cancelled():
                task.exception()
            if self.epoch == epoch:
                self._wakeup = None
                self.busy = False
                if not self.closed:
                    self.fetch_button.set_enabled(True)

        try:
            while True:
                with activity_lock:
                    remaining = max(0.0, UNFOLLOWED_FETCH_TIMEOUT - (monotonic() - last_progress))
                done, _ = await asyncio.wait((worker, waiter, activity_waiter), timeout=remaining,
                                             return_when=asyncio.FIRST_COMPLETED)
                if worker in done or waiter in done:
                    break
                if activity_waiter in done:
                    activity.clear()
                    activity_waiter = asyncio.create_task(activity.wait())
                    continue
                with activity_lock:
                    if monotonic() - last_progress < UNFOLLOWED_FETCH_TIMEOUT:
                        continue
                break
            if worker not in done:
                cancel.set()
                if waiter not in done:
                    with activity_lock:
                        stalled_stage = current_stage
                    logging.getLogger(__name__).warning(
                        'unfollowed authors fetch stage=%s type=%s status=%s',
                        stalled_stage, 'TimeoutError', None)
                    if self._current(epoch, reader):
                        self.authors = (); self._clear_rows()
                        self._set_notice(_failure_notice('timeout', stalled_stage, 'TimeoutError', None),
                                         error=True)
                worker.add_done_callback(finished)
                return False
            result = await worker
            if not self._current(epoch,reader,result.account_id):return False
            self.authors=result.authors;self._account=result.account_id;self._reader=reader;self.shown=50
            self._set_notice(f'未フォロー作者 {len(self.authors)} 人', empty=not self.authors)
            await self._render(epoch)
            return self._current(epoch,reader,result.account_id)
        except asyncio.CancelledError:
            cancel.set()
            worker.add_done_callback(finished)
            raise
        except Exception as error:
            if isinstance(error, UnfollowedAuthorFetchError):
                err_stage, err_type, err_status, err_category = (
                    error.stage, error.error_type, error.status_code, error.category)
            else:
                with activity_lock:
                    err_stage = current_stage
                err_type, err_status, err_category = classify_unfollowed_error(error)
            if not (err_category == 'cancelled' and (cancel.is_set() or not self.visible or self.closed)):
                logging.getLogger(__name__).warning(
                    'unfollowed authors fetch stage=%s type=%s status=%s',
                    err_stage, err_type, err_status)
            if self._current(epoch,reader):
                self.authors=();self._clear_rows()
                self._set_notice(_failure_notice(err_category, err_stage, err_type, err_status),
                                 error=True)
            return False
        finally:
            waiter.cancel()
            activity_waiter.cancel()
            if worker.done():
                finished(worker)

    async def _render(self,epoch, start=0):
        reader,account=self._reader,self._account
        targets=[]
        with self.rows:
            for item in self.authors[start:self.shown]:
                with ui.row().classes('pv-tone-b-author-row'):
                    image = _row_image('unfollowed-thumb').classes('pv-tone-b-thumb')
                    with ui.row().classes('pv-tone-b-author-name items-center no-wrap gap-2'):
                        if item.profile_img_url:
                            profile = _row_image('unfollowed-profile').classes('shrink-0').style('width:28px;height:28px')
                            targets.append((item.profile_img_url, profile, None))
                        ui.label(f'{item.name} ({item.author_id})')
                    ui.link('作者ページ',f'https://www.pixiv.net/users/{item.author_id}',new_tab=True).classes('pv-tone-b-author-link')
                    binding=_UnfollowedActions(self.services,prefix=f'unfollowed-{item.author_id}')
                    binding.notice.classes('pv-tone-b-author-notice')
                    binding.bookmark.set_visibility(False)
                    binding.bind(None,item.author_id,author_name=item.name,
                        is_current=lambda:self._follow_current(epoch,reader,account))
                    self.follow_actions.append(binding)
                    ui.label(f'代表作: {item.work_title}').classes('pv-subtitle pv-tone-b-author-kind').style('overflow-wrap:anywhere')
                    status=ui.label('プレビューなし' if not item.thumbnail else '読込中').classes('pv-subtitle pv-tone-b-author-preview')
                    if item.thumbnail:targets.append((item.thumbnail,image,status))
        self.more.set_visibility(self.shown<len(self.authors))
        stopped = self._images_stopped

        def load(url):
            if stopped.is_set():
                return None, None
            try:
                return _thumbnail(reader, url), None
            except Exception as error:
                if is_network_stop(error) or (
                        isinstance(error, HTTPStatusRejected) and error.status_code in (401, 403, 429)):
                    # Stop queued workers immediately, including later pages of this list.
                    stopped.set()
                    return None, network_stop_message(error)
                return None, None

        async def fill(url,image,status):
            async with self._semaphore:
                if not self._current(epoch, reader):
                    return
                data = notice = None
                if not stopped.is_set() and self._current(epoch, reader, account):
                    data, notice = await asyncio.to_thread(load, url)
                if not self._current(epoch, reader):
                    return
                if notice:
                    self._set_notice(notice, error=True)
                if data and self._current(epoch, reader, account):
                    image.set_source(data)
                    if status is not None:status.set_text('')
                elif status is None:
                    image.set_visibility(False)
                else:
                    status.set_text('プレビューを取得できません')
        await asyncio.gather(*(fill(*target) for target in targets))

    async def show_more(self):
        if self.closed or not self.visible or self.busy or self._reader is None:return
        if not self._current(self.epoch,self._reader,self._account):
            self.hide();return
        epoch=self.epoch
        self.busy=True
        try:
            start = self.shown
            self.shown+=50;await self._render(epoch, start)
        finally:
            if self.epoch==epoch:self.busy=False

    def close(self):
        if not self.closed:self.hide();self.closed=True
