"""After a confirmed Cookie: account-switch confirmation and the 24 hour auto sync.

Restores the original gui.py check_login_status tail (6274-6330) and
trigger_auto_sync / run_auto_sync_thread (6187-6209):

* A different account than the one last synced asks first. Nothing is deleted
  or fetched until the user confirms; Cancel only remembers the declined ID in
  memory (like the original ``_account_switch_declined_uid``).
* The same (or first) account syncs public and private following when more than
  24 hours have passed since the last sync (the sync timestamp is stored with
  the account's following data; an absent date means "sync").

Ordinary Native startup uses the exact reader proven by the header. Other
entry paths keep their separate stop-gated reader, so the stop fence applies
exactly as for the manual "取得・更新". A bare binding has no such path and sends
nothing. Cookie values are never read here.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Event

from .account_scope import AccountScope, ConfirmedFollowingSwitch, require_same_account
from .following_sync import FollowingSyncCancelled, FollowingSyncError

NOTICE_SWITCH_CONFIRMED = '別アカウント(ID: {uid})のCookieを読み込みました。旧フォロー中データを削除・再取得します。'
NOTICE_SWITCH_CANCELLED = '別アカウントのCookieを検出しましたが、フォロー一覧の削除をキャンセルしました。'
NOTICE_SYNC_DONE = '起動時自動同期完了 ({count}人の作者)'
NOTICE_SYNC_FAILED = '自動同期失敗: 保存済みの一覧は保持されています。'
NOTICE_SWITCH_NOT_STARTED = '別アカウントへの切り替えを始められませんでした（取得停止中など）。旧フォロー中データは削除していません。'
NOTICE_SWITCH_FETCH_FAILED = '自動同期失敗: 旧フォロー中データは削除済みです。取得できるようになってから、もう一度同期してください。'
NOTICE_SYNC_RUNNING = '同期中です。完了してからもう一度お試しください。'
SYNC_INTERVAL_SECONDS = 24 * 3600


@dataclass(frozen=True)
class AccountSwitchRequest:
    new_account: str
    old_account: str


class _PinnedReader:
    """Abort the run if the signed-in account changes while it is running."""

    def __init__(self, reader, account):
        self.reader, self.account = reader, account

    def require_identity(self):
        value = self.reader.require_identity()
        if str(value) != self.account:
            raise FollowingSyncCancelled()
        return self.account

    def get_following_users_detailed(self, account_id, rest_type='show'):
        return self.reader.get_following_users_detailed(account_id, rest_type)


def sync_is_due(last_synced_at, *, now=None):
    """Original rule: strictly more than 24 h; an absent/unreadable date syncs."""
    if not last_synced_at:
        return True
    try:
        stamp = datetime.fromisoformat(last_synced_at)
        current = datetime.now(stamp.tzinfo) if now is None else now
        return (current - stamp).total_seconds() > SYNC_INTERVAL_SECONDS
    except Exception:
        return True


class AccountFollowup:
    def __init__(self, binding):
        self.binding = binding
        self.store_provider = None       # callable -> FollowingSyncStore | None
        self.reader_factory = None       # test/override: callable(cookie_file) -> reader
        self.admission_provider = None   # callable -> shared request pacing (RequestAdmission)
        self.auto_sync_enabled = lambda: True
        self.on_following_ready = None   # (account, store) -> whether the timer was released
        # The shared GET fence admits one request at a time. Another request in
        # flight (for instance the first ranking fetch) surfaces as a failed
        # attempt; the transactional sync is simply tried again a little later.
        self.busy_retry_delay = 10.0
        self.busy_retries = 2
        self.pending = None
        self._declined = None
        self._listeners = []
        self._running = False

    # -- events (shell subscribes; payloads never carry credentials) --------

    def subscribe(self, listener):
        self._listeners.append(listener)

        def unsubscribe():
            if listener in self._listeners:
                self._listeners.remove(listener)
        return unsubscribe

    def _emit(self, kind, payload=None):
        for listener in tuple(self._listeners):
            try:
                listener(kind, payload or {})
            except Exception:
                if listener in self._listeners:
                    self._listeners.remove(listener)

    def _notice(self, text, level='info'):
        self._emit('notice', {'text': text, 'type': level})

    def _store(self):
        provider = self.store_provider
        try:
            return provider() if provider is not None else None
        except Exception:
            return None

    # -- entry point ---------------------------------------------------------

    def _can_auto_sync(self):
        return not getattr(self.binding, 'automatic_requests_deferred', False) and self.auto_sync_enabled()

    async def after_confirmed(self, account, *, sync=True, reader_ready=False, startup_pin=None):
        """Called with the verified account ID after a startup/saved/received check."""
        if self.binding._closed or getattr(self.binding, 'automatic_requests_deferred', False):
            return
        store = self._store()
        if store is None:
            return
        try:
            old = await asyncio.to_thread(store.last_synced_account)
            if old is not None and old != account:
                if self._declined == account:
                    return
                if self.pending is not None and self.pending.new_account == account:
                    return
                self._close_dialog()
                self.pending = AccountSwitchRequest(account, old)
                self._emit('account_switch', {'new_account': account, 'old_account': old})
                return
            if not sync or not self.auto_sync_enabled():
                if (sync or reader_ready) and old == account:
                    await self._signal_following_ready(account, store)
                return
        except Exception:
            return
        # Reserve before reading the timestamp. A late snapshot must not
        # start a second sync after a newer snapshot has already committed.
        if self._running:
            return
        self._running = True
        try:
            try:
                snapshot = await asyncio.to_thread(store.snapshot, account)
            except Exception:
                return
            if not self.binding._closed and self._can_auto_sync() and sync_is_due(snapshot.last_synced_at):
                from .shared_events import emit_shared
                emit_shared(getattr(self, '_shared_event_services', None), '起動時フォローリスト自動同期を開始します...', level='info')
                await self._sync(account, store, automatic=True, startup_pin=startup_pin)
        finally:
            self._running = False
        await self._signal_following_ready(account, store)

    async def _signal_following_ready(self, account, store):
        callback = self.on_following_ready
        if callback is None or self.binding._closed or getattr(self.binding, 'automatic_requests_deferred', False):
            return
        if await asyncio.to_thread(callback, account, store):
            self.on_following_ready = None

    def _close_dialog(self):
        if self.pending is not None:
            self.pending = None
            self._emit('account_switch_closed')

    def cancel_account_switch(self):
        if self.pending is None:
            return
        self._declined = self.pending.new_account
        self._close_dialog()
        self._notice(NOTICE_SWITCH_CANCELLED)

    async def confirm_account_switch(self):
        request = self.pending
        store = self._store()
        if request is None or store is None or self.binding._closed:
            return
        if self._running:
            self._notice(NOTICE_SYNC_RUNNING, 'warning')   # the dialog stays open
            return
        self._running = True
        self._close_dialog()
        # 元と同じく「削除してから取得」。ただし取得停止ゲートが閉じているときは、
        # 先に読み取り手段を開いて確かめ、何も削除せずに終える（新旧とも 0 件にしない）。
        reader = await self._open_gated_reader()
        if reader is None:
            self._running = False
            self._notice(NOTICE_SWITCH_NOT_STARTED, 'warning')
            return
        def clear_confirmed_account():
            require_same_account(request.new_account, reader.require_identity())
            scope = ConfirmedFollowingSwitch(request.old_account, AccountScope(request.new_account, reader))
            store.clear_account(request.old_account, scope=scope)

        try:
            await asyncio.to_thread(clear_confirmed_account)
        except Exception:
            self._running = False
            self._close_reader(reader)
            self._notice(NOTICE_SWITCH_NOT_STARTED, 'warning')
            return
        self._notice(NOTICE_SWITCH_CONFIRMED.format(uid=request.new_account), 'warning')
        await self._sync(request.new_account, store, failed_notice=NOTICE_SWITCH_FETCH_FAILED,
                         first_reader=reader)
        await self._signal_following_ready(request.new_account, store)

    # -- sync ------------------------------------------------------------------

    async def _open_gated_reader(self):
        """The stop-gated reader, or None when the gate is closed. No request is sent."""
        cookie = self.binding._configured_cookie()
        if cookie is None or self.binding._closed:
            return None
        try:
            return await asyncio.to_thread(self._open_reader, cookie)
        except Exception:
            return None

    @staticmethod
    def _close_reader(reader):
        try:
            reader.close()
        except Exception:
            pass

    async def _sync(self, account, store, failed_notice=NOTICE_SYNC_FAILED, first_reader=None, *,
                    automatic=False, startup_pin=None):
        """``_running`` is already set by the caller; always cleared here."""
        from .managed_network_stop_gate import ManagedNetworkGateBusy
        try:
            for attempt in range(self.busy_retries + 1):
                if automatic and not self._can_auto_sync():
                    return
                try:
                    reader, first_reader = first_reader, None
                    if startup_pin is None:
                        count = await self._attempt(account, store, reader, automatic=automatic)
                    else:
                        count = await self._attempt_startup(account, store, startup_pin)
                except (ManagedNetworkGateBusy, FollowingSyncError) as error:
                    transient = (isinstance(error, ManagedNetworkGateBusy)
                                 or type(error) is FollowingSyncError)
                    if transient and attempt < self.busy_retries and not self.binding._closed:
                        await asyncio.sleep(self.busy_retry_delay)
                        continue
                    raise
                if count is not None:
                    from .shared_events import emit_shared
                    emit_shared(getattr(self, '_shared_event_services', None), NOTICE_SYNC_DONE.format(count=count), level='success')
                    self._notice(NOTICE_SYNC_DONE.format(count=count), 'positive')
                elif not self.binding._closed:
                    from .shared_events import emit_shared
                    emit_shared(getattr(self, '_shared_event_services', None), 'フォローリスト自動同期を開始できませんでした。')
                return
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if not self.binding._closed and (not automatic or self.auto_sync_enabled()):
                from .managed_network_stop_gate import ManagedNetworkStopped, ManagedNetworkGateStorageError
                from .shared_events import emit_shared
                if isinstance(error, (ManagedNetworkStopped, ManagedNetworkGateStorageError, FollowingSyncCancelled)):
                    emit_shared(getattr(self, '_shared_event_services', None), 'フォローリスト自動同期は停止しました。')
                else:
                    emit_shared(getattr(self, '_shared_event_services', None), 'フォローリスト自動同期に失敗しました。', level='error')
                self._notice(failed_notice, 'negative')
        finally:
            self._running = False

    async def _attempt_startup(self, account, store, pin):
        from .pixiv_read_client import _reuse_list_identity
        from .request_policy import request_scope

        owner, _proof = pin
        services, reader = owner[:2]

        def cancelled():
            return self.binding._closed or not self._can_auto_sync()

        def checkpoint():
            if cancelled():
                raise FollowingSyncCancelled()

        def run():
            # The services map owns the primary reader, not this sync.
            with (request_scope(checkpoint=checkpoint, allow_retry=False),
                  _reuse_list_identity(reader, services, account, 'following',
                                       startup_pin=pin, following_store=store) as lease):
                return store.sync(_PinnedReader(reader, account), cancelled=cancelled,
                                  timeout=120, _verify_list_owner=lease.verify_selection)

        return len((await asyncio.to_thread(run)).following)

    async def _attempt(self, account, store, reader=None, *, automatic=False):
        """One gated run; the saved list changes only when the whole fetch succeeded."""
        cookie = self.binding._configured_cookie()
        if cookie is None or self.binding._closed:
            if reader is not None:
                self._close_reader(reader)
            return None
        key = Event()
        try:
            if reader is None:
                from .request_policy import request_scope

                def check_current():
                    if self.binding._closed or (automatic and not self._can_auto_sync()):
                        raise FollowingSyncCancelled()

                def open_reader():
                    with request_scope(checkpoint=check_current, wait_for_local_read_gate=True):
                        check_current()
                        return self._open_reader(cookie)

                reader = await asyncio.to_thread(open_reader)
            if reader is None:
                return None  # no stop-gated path here: no request is made
            with self.binding._reader_lock:
                self.binding._requests[key] = reader
            result = await asyncio.to_thread(
                store.sync, _PinnedReader(reader, account),
                cancelled=lambda: self.binding._closed or (automatic and not self._can_auto_sync()),
                timeout=120)
            return len(result.following)
        finally:
            with self.binding._reader_lock:
                self.binding._requests.pop(key, None)
            if reader is not None:
                try:
                    reader.close()
                except Exception:
                    pass

    def _open_reader(self, cookie_file):
        """A per-run reader on the same stop-gated path as the header check."""
        binding = self.binding
        if self.reader_factory is not None:
            return self.reader_factory(cookie_file)
        if not binding.auth_stop_required:
            return None
        scope = binding.managed_network_stop_scope
        if scope is None:
            return None
        from .managed_network_stop_profile_scope import _require_native_stop_owner
        from .request_policy import check_read_gate, request_gate_preflight

        shared = binding.shared_network_stop_scope
        with request_gate_preflight(binding.auth_retry_policy, (scope.gate, shared.gate if shared else None),
                                    checks_selection=binding.auth_shared_stop_required):
            _require_native_stop_owner(scope.root, scope.profile_identity)
            check_read_gate(scope.require_allowed)
            if binding.auth_shared_stop_required:
                if shared is None:
                    return None
                check_read_gate(shared.require_allowed)
                from .managed_network_stop_shared_transport import create_shared_profile_reader
                reader = create_shared_profile_reader(
                    scope, cookie_file, shared.gate, shared_owner_check=shared._check_owner)
            else:
                from .managed_network_stop_reader import create_exact_managed_read_client
                reader = create_exact_managed_read_client(cookie_file, scope.gate)
        reader.set_retry_policy(binding.auth_retry_policy)
        self._pace(reader)
        return reader

    def _pace(self, reader):
        """Same request pacing as the application's other readers (avoids a 429 stop)."""
        try:
            admission = self.admission_provider() if self.admission_provider is not None else None
        except Exception:
            admission = None
        configure = getattr(reader, 'set_request_admission', None)
        if admission is not None and callable(configure):
            configure(admission)

    def close(self):
        self.pending = None
