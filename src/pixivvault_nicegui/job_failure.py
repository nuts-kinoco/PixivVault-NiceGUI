"""Allowlisted job diagnostics: never serialize exception text or attributes."""
import errno

from .acquisition_stop import stop_code


_MESSAGES = {
    "unexpected_html": "PixivからJSONの代わりにHTMLが返ったため、今回の取得と待機中の取得を止めました。ログイン状態を確認してから再開してください。",
    "read_deadline": "制限時間内に取得できませんでした。通信状態を確認してください。",
    "read_response_rejected": "応答を確認できず、取得に失敗しました。",
    "network_stopped": "取得停止中です。「取得停止の確認・回復」が使える場合は、状態を確認してください。",
    "network_gate_busy": "別の処理が通信記録を使用中です。少し待ってからやり直してください。",
    "network_gate_unavailable": "取得停止の記録を確認できません。「取得停止の確認・回復」が使える場合は、状態を確認してください。",
    "process_rate_stopped": "アクセス制限（HTTP 429）で取得を停止しました。アプリの再起動後に手動で再開してください。",
    "http_forbidden": "アクセス拒否（HTTP 403）で取得できませんでした。「取得停止の確認・回復」で現在の状態を確認してください。",
    "http_not_found": "作品または画像が見つかりません（HTTP 404）。",
    "zip_member_ambiguous": "ZIP内の名前が複数の作品に一致し、帰属が曖昧なため更新を停止しました。元の ZIP は保持しています。",
    "legacy_zip_corrupt": "既存の作者ZIPが破損しているため更新できません。元のZIPを確認し、必要ならバックアップから復元してください。",
    "legacy_zip_replace_failed": "作者ZIPを置き換えられませんでした。ZIPを使用中のアプリを閉じ、保存先の権限と状態を確認して再試行してください。",
    "interrupted": "アプリの終了または異常終了で処理が中断されました。途中の保存は未完了です。再試行してください。",
    "permission_denied": "ファイル操作のアクセス権限がありません。保存先の権限を確認してください。",
    "operation_timeout": "処理が制限時間を超えました。通信状態などを確認してください。",
    "author_zip_unsettled": "作者ZIPの保存が未確定のため、この作者だけ保留しました。元のZIPを確認してください。",
    "author_zip_busy": "作者ZIPを使用中か更新できません。開いているウィンドウを閉じて、少し待ってから再試行してください。",
    "author_zip_invalid": "作者ZIPを検証できないため保存を保留しました。元のZIPを確認してください。",
    "author_zip_legacy_name": "旧形式のファイル名を安全に維持できないため、この作者のZIPへの追記を保留しました。元のZIPは変更していません。",
    "bookmark_link_rollback_unconfirmed": "保存に失敗し、新しく作ったブックマークリンクの取り消しを確認できません。保存先を確認してください。",
    "disk_full": "保存先の空き容量が不足しています。空き容量を確認してください。",
    "file_missing": "処理に必要なファイルが見つかりません。保存先や入力を確認してください。",
    "image_format_invalid": "画像形式に対応していないか、画像データが破損しています。",
    "image_size_limit": "画像サイズが保存可能な範囲外です。データ量または画素数の上限を確認してください。",
    "response_too_large": "画像1枚の大きさが取得上限（256MiB）を超えているため保存できませんでした。他の作品の取得は続けます。",
    "ugoira_response_too_large": "うごイラZIPの大きさが取得上限（64MiB）を超えているため保存できませんでした。他の作品の取得は続けます。",
    "download_size_limit": "作品の合計サイズが保存上限を超えています。",
    "target_exists_conflict": "書き出し先に同名のファイルが既にあるため上書きしませんでした。既存のファイルと元の保存データは変更していません。",
    "storage_capacity": "管理領域の保存作品数（または保存台帳の大きさ）が上限に達しました。これ以上は保存できません。",
    "ugoira_mp4_failed": "MP4変換を完了できませんでした。画像の寸法などの変換条件と既存の動画変換環境を確認してください。",
    "novel_storage_io": "小説のファイル操作に失敗しました。保存先の状態を確認してください。",
    "novel_storage_integrity": "小説の保存データの整合性を確認できません。保存先を確認してください。",
    "novel_publication_unconfirmed": "小説の保存結果を確認できません。保存済みデータの照合が必要です。",
}


def job_failure_text(code):
    """Unknown/legacy values have no public detail; callers keep their fallback."""
    return _MESSAGES.get(code, "") if type(code) is str else ""


class JobFailure(Exception):
    """Explicit safe-code carrier across a product's sanitized error boundary.

    The message remains internal. Only an exact allowlisted reason code may
    reach job persistence/UI; never infer codes from str/repr, paths or causes.
    """
    def __init__(self, message="", *, reason_code="runner_failed"):
        super().__init__(message)
        self.reason_code = reason_code if job_failure_text(reason_code) else "runner_failed"


class TargetExistsConflict(JobFailure, ValueError):
    """Export destination already holds a same-name file that is not ours; never overwritten."""
    def __init__(self, message="projection collision"):
        super().__init__(message, reason_code="target_exists_conflict")


def read_failure_code(error):
    """Public read diagnostics shared by request notices and the durable job."""
    from .pixiv_read_client import ReadDeadlineExceeded, ResponseRejected, UnexpectedHTML
    # HTTPStatusRejected also derives from ResponseRejected. Never hide a
    # specific HTTP result, nor infer a cause from exception text or attributes.
    if type(error) is ReadDeadlineExceeded:
        return "read_deadline"
    if type(error) is ResponseRejected:
        return "read_response_rejected"
    if type(error) is UnexpectedHTML:
        return "unexpected_html"
    return None


def job_failure_code(error):
    if isinstance(error, JobFailure):
        code = error.reason_code
        return code if job_failure_text(code) else "runner_failed"
    from .pixiv_read_client import HTTPStatusRejected
    from .request_policy import is_single_work_denial
    reason = stop_code(error)
    if reason:
        return reason
    if type(error) is HTTPStatusRejected and error.status_code == 403 and is_single_work_denial(error):
        return "http_forbidden"
    from .pixiv_read_client import ResponseLimitExceeded, UgoiraResponseLimitExceeded
    if type(error) is UgoiraResponseLimitExceeded:
        return "ugoira_response_too_large"
    if type(error) is ResponseLimitExceeded:
        return "response_too_large"
    read_code = read_failure_code(error)
    if read_code:
        return read_code
    # Exact built-in types avoid interpreting third-party payload attributes.
    if type(error) is PermissionError:
        return "permission_denied"
    if type(error) is TimeoutError:
        return "operation_timeout"
    if type(error) is FileNotFoundError:
        return "file_missing"
    if type(error) is OSError and type(error.errno) is int and error.errno == errno.ENOSPC:
        return "disk_full"
    return "runner_failed"
