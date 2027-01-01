"""Fixed user-visible queue failure reasons; transport remains the authority."""

from ..explicit_queue import CHANGED, UNKNOWN
from ..job_failure import job_failure_code, job_failure_text
from ..job_service import JobCancelled
from ..legacy_retry_errors import DownloadQueueCapacityReached
from ..pixiv_read_client import ArtworkDetailUnconfirmed, AuthenticationMissing, HTTPStatusRejected
from .artwork_status import DETAIL_UNCONFIRMED
from .network_stop_message import refusal_kind, refusal_message


def notify_detached_queue(message, *, level='normal'):
    """Non-blocking page-wide notice, backed separately by the queue log."""
    try:
        from .action_controls import notify_action
        notify_action(message, type='negative' if level == 'error' else 'info',
                      timeout=5, close_button=True)
    except (RuntimeError, AttributeError):
        pass  # The originating client has closed; the queue log remains.


def queue_failure(error):
    """Return fixed text and whether a batch must stop instead of trying the next item."""
    if isinstance(error, ArtworkDetailUnconfirmed):
        return DETAIL_UNCONFIRMED, False
    if isinstance(error, JobCancelled):
        return CHANGED, True
    if isinstance(error, AuthenticationMissing):
        return '認証を確認できないため、キューには追加しませんでした。', True
    kind = refusal_kind(error)
    if kind:
        return refusal_message(error), True
    if isinstance(error, HTTPStatusRejected) and error.status_code in (401, 403, 429):
        labels = {401: '認証エラー', 403: 'アクセス拒否', 429: 'アクセス制限'}
        return f'{labels[error.status_code]}（HTTP {error.status_code}）のため、キューには追加しませんでした。', True
    if isinstance(error, DownloadQueueCapacityReached):
        return '保存キューが上限に達したため、追加できませんでした。', True
    return job_failure_text(job_failure_code(error)) or UNKNOWN, False
