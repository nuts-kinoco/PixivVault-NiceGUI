"""右クリックメニューから使う、明示操作だけの Pixiv 書き込み・保存キュー積み込み。

どれもユーザーがメニュー項目を押した 1 回につき 1 件だけ動く。Pixiv への書き込みは
既存の ApplicationServices.pixiv_actions（検証済みアカウント・取得停止ゲート・状態台帳）を
そのまま通し、ここでは追加の通信経路を作らない。「ブックマークする」は追加専用で、
既に登録済みなら何も送らない（解除はビューアのブクマ導線だけ）。
"""
from __future__ import annotations

import re
from collections.abc import Callable
from uuid import uuid4

from .artwork_status import DETAIL_UNCONFIRMED, RETAINED_SAVE_NOTICE
from ..retained_save import RetainedAlreadySaved
from ..explicit_queue import (BUSY, CHANGED, NEW, REUSED, TERMINAL, UNAVAILABLE, UNKNOWN,
                              QueueAdmission, queue_owner, queue_result, report_queue)
from ..pixiv_read_client import ArtworkDetailUnconfirmed
from ..pixiv_actions import ActionBusy, ActionError, ActionNeedsReconciliation
from ..pixiv_write_client import WriteIntent
from .pixiv_action_request import PixivActionRequest, observed_state_message, pixiv_action_failure_message


def _id(value) -> bool:
    return type(value) is str and re.fullmatch(r'[1-9][0-9]{0,19}', value) is not None


