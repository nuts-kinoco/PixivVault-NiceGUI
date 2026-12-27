"""Keep an explicit Pixiv operation bound to its originating screen and account."""
from ..pixiv_actions import ActionCancelled
from ..job_failure import job_failure_text


_FAILURE_MESSAGES = {
    'verification_pending': job_failure_text('verification_pending'),
    'retry_pending': job_failure_text('retry_pending'),
    'cookie_authentication_failed': 'Pixivのログインを確認できません。Cookieの期限を確認し、設定でログイン済みのCookieを選び直してください。',
    'api_rejected': 'Pixivが操作を拒否しました。Pixivで対象を開き、ログイン状態と操作できるかを確認してください。',
    'network_stopped': 'Pixivへの通信が停止中です。「取得停止の確認・回復」が使える場合は、状態を確認してください。',
    'rate_limited': 'Pixivの利用制限（HTTP 429）で操作を完了できませんでした。「取得停止の確認・回復」が使える場合は、状態を確認してください。',
    'network_gate_busy': '別の処理が通信記録を使用中のため、操作は送信しませんでした。',
    'stop_state_unavailable': '通信停止の状態を確認できません。設定の通信停止の案内に従ってください。',
    'csrf_format_changed': 'Pixivのページ形式から送信に必要な情報を取得できませんでした。Pixivで直接操作するか、アプリの更新を確認してください。',
    'response_format_changed': 'Pixivの応答形式を読み取れませんでした。Pixivで対象の状態を確認し、アプリの更新を確認してください。',
    'response_unknown': 'Pixivの応答形式から結果を確認できません。Pixivで状態を確認してください。',
    'missing_or_ambiguous_bookmark_id': 'Pixivの応答形式からブックマークを特定できません。Pixivで状態を確認してください。',
    'unverified_bookmark_receipt': 'Pixivの作品情報から解除するブックマークを特定できません。Pixivで状態を確認してください。',
    'pixiv_action_account_changed': 'Pixivアカウントが変わりました。設定でアカウントを確認してから対象を開き直してください。',
    'connection_failed': 'Pixivに接続できませんでした。接続を確認してから押し直してください。',
    'pixiv_action_deadline': 'Pixivの確認が時間内に終わりませんでした。接続と対象の状態を確認してください。',
    'pixiv_action_busy': 'この対象は別の画面で処理中です。完了を待ってください。',
    'pixiv_action_requires_reconciliation': '先の送信結果が未確認です。Pixivで状態を確認してください。',
}


def observed_state_message(kind, outcome):
    """Describe the read-back, not an unproven remote mutation."""
    state = getattr(outcome, 'remote_state', None)
    if kind != 'follow' or type(state) is not bool:
        return 'Pixivの現在の状態を確認しました。'
    label = 'フォロー中' if state else '未フォロー'
    when = '操作後の状態' if getattr(outcome, 'reason', None) == 'post_state_verified' else '現在の状態'
    return f'Pixivで{when}が「{label}」であることを確認しました。'


def pixiv_action_failure_message(result, default):
    write = getattr(result, 'write_result', None)
    reason = getattr(result, 'reason', None) or getattr(result, 'code', None)
    return _FAILURE_MESSAGES.get(reason) or _FAILURE_MESSAGES.get(getattr(write, 'reason', None), default)


def pixiv_action_services(services):
    """Resolve view-specific media proxies to their shared application owner."""
    while (parent := getattr(services, '_pixiv_action_services', None)) is not None:
        services = parent
    return services


class PixivActionRequest:
    def __init__(self, services, is_current):
        self.services = pixiv_action_services(services)
        self._is_current = is_current
        self._revision = getattr(self.services, 'pixiv_actions_revision', None)
        self.actions = getattr(self.services, 'pixiv_actions', None)
        self.account = self.actions.cached_verified_account_id if self.actions is not None else None
        self._reader = getattr(self.services, 'live_client', None)

    def cancelled(self):
        return (not self._is_current()
                or getattr(self.services, 'closing', False)
                or getattr(self.services, 'pixiv_actions', None) is not self.actions
                or getattr(self.services, 'pixiv_actions_revision', None) != self._revision
                or getattr(self.services, 'live_client', None) is not self._reader
                or (self.account is not None
                    and self.actions.cached_verified_account_id != self.account))

    async def verify_account(self):
        if self.cancelled():
            raise ActionCancelled()
        if self.account is None:
            self.account = await self.actions.verify_account(cancelled=self.cancelled)
        if self.cancelled():
            raise ActionCancelled()
        return self.account

    async def submit(self, intent, *, author_name, reconcile=False):
        if self.cancelled() or self.account is None or intent.account_id != self.account:
            raise ActionCancelled()
        send = self.actions.reconcile if reconcile else self.actions.execute
        # PixivActions also calls this guard at the final pre-POST checkpoint.
        return await send(intent, author_name=author_name, cancelled=self.cancelled)
