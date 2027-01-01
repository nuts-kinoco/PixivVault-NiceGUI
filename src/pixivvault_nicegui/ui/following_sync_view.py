"""Explicit S03 synchronization; mounting and observation read only the local DB."""
from __future__ import annotations

import asyncio
from datetime import datetime
import logging
import math
import re
from threading import Event, Lock
import time

from nicegui import background_tasks, ui

from .view_lifetime import register_view_cleanup
from ..account_scope import require_same_account
from ..following_sync import (FollowingSyncCancelled, FollowingSyncConflict,
    FollowingSyncError, FollowingSyncTimedOut)
from ..pixiv_read_client import ReadDeadlineExceeded, _primary_list_owner, _reuse_list_identity
from ..request_policy import bookmark_page_scope, explicit_gate_wait, request_scope
from .action_controls import primary_button, secondary_button

_SYNC_STAGE_LABELS = {
    'identity': '認証確認',
    'snapshot': '保存状態確認',
    'following': 'フォロー一覧取得',
    'commit': '一覧保存',
}


def _sync_failure_message(error, fallback_stage, *, snapshot=None):
    stage = getattr(error, 'stage', None) or fallback_stage or 'following'
    stage_label = _SYNC_STAGE_LABELS.get(stage, '処理中')
    category = getattr(error, 'category', None)
    if snapshot is None:
        retained = '保存済みの一覧の状態を確認できません。'
    elif snapshot.last_synced_at is not None:
        retained = '前回取得した一覧をそのまま閲覧できます。'
    elif snapshot.following:
        retained = '保存済みの一覧を表示しています。'
    else:
        retained = '手元のキャッシュがないため一覧を表示できません。'
    if isinstance(error, FollowingSyncTimedOut) or category == 'timeout':
        return f'同期が時間内に完了しませんでした（{stage_label}）。保存済みの一覧と最終同期日時は保持されています。'
    if category == 'stopped':
        return f'取得停止中のため同期できませんでした（{stage_label}）。{retained}「取得停止の確認・回復」が使える場合は、状態を確認してください。'
    if category == 'gate_busy':
        return f'他の通信との競合により同期できませんでした（{stage_label}）。保存済みの一覧と最終同期日時は保持されています。'
    if category == 'gate_storage':
        return f'取得停止の状態を確認できず同期できませんでした（{stage_label}）。{retained}「取得停止の確認・回復」が使える場合は、状態を確認してください。'
    if category == 'auth':
        return f'認証を確認できないため同期できませんでした（{stage_label}）。保存済みの一覧と最終同期日時は保持されています。'
    if category == 'limit':
        return f'取得件数の上限に達したため同期できませんでした（{stage_label}）。保存済みの一覧と最終同期日時は保持されています。'
    return f'同期できませんでした（{stage_label}）。保存済みの一覧と最終同期日時は保持されています。'


class _PinnedReader:
    def __init__(self, reader, account_id, checkpoint):
        self.reader, self.account_id, self.checkpoint = reader, account_id, checkpoint

    def require_identity(self):
        self.checkpoint()
        require_same_account(self.account_id, self.reader.require_identity(), error=FollowingSyncError())
        return self.account_id

    def get_following_users_detailed(self, account_id, rest_type='show'):
        self.checkpoint()
        require_same_account(self.account_id, account_id, error=FollowingSyncError())
        return self.reader.get_following_users_detailed(account_id, rest_type)


