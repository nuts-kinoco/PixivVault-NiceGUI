"""Explain how to recover from the stop that prevented the request."""

from ..acquisition_stop import stop_code
from ..job_failure import job_failure_text

SAVED_VIEWING = '保存済みの作品は閲覧できます。'
VIEWING_SCOPE = SAVED_VIEWING + '前回の一覧は端末に残っていても表示できない場合があります。'
PROCESS_RATE_STOP_MESSAGE = ('取得停止中です（アクセス制限）。' + VIEWING_SCOPE
                             + '取得を再開するにはアプリの再起動が必要です。')
_CHECK_STOP = '「取得停止の確認・回復」が使える場合は、状態を確認してください。'

FORBIDDEN_REASON = ('特定の作品だけへの拒否か判別できず、取得全体を停止しました。'
                    '停止後の新しい取得は未処理です。')
AUTH_RECOVERY = '設定の「選択したCookieの認証を確認」で認証と保存に成功すると、停止が解除されます。'
FORBIDDEN_SCOPE = (FORBIDDEN_REASON + VIEWING_SCOPE + _CHECK_STOP + AUTH_RECOVERY
                   + '解決しない場合は停止履歴を消さず、ログイン情報とアクセス権の確認を依頼してください。')
FORBIDDEN_NOTICE = '取得停止中です（HTTP 403・アクセス拒否）。' + FORBIDDEN_SCOPE


def is_network_stop(error):
    return stop_code(error) in ('network_stopped', 'process_rate_stopped', 'verification_pending', 'retry_pending')


def network_stop_message(error=None):
    if error is None:
        return '取得停止中です。' + VIEWING_SCOPE + _CHECK_STOP
    return stop_message(stop_code(error), getattr(error, 'status_code', None))


def stop_message(code, status=None):
    if code == 'process_rate_stopped':
        return PROCESS_RATE_STOP_MESSAGE
    if code in ('network_gate_busy', 'verification_pending', 'retry_pending'):
        return job_failure_text(code)
    if code == 'network_gate_unavailable':
        return '取得停止の記録を確認できません。' + VIEWING_SCOPE + _CHECK_STOP
    if code == 'network_stopped' and status == 403:
        return FORBIDDEN_NOTICE
    if code == 'network_stopped' and status in (401, 429):
        reason = ('取得停止中です（認証エラー）。認証を確認できないため、取得を停止しました。' if status == 401 else
                  '取得停止中です（アクセス制限）。アクセス制限のため、新しい取得を停止しました。')
        return reason + VIEWING_SCOPE + _CHECK_STOP
    reason = {401: '認証エラー', 403: 'アクセス拒否', 429: 'アクセス制限'}.get(
        status, '通信制限')
    return f'取得停止中です（{reason}）。' + VIEWING_SCOPE + _CHECK_STOP


# Borrowed reads report the shared stop as vault codes. These are the codes the
# personal search already treats as a stop (personal_ranking_view); keep them in step.
_VAULT_STOPPED = frozenset(('pixiv-network-stopped', 'verification-pending'))
_VAULT_UNKNOWN = frozenset(('borrow-stop-unverified', 'pixiv-outcome-uncertain',
                            'shared-get-outcome-uncertain', 'shared-stop-migration-required'))
_VAULT_BUSY = frozenset(('pixiv-network-busy',))


def refusal_kind(error):
    """Sort a refused fetch for the screen; this never decides when to stop.

    'stopped': a recorded stop or the process 429 stop. Retrying is refused the same way.
    'busy':    another process holds the network record for a moment. Retrying later is fine.
    'unknown': the stop record could not be read. Treat it like a stop until it is checked.
    None:      an ordinary failure; the screen keeps its usual retry.
    """
    code = stop_code(error)
    if code in ('network_stopped', 'process_rate_stopped', 'verification_pending', 'retry_pending'):
        return 'stopped'
    if code == 'network_gate_busy':
        return 'busy'
    if code == 'network_gate_unavailable':
        return 'unknown'
    from ..external_vault import VaultError
    if isinstance(error, VaultError):
        vault_code = getattr(error, 'code', None)
        if vault_code in _VAULT_STOPPED:
            return 'stopped'
        if vault_code in _VAULT_UNKNOWN:
            return 'unknown'
        if vault_code in _VAULT_BUSY:
            return 'busy'
    return None


def refusal_message(error):
    """The text for a refusal that refusal_kind recognised."""
    if stop_code(error):
        return network_stop_message(error)
    kind = refusal_kind(error)
    if kind == 'busy':
        return stop_message('network_gate_busy')
    from ..premium_read import unavailable_message
    return (unavailable_message(getattr(error, 'code', None))
            or stop_message('network_gate_unavailable' if kind == 'unknown' else 'network_stopped'))