class CardActions:
    """1 つの画面が持つ、カード用の明示操作。`say` は結果文言の出力先。"""

    def __init__(self, services, say: Callable[[str], None], is_current: Callable[[], bool]):
        self.services = services
        self._say = say
        self._current = is_current
        self._busy: set[tuple[str, str]] = set()
        self._save_operations: dict[str, str] = {}

    def _operation_current(self, is_current):
        reader = getattr(self.services, 'live_client', None)

        def current():
            return (self._current() and (is_current is None or is_current())
                    and not getattr(self.services, 'closing', False)
                    and getattr(self.services, 'live_client', None) is reader)

        return current

    @property
    def actions(self):
        return getattr(self.services, 'pixiv_actions', None)

    def can_write(self) -> bool:
        return self.actions is not None

    def can_enqueue(self, *, novel=False) -> bool:
        if novel:
            return (getattr(self.services, 'novel_jobs', None) is not None
                    and callable(getattr(self.services, 'queue_explicit_novel', None)))
        return (getattr(self.services, 'managed_downloads', None) is not None
                and callable(getattr(self.services, 'save_explicit_work', None)))

    async def bookmark(self, work_id: str, author_id: str, author_name: str = '', *, is_current=None) -> bool:
        return await self._write('bookmark', work_id, author_id, author_name, is_current)

    async def follow(self, author_id: str, author_name: str = '', *, is_current=None) -> bool:
        return await self._write('follow', author_id, author_id, author_name, is_current)

    async def _write(self, kind: str, target: str, author_id: str, author_name: str, is_current) -> bool:
        request = PixivActionRequest(self.services, lambda: self._current() and (
            is_current is None or is_current()))
        actions, account = request.actions, request.account

        def notify(message):
            if not request.cancelled():
                self._say(message)

        if request.cancelled():
            return False
        noun = 'ブックマーク' if kind == 'bookmark' else 'フォロー'
        if actions is None:
            from .pixiv_action_buttons import pixiv_actions_unavailable_reason
            notify(pixiv_actions_unavailable_reason(request.services))
            return False
        if not _id(target) or not _id(author_id):
            notify(f'{noun}の対象を特定できません。作品や作者を開き直してください。')
            return False
        key = (kind, target)
        if key in self._busy:
            notify('この対象は処理中です。完了を待ってください。')
            return False
        self._busy.add(key)
        entity = 'illust' if kind == 'bookmark' else 'user'

        try:
            state = actions.state(account, entity, target) if account else None
            if state is not None and state.pending:
                notify('この対象は別の画面で処理中です。完了を待ってください。')
                return False
            if state is not None and state.unknown:
                notify('先の送信結果が未確認です。ビューアで結果を確認してください。')
                return False
            if state is not None and state.observed is True:
                notify(f'Pixivでは既に{noun}済みです。')
                return True
            notify('Pixivの状態を確認しています…')
            account = await request.verify_account()
            intent = WriteIntent(uuid4().hex, account, target,
                                 'bookmark_add' if kind == 'bookmark' else 'follow',
                                 'illust', author_id, 0)
            outcome = await request.submit(intent, author_name=author_name)
            messages = {
                'confirmed': f'{noun}しました。',
                'already': f'Pixivでは既に{noun}済みです。',
                'observed': observed_state_message(kind, outcome),
                'indeterminate': '送信結果を確認できません。結果を確認してから次の操作を行ってください。',
                'rejected': f'{noun}に失敗しました。',
                'cancelled': '送信前に操作を取り消しました。',
            }
            message = messages.get(outcome.status, '結果を確認できませんでした。')
            if outcome.status in ('rejected', 'indeterminate'):
                message = pixiv_action_failure_message(outcome, message)
            notify(message)
            return outcome.status in ('confirmed', 'already', 'observed')
        except ActionNeedsReconciliation:
            notify('先の送信結果が未確認です。ビューアで結果を確認してください。')
        except ActionBusy:
            notify('この対象は別の画面で処理中です。完了を待ってください。')
        except ActionError as error:
            notify(pixiv_action_failure_message(error, '認証または接続を確認できませんでした。再操作できます。'))
        finally:
            self._busy.discard(key)
        return False

    async def enqueue(self, work_id: str, *, is_current=None, wait_for_save=False,
                      queue_current=None, source=None, submit_queue=None, novel_author_id=None) -> bool:
        """Keep legacy save flows; tracked queue clicks freeze their authorized scope."""
        current = self._operation_current(is_current)
        if novel_author_id is not None:
            if wait_for_save or source is None or not current():
                return False
            return await self._enqueue_received(
                work_id, getattr(self.services, 'queue_explicit_novel', None),
                current, queue_current, source, novel_author_id=novel_author_id)
        submit = submit_queue if submit_queue is not None else getattr(self.services, 'queue_explicit_work', None)
        if not wait_for_save and source is not None and callable(submit):
            if not current():
                return False  # Stale events must never establish ownership.
            return await self._enqueue_received(work_id, submit, current, queue_current, source)

        def notify(message):
            if current():
                self._say(message)

        if not current():
            return False
        if not self.can_enqueue():
            notify('保存の準備ができていないため、キューへ積めません。')
            return False
        key = ('queue', work_id)
        if key in self._busy:
            notify('この対象は処理中です。完了を待ってください。')
            return False
        self._busy.add(key)
        operation = self._save_operations.setdefault(work_id, uuid4().hex)
        try:
            job = await self.services.save_explicit_work(work_id, operation, is_current=current)
            if getattr(job, 'state', None) in ('error', 'stopped') and current():
                # A new click may requeue a confirmed terminal failure. Keep
                # reusing the ID while acceptance or the outcome is unresolved.
                operation = self._save_operations[work_id] = uuid4().hex
                job = await self.services.save_explicit_work(work_id, operation, is_current=current)
            if job is not None:
                if not wait_for_save:
                    notify('ダウンロードキューへ積みました。')
                    return True
                notify('作品を保存しています…')
                saved = await self.services.wait_for_explicit_save(job)
                notify((f'作品を保存しました。保存先: {saved}' if isinstance(saved, str) else '作品を保存しました。') if saved else '作品を保存できませんでした。')
                if getattr(saved, 'refresh_failed', False):
                    notify('\u4fdd\u5b58\u306f\u3067\u304d\u305f\u304c\u4e00\u89a7\u306e\u66f4\u65b0\u3092\u78ba\u8a8d\u3067\u304d\u307e\u305b\u3093' + (f'\u3002\u4fdd\u5b58\u5148: {saved}' if saved and str(saved) else ''))
                if saved:
                    self._save_operations.pop(work_id, None)
                return bool(saved)
        except RetainedAlreadySaved:
            self._save_operations.pop(work_id, None)
            notify(RETAINED_SAVE_NOTICE)
            return True
        except ArtworkDetailUnconfirmed:
            notify(DETAIL_UNCONFIRMED)
        except Exception:
            notify('保存またはライブラリの更新を確認できません。キューとライブラリを確認してください。')
        finally:
            self._busy.discard(key)
        return False

    async def _enqueue_received(self, work_id, submit, view_current, queue_current, source,
                                *, novel_author_id=None):
        owner_current = queue_owner(self.services, queue_current)
        key = ('queue', work_id)

        def say(message, *, level='normal'):
            report_queue(self.services, source, message, level=level)
            if view_current():
                try:
                    self._say(message)
                except Exception:
                    pass  # The queue log already has the final result.
            else:
                from .queue_feedback import notify_detached_queue
                notify_detached_queue(message, level=level)

        # Keep the qualified ID for busy/replay tracking. Only the novel
        # service receives the numeric ID and the selected author's pin.
        novel = novel_author_id is not None
        remote_id = work_id.removeprefix('novel:') if novel else work_id
        if (not self.can_enqueue(novel=novel) or not _id(remote_id)
                or (novel and (remote_id == work_id or not _id(novel_author_id)))):
            say(UNAVAILABLE, level='error')
            return False
        if key in self._busy:
            say(BUSY)
            return False
        self._busy.add(key)
        previous = self._save_operations.get(work_id)
        operation = previous or uuid4().hex
        self._save_operations[work_id] = operation
        try:
            if not owner_current():
                say(CHANGED, level='error')
                return False
            admission = await submit(
                remote_id, operation, is_current=owner_current,
                explicit_retry_id=uuid4().hex if previous is not None else None,
                **({'author_id': novel_author_id} if novel else {}))
            message = queue_result(admission)
            if isinstance(admission, QueueAdmission):
                self._save_operations[work_id] = admission.operation_id
            say(message, level='normal' if message in (NEW, REUSED) else 'error')
            return message in (NEW, REUSED)
        except RetainedAlreadySaved:
            self._save_operations.pop(work_id, None)
            say(RETAINED_SAVE_NOTICE)
            return True
        except ArtworkDetailUnconfirmed:
            say(DETAIL_UNCONFIRMED, level='error')
        except Exception as error:
            from .queue_feedback import queue_failure
            reason, _stop_batch = queue_failure(error)
            say(reason, level='error')
        finally:
            self._busy.discard(key)
        return False