class FollowingSyncView:
    """Borrow services.following_sync/live_client; never close either service.

    Optional allow_get() and cached_identity() are pure, thread-safe callbacks.
    cached_identity must only return an already verified ID, without I/O.
    """
    PAGE_SIZE = 50

    def __init__(self, services, *, allow_get=None, cached_identity=None, timeout=120):
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('invalid following sync timeout')
        self.services = services
        self.allow_get, self.cached_identity, self.timeout = allow_get, cached_identity, timeout
        self.client = ui.context.client
        self.snapshot = None
        self.account_id = None
        self.status = self.summary = self.synced_at = None
        self.sync_button = self.cancel_button = self.more_button = self.rows = None
        self._store = self._reader = None
        self._active = self._closed = self._busy = False
        self._epoch = self._read_generation = self._reading = 0
        self._limit = self.PAGE_SIZE
        self._rows_signature = None
        self._message = ''
        self._message_is_error = False
        self._cancel_event = self._worker = self._initial_task = None
        self._timer = ui.timer(1.0, self.refresh, active=False)
        register_view_cleanup(self.client, self.close)

    def _cached_account(self, reader):
        if reader is None or getattr(reader, '_closed', False):
            return None
        try:
            value = (self.cached_identity() if self.cached_identity is not None
                     else getattr(reader, '_verified_identity', None))
        except Exception:
            return None
        return value if type(value) is str and re.fullmatch(r'[1-9][0-9]{0,19}', value) else None

    def _can_get(self, store=None, reader=None):
        store = getattr(self.services, 'following_sync', None) if store is None else store
        reader = getattr(self.services, 'live_client', None) if reader is None else reader
        try:
            return (not self._closed and not getattr(self.services, 'closing', False)
                and store is not None and not getattr(store, '_closed', False)
                and reader is not None and not getattr(reader, '_closed', False)
                and callable(getattr(reader, 'require_identity', None))
                and callable(getattr(reader, 'get_following_users_detailed', None))
                and (self.allow_get is None or bool(self.allow_get())))
        except Exception:
            return False

    def _adopt_context(self):
        store = getattr(self.services, 'following_sync', None)
        reader = getattr(self.services, 'live_client', None)
        account = self._cached_account(reader)
        if store is not self._store or reader is not self._reader or account != self.account_id:
            changed = (store is not self._store or reader is not self._reader
                       or self.account_id is not None)
            if changed and self._cancel_event is not None:
                self._cancel_event.set()
            self._store, self._reader, self.account_id = store, reader, account
            self.snapshot = None
            self._limit = self.PAGE_SIZE
            self._read_generation += 1
            if not self._busy:
                self._message = ''
                self._message_is_error = False
        return store, reader, account

    def _current(self, epoch, store, reader, account=None):
        return (self._active and not self._closed and self._epoch == epoch
            and getattr(self.services, 'following_sync', None) is store
            and getattr(self.services, 'live_client', None) is reader
            and (account is None or self._cached_account(reader) == account))

    def build(self, *, embedded=False):
        if self._closed:
            return
        self.deactivate()
        self._active = True
        epoch = self._epoch
        self._adopt_context()
        self._message = '前の同期の停止を待っています…' if self._busy else ''
        self._message_is_error = False
        self._rows_signature = object()

        async def synchronize():
            if self._active and self._epoch == epoch:
                await self.sync_now()

        def cancel():
            if self._active and self._epoch == epoch:
                self.cancel_sync()

        def more():
            if self._active and self._epoch == epoch:
                self._limit += self.PAGE_SIZE
                self._render()

        with ui.column().classes('w-full gap-2').props('data-testid=following-sync-view') as self.root:
            if not embedded:
                ui.label('フォロー中リストの同期').classes('pv-library-heading pv-serif-heading')
            ui.label('公開・非公開のフォローを保存します。').classes('pv-subtitle')
            with ui.row().classes('pv-toolbar pv-compact-toolbar'):
                self.sync_button = primary_button('Pixivから同期', synchronize, icon='sync', testid='following-sync-button')
                self.cancel_button = secondary_button('同期を取消', cancel, icon='close', outline=True, testid='following-sync-cancel')
                self.synced_at = ui.label('').classes('pv-subtitle').props('data-testid=following-sync-time')
            with ui.row().classes('w-full items-baseline gap-x-4 gap-y-1'):
                self.summary = ui.label('').classes('pv-subtitle').props('data-testid=following-sync-summary')
                self.status = ui.label('').classes('pv-subtitle pv-tone-b-notice').props(
                    'role=status data-testid=following-sync-status')
            with ui.expansion('同期済みの作者一覧を見る').props(
                    'dense data-testid=following-sync-list').classes('w-full'):
                self.rows = ui.column().classes('pv-tone-b-following-list pv-tone-b-list w-full gap-1').props(
                    'data-testid=following-sync-rows')
                self.more_button = secondary_button('もっと見る', more, outline=True, testid='following-sync-more')
        self._render()
        self._timer.active = True
        self._initial_task = background_tasks.create(self.refresh(), name='following-local-snapshot')

    def _render(self):
        if not self._active or self._closed or self.status is None:
            return
        snapshot = self.snapshot
        authors = snapshot.following if snapshot is not None else ()
        if self._store is None:
            summary = 'この起動ではフォロー一覧を保存できません。「設定」の「保存フォルダーの設定」を確認してください。'
        elif self._reader is None or getattr(self._reader, '_closed', False):
            summary = 'Pixivへの接続が未設定です。Cookieの設定を確認してください。'
        elif self.account_id is None:
            summary = 'まだ本人確認をしていません。「Pixivから同期」で確認して取得します。'
        elif snapshot is None:
            summary = '保存済みの一覧を確認しています…'
        elif snapshot.last_synced_at is None:
            summary = 'まだ同期していません。'
            if authors:
                summary += f' 保存済みの作者は{len(authors)}人です。'
        else:
            summary = f'同期済みの作者: {len(authors)}人'
        self.summary.set_text(summary)
        if snapshot is not None and snapshot.last_synced_at is not None:
            value = datetime.fromisoformat(snapshot.last_synced_at).astimezone().strftime('%Y/%m/%d %H:%M:%S')
            self.synced_at.set_text('最終同期: ' + value)
        else:
            self.synced_at.set_text('最終同期: 未同期' if snapshot is not None else '最終同期: 未確認')
        self.status.set_text(self._message)
        self.status.classes(add='pv-tone-b-error' if self._message_is_error else None,
                            remove=None if self._message_is_error else 'pv-tone-b-error')
        self.sync_button.set_enabled(not self._busy and self._can_get())
        self.cancel_button.set_visibility(self._busy)
        self.cancel_button.set_enabled(self._busy and self._cancel_event is not None
                                       and not self._cancel_event.is_set())
        key = None if snapshot is None else (snapshot.account_id, snapshot.revision, self._limit)
        if key != self._rows_signature:
            self.rows.clear()
            with self.rows:
                if not authors:
                    ui.label('保存済みの作者はいません。' if snapshot is not None else '作者一覧はまだ確認できていません。').classes('pv-empty')
                for author in authors[:self._limit]:
                    with ui.row().classes('w-full items-center gap-2').props('data-testid=following-sync-row'):
                        ui.label(author.name or author.account or '名前未取得').classes('break-all')
                        ui.label('非公開' if author.restrict else '公開').classes('pv-subtitle')
            self._rows_signature = key
        self.more_button.set_visibility(len(authors) > self._limit)

    async def refresh(self, *, _during_sync=False):
        """Observe only the dedicated local DB; never verify identity or issue GET."""
        if not self._active or self._closed:
            return
        store, reader, account = self._adopt_context()
        self._render()
        if ((self._busy or self._reading) and not _during_sync) or store is None or account is None:
            return
        epoch = self._epoch
        self._read_generation += 1
        generation = self._read_generation
        self._reading += 1
        try:
            result = await asyncio.to_thread(store.snapshot, account)
            if self._current(epoch, store, reader, account) and generation == self._read_generation:
                self.snapshot = result
                self._render()
        except Exception:
            if self._current(epoch, store, reader, account) and generation == self._read_generation:
                self._message = '保存済みの一覧を読み込めませんでした。'
                self._message_is_error = True
                self._render()
        finally:
            self._reading -= 1

    def _run_sync(self, store, reader, account, revision, cancelled, progress=None):
        progress_lock = Lock()
        last_progress = time.monotonic()

        def report(event):
            nonlocal last_progress
            with progress_lock:
                last_progress = time.monotonic()
            if progress is not None:
                progress(event)

        def checkpoint():
            if cancelled():
                raise FollowingSyncCancelled()
            with progress_lock:
                if time.monotonic() - last_progress >= self.timeout:
                    raise FollowingSyncTimedOut()

        try:
            with (request_scope(checkpoint=checkpoint, allow_retry=False),
                  explicit_gate_wait(),
                  bookmark_page_scope(lambda: report('page'))):
                report('identity')
                checkpoint()
                primary = _primary_list_owner(reader, self.services)
                if primary is not None and reader._identity_snapshot()[0] is not None:
                    actual = reader.verify_identity()
                else:
                    actual = reader.require_identity()
                checkpoint()
                if type(actual) is not str or re.fullmatch(r'[1-9][0-9]{0,19}', actual) is None:
                    raise FollowingSyncError(stage='identity', error_type='InvalidPayload', category='other')
                if account is not None:
                    require_same_account(account, actual, error=FollowingSyncCancelled())
                with _reuse_list_identity(reader, self.services, actual, 'following',
                                          following_store=store) as lease:
                    options = {'_verify_list_owner': lease.verify_selection} if lease else {}
                    result = store.sync(_PinnedReader(reader, actual, checkpoint),
                        expected_revision=revision if actual == account else None,
                        cancelled=cancelled, timeout=self.timeout, progress=report, **options)
        except ReadDeadlineExceeded:
            logging.getLogger(__name__).warning('following sync stage=%s type=%s status=%s',
                                                'identity', 'ReadDeadlineExceeded', None)
            raise FollowingSyncTimedOut(stage='identity', error_type='ReadDeadlineExceeded', category='timeout') from None
        # The committed result is authoritative even if the view was dismissed.
        release = getattr(self.services, 'start_managed_scheduler_after_auth', None)
        if release is not None:
            release(result.account_id, store, reader=reader)
        return result

    def cancel_sync(self):
        if self._active and self._busy and self._cancel_event is not None:
            self._cancel_event.set()
            self._message = '同期を取り消しています…'
            self._message_is_error = False
            self._render()

    def _finish_worker(self, task, abandoned=False):
        if not task.cancelled():
            task.exception()
        if self._worker is not task:
            return
        self._worker = self._cancel_event = None
        self._busy = False
        if self._active and not self._closed:
            with self.client:
                if self._message == '前の同期の停止を待っています…':
                    self._message = ''
                if abandoned:
                    self._message = '処理は終了しました。保存済みの一覧を確認しています…'
                    self._message_is_error = False
                    self._initial_task = background_tasks.create(self.refresh(), name='following-local-after-cancel')
                self._render()

    async def sync_now(self):
        if not self._active or self._closed or self._busy:
            return False
        store, reader, account = self._adopt_context()
        if not self._can_get(store, reader):
            self._message = 'この起動ではPixivから同期できません。接続と保存先の設定を確認してください。'
            self._message_is_error = True
            self._render()
            return False
        epoch = self._epoch
        revision = (self.snapshot.revision if self.snapshot is not None
                    and self.snapshot.account_id == account else None)
        event = Event()
        self._cancel_event = event
        self._busy = True
        self._read_generation += 1
        self._message = 'Pixivから同期中…'
        self._message_is_error = False
        self._render()

        def cancelled():
            return (event.is_set() or not self._current(epoch, store, reader)
                or not self._can_get(store, reader)
                or (account is not None and self._cached_account(reader) != account))

        loop = asyncio.get_running_loop()
        activity = asyncio.Event()
        activity_lock = Lock()
        last_progress = time.monotonic()
        current_stage = 'identity'
        pages_completed = 0

        def progress(stage_event):
            nonlocal last_progress, current_stage, pages_completed
            with activity_lock:
                if stage_event == 'page':
                    pages_completed += 1
                    last_progress = time.monotonic()
                elif stage_event != current_stage:
                    current_stage = stage_event
                    last_progress = time.monotonic()
                stage_snapshot = current_stage
                page_count = pages_completed

            def apply():
                if self._current(epoch, store, reader) and self._busy and not event.is_set():
                    label = _SYNC_STAGE_LABELS.get(stage_snapshot, '処理中')
                    suffix = f'（{page_count}頁取得）' if stage_snapshot == 'following' and page_count else ''
                    self._message = f'Pixivから同期中：{label}{suffix}'
                    self._message_is_error = False
                    self._render()

            try:
                loop.call_soon_threadsafe(apply)
                loop.call_soon_threadsafe(activity.set)
            except RuntimeError:
                if not loop.is_closed():
                    raise

        task = asyncio.create_task(asyncio.to_thread(
            self._run_sync, store, reader, account, revision, cancelled, progress))
        self._worker = task
        activity_waiter = asyncio.create_task(activity.wait())
        abandoned = False
        message = None
        message_is_error = True
        try:
            while True:
                with activity_lock:
                    remaining = max(0.0, self.timeout - (time.monotonic() - last_progress))
                done, _ = await asyncio.wait((task, activity_waiter), timeout=remaining,
                                             return_when=asyncio.FIRST_COMPLETED)
                if task in done:
                    break
                if activity_waiter in done:
                    activity.clear()
                    activity_waiter = asyncio.create_task(activity.wait())
                    continue
                with activity_lock:
                    if time.monotonic() - last_progress < self.timeout:
                        continue
                break
            if task not in done:
                event.set()
                with activity_lock:
                    stalled_stage = current_stage
                logging.getLogger(__name__).warning('following sync stage=%s type=%s status=%s',
                                                    stalled_stage, 'TimeoutError', None)
                message = _sync_failure_message(
                    FollowingSyncTimedOut(stage=stalled_stage, error_type='TimeoutError', category='timeout'),
                    stalled_stage, snapshot=self.snapshot)
                return False
            result = await asyncio.shield(task)
            if not self._current(epoch, store, reader, result.account_id):
                return False
            self._adopt_context()
            self.snapshot = result
            self._read_generation += 1
            prefix = '取消前に同期が完了しました' if event.is_set() else '同期完了'
            self._message = f'{prefix}（{len(result.following)}人の作者）'
            self._message_is_error = False
            self._render()
            return True
        except asyncio.CancelledError:
            abandoned = True
            event.set()
            raise
        except FollowingSyncConflict:
            message = '別の画面で一覧が更新されました。この同期は保存していません。'
        except FollowingSyncCancelled:
            message = '同期を取消しました。保存済みの一覧と最終同期日時は保持されています。'
            message_is_error = False
        except FollowingSyncTimedOut as error:
            with activity_lock:
                stalled_stage = current_stage
            message = _sync_failure_message(error, stalled_stage, snapshot=self.snapshot)
        except Exception as error:
            with activity_lock:
                stalled_stage = current_stage
            if not isinstance(error, FollowingSyncError):
                logging.getLogger(__name__).warning('following sync stage=%s type=%s status=%s',
                                                    stalled_stage, type(error).__name__, None)
            message = _sync_failure_message(error, stalled_stage, snapshot=self.snapshot)
        finally:
            activity_waiter.cancel()
            try:
                if message is not None and self._current(epoch, store, reader):
                    await self.refresh(_during_sync=True)
                    if self._current(epoch, store, reader):
                        self._message = message
                        self._message_is_error = message_is_error
                        self._render()
            finally:
                if task.done():
                    self._finish_worker(task, abandoned)
                else:
                    task.add_done_callback(lambda done: self._finish_worker(done, abandoned))
        return False

    def deactivate(self):
        self._epoch += 1
        self._read_generation += 1
        self._active = False
        self._timer.active = False
        if self._cancel_event is not None:
            self._cancel_event.set()

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.deactivate()
        self._timer.cancel()
