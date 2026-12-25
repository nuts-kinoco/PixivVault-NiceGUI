"""Bounded native authentication diagnostics; never includes remote text."""
from dataclasses import dataclass


@dataclass(frozen=True)
class NativeAuthResult:
    code: str
    status_code: int | None = None
    response_origin: str | None = None
    automatic_deferred: bool = False

    @property
    def ok(self):
        return self.code in ('verified', 'recovered', 'recovered_restart')

    @property
    def message(self):
        if self.code == 'verification_pending':
            from .job_failure import job_failure_text
            return job_failure_text(self.code)
        if self.automatic_deferred and self.code == 'recovered':
            return '取得停止を解除しましたが、自動取得は次回起動まで行いません。'
        if self.automatic_deferred and self.code == 'recovered_restart':
            return '取得停止を解除し、保存したCookieでの取得は次回起動から再開できます。'
        if self.code == 'stopped' and self.status_code == 401:
            return '認証エラーで取得を停止しています。有効なCookieを選び、「選択したCookieの認証を確認」を押してください。'
        if self.code == 'rate_limited':
            return {
                'retry_after': 'HTTP 429 の指定待機時間（Retry-After）が残っています。今回は通信していません。',
                'received': 'Pixivから429が返されました。通信を止めて待機しています。時間を置いて状態を確認してください。',
                'persisted': '以前のアクセス制限（HTTP 429）の記録があります。取得停止の確認・回復で状態を確認してください。',
                'process': 'この起動でのアクセス制限に達したため、通信を停止しています。今回の操作では通信していません。',
            }.get(self.response_origin, 'アクセス制限により取得を停止しています。今回の応答は未確認です。')
        return {
            'recovery_account_mismatch': '停止は解除されていないため、停止時と同じアカウントのCookieを選んでください。',
            'recovered': '認証を確認し、Cookieを保存しました。取得を再開できます。',
            'recovered_restart': '認証を確認し、Cookieを保存しました。取得を再開するにはアプリを起動し直してください。',
            'verified': '認証を確認できました。変更した設定を保存してください。',
            'cookie_unreadable': 'Cookieを読み込めません。選択したファイルの形式・有効期限・読取権限を確認してください。通信は行っていません。',
            'owner_absent': '共有STOPの初期設定が完了していません。アプリを再起動してください。認証通信は行っていません。',
            'legacy_stop_migration': '以前の保存先に停止記録があります。待機時間が過ぎてから「停止履歴を確認」で引き継ぎ、再起動後に設定で認証を確認してください。移行中は保存先を変更できません。',
            'local_unavailable': 'STOP保護または設定の保存状態を確認できません。記録を保持したまま設定画面で確認してください。Pixivの認証失敗ではありません。',
            'uncertain': '前回の通信結果が不明なため取得を停止しています。「取得停止の確認・回復」で記録を確認してください。',
            'busy': '別の通信または設定処理が実行中です。完了を待ってから確認してください。',
            'stop_rechecked': '通信記録を確認できました。設定画面から認証を確認できます。通常画面を開くにはアプリを再起動してください。',
            'profile_changed': '起動後に設定が変わりました。新しい設定を反映するにはアプリを再起動してください。',
            'stopped': '既存のSTOP記録により通信を停止しています。停止理由を確認してください。Cookieの再選択では解除されません。',
            'remote_denied': 'Pixivが認証確認の通信を拒否しました。追加通信を止めています。ブラウザーで認証状態を確認してください。',
            'identity_unverified': 'Pixivの応答からログイン状態を確認できません。ブラウザーで認証・ログイン要求を確認してください。',
            'process_rate_stopped': 'この起動でのアクセス制限に達したため、通信を停止しています。今回の操作では通信していません。',
            'communication_failed': '通信を完了できませんでした。接続状態を確認してください。認証拒否かどうかは未確認です。',
            'closed': '終了処理中のため認証確認を中止しました。',
        }.get(self.code, '認証確認の結果を取得できませんでした。')
