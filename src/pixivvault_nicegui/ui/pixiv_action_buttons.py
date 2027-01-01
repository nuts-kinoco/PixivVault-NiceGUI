"""Explicit Pixiv actions bound to the displayed work and this client.

Rendering/polling reads only app-owned cached state. Browser events carry an
opaque render token; an old card/page/account never authorizes a new target.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import re
from uuid import uuid4
from weakref import WeakKeyDictionary

from nicegui import ui

from .view_lifetime import register_view_cleanup
from ..pixiv_actions import ActionBusy, ActionError, ActionNeedsReconciliation
from ..pixiv_write_client import WriteIntent
from .pixiv_action_request import PixivActionRequest, observed_state_message, pixiv_action_failure_message, pixiv_action_services

_HUBS = WeakKeyDictionary()
_UNKNOWN = object()
_RESULT_LABELS = {'bookmark': 'ブクマ結果を確認', 'follow': 'フォロー結果を確認'}
_ACTION_TIPS = {
    'bookmark_add': '表示中の作品をPixivでブックマークします',
    'bookmark_delete': '表示中の作品のブックマークを解除します',
    'follow': '表示中の作者をPixivでフォローします',
    'unfollow': '表示中の作者のフォローを解除します',
    'observe_bookmark': 'Pixivで現在の状態を確認し、未登録ならブックマークします',
    'observe_follow': 'Pixivで現在の状態を確認し、未フォローならフォローします',
}


def _id(value):
    return type(value) is str and re.fullmatch(r'[1-9][0-9]{0,19}', value) is not None


def pixiv_actions_unavailable_reason(services) -> str:
    """pixiv_actions が利用できない理由を画面表示用の日本語で返す。"""
    if getattr(services, 'closing', False):
        return '終了処理中のため操作できません。'
    mode = getattr(services, 'pixiv_actions_mode', 'readonly')
    if mode == 'readonly':
        return '読取専用起動のため押せません。通常のプロファイルで起動してください。'
    preferences = getattr(services, 'preferences', None)
    if mode == 'preferences' and preferences is not None:
        try:
            if preferences.get_setting('pixiv_actions_enabled', '1') != '1':
                return '設定「Pixiv操作（ブクマ・フォロー）」がオフです。オンにすると操作できます。'
        except Exception:
            pass
    from ..pixiv_read_client import LivePixivReadClient
    live_client = getattr(services, 'live_client', None)
    if not isinstance(live_client, LivePixivReadClient):
        return 'PixivのCookieを読み込めません。設定でログイン済みのCookieを選んでください。'
    if mode == 'preferences' and getattr(services, 'pixiv_actions', None) is None:
        return 'Pixiv操作の準備ができていないため押せません。'
    return '現在はPixiv操作（ブクマ・フォロー）を利用できません。'


@dataclass(frozen=True)
class _Selection:
    token: str
    epoch: int
    account: str | None
    action: str
    target: str
    work_kind: str
    author: str
    author_name: str
    prior_intent: WriteIntent | None = None


class _ClientActions:
    def __init__(self, services, client):
        self.services = services
        self.actions = getattr(services, 'pixiv_actions', None)
        self.client = client
        self.bindings = set()
        self.closed = False
        # Shelf contents can be cleared/rebuilt while this client-wide hub
        # survives. Its timer belongs to the client layout, never a card slot.
        self.timer = None
        self._sync_timer()
        register_view_cleanup(client, self.close)

    def _sync_timer(self):
        if self.closed:
            return
        self.actions = getattr(self.services, 'pixiv_actions', None)
        if self.actions is not None:
            if self.timer is None:
                with self.client.layout:
                    self.timer = ui.timer(.5, self.refresh, active=False)
            if self.bindings:
                self.timer.activate()
            else:
                self.timer.deactivate()
        elif self.timer is not None:
            self.timer.deactivate()

    def refresh(self):
        if not self.closed:
            try:
                self._sync_timer()
            except Exception:
                pass
            for binding in tuple(self.bindings):
                try:
                    binding.refresh()
                except Exception:
                    pass

    def add(self, binding):
        self.bindings.add(binding)
        self._sync_timer()

    def remove(self, binding):
        self.bindings.discard(binding)
        if not self.bindings and self.timer is not None:
            self.timer.deactivate()

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.timer is not None:
            self.timer.deactivate()
            self.timer.cancel()
        for binding in tuple(self.bindings):
            binding.close()
        self.bindings.clear()
        hubs = _HUBS.get(self.client)
        if hubs is not None:
            hubs.pop(id(self.services), None)
            if not hubs:
                _HUBS.pop(self.client, None)
        # The app owns in-flight results, writer, reader and following store.


def _client_hub(services, client):
    services = pixiv_action_services(services)
    hubs = _HUBS.setdefault(client, {})
    key = id(services)
    hub = hubs.get(key)
    if hub is None or hub.closed:
        hub = _ClientActions(services, client)
        hubs[key] = hub
    return hub


def close_client_pixiv_actions(services, client):
    hubs = _HUBS.get(client)
    hub = hubs.get(id(pixiv_action_services(services))) if hubs is not None else None
    if hub is not None:
        hub.close()


def refresh_client_pixiv_actions(services, client=None):
    """Refresh PixivActionButtons bound to *services* immediately after preference changes."""
    key = id(pixiv_action_services(services))
    if client is not None:
        hubs = _HUBS.get(client)
        hub = hubs.get(key) if hubs is not None else None
        if hub is not None and not hub.closed:
            hub.refresh()
        return
    for hubs in tuple(_HUBS.values()):
        hub = hubs.get(key)
        if hub is not None and not hub.closed:
            hub.refresh()


class PixivActionButtons:
    """Reusable viewer/card controls borrowing one app-wide coordinator."""
    bookmark_add_icon = 'favorite_border'
    bookmark_remove_icon = 'favorite'

    def __init__(self, services, *, bookmark_button=None, follow_button=None,
                 notice=None, prefix='pixiv-action'):
        services = pixiv_action_services(services)
        self.services = services
        self.client = ui.context.client
        self.actions = getattr(services, 'pixiv_actions', None)
        self.hub = _client_hub(services, self.client)
        self.bookmark = bookmark_button if bookmark_button is not None else ui.button(
            'ブクマ', icon=self.bookmark_add_icon, color=None).props('flat dense no-caps')
        self.follow = follow_button if follow_button is not None else ui.button(
            'フォロー', icon='person_add', color=None).props('flat dense no-caps')
        self.notice = notice if notice is not None else ui.label().classes('pv-subtitle')
        self.bookmark.props(f'data-testid={prefix}-bookmark')
        self.follow.props(f'data-testid={prefix}-follow')
        self.notice.props(f'role=status aria-live=polite data-testid={prefix}-status')
        self.notice.set_visibility(False)
        self._closed = False
        self._epoch = 0
        self._target = None
        self._current = lambda: False
        self._busy = None
        self._selections = {}
        self._signatures = {}
        self._last_account = _UNKNOWN
        self._confirm_unknown = False
        self._following_key = None
        self._following_snapshot = None
        self._tooltips = {}
        for kind, button in (('bookmark', self.bookmark), ('follow', self.follow)):
            existing = next((c for c in button.default_slot.children if isinstance(c, ui.tooltip)), None)
            if existing is None:
                with button:
                    existing = ui.tooltip('')
            self._tooltips[kind] = existing
        for kind, button, handler in (
                ('bookmark', self.bookmark, self._bookmark_clicked),
                ('follow', self.follow, self._follow_clicked)):
            button.on('click', handler, js_handler=f"""event => {{
                const button = document.getElementById('{button.html_id}');
                if (button) emit(button.dataset.actionToken);
            }}""")
        if self.hub is not None:
            self.hub.add(self)
        self.refresh()

    def bind(self, work_id, author_id, *, author_name='', work_kind='illust', is_current=None,
             confirm_unknown=False):
        self._epoch += 1
        self._target = (work_id, author_id, author_name, work_kind)
        self._confirm_unknown = confirm_unknown
        self._current = is_current if is_current is not None else lambda: True
        self._selections.clear()
        self._signatures.clear()
        self._message('')
        self.refresh()

    def clear(self):
        self._epoch += 1
        self._target = None
        self._selections.clear()
        self._signatures.clear()
        if not self._closed:
            self._message('')
            self.refresh()

    def _visible(self, epoch=None):
        return bool(not self._closed and self._target is not None
                    and not getattr(self.services, 'closing', False)
                    and getattr(self.services, 'pixiv_actions', None) is self.actions
                    and (epoch is None or self._epoch == epoch)
                    and self._current())

    def _message(self, message):
        if self._closed:
            return
        self.notice.set_text(message)
        self.notice.set_visibility(bool(message))

    def _safe_message(self, message):
        try:
            self._message(message)
        except Exception:
            pass

    def _synced_state(self, account, kind, target):
        if not account:
            return None
        if kind != 'user':
            lookup = getattr(self.services, 'viewer_bookmark_state', None)
            return lookup(account, kind, target) if callable(lookup) else None
        store = getattr(self.services, 'following_sync', None)
        if store is None:
            return None
        from ..account_followup import sync_is_due
        key = (self.actions, store, account, self._epoch)
        if key != self._following_key:
            self._following_key = key
            self._following_snapshot = None

            async def load():
                try:
                    snapshot = await asyncio.to_thread(store.snapshot, account)
                except Exception:
                    return
                if self._visible(key[-1]) and self._following_key == key:
                    self._following_snapshot = snapshot
                    self.refresh()

            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                self._following_key = None
            else:
                loop.create_task(load())
        snapshot = self._following_snapshot
        if (snapshot is not None and snapshot.account_id == account
                and not sync_is_due(snapshot.last_synced_at)):
            return any(row.user_id == target for row in snapshot.authors)
        return None

    def refresh(self):
        if self._closed:
            return
        self.actions = getattr(self.services, 'pixiv_actions', None)
        account = self.actions.cached_verified_account_id if self.actions is not None else None
        if self._last_account is not _UNKNOWN and account != self._last_account:
            self._following_key = None
            self._following_snapshot = None
            if self._last_account is not None:
                self._message('')
        self._last_account = account
        target = self._target
        valid = self.actions is not None and self._visible()
        for kind, button in (('bookmark', self.bookmark), ('follow', self.follow)):
            label = 'ブクマ' if kind == 'bookmark' else 'フォロー'
            observed = None
            selection = None
            enabled = False
            state = None
            disabled_reason = ''
            if valid and target is not None:
                work_id, author_id, author_name, work_kind = target
                metadata_ok = (_id(author_id) and (kind == 'follow'
                               or (_id(work_id) and work_kind in ('illust', 'novel'))))
                if metadata_ok:
                    entity_kind = 'user' if kind == 'follow' else work_kind
                    target_id = author_id if kind == 'follow' else work_id
                    state = self.actions.state(account, entity_kind, target_id) if account else None
                    pending = bool(state and state.pending)
                    unknown = bool(state and state.unknown)
                    observed = state.observed if state is not None else None
                    if self._confirm_unknown and observed is None and not unknown:
                        observed = self._synced_state(account, entity_kind, target_id)
                    prior = None
                    if unknown:
                        outcome = self.actions.result(state.operation_id)
                        if (outcome is not None and outcome.intent.account_id == account
                                and outcome.intent.target_id == target_id):
                            prior = outcome.intent
                        label = _RESULT_LABELS[kind]
                        action = 'reconcile'
                    elif self._confirm_unknown and observed is None:
                        action = 'observe_bookmark' if kind == 'bookmark' else 'observe_follow'
                    elif kind == 'bookmark':
                        label = 'ブクマ解除' if observed is True else 'ブクマ'
                        action = 'bookmark_delete' if observed is True else 'bookmark_add'
                    else:
                        label = 'フォロー解除' if observed is True else 'フォロー'
                        action = 'unfollow' if observed is True else 'follow'
                    if pending or self._busy == kind:
                        label = '確認中…' if pending and unknown else '処理中…'
                    enabled = (not pending and self._busy is None
                               and (not unknown or prior is not None))
                    if not enabled:
                        if pending or self._busy is not None:
                            disabled_reason = '処理中です。完了をお待ちください。'
                        elif unknown and prior is None:
                            disabled_reason = '先の送信結果が未確認です。Pixivで対象の状態を確認してください。'
                    signature = (self._epoch, getattr(self.services, 'pixiv_actions_revision', None),
                                 account, action, target_id, work_kind,
                                 author_id, author_name, state, enabled)
                    if signature == self._signatures.get(kind):
                        selection = self._selections.get(kind)
                    else:
                        intent_kind = work_kind if kind == 'bookmark' else 'illust'
                        selection = _Selection(uuid4().hex, self._epoch, account, action,
                            target_id, intent_kind, author_id, author_name, prior)
                        self._signatures[kind] = signature
                else:
                    if kind == 'bookmark' and not _id(work_id):
                        disabled_reason = '作品IDが不明です。作品一覧から開き直してください。'
                    elif not _id(author_id):
                        disabled_reason = '作者IDが不明です。作者が確認できる作品一覧から開き直してください。'
                    else:
                        disabled_reason = 'この作品種別では操作できません。'
            else:
                if self.actions is None:
                    disabled_reason = pixiv_actions_unavailable_reason(self.services)
                elif target is None:
                    disabled_reason = '作品または作者を表示すると押せます。'
                elif getattr(self.services, 'closing', False):
                    disabled_reason = '終了処理中のため操作できません。'
                else:
                    disabled_reason = '認証済みアカウントの一致を確認できないため押せません。'
            if selection is None:
                self._selections.pop(kind, None)
                self._signatures.pop(kind, None)
                token = ''
            else:
                self._selections[kind] = selection
                token = selection.token
            # Avoid sending identical element updates on the periodic poll.
            if button.text != label:
                button.set_text(label)
            if kind == 'bookmark':
                icon = self.bookmark_remove_icon if observed is True else self.bookmark_add_icon
                if button.props.get('icon') != icon:
                    button.props(f'icon={icon}')
            if button.enabled != enabled:
                button.set_enabled(enabled)
            changed = False
            if button.props.get('data-action-token') != token:
                button.props['data-action-token'] = token
                changed = True
            if enabled:
                if 'data-disabled-reason' in button.props:
                    button.props.pop('data-disabled-reason', None)
                    changed = True
                if 'title' in button.props:
                    button.props.pop('title', None)
                    changed = True
                if selection.action == 'reconcile':
                    operation = 'ブックマーク' if kind == 'bookmark' else 'フォロー'
                    tip_text = f'再送せずにPixivで{operation}結果を確認します'
                else:
                    tip_text = _ACTION_TIPS[selection.action]
            else:
                if button.props.get('data-disabled-reason') != disabled_reason:
                    button.props['data-disabled-reason'] = disabled_reason
                    changed = True
                if button.props.get('title') != disabled_reason:
                    button.props['title'] = disabled_reason
                    changed = True
                tip_text = disabled_reason
            tip = self._tooltips.get(kind)
            if tip is not None and tip.text != tip_text:
                tip.set_text(tip_text)
            if changed:
                button.update()

    async def _bookmark_clicked(self, event):
        return await self.click('bookmark', event.args)

    async def _follow_clicked(self, event):
        return await self.click('follow', event.args)

    async def click(self, kind, token):
        self.refresh()
        actions = self.actions
        selection = self._selections.get(kind)
        button = self.bookmark if kind == 'bookmark' else self.follow
        if (actions is None or type(token) is not str or selection is None or token != selection.token
                or not button.enabled or not self._visible(selection.epoch) or self._busy is not None):
            return False

        request = PixivActionRequest(self.services, lambda: self._visible(selection.epoch))
        if request.actions is not actions or request.account != selection.account:
            return False
        cancelled = request.cancelled

        self._busy = kind
        try:
            self._message('Pixivの状態を確認しています…')
            self.hub.refresh()
            observing = selection.action.startswith('observe_')
            if observing:
                from ..premium_read import VaultError, require_own_read_safe
                try:
                    await asyncio.to_thread(require_own_read_safe,
                                            getattr(self.services, 'external_vault', None))
                except VaultError as error:
                    from ..premium_read import unavailable_message
                    if not cancelled():
                        self._message(unavailable_message(error.code) or '本人の状態を確認できません。')
                    return False
            account = await request.verify_account()
            if observing:
                intent = WriteIntent(uuid4().hex, account, selection.target,
                    'bookmark_add' if kind == 'bookmark' else 'follow',
                    selection.work_kind, selection.author, 0)
                outcome = await actions.observe(intent, cancelled=cancelled)
                if outcome.status != 'observed' or type(outcome.remote_state) is not bool:
                    if not cancelled():
                        self._message(pixiv_action_failure_message(outcome, '本人の状態を確認できません。'))
                    return False
                if outcome.remote_state is False and not cancelled():
                    outcome = await request.submit(intent, author_name=selection.author_name)
            elif selection.prior_intent is not None:
                outcome = await request.submit(selection.prior_intent,
                    author_name=selection.author_name, reconcile=True)
            else:
                intent = WriteIntent(uuid4().hex, account, selection.target, selection.action,
                    selection.work_kind, selection.author, 0)
                outcome = await request.submit(intent, author_name=selection.author_name)
            if not cancelled():
                messages = {
                    'confirmed': 'Pixivへの変更を確認しました。',
                    'already': 'Pixivでは既にこの状態でした。',
                    'observed': observed_state_message(kind, outcome),
                    'indeterminate': '送信結果を確認できません。',
                    'rejected': '変更できませんでした。状態や接続を確認してから再操作できます。',
                    'cancelled': '送信前に操作を取り消しました。',
                }
                message = messages.get(outcome.status, '結果を確認できませんでした。')
                if (kind == 'follow' and outcome.status in ('confirmed', 'already')
                        and type(getattr(outcome, 'remote_state', None)) is bool):
                    message += ' ' + observed_state_message(kind, outcome)
                if (outcome.status == 'indeterminate' and kind == 'follow'
                        and type(outcome.remote_state) is bool):
                    current = 'フォロー中' if outcome.remote_state else '未フォロー'
                    message = f'Pixivの現在の状態は「{current}」です。送信結果は未確定です。'
                if outcome.local_warning:
                    message += ' ローカルのフォロー記録は更新できませんでした。設定からフォローを同期してください。'
                if outcome.status in ('rejected', 'indeterminate'):
                    message = pixiv_action_failure_message(outcome, message)
                if outcome.status == 'indeterminate':
                    message += f'「{_RESULT_LABELS[kind]}」を押してください。'
                self._message(message)
            return outcome.status in ('confirmed', 'already', 'observed')
        except ActionNeedsReconciliation:
            if not cancelled():
                self._safe_message(f'先の送信結果が未確認です。「{_RESULT_LABELS[kind]}」を押してください。')
            return False
        except ActionBusy:
            if not cancelled():
                self._safe_message('この対象は別の画面で処理中です。完了を待ってください。')
            return False
        except ActionError as error:
            if not cancelled():
                self._safe_message(pixiv_action_failure_message(
                    error, '認証または接続を確認できませんでした。再操作できます。'))
            return False
        except Exception:
            if not cancelled():
                self._safe_message('変更結果を確認できませんでした。状態を確認してください。')
            return False
        finally:
            self._busy = None
            if self.hub is not None:
                self.hub.refresh()

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._epoch += 1
        self._target = None
        self._selections.clear()
        if self.hub is not None:
            self.hub.remove(self)
