from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class QueueAdmission:
    job: object
    created: bool
    operation_id: str


NEW = 'ダウンロードキューへ積みました。'
REUSED = '既存のキュー項目を使用します。新規追加はありません。'
TERMINAL = '既存のキュー項目は失敗または停止済みです。キューを確認してください。'
CHANGED = '対象や保存条件が変わったため、キューには追加しませんでした。'
UNKNOWN = 'キューの受付結果を確認できません。キューを確認してください。'
BUSY = 'この対象は処理中です。完了を待ってください。'
UNAVAILABLE = '保存の準備ができていないため、キューへ積めません。'


def queue_owner(services, eligible=None):
    # Navigation is not a change of reader, destination or admission owner.
    names = ('live_client', 'managed_downloads', 'static_jobs', 'ugoira',
             'native_profile', '_save_drain_admission')
    pinned = tuple((name, getattr(services, name, None)) for name in names)

    def current():
        return (not getattr(services, 'closing', False)
                and all(getattr(services, name, None) is value for name, value in pinned)
                and (eligible is None or eligible()))
    return current


def queue_result(admission):
    if admission is None:
        return CHANGED
    if not isinstance(admission, QueueAdmission) or admission.job is None:
        return UNKNOWN
    if admission.created:
        return NEW
    return TERMINAL if getattr(admission.job, 'state', None) in ('error', 'stopped') else REUSED


def report_queue(services, source, message, *, level='normal'):
    # The Queue view consumes queue_log, not the automation shared log.
    # Only fixed messages and source labels, never public work IDs or paths.
    log = getattr(services, 'queue_log', None)
    if log is not None:
        try:
            log.append(f'{source}：{message}', level=level)
        except Exception:
            pass  # A UI/log sink does not reverse a committed admission.
